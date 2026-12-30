# quick_mcp

给 **AWS Quick 桌面端**用的两个本地 MCP 服务（stdio），装上后 Quick 就能操作你的 Mac、在你的项目里写代码。

| 目录 | 作用 | 工具 | 依赖 |
|---|---|---|---|
| [`computer-use/`](computer-use/) | 看到并操作 Mac 上的原生应用：截图（可标号）、读取界面元素、鼠标、键盘、菜单、剪贴板 | 17 个（`screenshot`、`get_ui_elements`、`click_element`、`wait_for`、`run_actions`、`type_text` ……） | macOS + [uv](https://docs.astral.sh/uv/)（自动安装 mcp、pyobjc、pillow） |
| [`code-agent/`](code-agent/) | Pi 风格的极简编程工具：在项目里读、写、改代码，执行命令 | 5 个（`read`、`write`、`edit`、`bash`、`search`） | Python 3.8+ 标准库，零依赖 |

## 快速开始

```bash
git clone https://github.com/<你的账号>/quick_mcp.git ~/quick_mcp
```

### computer-use

```bash
cd ~/quick_mcp/computer-use
./install.sh
```

脚本会安装到 `~/QuickComputerUse/`，并打印 Quick 需要填写的配置。添加到 Quick 后，记得给 **Amazon Quick** 打开 辅助功能、屏幕录制、自动化 三项系统权限，然后重启 Quick。详见 [computer-use/README.md](computer-use/README.md)。

### code-agent

```bash
cd ~/quick_mcp/code-agent
python3 pi_tools_mcp.py --selftest     # 最后一行应为 ALL PASS
```

然后在 Quick 里添加本地 MCP 服务，命令是 Python 的完整路径，参数是 `pi_tools_mcp.py --root <项目目录>`。详见 [code-agent/README.md](code-agent/README.md)。

## Quick 配置示例

两个服务一起配置时的 JSON（把 `<你>` 和路径换成自己的，命令要写**绝对路径**）。这里两个服务都**直接运行仓库里的文件**，以后 `git pull` 之后在 Quick 里重启连接器就是新版；截图和日志仍然放在 `~/QuickComputerUse/`：

```json
{
  "mcpServers": {
    "computer-use": {
      "command": "/Users/<你>/.local/bin/uv",
      "args": ["run", "--script", "/Users/<你>/quick_mcp/computer-use/cu_server.py"],
      "env": {
        "PATH": "/Users/<你>/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "CU_KEEP_SHOTS": "5",
        "CU_ALLOWED_APPS": "Microsoft PowerPoint,Microsoft Excel,Finder"
      }
    },
    "code-agent": {
      "command": "/opt/homebrew/bin/python3",
      "args": ["/Users/<你>/quick_mcp/code-agent/pi_tools_mcp.py", "--root", "/Users/<你>/Projects/my-app"],
      "env": { "PI_MCP_RESTRICT": "1" }
    }
  }
}
```

改了 Quick 的配置以后，到 **Customize → Connectors** 把对应连接器关掉再打开。直接运行仓库文件前，先用 Quick 配置里的那个 uv 预装一次依赖，避免首次启动超时：`uv sync --script ~/quick_mcp/computer-use/cu_server.py`。

## 安全提示

这两个服务的权限都等同于你的用户账号：computer-use 能控制鼠标键盘、截取屏幕；code-agent 能读写文件、执行任意命令。建议：

- computer-use 设置 `CU_ALLOWED_APPS` 白名单，限制可操作的应用；
- code-agent 的 `--root` 只指向具体项目，并开启 `PI_MCP_RESTRICT=1`；
- 操作重要项目前先 `git commit`；不要在 Quick 操作电脑时处理密码、密钥等敏感信息。

## License

[MIT](LICENSE)
