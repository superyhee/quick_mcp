# Quick Computer Use 安装指南

让 AWS Quick 看到并操作 Mac 上的原生应用：截图、读取界面元素、鼠标、键盘、菜单、剪贴板。
这是一个本地 MCP 服务（stdio），由 Quick 桌面端在你的 Mac 上启动。

## 目录里有什么

| 文件 | 说明 |
|---|---|
| `cu_server.py` | MCP 服务主程序（单文件 Python 脚本，依赖由 uv 自动安装） |
| `install.sh` | 一键安装脚本 |
| `README.md` | 本文档 |

## 环境要求

- macOS（Apple 芯片和 Intel 芯片都可以）
- 已安装 **Amazon Quick 桌面端**并登录
- **uv**（Python 包管理器）。没装的话 `install.sh` 会提示帮你装，也可以手动装：
  `brew install uv` 或 `curl -LsSf https://astral.sh/uv/install.sh | sh`
- 首次安装需要联网（下载 Python 和依赖：mcp、pyobjc、pillow）

## 第 1 步：运行安装脚本

```bash
git clone https://github.com/<你的账号>/quick_mcp.git ~/quick_mcp
cd ~/quick_mcp/computer-use
chmod +x install.sh
./install.sh
```

脚本会：
1. 检查或安装 uv
2. 把 `cu_server.py` 复制到 `~/QuickComputerUse/`（已有旧版会先自动备份）
3. 预装 Python 依赖
4. 打印 Quick 需要的 MCP 配置，并保存到 `~/QuickComputerUse/quick-mcp-config.json`

> 想装到别的目录：`CU_HOME=/你的/目录 ./install.sh`

## 第 2 步：在 Quick 里添加 MCP 服务

打开 Quick 桌面端 → **Customize → Connectors**，添加一个本地连接器（本地 MCP 服务，stdio 类型），按安装脚本最后打印的内容填写：

| 字段 | 填写内容（示例，以脚本输出为准） |
|---|---|
| 名称 | `computer-use` |
| 命令 | uv 的完整路径，例如 `/Users/<你>/.local/bin/uv` |
| 参数 | `run --script /Users/<你>/QuickComputerUse/cu_server.py` |
| 环境变量 | `PATH` = 脚本打印的 PATH（要包含 uv 所在目录） |

注意事项：
- **命令一定要写 uv 的完整路径**。Quick 启动服务时拿不到你终端里的 PATH，只写 `uv` 通常会找不到。
- 名称建议就用 `computer-use`，Quick 里的工具会显示为 `computer_use__screenshot` 这样的名字。

保存时 macOS 可能弹出系统对话框确认本地命令，选择允许即可。保存后，Quick 会启动这个服务。本地连接器只在 Quick 桌面端在线时可用。

## 第 3 步：授予 macOS 权限

权限是授予**启动服务的应用，也就是 Amazon Quick**，不是终端。

1. 在 Quick 里对话说：「调用 computer use 的 check_permissions，request 设为 true」，这会触发系统授权弹窗。
2. 打开 **系统设置 → 隐私与安全性**，给 **Amazon Quick** 打开：
   - **辅助功能**：鼠标、键盘、读取界面元素
   - **屏幕与系统录音 / 屏幕录制**：截图
   - **自动化 → System Events**：快捷键、菜单、输入文字（首次使用时弹窗允许即可）
3. **完全退出并重新打开 Quick**（屏幕录制权限必须重启应用才生效）。
4. 再调用一次 `check_permissions`，三项都显示 `true` 就装好了。

## 第 4 步：试一下

在 Quick 里说：
- 「截一张屏幕截图，告诉我屏幕上有什么」
- 「打开备忘录，新建一条笔记，写上 hello」

## 提供的工具（15 个）

| 工具 | 作用 |
|---|---|
| `check_permissions` | 检查或申请辅助功能、屏幕录制、自动化权限 |
| `screenshot` | 截全屏、指定应用窗口或区域 |
| `get_ui_elements` | 通过辅助功能接口列出应用里的按钮、输入框等元素 |
| `click_element` | 按元素直接点击（比坐标点击更稳） |
| `click` / `move_mouse` / `drag` / `scroll` | 鼠标操作 |
| `type_text` / `press_key` | 输入文字、按快捷键 |
| `open_app` / `list_windows` / `click_menu` | 打开或切换应用、列出窗口、点菜单栏 |
| `clipboard` | 读写剪贴板 |
| `wait` | 等界面加载 |

## 可选配置（在 Quick 的 MCP 配置里加环境变量）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `CU_HOME` | `~/QuickComputerUse` | 截图和日志的存放目录 |
| `CU_MAX_WIDTH` | `1280` | 返回给模型的截图最大宽度，调小可以省 token |
| `CU_ALLOWED_APPS` | 不限制 | 应用白名单，逗号分隔，如 `备忘录,Keynote,Microsoft Excel`。设置后，前台应用不在名单里时会拒绝鼠标和键盘操作，**推荐在给别人用或者处理敏感数据时设置** |

## 常见问题

**Quick 里看不到 computer use 工具**
- 检查命令是不是 uv 的**完整路径**，路径里不要有拼写错误
- 在终端手动运行一次，看看有没有报错：
  `~/.local/bin/uv run --script ~/QuickComputerUse/cu_server.py < /dev/null`
- 修改配置后重启 Quick

**截图是黑的，或者只有桌面壁纸**
- 屏幕录制权限没生效：确认给的是 Amazon Quick，然后完全退出 Quick 再打开

**点击、输入没反应**
- 辅助功能权限没开，或者开完没重启 Quick
- 设置了 `CU_ALLOWED_APPS`，而当前前台应用不在白名单里

**快捷键或菜单报「不允许发送按键」**
- 系统设置 → 隐私与安全性 → 自动化 → Amazon Quick 下勾选 System Events

**在终端里自检**
- `uv run --script ~/QuickComputerUse/cu_server.py --selftest`
- 注意：从终端运行时，系统检查的是**终端**的权限，结果和 Quick 里的不一样，只适合排查依赖和截图功能

**日志在哪里**
- `~/QuickComputerUse/logs/actions.log`，每一次操作都会记录在这里

## 卸载

1. 在 Quick 的 MCP 设置里删除 `computer-use` 服务
2. 运行 `./install.sh --uninstall`（会删除 `~/QuickComputerUse`，包括截图和日志）
3. 需要的话，到 系统设置 → 隐私与安全性 里收回 Quick 的相关权限

## 安全提示

这个服务可以控制你的鼠标和键盘，也能截取屏幕上的任何内容。截图会保存在本机 `~/QuickComputerUse/screenshots/`。建议：
- 用 `CU_ALLOWED_APPS` 限制可操作的应用
- 在 Quick 操作电脑的时候不要同时处理密码、密钥等敏感信息
- 定期清理 `screenshots/` 目录
