# code-agent（pi-tools-mcp）

一个**零依赖**的本地 MCP 服务器（stdio），复刻 [Pi coding agent](https://github.com/badlogic/pi-mono) 的 4 个核心工具，让 AWS Quick（或任何支持 MCP 的客户端）具备编程智能体的基础能力。

| 工具 | 参数 | 行为（与 Pi 对齐） |
|---|---|---|
| `read` | `path`, `offset?`, `limit?` | 读文本文件，默认前 2000 行、最多 50KB，超长行截断；png/jpg/gif/webp 以图片返回 |
| `write` | `path`, `content` | 新建或整个覆盖文件，自动创建上级目录 |
| `edit` | `path`, `oldText`, `newText` | 精确替换：`oldText` 必须完全一致且在文件里只出现一次；返回 diff；自动兼容 CRLF；匹配失败时给出最相近的行作提示 |
| `bash` | `command`, `timeout?` | 在项目根目录执行命令，合并 stdout/stderr；输出超过 2000 行或 50KB 时只保留尾部，完整内容写到临时文件；非 0 退出码或超时会标记为错误；支持取消（整个进程组一起结束） |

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
| `--root` | `PI_MCP_ROOT` | 当前目录 | 项目根目录：相对路径基于它，bash 也在这里执行 |
| `--restrict` | `PI_MCP_RESTRICT=1` | 关闭 | 只允许读写 root 目录内的文件（只限制 read/write/edit，bash 仍然能访问任意位置） |
| `--bash-timeout` | `PI_MCP_BASH_TIMEOUT` | 300 | bash 默认超时秒数，`0` 表示不限时（和 Pi 原版一样） |
| `--shell` | `PI_MCP_SHELL` | `/bin/bash` | 执行命令用的 shell |

命令行参数优先于环境变量。启动时会自动把 `/opt/homebrew/bin`、`/usr/local/bin`、`~/.local/bin` 等目录补进 PATH，避免从 GUI 拉起时找不到 brew/npm/uv。

## 5. 推荐搭配的 Quick 智能体指令

可以在 Quick 里建一个 "Pi Coder" 智能体，挂上这个连接器，指令参考（借鉴 Pi 的系统提示词）：

```
你是一个编程助手，通过 read / write / edit / bash 工具在用户的项目里工作。
- 用 bash 做 ls、grep、find、git、运行测试和构建。
- 修改前先用 read 看文件；用 edit 做精确修改（oldText 必须完全一致且唯一）；write 只用于新文件或整体重写。
- 长时间运行的进程（dev server、watch、REPL）用 tmux 启动，再用 tmux capture-pane 查看输出。
- 任务进度写到 TODO.md，方案写到 PLAN.md。
- 删除文件、git push、sudo 等危险操作先征求用户同意。
- 每次改完运行测试或构建来验证；最后用纯文本简洁总结改了什么。
```

## 6. 安全提示

和 Pi 一样默认**完全放权（YOLO）**：智能体可以读写任意文件、执行任意命令，权限等同你的用户账号。建议：

- `--root` 只指向具体项目目录，并加上 `--restrict`（或 `PI_MCP_RESTRICT=1`）；
- 重要项目先 `git commit`，有问题随时 `git diff` / `git checkout` 回滚；
- 不受信任的代码库放在容器或虚拟机里运行。
