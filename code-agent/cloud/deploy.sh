#!/usr/bin/env bash
#
# deploy.sh —— 把 code-agent 部署成一台云端开发机（原型）
#
#   ./deploy.sh deploy   [--region R] [--stack S] [--domain D] [--github-token-param P] [--cidr C]
#   ./deploy.sh update                上传最新代码，远程重建镜像并重启服务
#   ./deploy.sh status                看实例状态、MCP 地址、健康检查
#   ./deploy.sh token                 打印访问令牌（填到 Quick 连接器里）
#   ./deploy.sh rotate-token          生成新令牌并重启服务
#   ./deploy.sh stop | start          停机省钱 / 再开机（Elastic IP 和数据都保留）
#   ./deploy.sh destroy               删除堆栈（EBS 数据卷会保留，需要手动删除）
#
# 需要：aws CLI v2、已配置好凭证；在 code-agent 目录或 cloud 目录下运行都可以。
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$(cd "${HERE}/.." && pwd)"          # code-agent 目录
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
STACK="code-agent-devbox"
DOMAIN=""
GH_PARAM=""
CIDR="0.0.0.0/0"
TOKEN_PARAM="/code-agent/token"
PREFIX="code-agent"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[注意]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[错误]\033[0m %s\n' "$*" >&2; exit 1; }

CMD="${1:-}"; shift || true
while [[ $# -gt 0 ]]; do
  case "$1" in
    --region) REGION="$2"; shift 2 ;;
    --stack) STACK="$2"; shift 2 ;;
    --domain) DOMAIN="$2"; shift 2 ;;
    --github-token-param) GH_PARAM="$2"; shift 2 ;;
    --cidr) CIDR="$2"; shift 2 ;;
    *) die "未知参数: $1" ;;
  esac
done

command -v aws >/dev/null || die "需要 aws CLI"
AWS=(aws --region "${REGION}")

account() { "${AWS[@]}" sts get-caller-identity --query Account --output text; }
bucket()  { echo "code-agent-artifacts-$(account)-${REGION}"; }
output()  { "${AWS[@]}" cloudformation describe-stacks --stack-name "${STACK}" \
              --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }

upload() {
  local b; b="$(bucket)"
  if ! "${AWS[@]}" s3api head-bucket --bucket "${b}" 2>/dev/null; then
    say "创建构建内容存储桶 ${b}"
    if [[ "${REGION}" == "us-east-1" ]]; then
      "${AWS[@]}" s3api create-bucket --bucket "${b}" >/dev/null
    else
      "${AWS[@]}" s3api create-bucket --bucket "${b}" --create-bucket-configuration "LocationConstraint=${REGION}" >/dev/null
    fi
    "${AWS[@]}" s3api put-public-access-block --bucket "${b}" \
      --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
    "${AWS[@]}" s3api put-bucket-encryption --bucket "${b}" \
      --server-side-encryption-configuration '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
  fi
  say "上传构建内容到 s3://${b}/${PREFIX}/"
  "${AWS[@]}" s3 cp "${SRC}/pi_tools_mcp.py" "s3://${b}/${PREFIX}/pi_tools_mcp.py" --only-show-errors
  "${AWS[@]}" s3 cp "${HERE}/Dockerfile" "s3://${b}/${PREFIX}/cloud/Dockerfile" --only-show-errors
  "${AWS[@]}" s3 cp "${HERE}/Caddyfile" "s3://${b}/${PREFIX}/cloud/Caddyfile" --only-show-errors
}

ensure_token() {
  if "${AWS[@]}" ssm get-parameter --name "${TOKEN_PARAM}" >/dev/null 2>&1; then
    say "访问令牌已存在（${TOKEN_PARAM}），沿用"
  else
    say "生成访问令牌，存到 SSM SecureString ${TOKEN_PARAM}"
    "${AWS[@]}" ssm put-parameter --name "${TOKEN_PARAM}" --type SecureString \
      --value "$(openssl rand -hex 32)" >/dev/null
  fi
}

run_remote() {   # 通过 SSM 在实例上执行命令（不需要 SSH）
  local id cmd_id
  id="$(output InstanceId)"
  cmd_id="$("${AWS[@]}" ssm send-command --instance-ids "${id}" --document-name AWS-RunShellScript \
    --parameters "commands=[\"$1\"]" --query Command.CommandId --output text)"
  say "已发送到 ${id}（命令 ${cmd_id}），等待完成…"
  "${AWS[@]}" ssm wait command-executed --command-id "${cmd_id}" --instance-id "${id}" || true
  "${AWS[@]}" ssm get-command-invocation --command-id "${cmd_id}" --instance-id "${id}" \
    --query '[Status,StandardOutputContent,StandardErrorContent]' --output text | tail -20
}

case "${CMD}" in
  deploy)
    ACC="$(account)"
    warn "将在账号 ${ACC}、区域 ${REGION} 创建堆栈 ${STACK}（EC2 实例、Elastic IP、IAM 角色、安全组、S3 桶、SSM 参数），会产生费用。"
    read -r -p "确认继续？[y/N] " ans; [[ "${ans}" =~ ^[Yy]$ ]] || { say "已取消"; exit 0; }
    upload
    ensure_token
    say "部署 CloudFormation 堆栈 ${STACK}（首次约 5–8 分钟）"
    "${AWS[@]}" cloudformation deploy --stack-name "${STACK}" \
      --template-file "${HERE}/ec2-devbox.yaml" --capabilities CAPABILITY_IAM \
      --parameter-overrides "ArtifactBucket=$(bucket)" "ArtifactPrefix=${PREFIX}" "TokenParameterName=${TOKEN_PARAM}" \
        "GitHubTokenParameterName=${GH_PARAM}" "DomainName=${DOMAIN}" "AllowedCidr=${CIDR}"
    say "完成。实例还要几分钟装 Docker、构建镜像、申请证书。"
    echo "  MCP 地址: $(output McpUrl)"
    echo "  令牌:     ./deploy.sh token"
    echo "  进度:     ./deploy.sh status"
    ;;
  update)
    upload
    run_remote "/usr/local/bin/code-agent-update"
    ;;
  status)
    URL="$(output McpUrl)"; ID="$(output InstanceId)"
    echo "实例:     ${ID}（$("${AWS[@]}" ec2 describe-instances --instance-ids "${ID}" --query 'Reservations[0].Instances[0].State.Name' --output text)）"
    echo "MCP 地址: ${URL}"
    printf '健康检查: '; curl -fsS --max-time 10 "${URL%/mcp}/healthz" || echo "（还没就绪：查看 /var/log/code-agent-bootstrap.log）"
    echo
    ;;
  token)
    "${AWS[@]}" ssm get-parameter --name "${TOKEN_PARAM}" --with-decryption --query Parameter.Value --output text
    ;;
  rotate-token)
    "${AWS[@]}" ssm put-parameter --name "${TOKEN_PARAM}" --type SecureString --overwrite \
      --value "$(openssl rand -hex 32)" >/dev/null
    run_remote "systemctl restart code-agent"
    say "已换新令牌，记得同步更新 Quick 连接器里的令牌"
    ;;
  stop)  "${AWS[@]}" ec2 stop-instances --instance-ids "$(output InstanceId)" --query 'StoppingInstances[0].CurrentState.Name' --output text ;;
  start) "${AWS[@]}" ec2 start-instances --instance-ids "$(output InstanceId)" --query 'StartingInstances[0].CurrentState.Name' --output text ;;
  destroy)
    warn "将删除堆栈 ${STACK}。EBS 数据卷（工作区）设置为保留，不会被删除；不需要时请在 EC2 控制台手动删除。"
    read -r -p "确认删除？[y/N] " ans; [[ "${ans}" =~ ^[Yy]$ ]] || { say "已取消"; exit 0; }
    "${AWS[@]}" cloudformation delete-stack --stack-name "${STACK}"
    "${AWS[@]}" cloudformation wait stack-delete-complete --stack-name "${STACK}"
    say "已删除。SSM 参数 ${TOKEN_PARAM} 和 S3 桶 $(bucket) 也还在，不需要时请手动删除。"
    ;;
  *) sed -n '3,12p' "$0"; exit 1 ;;
esac
