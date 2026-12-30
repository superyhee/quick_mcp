#!/usr/bin/env bash
#
# deploy-lightsail.sh —— 把 code-agent 部署到一台 Lightsail 实例（原型）
#
#   ./deploy-lightsail.sh deploy [--region R] [--name N] [--bundle B] [--domain D] [--github-token-file F] [--no-snapshots]
#   ./deploy-lightsail.sh update          上传最新代码，远程重建镜像并重启
#   ./deploy-lightsail.sh status          实例状态、MCP 地址、健康检查
#   ./deploy-lightsail.sh token           打印访问令牌（填到 Quick 连接器里）
#   ./deploy-lightsail.sh rotate-token    换新令牌并重启
#   ./deploy-lightsail.sh allow-ssh       把 SSH 放行到你当前的 SSH 出口 IP（换了网络时用；也可 SSH_CIDR=x.x.x.x/32 指定）
#   ./deploy-lightsail.sh ssh             登录实例
#   ./deploy-lightsail.sh destroy [--no-final-snapshot]   先建最终快照，再删除实例和静态 IP
#
# 本机保存：~/.config/code-agent-lightsail/<name>/{token, id_rsa, known_hosts}（权限 600）
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "${HERE}/.." && pwd)"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-west-2}}"
NAME="code-agent"
BUNDLE="medium_3_0"            # 2 vCPU / 4 GB / 80 GB SSD，含公网 IPv4
BLUEPRINT="amazon_linux_2023"
DOMAIN=""
GH_FILE=""
SNAPSHOTS=1
FINAL_SNAPSHOT=1

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[注意]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[错误]\033[0m %s\n' "$*" >&2; exit 1; }

CMD="${1:-}"; shift || true
while [[ $# -gt 0 ]]; do
  case "$1" in
    --region) REGION="$2"; shift 2 ;;
    --name) NAME="$2"; shift 2 ;;
    --bundle) BUNDLE="$2"; shift 2 ;;
    --domain) DOMAIN="$2"; shift 2 ;;
    --github-token-file) GH_FILE="$2"; shift 2 ;;
    --no-snapshots) SNAPSHOTS=0; shift ;;
    --no-final-snapshot) FINAL_SNAPSHOT=0; shift ;;
    *) die "未知参数: $1" ;;
  esac
done

command -v aws >/dev/null || die "需要 aws CLI"
LS=(aws --region "${REGION}" lightsail)
IP_NAME="${NAME}-ip"
KEY_NAME="${NAME}-key"
STATE="${HOME}/.config/code-agent-lightsail/${REGION}-${NAME}"
KEY="${STATE}/id_rsa"
SSH_OPTS=(-i "${KEY}" -o UserKnownHostsFile="${STATE}/known_hosts" -o StrictHostKeyChecking=accept-new
          -o ConnectTimeout=10 -o ServerAliveInterval=30 -o LogLevel=ERROR)

ip()      { "${LS[@]}" get-static-ip --static-ip-name "${IP_NAME}" --query staticIp.ipAddress --output text; }
host()    { if [[ -n "${DOMAIN}" ]]; then echo "${DOMAIN}"; elif [[ -f "${STATE}/domain" ]]; then cat "${STATE}/domain"; else echo "$(ip | tr . -).sslip.io"; fi; }
remote()  { ssh "${SSH_OPTS[@]}" "ec2-user@$(ip)" "$@"; }
my_ip()   { curl -fsS --max-time 10 https://checkip.amazonaws.com | tr -d '[:space:]'; }

set_ports() {
  "${LS[@]}" put-instance-public-ports --instance-name "${NAME}" --port-infos \
    "fromPort=80,toPort=80,protocol=tcp,cidrs=0.0.0.0/0" \
    "fromPort=443,toPort=443,protocol=tcp,cidrs=0.0.0.0/0" \
    "fromPort=22,toPort=22,protocol=tcp,cidrs=$1" >/dev/null
}

open_ports() {
  # 公司 VPN 往往按目的地走不同的出口 IP，checkip 看到的不一定是 SSH 用的那个。
  # 所以先临时开放 22（只接受密钥登录），SSH 登进去读出真实来源 IP，再收紧到这个 IP。也可用 SSH_CIDR 直接指定。
  if [[ -n "${SSH_CIDR:-}" ]]; then
    say "防火墙：80/443 对外开放；22 只放行 ${SSH_CIDR}"
    set_ports "${SSH_CIDR}"; return
  fi
  local t0 src=""; t0=$(date +%s)
  say "临时开放 22 端口，探测你的 SSH 出口 IP…"
  set_ports 0.0.0.0/0
  for _ in $(seq 1 36); do
    src="$(remote 'echo ${SSH_CLIENT%% *}' 2>/dev/null || true)"
    [[ "${src}" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] && break
    src=""; sleep 5
  done
  if [[ -z "${src}" ]]; then
    set_ports "$(my_ip)/32"
    die "3 分钟内 SSH 登不上，已把 22 收回为只放行 $(my_ip)；网络环境特殊时用 SSH_CIDR=x.x.x.x/32 ./deploy-lightsail.sh allow-ssh"
  fi
  set_ports "${src}/32"
  say "防火墙：80/443 对外开放；22 只放行你的 SSH 出口 IP ${src}（临时开放了 $(( $(date +%s) - t0 )) 秒）"
}

wait_running() {
  say "等待实例启动…"
  for _ in $(seq 1 60); do
    [[ "$("${LS[@]}" get-instance-state --instance-name "${NAME}" --query state.name --output text 2>/dev/null)" == running ]] && return 0
    sleep 5
  done
  die "实例 5 分钟内没有进入 running 状态"
}

wait_bootstrap() {
  say "等待启动脚本装好 Docker（首次约 2–4 分钟）…"
  for _ in $(seq 1 60); do
    if remote "test -f /var/lib/code-agent/bootstrap.done" 2>/dev/null; then return 0; fi
    sleep 10
  done
  die "启动脚本 10 分钟内没完成，登录后查看 /var/log/code-agent-bootstrap.log"
}

install() {     # 送代码和令牌上去，重建镜像，启动服务
  say "上传代码和令牌，在实例上构建镜像（首次约 3–5 分钟）"
  local tmp; tmp="$(mktemp -d)"
  mkdir -p "${tmp}/build/cloud" "${tmp}/secrets"
  cp "${SRC}/pi_tools_mcp.py" "${tmp}/build/"
  cp "${HERE}/Dockerfile" "${HERE}/Caddyfile" "${tmp}/build/cloud/"
  cp "${STATE}/token" "${tmp}/secrets/token"
  if [[ -f "${STATE}/github-token" ]]; then
    printf 'GH_TOKEN=%s\n' "$(cat "${STATE}/github-token")" > "${tmp}/secrets/env"
  else
    : > "${tmp}/secrets/env"
  fi
  printf 'DOMAIN=%s\n' "$(host)" > "${tmp}/code-agent.env"
  chmod 600 "${tmp}/secrets/"*
  COPYFILE_DISABLE=1 tar --no-mac-metadata --no-xattrs -C "${tmp}" -czf "${tmp}.tgz" . 2>/dev/null \
    || COPYFILE_DISABLE=1 tar -C "${tmp}" -czf "${tmp}.tgz" .
  scp -q "${SSH_OPTS[@]}" "${tmp}.tgz" "ec2-user@$(ip):/tmp/code-agent.tgz"
  rm -rf "${tmp}" "${tmp}.tgz"
  remote 'set -e; d=$(mktemp -d); tar -C "$d" -xzf /tmp/code-agent.tgz; rm -f /tmp/code-agent.tgz
    sudo rsync -a --delete "$d/build/" /srv/code-agent/build/ 2>/dev/null || { sudo rm -rf /srv/code-agent/build; sudo cp -r "$d/build" /srv/code-agent/build; }
    sudo install -m 600 "$d/secrets/token" /srv/code-agent/secrets/token
    sudo install -m 600 "$d/secrets/env" /srv/code-agent/secrets/env
    sudo install -m 644 "$d/code-agent.env" /etc/code-agent.env
    rm -rf "$d"
    sudo /usr/local/bin/code-agent-update'
}

wait_healthy() {
  local url="https://$(host)/healthz"
  say "等待 HTTPS 就绪（申请证书约 1 分钟）…"
  for _ in $(seq 1 36); do
    if curl -fsS --max-time 10 "${url}" >/dev/null 2>&1; then say "健康检查通过：$(curl -fsS --max-time 10 "${url}")"; return 0; fi
    sleep 5
  done
  warn "3 分钟内健康检查没通过，可用 ./deploy-lightsail.sh ssh 登录后看 journalctl -u caddy -u code-agent"
}

case "${CMD}" in
  deploy)
    ACC="$(aws sts get-caller-identity --query Account --output text)"
    warn "将在账号 ${ACC}、区域 ${REGION} 创建 Lightsail 实例 ${NAME}（${BUNDLE}）、静态 IP、密钥对$([[ ${SNAPSHOTS} == 1 ]] && echo '，并开启每日自动快照')，会产生费用。"
    read -r -p "确认继续？[y/N] " ans; [[ "${ans}" =~ ^[Yy]$ ]] || { say "已取消"; exit 0; }
    mkdir -p "${STATE}"; chmod 700 "${STATE}"
    [[ -f "${STATE}/token" ]] || { (umask 077; openssl rand -hex 32 > "${STATE}/token"); say "已生成访问令牌（保存在 ${STATE}/token）"; }
    if [[ -n "${GH_FILE}" ]]; then (umask 077; tr -d '[:space:]' < "${GH_FILE}" > "${STATE}/github-token"); fi
    [[ -n "${DOMAIN}" ]] && echo "${DOMAIN}" > "${STATE}/domain"
    if [[ ! -f "${KEY}" ]]; then
      say "创建 SSH 密钥对 ${KEY_NAME}"
      (umask 077; "${LS[@]}" create-key-pair --key-pair-name "${KEY_NAME}" --query privateKeyBase64 --output text > "${KEY}")
    fi
    say "创建实例 ${NAME}"
    "${LS[@]}" create-instances --instance-names "${NAME}" --availability-zone "${REGION}a" \
      --blueprint-id "${BLUEPRINT}" --bundle-id "${BUNDLE}" --key-pair-name "${KEY_NAME}" \
      --user-data "file://${HERE}/lightsail-bootstrap.sh" --tags key=project,value=code-agent >/dev/null
    wait_running
    say "分配并绑定静态 IP"
    "${LS[@]}" allocate-static-ip --static-ip-name "${IP_NAME}" >/dev/null
    "${LS[@]}" attach-static-ip --static-ip-name "${IP_NAME}" --instance-name "${NAME}" >/dev/null
    open_ports
    if [[ ${SNAPSHOTS} == 1 ]]; then
      "${LS[@]}" enable-add-on --resource-name "${NAME}" \
        --add-on-request 'addOnType=AutoSnapshot,autoSnapshotAddOnRequest={snapshotTimeOfDay=18:00}' >/dev/null
      say "已开启每日自动快照（UTC 18:00，即北京时间凌晨 2 点）"
    fi
    sleep 15
    wait_bootstrap
    install
    wait_healthy
    echo
    echo "  MCP 地址: https://$(host)/mcp"
    echo "  令牌:     ./deploy-lightsail.sh token"
    ;;
  update)  install; wait_healthy ;;
  status)
    echo "实例:     ${NAME}（$("${LS[@]}" get-instance-state --instance-name "${NAME}" --query state.name --output text)）"
    echo "静态 IP:  $(ip)"
    echo "MCP 地址: https://$(host)/mcp"
    printf '健康检查: '; curl -fsS --max-time 10 "https://$(host)/healthz" || echo "（还没就绪）"; echo
    ;;
  token)   cat "${STATE}/token" ;;
  rotate-token)
    (umask 077; openssl rand -hex 32 > "${STATE}/token")
    install; wait_healthy
    say "已换新令牌，记得同步更新 Quick 连接器"
    ;;
  allow-ssh) open_ports ;;
  ssh)     ssh "${SSH_OPTS[@]}" "ec2-user@$(ip)" ;;
  destroy)
    if [[ ${FINAL_SNAPSHOT} == 1 ]]; then
      SNAP="${NAME}-final-$(date +%Y%m%d-%H%M%S)"
      warn "将先创建最终快照 ${SNAP}（按存储量计费），再删除实例 ${NAME} 和静态 IP ${IP_NAME}。"
    else
      warn "将删除实例 ${NAME} 和静态 IP ${IP_NAME}，不保留快照：工作区里没有推到远程仓库的代码会全部丢失。"
    fi
    read -r -p "确认删除？[y/N] " ans; [[ "${ans}" =~ ^[Yy]$ ]] || { say "已取消"; exit 0; }
    if [[ ${FINAL_SNAPSHOT} == 1 ]]; then
      "${LS[@]}" create-instance-snapshot --instance-name "${NAME}" --instance-snapshot-name "${SNAP}" >/dev/null
      say "等待快照完成…"
      for _ in $(seq 1 120); do
        st="$("${LS[@]}" get-instance-snapshot --instance-snapshot-name "${SNAP}" --query instanceSnapshot.state --output text 2>/dev/null || true)"
        [[ "${st}" == available ]] && break
        [[ "${st}" == error ]] && die "快照失败，已停止删除"
        sleep 10
      done
      [[ "${st}" == available ]] || die "快照 20 分钟内没完成，已停止删除；稍后再试"
      say "快照 ${SNAP} 已完成（以后可以用它新建实例恢复数据）"
    fi
    "${LS[@]}" detach-static-ip --static-ip-name "${IP_NAME}" >/dev/null 2>&1 || true
    "${LS[@]}" release-static-ip --static-ip-name "${IP_NAME}" >/dev/null 2>&1 || true
    "${LS[@]}" delete-instance --instance-name "${NAME}" >/dev/null
    "${LS[@]}" delete-key-pair --key-pair-name "${KEY_NAME}" >/dev/null 2>&1 || true
    rm -f "${KEY}" "${STATE}/known_hosts"
    say "已删除。本机的令牌还在 ${STATE}/token。"
    ;;
  *) sed -n '3,14p' "$0"; exit 1 ;;
esac
