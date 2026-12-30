# Quick Computer Use 安装指南

让 AWS Quick 看到并操作 Mac 上的原生应用：截图、读取界面元素、鼠标、键盘、菜单、剪贴板。
这是一个本地 MCP 服务（stdio），由 Quick 桌面端在你的 Mac 上启动。

## 目录里有什么

| 文件 | 说明 |
|---|---|
| `cu_server.py` | MCP 服务主程序（单文件 Python 脚本，依赖由 uv 自动安装） |
| `cu_server.py.lock` | 依赖锁文件，保证每台机器装到同一组测试过的依赖版本 |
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

打开 Quick 桌面端 → **Customize → Connectors**，添加一个本地连接器（本地 MCP 服务，stdio 类型），按安装脚本最后打印的内容填写。

> 如果你是 `git clone` 下来的仓库，也可以不复制，参数直接写仓库里的 `cu_server.py`（例如 `run --script /Users/<你>/quick_mcp/computer-use/cu_server.py`），这样 `git pull` 后重启连接器就是新版。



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

## 提供的工具（17 个）

| 工具 | 作用 | 只读 |
|---|---|---|
| `check_permissions` | 检查或申请辅助功能、屏幕录制、自动化权限，并显示屏幕、白名单、紧急停止等状态 | ✓ |
| `screenshot` | 截全屏、指定应用窗口、区域或第 n 块屏幕（`display`）；`mark=true` 时在图上框出可交互元素并编号 | ✓ |
| `get_ui_elements` | 通过辅助功能接口列出应用里的按钮、输入框等元素 | ✓ |
| `list_windows` | 列出屏幕上的窗口和当前前台应用 | ✓ |
| `wait` / `wait_for` | 固定等待；或者等到某个元素出现/消失再继续 | ✓ |
| `click_element` | 按编号点击元素（比坐标点击更稳），点击前会重新确认元素还在、位置没变 | |
| `click` / `move_mouse` / `drag` / `scroll` | 鼠标操作 | |
| `type_text` / `press_key` | 输入文字、按快捷键 | |
| `open_app` / `click_menu` | 打开或切换应用、点菜单栏 | |
| `clipboard` | 读写剪贴板 | |
| `run_actions` | 一次调用按顺序执行多个动作（最多 30 步，其中截图最多 5 张），任何一步失败就停下，并报告是第几步、原因和每步耗时 | |

所有工具都带 MCP 标注，Quick 能区分"只是看看"（只读）和"要动手操作"的工具。耗时的操作在后台线程执行，不会卡住其他请求，也可以被 Quick 取消；鼠标键盘类操作会排队依次执行。

**少调用几次更快：** 每次工具调用都要等模型推理一轮（通常好几秒），比工具本身慢得多。已经知道接下来几步时，用 `run_actions` 一次发出去；动作工具都支持 `observe` 参数（`elements` 最省 token，`marks` 带编号截图，`screenshot` 普通截图），执行完直接返回界面状态，不用再单独截图。

```json
{"actions": [
  {"action": "click_element", "index": 3},
  {"action": "type_text", "text": "季度汇报"},
  {"action": "press_key", "keys": "return"},
  {"action": "wait_for", "text": "已保存", "timeout_ms": 5000}
], "observe": "elements"}
```

**应用名怎么写都行：** `open_app`、`screenshot(app=...)`、`list_windows(app=...)` 和白名单都能识别应用的任一语言名称、bundle id 和 `.app` 文件名，比如飞书写 `飞书`、`Feishu`、`Lark`、`com.electron.lark` 都可以，也不会误认成「Lark Helper」这类辅助进程。应用在运行但窗口关掉了（飞书点关闭只是收到后台）、最小化或隐藏时，`open_app` 会把窗口叫回来。

**推荐用法：** `screenshot(mark=true)` 截一张带编号的图 → `click_element(编号)` 点击 → `wait_for` 等界面变化，比让模型估坐标准确得多。

**紧急停止：** Quick 操作电脑时，把鼠标甩到**任一屏幕角落**，之后所有鼠标/键盘操作都会被拒绝，直到你把鼠标移开。

## 可选配置（在 Quick 的 MCP 配置里加环境变量）

| 变量 | 默认值 | 说明 |
|---|---|---|
| `CU_HOME` | `~/QuickComputerUse` | 截图和日志的存放目录 |
| `CU_MAX_WIDTH` | `1280` | 返回给模型的截图最大宽度，调小可以省 token |
| `CU_ALLOWED_APPS` | 不限制 | 应用白名单，逗号分隔，按**应用名或 bundle id 完全匹配**（不区分大小写），如 `备忘录,Keynote,com.microsoft.Excel`。设置后按实际被操作的应用判断：点击/拖拽/滚动看坐标落在哪个应用上，菜单/打开应用看目标应用，输入/按键看当前焦点应用，不在名单里一律拒绝。**推荐在给别人用或者处理敏感数据时设置** |
| `CU_CLIPBOARD_READ` | 关闭 | 设置了白名单时，默认禁止读取剪贴板（可能有你复制过的密码）；设为 `1` 允许 |
| `CU_FAILSAFE` | 开启 | 紧急停止：鼠标在屏幕角落时拒绝所有鼠标/键盘操作；设为 `0` 关闭 |
| `CU_KEEP_SHOTS` | `40` | 保留多少张历史截图；`0` 表示截图不保存到磁盘 |
| `CU_LOG_MAX_MB` | `5` | `actions.log` 超过多少 MB 轮转为 `actions.log.1` |
| `CU_PASTE_DELAY_MS` | `500` | `type_text` 粘贴后最多等多久再恢复原剪贴板。能读到输入框内容的应用，内容一变就马上恢复；读不到的（部分 Electron、Office 画布）按这个时间等。反应慢的应用粘贴出旧内容时调大 |
| `CU_INPROC_APPLESCRIPT` | 开启 | 按键、粘贴、菜单的 AppleScript 在本进程内执行（预编译缓存，启动时后台预热），权限不足时自动回退 `osascript`；设为 `0` 一律用 `osascript` |
| `CU_INPROC_CAPTURE` | 开启 | 截图在本进程内完成，不可用时自动回退 `screencapture`；设为 `0` 一律用 `screencapture` |
| `CU_JPEG_QUALITY` | `72` | 返回给模型的截图 JPEG 质量；和 `CU_MAX_WIDTH=1024` 一起调小能让图片更小、模型看图更快 |
| `CU_OBSERVE_DELAY_MS` | `300` | `observe` 截图或读元素前，等界面刷新的时间 |
| `CU_OPEN_APP_TIMEOUT` | `5` | `open_app` 最多等应用切到前台的秒数，切过去就立即返回 |
| `CU_AX_TIMEOUT` | `2` | 单次辅助功能查询的超时（秒），避免卡死的应用拖住服务 |
| `CU_AX_BUDGET` | `8` | 一次读取界面元素的总时长上限（秒），超出时返回已读到的部分 |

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
- 设置了 `CU_ALLOWED_APPS`，而被操作的应用不在白名单里（报错里会写明是哪个应用）。注意 0.2.0 起白名单是**完全匹配**，要写完整的应用名或 bundle id
- 鼠标停在屏幕角落触发了紧急停止（报错「紧急停止」），把鼠标移开即可

**快捷键或菜单报「不允许发送按键」**
- 系统设置 → 隐私与安全性 → 自动化 → Amazon Quick 下勾选 System Events

**在终端里测试**
- 纯逻辑测试（不弹窗、不截图、不操作电脑，安装脚本会自动跑一遍）：`uv run --script ~/QuickComputerUse/cu_server.py --test`
- 权限和截图自检（会触发权限弹窗、真实截一张图）：`uv run --script ~/QuickComputerUse/cu_server.py --selftest`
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
- 定期清理 `screenshots/` 目录，或者设置 `CU_KEEP_SHOTS=0` 让截图不落盘
- `type_text` 临时放进剪贴板的文字带有「临时/隐藏」标记，剪贴板管理工具（如 Paste、Maccy）不会记录；`actions.log` 只记录输入了多少个字符，不记录内容

## 更新记录

- **0.3.1**
  - 修复：应用在运行但窗口已关闭/最小化/隐藏时，`open_app` 叫不回窗口，要等满 5 秒才报失败；现在依次尝试取消隐藏、恢复最小化、点程序坞图标，实测飞书 1.3 秒叫回
  - 修复：应用名只认系统当前语言的显示名，英文系统上写「飞书」找不到飞书；写「Lark」会匹配到辅助进程「Lark Helper」。现在读取应用各语言的本地化名，并优先普通应用
  - 修复：截图找窗口按进程匹配，优先选最大的主窗口，不会选中标题栏条这类小窗口；找不到时说明是「没运行」还是「在运行但窗口不可见」，并提示下一步
  - 新增：`run_actions` 支持截图步骤（一批最多 5 张），翻聊天记录、长文档时「滚动 → 截图」可以一次调用完成
  - `--test` 纯逻辑测试扩充到 88 项
- **0.3.0** 提速（同一台 Mac 上实测，旧 0.2.1 → 新）
  - 全屏截图 345 → 93ms；窗口截图加编号 288 → 141ms（进程内截取 + 更快的缩放）
  - `press_key` 230 → 23ms；中文 `type_text` 816 → 87ms（AppleScript 进程内执行并缓存、启动时预热；粘贴确认后马上恢复剪贴板；粘贴和回车合并成一次）
  - `open_app`（应用已在运行）1149 → 324ms（切到前台就返回，不再固定等 1 秒；超时会明确提示，不假装成功）
  - 输入→回车→输入→等待→看界面这一串：5 次调用 1965ms → `run_actions` 1 次调用 570ms，还省掉 4 轮模型推理
  - 新增 `run_actions` 批量执行、动作工具的 `observe` 参数
  - 新增配置 `CU_INPROC_APPLESCRIPT`、`CU_INPROC_CAPTURE`、`CU_JPEG_QUALITY`、`CU_OBSERVE_DELAY_MS`、`CU_OPEN_APP_TIMEOUT`；`check_permissions` 显示提速相关状态
  - `--test` 纯逻辑测试扩充到 73 项
- **0.2.1**
  - 修复：元素自身没有文字时（如 Finder 侧边栏的行、只有图标的按钮），名称为空；现在从子元素取文字，编号图例和 `text` 过滤都能用
- **0.2.0**
  - 修复：服务读到的「前台应用」一直停留在启动时的值（白名单判断因此不可靠），改为每次调用时实时获取
  - 修复：`type_text` 会清掉剪贴板里的图片、富文本；现在完整保存并恢复所有类型，期间你复制了新内容时不覆盖
  - 修复：任何工具执行时整个服务卡住、无法取消；改为异步执行
  - 修复：白名单可被 `click_menu`、`open_app`、`clipboard` 和坐标点击绕过；改为按实际被操作的应用判断，并改为完全匹配
  - 修复：`click_element` 不校验元素是否还在、位置是否变化
  - 修复：辅助功能查询没有超时
  - 新增：`screenshot(mark=true)` 截图标号、`screenshot(display=n)` 多屏截图、`wait_for`、紧急停止、工具只读标注、`CU_KEEP_SHOTS` 等配置、日志轮转、依赖锁文件、`--test` 纯逻辑测试
  - 多屏截图按 macOS 接口实现，目前只在单屏 Mac 上测试过
- **0.1.0** 初始版本
