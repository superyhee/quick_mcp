#!/bin/bash
# lightsail-bootstrap.sh —— Lightsail 实例首次启动时以 root 运行（作为启动脚本传入）
# 只装 Docker、建目录、写 systemd 服务和辅助脚本；代码和令牌由 deploy-lightsail.sh 之后通过 SSH 送上来。
set -euxo pipefail
exec > >(tee -a /var/log/code-agent-bootstrap.log) 2>&1

dnf install -y docker
systemctl enable --now docker

mkdir -p /srv/code-agent/workspace /srv/code-agent/home /srv/code-agent/secrets /srv/code-agent/build
chown 1000:1000 /srv/code-agent/workspace /srv/code-agent/home
chmod 700 /srv/code-agent/secrets
touch /srv/code-agent/secrets/env

# 重建镜像并重启服务（deploy-lightsail.sh install/update 会调用）
cat > /usr/local/bin/code-agent-update <<'EOF'
#!/bin/bash
set -euo pipefail
docker build -t code-agent:local -f /srv/code-agent/build/cloud/Dockerfile /srv/code-agent/build
cp /srv/code-agent/build/cloud/Caddyfile /srv/code-agent/Caddyfile
chown 1000:1000 /srv/code-agent/secrets/token /srv/code-agent/secrets/env
chmod 600 /srv/code-agent/secrets/token /srv/code-agent/secrets/env
systemctl restart code-agent caddy
EOF
chmod 755 /usr/local/bin/code-agent-update

docker network inspect codeagent >/dev/null 2>&1 || docker network create codeagent

cat > /etc/systemd/system/code-agent.service <<'EOF'
[Unit]
Description=code-agent MCP server (Streamable HTTP)
After=docker.service
Requires=docker.service

[Service]
Restart=always
RestartSec=5
TimeoutStopSec=45
ExecStartPre=-/usr/bin/docker rm -f code-agent
ExecStart=/usr/bin/docker run --rm --name code-agent --network codeagent \
  --memory 3g --pids-limit 1024 --security-opt no-new-privileges \
  -v /srv/code-agent/workspace:/workspace -v /srv/code-agent/home:/home/coder \
  -v /srv/code-agent/secrets/token:/run/secrets/code-agent-token:ro \
  --env-file /srv/code-agent/secrets/env \
  -e PI_MCP_SHUTDOWN_GRACE=30 \
  code-agent:local
ExecStop=/usr/bin/docker stop -t 40 code-agent

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/systemd/system/caddy.service <<'EOF'
[Unit]
Description=Caddy HTTPS reverse proxy for code-agent
After=docker.service code-agent.service
Requires=docker.service

[Service]
Restart=always
RestartSec=5
EnvironmentFile=/etc/code-agent.env
ExecStartPre=-/usr/bin/docker rm -f caddy
ExecStart=/usr/bin/docker run --rm --name caddy --network codeagent -p 80:80 -p 443:443 \
  -e DOMAIN=${DOMAIN} \
  -v /srv/code-agent/Caddyfile:/etc/caddy/Caddyfile:ro \
  -v caddy-data:/data -v caddy-config:/config \
  caddy:2
ExecStop=/usr/bin/docker stop caddy

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable code-agent caddy
# 提前拉取基础镜像，缩短第一次构建时间
docker pull python:3.12-slim-bookworm || true
docker pull caddy:2 || true
mkdir -p /var/lib/code-agent && touch /var/lib/code-agent/bootstrap.done
