# code-agent（pi-tools-mcp）

一个**零依赖**的本地 MCP 服务器（stdio），复刻 [Pi coding agent](https://github.com/badlogic/pi-mono) 的 4 个核心工具，让 AWS Quick（或任何支持 MCP 的客户端）具备编程智能体的基础能力。

| 工具 | 参数 | 行为（与 Pi 对齐） |
|---|---|---|
| `read` | `path`, `offset?`, `limit?` | 读文本文件，默认前 2000 行、最多 50KB，超长行截断；png/jpg/gif/webp 以图片返回 |
| `write` | `path`, `content` | 新建或整个覆盖文件，自动创建上级目录 |
| `edit` | `path`, `oldText`, `newText`，或 `path`, `edits` | 精确替换：`oldText` 必须完全一致且在文件里只出现一次；返回 diff；自动兼容 CRLF；匹配失败时给出最相近的行作提示；传 `edits`（`{oldText, newText}` 列表，最多 50 处）可一次改同一文件的多处 |
| `search` | `pattern`, `path?`, `glob?`, `literal?`, `ignore_case?`, `context?`, `files_only?`, `max_results?` | 搜索代码：结果是 `文件:行号:内容`，路径相对项目根目录；遵守 `.gitignore`，跳过 node_modules、构建目录和二进制文件；全小写时自动忽略大小写。有 ripgrep 时用 rg，在 git 仓库里用 git grep，否则用 Python 遍历 |
| `bash` | `command`, `timeout?`, `cwd?` | 在项目根目录执行命令，合并 stdout/stderr；输出超过 2000 行或 50KB 时只保留尾部，完整内容写到临时文件；非 0 退出码或超时会标记为错误；支持取消（整个进程组一起结束） |

服务在 MCP 握手时还会通过 `instructions` 下发一段 Pi 风格的使用规范（先读再改、edit 要精确匹配、长任务用 tmux、状态写到 TODO.md/PLAN.md 等）。

## 1. 环境要求

- macOS / Linux
- Python 3.8+（只用标准库，不需要 `pip install`）

查看 Python 的完整路径（后面配置 Quick 要用）：

```bash
which python3
# 例如 /usr/bin/python3、/opt/homebrew/bin/python3
# 或 /Library/Frameworks/Python.framework/Versions/3.11/bin/python3
```

## 2. 下载与自检

```bash
git clone https://github.com/<你的账号>/quick_mcp.git ~/quick_mcp
cd ~/quick_mcp/code-agent
python3 pi_tools_mcp.py --selftest
```

预期最后一行是 `ALL PASS`。

手动测一次 MCP 握手：

```bash
( printf '%s\n' \
 '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"cli","version":"1"}}}' \
 '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
 '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
 '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"bash","arguments":{"command":"pwd && ls"}}}'
  sleep 2 ) | python3 pi_tools_mcp.py --root ~/quick_mcp
```

应该看到 3 行 JSON 返回：握手、工具列表（read / write / edit / bash）和 `pwd && ls` 的结果（通知消息没有返回）。

> 末尾的 `sleep 2` 不能省：工具调用是异步执行的，stdin 一结束服务就会退出，不等待的话只能看到前两行返回。Quick 里使用时连接一直保持，不受影响。
> `--root` 指向的目录必须存在，否则服务会报 `root does not exist` 并退出。


## 3. 在 Quick 中接入

在 Quick 桌面端打开 **Customize → Connectors**，添加一个本地连接器（本地 MCP 服务，stdio 类型），填写：

| 字段 | 值 |
|---|---|
| 名称 | `code-agent` |
| Command | Python 的**完整路径**，例如 `/opt/homebrew/bin/python3` |
| Args | `/Users/<你>/quick_mcp/code-agent/pi_tools_mcp.py` `--root` `/Users/<你>/Projects/<你的项目>` |
| Env（可选） | `PI_MCP_RESTRICT=1`（推荐）、`PI_MCP_BASH_TIMEOUT=600` |

> - Command 和 Args 里的路径都要写**绝对路径**，不要用 `~` 或只写 `python3`：Quick 启动服务时拿不到终端里的 PATH。
> - 首次创建时 macOS 可能弹出系统对话框确认本地命令，选择允许即可。
> - 本地连接器只在 Quick 桌面端在线时可用。

对应的 JSON 配置（Quick、Claude Desktop、Kiro 等 MCP 客户端通用）：

```json
{
  "mcpServers": {
    "code-agent": {
      "command": "/opt/homebrew/bin/python3",
      "args": [
        "/Users/<你>/quick_mcp/code-agent/pi_tools_mcp.py",
        "--root", "/Users/<你>/Projects/my-app"
      ],
      "env": { "PI_MCP_RESTRICT": "1", "PI_MCP_BASH_TIMEOUT": "600" }
    }
  }
}
```

## 4. 配置项

| 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|
| `--root`（可重复） | `PI_MCP_ROOT`（多个用 `:` 分隔） | 当前目录 | 项目根目录。可以给多个，第一个是主目录：相对路径基于它，bash 默认在这里执行；其他目录用绝对路径访问，或给 bash 传 `cwd` |
| `--restrict` | `PI_MCP_RESTRICT=1` | 关闭 | 只允许读写这些根目录内的文件，bash 的 `cwd` 也必须在根目录内（命令本身仍能访问任意位置，比如 `cd /`） |
| `--bash-timeout` | `PI_MCP_BASH_TIMEOUT` | 300 | bash 默认超时秒数，`0` 表示不限时（和 Pi 原版一样） |
| `--shell` | `PI_MCP_SHELL` | `/bin/bash` | 执行命令用的 shell |
| `--audit-log` | `PI_MCP_AUDIT_LOG` | `~/.pi-tools-mcp/audit.log` | write/edit/bash 的审计日志，`0` 关闭 |
| `--shutdown-grace` | `PI_MCP_SHUTDOWN_GRACE` | 30 | 客户端断开或收到 SIGTERM 后，等待正在执行的调用完成的秒数，超时后结束剩下的命令 |
| `--no-check` | `PI_MCP_CHECK=0` | 开启 | 关闭 write/edit 后的自动检查 |
| `--http HOST:PORT` | `PI_MCP_HTTP` | 不设（stdio） | 以 Streamable HTTP 提供远程 MCP，地址 `http://HOST:PORT/mcp`，健康检查 `/healthz` |
| `--token-file` | `PI_MCP_TOKEN` / `PI_MCP_TOKEN_FILE` | 无 | HTTP 模式的访问令牌（`Authorization: Bearer` 或 `X-API-Key`）。监听非本机地址时必须设置，至少 24 个字符 |
| `--allowed-origin` | `PI_MCP_ALLOWED_ORIGINS` | 无 | 允许的浏览器 Origin；带了其他 Origin 的请求一律拒绝（防 DNS 重绑定） |
| `--no-rules` | `PI_MCP_RULES=0` | 开启 | 不自动附带 AGENTS.md / CLAUDE.md 等项目规矩文件 |
| `--rules-ttl` | `PI_MCP_RULES_TTL` | 1800 | 同一个规矩文件多少秒后再附带一次（服务进程会跨多次对话） |

命令行参数优先于环境变量。启动时会自动把 `/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin` 等目录补进 PATH，避免从 GUI 拉起时找不到 brew/npm/uv；如果没有任何 `LANG`/`LC_*` 变量，会补上 UTF-8 locale。

## 5. 行为说明

- **文件编码**：read/edit/write 支持 UTF-8、带 BOM 的 UTF-8、UTF-16（带 BOM）和 GBK/GB18030。edit 和覆盖写入会**保持文件原来的编码、BOM 和换行风格（CRLF/LF）**；只有能无损往返的解码才会被采用，所以没改动的部分一个字节都不会变。无法识别编码的文件，edit 会直接拒绝并提示用 `iconv` 转换，不会写坏文件；新内容里有原编码表示不了的字符（比如往 GBK 文件里写 emoji）时也会拒绝写入。新建文件一律是 UTF-8。
- **一次改多处**：edit 传 `edits` 时，每一处都在**调用前的原文**上定位（必须唯一、互不重叠），全部检查通过后一次写入；任何一处失败都不写文件，并逐条指出是第几处出错。单处的 `oldText`/`newText` 用法不变，两种写法不能混用。示例：

  ```json
  {"path": "src/app.py", "edits": [
    {"oldText": "TIMEOUT = 30", "newText": "TIMEOUT = 60"},
    {"oldText": "    retry(3)", "newText": "    retry(5)"}
  ]}
  ```
- **原子写入**：write/edit 先写同目录的临时文件再替换，中途失败不会留下半个文件；保留原文件权限，路径是符号链接时写入链接指向的文件。
- **后台进程**：bash 在 shell 退出时就返回，`cmd &` 启动的后台进程会继续运行，不会让调用卡到超时。开发服务器这类需要反复看输出的进程，还是建议用 tmux。
- **改完自动检查**：write/edit 成功后按文件类型做一次快速检查，结果附在返回里（文件照样写入）：Python 语法（装了 ruff 时再查语法错误和未定义的名字）、JSON、TOML、YAML（装了 PyYAML 时）、XML/plist、JS（`node --check`）、Shell（`bash -n`）、Ruby、Go、PHP（装了对应工具时）。模型能在改完的当下发现缩进错、括号漏了、名字写错，不用等到跑测试。每项检查最多 10 秒。
- **项目规矩**：第一次在某个目录里读写或执行命令时，服务会找出从项目根目录（及其上级，最多到 home）到这个目录沿途的 `AGENTS.md`、`CLAUDE.md`、`AGENT.md`、`.cursorrules`、`.github/copilot-instructions.md`，以及 `~/.pi-tools-mcp/AGENTS.md`（全局），把内容附在那次工具结果的最前面（单个文件最多 8KB，一次最多 16KB）。同一个文件之后不再重复，文件改了或过了 30 分钟会再附带一次。这样不依赖客户端是否把 MCP 的 `instructions` 交给模型。
- **大输出**：命令输出直接写到日志文件，不占内存；超过 2000 行或 50KB 时只把尾部返回给模型，完整输出保留在 `$TMPDIR/pi-tools-mcp/`，服务启动时会清理超过 1 天的旧日志。
- **输出清理**：bash 输出里的 ANSI 颜色/光标转义会去掉；用 `\r` 刷新的进度条只保留最后显示的内容；man 页面的加粗退格、其他控制字符会去掉，NUL 显示成 `␀`（如 `find -print0`）。看起来是二进制的输出（NUL、控制字节、无效 UTF-8 超过 10%，如 `cat` 了可执行文件或图片）不直接返回，只给出完整日志的路径。这样模型不会读到乱码，Quick 处理结果时也不会因为控制字符出错。完整日志保留原始字节。read 不做这层清理，因为 edit 需要和文件内容逐字一致。
- **取消**：客户端取消调用时，整个进程组会被结束，被取消的请求不再返回结果（符合 MCP 规范）。
- **断开不丢调用**：Quick 重启连接器（关闭 stdin 或发 SIGTERM）时，服务会先等正在执行的命令和写入完成，最多 `--shutdown-grace` 秒，不会把执行到一半的操作直接丢掉。
- **审计日志**：每一次 write/edit/bash 都记一行 JSON：时间、路径或命令、工作目录、退出码、耗时、是否成功；被拒绝的操作也会记录。**不记录文件内容**，报错只记第一行（edit 报错里"最相近的行"含文件内容，不写入）。超过 5MB 轮转为 `audit.log.1`。

## 6. 远程模式（云端开发机）

`--http` 让 code-agent 以 Streamable HTTP 提供远程 MCP，可以部署到云端，让 Quick Coder 不依赖你的 Mac 在线。[`cloud/`](cloud/) 里有 Dockerfile、Caddy（HTTPS）配置，以及 Lightsail 和 EC2 两种一键部署脚本，详见 [cloud/README.md](cloud/README.md)。

```bash
openssl rand -hex 32 > ~/.code-agent-token
python3 pi_tools_mcp.py --root ~/Projects --restrict --http 127.0.0.1:8080 --token-file ~/.code-agent-token
```

## 7. 测试任务集

[`bench/`](bench/) 里有 6 个固定的编程任务（修 bug、加功能、跨文件重命名、改 GBK 老文件、遵守 AGENTS.md、根据报错定位），每个都有模型看不到的检查脚本。每次改进前后各跑一遍，比较通过率、调用次数和耗时，详见 [bench/README.md](bench/README.md)。

## 8. 推荐搭配的 Quick 智能体指令

可以在 Quick 里建一个 "Quick Coder" 智能体，挂上这个连接器，指令参考（借鉴 Pi 的系统提示词）：

```
你是一个编程助手，通过 read / write / edit / bash / search 工具在用户的项目里工作。
- 用 search 找代码，用 bash 做 ls、git、运行测试和构建。
- 工具结果里附带的项目规矩（AGENTS.md 等）必须遵守；write/edit 报告的检查问题要马上修。
- 修 bug 先写一个能复现的测试；改完跑相关测试，没跑过不说完成。
- 修改前先用 read 看文件；用 edit 做精确修改（oldText 必须完全一致且唯一）；write 只用于新文件或整体重写。
- 长时间运行的进程（dev server、watch、REPL）用 tmux 启动，再用 tmux capture-pane 查看输出。
- 任务进度写到 TODO.md，方案写到 PLAN.md。
- 删除文件、git push、sudo 等危险操作先征求用户同意。
- 每次改完运行测试或构建来验证；最后用纯文本简洁总结改了什么。
```

## 9. 安全提示

和 Pi 一样默认**完全放权（YOLO）**：智能体可以读写任意文件、执行任意命令，权限等同你的用户账号。建议：

- `--root` 只指向具体项目目录，并加上 `--restrict`（或 `PI_MCP_RESTRICT=1`）；
- 重要项目先 `git commit`，有问题随时 `git diff` / `git checkout` 回滚；
- 不受信任的代码库放在容器或虚拟机里运行。

## 更新记录

- **0.6.1**
  - 修复：HTTP 模式下被拒绝的请求（401/403/404 等）没有读掉请求体，经反向代理复用的长连接里，残留的请求体会拼到下一个请求开头，导致正常请求返回 501。现在回复前总会读掉请求体，读不掉时关闭连接
  - 部署脚本：SSH 白名单改为登录后读取真实来源 IP（公司 VPN 会按目的地使用不同的出口 IP）
- **0.6.0**
  - 新增 Streamable HTTP 远程模式（`--http`）：Bearer/X-API-Key 令牌认证、Mcp-Session-Id 会话、批量请求、取消、Origin 校验、`/healthz`；没有令牌时拒绝监听公网地址
  - 新增 [`cloud/`](cloud/)：Docker 镜像、Caddy HTTPS、EC2 CloudFormation 模板、`deploy.sh`
  - 新增 Lightsail 部署：`lightsail-bootstrap.sh`、`deploy-lightsail.sh`（固定月费、自动快照、删除前建最终快照）
  - 用官方 MCP Python SDK 客户端验证（直连和经 Caddy HTTPS）
  - 自检扩充到 80 项
- **0.5.0**
  - 新增 `search` 工具：rg → git grep → Python 三级后端，遵守 `.gitignore`，跳过依赖和构建目录，结果带行号
  - write/edit 后自动检查语法（Python、ruff、JSON、TOML、YAML、XML、JS、Shell 等），问题附在结果里
  - 自动附带项目规矩文件（AGENTS.md、CLAUDE.md 等），不依赖 MCP `instructions`
  - 修复：客户端把 `oldText`/`newText` 补成空字符串时，`edits` 被误判为两种写法混用
  - 审计日志新增 read/search 记录和检查结果（`check: ok/fail`）
  - 新增测试任务集 [`bench/`](bench/)：6 个固定编程任务 + 隐藏检查脚本，从审计日志统计调用次数和耗时
  - 自检扩充到 64 项
- **0.4.0**
  - edit 支持 `edits`：一次调用改同一文件的多处，全部成功才写入，返回一个合并的 diff；审计日志记录改动处数和行号
  - 自检扩充到 39 项
- **0.3.1**
  - bash 输出去掉 ANSI 转义和控制字符、折叠 `\r` 进度条；二进制输出不直接返回，只给日志路径（修复打印二进制文件时 Quick 报 400 错误）
  - 自检扩充到 33 项
- **0.3.0**
  - 支持多个项目根目录（`--root` 可重复）；bash 新增 `cwd` 参数
  - 客户端断开或收到 SIGTERM 时，等待正在执行的调用完成（`--shutdown-grace`）
  - 被取消的请求不再返回结果
  - 新增 write/edit/bash 审计日志（不记录文件内容）
  - 自检扩充到 28 项
- **0.2.0**
  - edit/write 保持文件原编码（GBK/GB18030、UTF-8 BOM、UTF-16），无法无损解码的文件拒绝编辑，修复 GBK 文件被 edit 写坏的问题
  - write/edit 改为原子写入，保留文件权限
  - bash 输出改为写日志文件：后台进程不再让调用卡到超时，大输出不再全部读进内存；自动清理旧日志
  - 没有 locale 环境变量时补上 UTF-8 locale
  - 自检从 10 项扩充到 22 项
- **0.1.0** 初始版本
