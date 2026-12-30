# code-agent 云端开发机（原型）

把 code-agent 跑在一台 EC2 上，作为 **远程 MCP 服务** 给 AWS Quick 用。Quick Coder 不再依赖你的 Mac 在线，bash 也被关在云端容器里，碰不到你的电脑。

```
AWS Quick（Quick Coder）
   │  HTTPS + Bearer 令牌（远程 MCP，Streamable HTTP）
Caddy（自动申请 Let's Encrypt 证书）
   │
code-agent 容器（非 root，PI_MCP_RESTRICT=1）
   ├─ /workspace      ← 项目代码，EBS 持久保存
   └─ /home/coder     ← git 配置、gh 登录、npm/pip 缓存、审计日志，EBS 持久保存
EC2（Amazon Linux 2023，arm64），Elastic IP，SSM 管理（不开 SSH）
```

## 文件

| 文件 | 作用 |
|---|---|
| `Dockerfile` | 镜像：Python 3.12 + git、gh、ripgrep、node、tmux、ruff |
| `Caddyfile` | HTTPS 反向代理，只转发 `/mcp` 和 `/healthz` |
| `ec2-devbox.yaml` | CloudFormation：EC2、Elastic IP、安全组（只开 80/443）、IAM 角色、启动脚本 |
| `deploy.sh` | EC2 版：部署、更新、查看状态、取令牌、换令牌、停机/开机、删除 |
| `lightsail-bootstrap.sh` | Lightsail 版：实例首次启动时安装 Docker、写好 systemd 服务 |
| `deploy-lightsail.sh` | Lightsail 版：部署、更新、查看状态、取令牌、换令牌、放行 SSH、登录、删除 |

两个版本用同一个镜像和 Caddyfile，区别如下：

| | Lightsail（`deploy-lightsail.sh`） | EC2（`deploy.sh`） |
|---|---|---|
| 费用 | 固定月费，默认 `medium_3_0`：2 vCPU / 4 GB / 80 GB SSD，含公网 IPv4 和流量 | 按小时计费；停机后只付存储和 IP |
| 令牌 | 本机生成，保存在 `~/.config/code-agent-lightsail/`，用 SSH 送到实例 | 存在 SSM SecureString，实例用 IAM 角色读取 |
| 管理 | SSH（22 端口只放行你当前的公网 IP） | SSM，不开 SSH |
| 备份 | 默认开启每日自动快照；删除前自动建最终快照 | 删除实例时保留 EBS 卷 |

## 部署（Lightsail）

```bash
cd ~/quick_mcp/code-agent/cloud
./deploy-lightsail.sh deploy --region us-west-2     # 会先显示账号并让你确认，约 10 分钟
./deploy-lightsail.sh token                         # 取访问令牌
./deploy-lightsail.sh status
```

- 换了网络后 SSH 连不上：`./deploy-lightsail.sh allow-ssh`
- 改了 code-agent：`./deploy-lightsail.sh update`
- GitHub 令牌：`--github-token-file ~/gh-token.txt`（细粒度令牌，只授权需要的仓库），会以 `GH_TOKEN` 提供给沙箱
- 删除：`./deploy-lightsail.sh destroy` 会先建一个最终快照再删除；`--no-final-snapshot` 跳过

## 部署（EC2）

```bash
cd ~/quick_mcp/code-agent/cloud
./deploy.sh deploy --region us-east-1          # 会先显示账号并让你确认
./deploy.sh status                             # 等健康检查返回 ok（首次约 5–10 分钟）
./deploy.sh token                              # 取访问令牌
```

部署完成后，`McpUrl` 形如 `https://3-81-12-34.sslip.io/mcp`。

可选参数：
- `--domain code.example.com`：用自己的域名（先把 DNS 指到 Elastic IP）。不填就用 `<IP>.sslip.io`，**只适合原型**：sslip.io 是第三方 DNS 服务，而且所有用户共用 Let's Encrypt 的频率限制。
- `--github-token-param /code-agent/github-token`：把一个 SSM SecureString 里的 GitHub 细粒度令牌，以 `GH_TOKEN` 提供给沙箱，用于 clone、push、开 PR。令牌只授权需要的仓库。
- `--cidr x.x.x.x/32`：限制谁能访问。Quick 的出口 IP 不固定时只能保持 `0.0.0.0/0`，靠令牌认证。

## 接入 Quick

在 Quick 里添加一个**远程 MCP 连接器**：地址填 `McpUrl`，认证填 `Authorization: Bearer <令牌>`（服务也接受 `X-API-Key: <令牌>`）。然后在 Quick Coder 里选这个连接器。

> 原型阶段还没在 Quick 里实测远程连接器的具体配置项。如果 Quick 只支持 OAuth，需要在前面加一层 AgentCore Gateway 或 Cognito。

## 日常使用

- 项目放在 `/workspace/<仓库>`：让 Quick Coder `git clone` 进来。改完 **推分支、开 PR**，不要直接推 main。
- 不用的时候 `./deploy.sh stop` 停机，只付 EBS 和 Elastic IP 的钱；`./deploy.sh start` 开机后数据都在。
- 改了 code-agent 代码：`./deploy.sh update`，上传后远程重建镜像并重启。
- 换令牌：`./deploy.sh rotate-token`，然后更新 Quick 连接器。
- 登录排查：`aws ssm start-session --target <InstanceId>`；启动日志在 `/var/log/code-agent-bootstrap.log`，服务日志 `journalctl -u code-agent -u caddy`。

## 安全要点

- 只开 80（证书验证）和 443；没有 SSH，管理走 SSM。实例元数据强制 IMDSv2。
- 令牌存在 SSM SecureString，每次服务启动时读取，只挂载进容器、不写进镜像和日志；服务拒绝在没有令牌的情况下监听公网地址，令牌至少 24 个字符。
- 容器以非 root 用户运行，`no-new-privileges`，限制内存和进程数；`PI_MCP_RESTRICT=1` 限制 read/write/edit 只能访问 `/workspace`。
- EBS 加密，实例删除时保留数据卷。
- **原型的局限**：一台机器一个人用，没有按用户隔离；沙箱出网不受限；系统补丁要自己打（`dnf upgrade` 后重启）。给团队用请升级到 AgentCore Runtime + EFS 的方案。
- 公司代码放到云端前，先确认符合 Amazon 的代码和数据处理规定，并使用团队或公司允许的 AWS 账号。

## 本地验证（不用 AWS）

```bash
cd ~/quick_mcp/code-agent
docker build -f cloud/Dockerfile -t code-agent:local .
openssl rand -hex 32 > /tmp/code-agent-token
docker run --rm -p 127.0.0.1:8080:8080 -v /tmp/code-agent-token:/run/secrets/code-agent-token:ro code-agent:local
curl -s http://127.0.0.1:8080/healthz
```
