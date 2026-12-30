# code-agent 云端开发机镜像
# 构建（在 code-agent 目录下）：docker build -f cloud/Dockerfile -t code-agent:local .
FROM python:3.12-slim-bookworm

# 编码常用工具链：git / gh / ripgrep（search 工具优先用它）/ node / tmux / make，ruff 用于改完自动检查
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git gh ripgrep nodejs npm tmux make curl ca-certificates openssh-client jq less procps \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir ruff pyyaml \
 && useradd -m -u 1000 -s /bin/bash coder \
 && mkdir -p /workspace \
 && chown coder:coder /workspace

COPY pi_tools_mcp.py /app/pi_tools_mcp.py

USER coder
WORKDIR /workspace
ENV PYTHONUNBUFFERED=1 \
    LANG=C.UTF-8 \
    PI_MCP_HTTP=0.0.0.0:8080 \
    PI_MCP_ROOT=/workspace \
    PI_MCP_RESTRICT=1 \
    PI_MCP_TOKEN_FILE=/run/secrets/code-agent-token

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fsS http://127.0.0.1:8080/healthz || exit 1
ENTRYPOINT ["python3", "/app/pi_tools_mcp.py"]
