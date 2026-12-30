#!/usr/bin/env bash
#
# install.sh —— Quick Computer Use（macOS 本地 MCP 服务）一键安装
#
# 用法：
#   ./install.sh              安装到 ~/QuickComputerUse，预装依赖，并打印 Quick 的 MCP 配置
#   ./install.sh --uninstall  删除 ~/QuickComputerUse（含截图和日志）
#
# 可选环境变量：
#   CU_HOME   安装目录，默认 ~/QuickComputerUse
#
set -euo pipefail

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${CU_HOME:-${HOME}/QuickComputerUse}"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[注意]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[错误]\033[0m %s\n' "$*" >&2; exit 1; }

if [[ "${1:-}" == "--uninstall" ]]; then
  [[ -d "${DEST}" ]] || { say "未找到 ${DEST}，无需卸载"; exit 0; }
  read -r -p "将删除 ${DEST}（包括截图和日志），确认？[y/N] " ans
  [[ "${ans}" =~ ^[Yy]$ ]] || { say "已取消"; exit 0; }
  rm -rf "${DEST}"
  say "已删除 ${DEST}。别忘了在 Quick 的 MCP 设置里移除 computer-use 服务。"
  exit 0
fi

# 1. 系统检查
[[ "$(uname -s)" == "Darwin" ]] || die "只支持 macOS"
say "macOS $(sw_vers -productVersion)（$(uname -m)）"

# 2. 检查 / 安装 uv
UV_BIN="$(command -v uv || true)"
if [[ -z "${UV_BIN}" ]]; then
  for c in "${HOME}/.local/bin/uv" "${HOME}/.cargo/bin/uv" /opt/homebrew/bin/uv /usr/local/bin/uv; do
    [[ -x "${c}" ]] && { UV_BIN="${c}"; break; }
  done
fi
if [[ -z "${UV_BIN}" ]]; then
  warn "没有找到 uv（Python 包管理器）。"
  read -r -p "现在用官方脚本安装 uv 吗（会访问 astral.sh）？[Y/n] " ans
  if [[ ! "${ans}" =~ ^[Nn]$ ]]; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    UV_BIN="${HOME}/.local/bin/uv"
  fi
  [[ -x "${UV_BIN}" ]] || die "uv 安装失败。也可以用 Homebrew 安装：brew install uv，然后重新运行本脚本"
fi
say "uv: ${UV_BIN}（$("${UV_BIN}" --version)）"

# 3. 复制服务文件
mkdir -p "${DEST}/logs" "${DEST}/screenshots"
if [[ -f "${DEST}/cu_server.py" ]] && ! cmp -s "${SRC_DIR}/cu_server.py" "${DEST}/cu_server.py"; then
  cp "${DEST}/cu_server.py" "${DEST}/cu_server.py.bak.$(date +%Y%m%d%H%M%S)"
  warn "已备份旧版 cu_server.py"
fi
cp "${SRC_DIR}/cu_server.py" "${DEST}/cu_server.py"
chmod +x "${DEST}/cu_server.py"
# 依赖锁文件：保证每台机器装到同一组经过测试的依赖版本
if [[ -f "${SRC_DIR}/cu_server.py.lock" ]]; then
  cp "${SRC_DIR}/cu_server.py.lock" "${DEST}/cu_server.py.lock"
fi
say "已安装到 ${DEST}/cu_server.py"

# 4. 预装依赖（mcp、pyobjc、pillow），避免 Quick 首次启动时超时
say "预装 Python 依赖（首次需要联网，约 1 分钟）……"
if ! "${UV_BIN}" sync --script "${DEST}/cu_server.py" >/dev/null 2>&1; then
  # 旧版 uv 没有 sync --script：直接运行一次，stdin 关闭后服务会立即退出
  "${UV_BIN}" run --script "${DEST}/cu_server.py" </dev/null >/dev/null 2>&1 || true
fi
say "依赖已就绪"

# 5. 纯逻辑测试（不弹窗、不操作电脑）
if "${UV_BIN}" run --script "${DEST}/cu_server.py" --test >/dev/null 2>&1; then
  say "逻辑测试通过"
else
  warn "逻辑测试未通过，可运行 ${UV_BIN} run --script ${DEST}/cu_server.py --test 查看详情"
fi

# 6. 生成 Quick 的 MCP 配置
UV_DIR="$(dirname "${UV_BIN}")"
CFG_PATH="${UV_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
cat > "${DEST}/quick-mcp-config.json" <<EOF
{
  "mcpServers": {
    "computer-use": {
      "command": "${UV_BIN}",
      "args": ["run", "--script", "${DEST}/cu_server.py"],
      "env": { "PATH": "${CFG_PATH}" }
    }
  }
}
EOF

echo
say "安装完成。在 Quick 里添加 MCP 服务时填写："
echo "    名称:     computer-use"
echo "    命令:     ${UV_BIN}"
echo "    参数:     run --script ${DEST}/cu_server.py"
echo "    环境变量: PATH=${CFG_PATH}"
echo
echo "（同样的内容已保存到 ${DEST}/quick-mcp-config.json）"
echo
say "下一步：在 Quick 里让它调用 check_permissions(request=true)，"
echo "    再到 系统设置 → 隐私与安全性 给 Amazon Quick 打开 辅助功能、屏幕录制、自动化 权限。"
echo "    详见 README.md。"
