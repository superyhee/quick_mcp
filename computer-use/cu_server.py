#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "mcp>=1.2,<2",
#   "pyobjc-framework-Quartz>=10",
#   "pyobjc-framework-ApplicationServices>=10",
#   "pillow>=10",
# ]
# ///
"""
Quick Computer Use —— macOS 本地 MCP 服务（stdio）

让 AWS Quick 看到并操作 Mac 上的原生应用：截图、读取 UI 元素、鼠标、键盘、菜单、剪贴板。

运行:   uv run --script ~/QuickComputerUse/cu_server.py
自检:   uv run --script ~/QuickComputerUse/cu_server.py --selftest

环境变量（可选）:
  CU_HOME          工作目录，默认 ~/QuickComputerUse（截图、日志存这里）
  CU_MAX_WIDTH     返回给模型的截图最大宽度，默认 1280
  CU_ALLOWED_APPS  逗号分隔的应用白名单（如 "备忘录,Keynote,Microsoft Excel"）。
                   设置后，前台应用不在名单中时拒绝执行鼠标/键盘操作。

坐标约定:
  - space="screenshot"（默认）：坐标为最近一次 screenshot 返回图片上的像素坐标，服务自动换算。
  - space="points"：macOS 全局逻辑坐标（点），左上角为主屏原点；get_ui_elements 返回的就是这种坐标。

所需系统权限（授予启动本服务的应用，通常是 Quick）:
  辅助功能（鼠标/键盘/读UI）、屏幕录制（截图）、自动化→System Events（快捷键/菜单/输入）。
"""
from __future__ import annotations

import datetime
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import ApplicationServices as AS
import Quartz
from AppKit import NSPasteboard, NSPasteboardTypeString, NSWorkspace
from mcp.server.fastmcp import FastMCP, Image
from PIL import Image as PILImage

# ---------------------------------------------------------------- 配置
HOME = Path(os.environ.get("CU_HOME", str(Path.home() / "QuickComputerUse"))).expanduser()
SHOT_DIR = HOME / "screenshots"
LOG_DIR = HOME / "logs"
MAX_W = int(os.environ.get("CU_MAX_WIDTH", "1280"))
ALLOWED = [a.strip().lower() for a in os.environ.get("CU_ALLOWED_APPS", "").split(",") if a.strip()]
KEEP_SHOTS = 40
for _d in (SHOT_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

mcp = FastMCP("computer-use")
_state: dict = {"factor": 1.0, "origin": (0.0, 0.0), "elements": []}


# ---------------------------------------------------------------- 工具函数
def _log(action: str, **kw) -> None:
    rec = {"t": datetime.datetime.now().isoformat(timespec="seconds"), "action": action, **kw}
    with open(LOG_DIR / "actions.log", "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def _run(cmd: list[str], timeout: int = 20) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"{Path(cmd[0]).name} 失败: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def _osa(script: str) -> str:
    return _run(["/usr/bin/osascript", "-e", script])


def _q(s: str) -> str:
    """AppleScript 字符串转义"""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _frontmost_name() -> str:
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return str(app.localizedName()) if app else ""


def _guard(action: str) -> None:
    """白名单检查：只允许在指定应用前台时执行输入类操作"""
    if not ALLOWED:
        return
    name = _frontmost_name().lower()
    if not any(a in name for a in ALLOWED):
        raise PermissionError(f"前台应用「{name}」不在 CU_ALLOWED_APPS 白名单中，已拒绝 {action}")


def _to_points(x: float, y: float, space: str) -> tuple[float, float]:
    if space == "points":
        return float(x), float(y)
    f = _state["factor"]
    ox, oy = _state["origin"]
    return ox + float(x) * f, oy + float(y) * f


def _find_app(name: str):
    """按名称（模糊）找正在运行的应用，返回 NSRunningApplication"""
    if not name:
        return NSWorkspace.sharedWorkspace().frontmostApplication()
    n = name.lower()
    apps = [a for a in NSWorkspace.sharedWorkspace().runningApplications() if a.localizedName()]
    for a in apps:
        if str(a.localizedName()).lower() == n:
            return a
    for a in apps:
        if n in str(a.localizedName()).lower():
            return a
    return None


# ---------------------------------------------------------------- 鼠标
_BTN = {
    "left": (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft),
    "right": (Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight),
    "middle": (Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp, Quartz.kCGMouseButtonCenter),
}
_FLAG = {
    "cmd": Quartz.kCGEventFlagMaskCommand, "command": Quartz.kCGEventFlagMaskCommand,
    "shift": Quartz.kCGEventFlagMaskShift,
    "option": Quartz.kCGEventFlagMaskAlternate, "alt": Quartz.kCGEventFlagMaskAlternate,
    "ctrl": Quartz.kCGEventFlagMaskControl, "control": Quartz.kCGEventFlagMaskControl,
}


def _post(ev) -> None:
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)


def _move(x: float, y: float) -> None:
    _post(Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, (x, y), Quartz.kCGMouseButtonLeft))


def _click_pts(x: float, y: float, button: str = "left", count: int = 1, modifiers: str = "") -> None:
    down, up, b = _BTN[button]
    flags = 0
    for m in [m.strip().lower() for m in modifiers.split("+") if m.strip()]:
        flags |= _FLAG[m]
    _move(x, y)
    time.sleep(0.05)
    for i in range(1, count + 1):
        for t in (down, up):
            ev = Quartz.CGEventCreateMouseEvent(None, t, (x, y), b)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventClickState, i)
            if flags:
                Quartz.CGEventSetFlags(ev, flags)
            _post(ev)
            time.sleep(0.02)
        time.sleep(0.04)


# ---------------------------------------------------------------- 键盘（macOS 26+ 合成键盘事件受限，统一走 System Events）
_KEYCODES = {
    "return": 36, "enter": 36, "tab": 48, "space": 49, "delete": 51, "backspace": 51,
    "escape": 53, "esc": 53, "forwarddelete": 117, "home": 115, "end": 119,
    "pageup": 116, "pagedown": 121, "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
}
_MODS = {
    "cmd": "command down", "command": "command down", "shift": "shift down",
    "option": "option down", "alt": "option down", "ctrl": "control down", "control": "control down",
}


def _press(combo: str) -> None:
    parts = [p.strip() for p in combo.split("+") if p.strip()]
    if not parts:
        raise ValueError("空按键")
    key, mods = parts[-1], [p.lower() for p in parts[:-1]]
    using = ""
    if mods:
        using = " using {" + ", ".join(_MODS[m] for m in mods) + "}"
    k = key.lower()
    if k in _KEYCODES:
        _osa(f'tell application "System Events" to key code {_KEYCODES[k]}{using}')
    elif len(key) == 1:
        _osa(f'tell application "System Events" to keystroke {_q(key.lower() if mods else key)}{using}')
    else:
        raise ValueError(f"不支持的按键: {key}")


def _pb_get():
    return NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString)


def _pb_set(s: str) -> None:
    pb = NSPasteboard.generalPasteboard()
    pb.clearContents()
    pb.setString_forType_(s, NSPasteboardTypeString)


# ---------------------------------------------------------------- 无障碍（AX）
_PT = getattr(AS, "kAXValueCGPointType", 1)
_SZ = getattr(AS, "kAXValueCGSizeType", 2)


def _ax(el, attr):
    try:
        err, v = AS.AXUIElementCopyAttributeValue(el, attr, None)
        return v if err == 0 else None
    except Exception:
        return None


def _ax_val(v, kind):
    if v is None:
        return None
    try:
        ok, p = AS.AXValueGetValue(v, kind, None)
        return p if ok else None
    except Exception:
        return None


def _walk(el, depth, max_depth, out, limit, role_f, text_f):
    if len(out) >= limit or depth > max_depth:
        return
    role = _ax(el, "AXRole")
    title = _ax(el, "AXTitle")
    desc = _ax(el, "AXDescription")
    val = _ax(el, "AXValue")
    label = " / ".join(str(s) for s in (title, desc) if s)
    vstr = "" if val is None else str(val)[:120]
    ok_role = (not role_f) or (role and role_f.lower() in str(role).lower())
    ok_text = (not text_f) or (text_f.lower() in label.lower()) or (text_f.lower() in vstr.lower())
    if ok_role and ok_text and role:
        p = _ax_val(_ax(el, "AXPosition"), _PT)
        s = _ax_val(_ax(el, "AXSize"), _SZ)
        if p is not None and s is not None and s.width > 0 and s.height > 0:
            out.append({
                "role": str(role), "label": label, "value": vstr,
                "enabled": bool(_ax(el, "AXEnabled")) if _ax(el, "AXEnabled") is not None else None,
                "x": round(p.x + s.width / 2, 1), "y": round(p.y + s.height / 2, 1),
                "w": round(s.width, 1), "h": round(s.height, 1), "_el": el,
            })
    for c in (_ax(el, "AXChildren") or []):
        if len(out) >= limit:
            break
        _walk(c, depth + 1, max_depth, out, limit, role_f, text_f)


def _query_elements(app, role, text, max_depth, limit, include_menu_bar):
    ra = _find_app(app)
    if ra is None:
        raise RuntimeError(f"找不到正在运行的应用: {app}")
    root = AS.AXUIElementCreateApplication(ra.processIdentifier())
    roots = list(_ax(root, "AXWindows") or [])
    if include_menu_bar:
        mb = _ax(root, "AXMenuBar")
        if mb is not None:
            roots.append(mb)
    if not roots:
        roots = [root]
    out: list = []
    for r in roots:
        _walk(r, 0, max_depth, out, limit, role, text)
    _state["elements"] = out
    return str(ra.localizedName()), out


# ---------------------------------------------------------------- MCP 工具
@mcp.tool()
def check_permissions(request: bool = False) -> str:
    """检查（可选：触发系统弹窗申请）辅助功能、屏幕录制、自动化权限。首次使用或操作失败时先调用。"""
    if request:
        try:
            AS.AXIsProcessTrustedWithOptions({AS.kAXTrustedCheckOptionPrompt: True})
        except Exception:
            pass
        try:
            Quartz.CGRequestScreenCaptureAccess()
        except Exception:
            pass
    ax = bool(AS.AXIsProcessTrusted())
    try:
        sr = bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        sr = None
    try:
        _osa('tell application "System Events" to get name of first process whose frontmost is true')
        auto = True
    except Exception as e:
        auto = f"未授权或失败: {e}"
    b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
    res = {
        "accessibility(辅助功能)": ax,
        "screen_recording(屏幕录制)": sr,
        "automation_system_events(自动化)": auto,
        "python": sys.executable,
        "main_display_points": [b.size.width, b.size.height],
        "frontmost_app": _frontmost_name(),
        "allowed_apps": ALLOWED or "未限制",
        "work_dir": str(HOME),
    }
    return json.dumps(res, ensure_ascii=False, indent=1)


@mcp.tool()
def screenshot(app: str = "", window_title: str = "", region: list[float] | None = None,
               return_image: bool = True, max_width: int = 0) -> list:
    """截图（默认主屏）。可按 app/window_title 截单个窗口，或 region=[x,y,w,h]（点）截区域。
    返回图片 + 元信息；图片同时保存到 ~/QuickComputerUse/screenshots/latest.jpg。
    之后 click 等工具的默认坐标即为这张图上的像素坐标。"""
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    raw = SHOT_DIR / f"raw_{ts}.png"
    origin, width_pts, target = (0.0, 0.0), None, "main_display"
    if app or window_title:
        info = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
            Quartz.kCGNullWindowID)
        cand = []
        for w in info:
            owner = str(w.get("kCGWindowOwnerName", "") or "")
            title = str(w.get("kCGWindowName", "") or "")
            if w.get("kCGWindowLayer", 0) != 0:
                continue
            if app and app.lower() not in owner.lower():
                continue
            if window_title and window_title.lower() not in title.lower():
                continue
            cand.append(w)
        if not cand:
            raise RuntimeError("没找到匹配的窗口，可先用 list_windows 查看")
        w = cand[0]
        bd = w["kCGWindowBounds"]
        origin, width_pts = (float(bd["X"]), float(bd["Y"])), float(bd["Width"])
        target = f'{w.get("kCGWindowOwnerName")} - {w.get("kCGWindowName")}'
        _run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(w["kCGWindowNumber"]), str(raw)])
    elif region:
        x, y, rw, rh = [float(v) for v in region]
        origin, width_pts, target = (x, y), rw, f"region {region}"
        _run(["/usr/sbin/screencapture", "-x", "-R", f"{x},{y},{rw},{rh}", str(raw)])
    else:
        b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        width_pts = float(b.size.width)
        _run(["/usr/sbin/screencapture", "-x", "-m", str(raw)])
    if not raw.exists() or raw.stat().st_size == 0:
        raise RuntimeError("截图失败：请检查「屏幕录制」权限（check_permissions）")
    im = PILImage.open(raw).convert("RGB")
    tw = min(max_width or MAX_W, int(width_pts))
    th = round(im.height * tw / im.width)
    im = im.resize((tw, th), PILImage.LANCZOS)
    _state["factor"] = width_pts / tw
    _state["origin"] = origin
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=72)
    data = buf.getvalue()
    (SHOT_DIR / "latest.jpg").write_bytes(data)
    (SHOT_DIR / f"shot_{ts}.jpg").write_bytes(data)
    raw.unlink(missing_ok=True)
    shots = sorted(SHOT_DIR.glob("shot_*.jpg"))
    for old in shots[:-KEEP_SHOTS]:
        old.unlink(missing_ok=True)
    meta = {
        "target": target, "image_size": [tw, th], "points_per_pixel": round(_state["factor"], 4),
        "origin_points": origin, "file": str(SHOT_DIR / "latest.jpg"), "frontmost_app": _frontmost_name(),
    }
    _log("screenshot", **meta)
    meta_s = json.dumps(meta, ensure_ascii=False)
    return [meta_s, Image(data=data, format="jpeg")] if return_image else [meta_s]


@mcp.tool()
def get_ui_elements(app: str = "", role: str = "", text: str = "", max_depth: int = 12,
                    limit: int = 80, include_menu_bar: bool = False) -> str:
    """通过无障碍接口列出应用窗口中的 UI 元素（按钮、输入框、列表项……）。
    role 例: AXButton / AXTextField / AXTextArea / AXStaticText / AXRow / AXMenuItem；text 按标题/描述/值模糊匹配。
    返回的 x,y 为元素中心（points 坐标），可直接 click(x,y,space="points") 或 click_element(index)。
    比截图识别更准更省 token，优先使用。"""
    name, els = _query_elements(app, role, text, max_depth, limit, include_menu_bar)
    rows = [{"index": i, **{k: v for k, v in e.items() if k != "_el"}} for i, e in enumerate(els)]
    return json.dumps({"app": name, "count": len(rows), "elements": rows}, ensure_ascii=False)


@mcp.tool()
def click_element(index: int = -1, app: str = "", role: str = "", text: str = "", action: str = "press") -> str:
    """点击 UI 元素：传 index（来自最近一次 get_ui_elements），或传 role/text 自动查找第一个匹配项。
    action="press" 优先用无障碍 AXPress（不移动鼠标，最稳），失败时回退为鼠标点击中心；action="click" 直接鼠标点击。"""
    _guard("click_element")
    if index >= 0:
        els = _state["elements"]
        if index >= len(els):
            raise IndexError("index 超出范围，请重新调用 get_ui_elements")
        e = els[index]
    else:
        _, els = _query_elements(app, role, text, 14, 30, False)
        if not els:
            raise RuntimeError(f"没找到匹配元素 role={role} text={text}")
        e = els[0]
    how = "mouse"
    if action == "press":
        try:
            if AS.AXUIElementPerformAction(e["_el"], "AXPress") == 0:
                how = "AXPress"
        except Exception:
            pass
    if how == "mouse":
        _click_pts(e["x"], e["y"])
    _log("click_element", label=e["label"], role=e["role"], x=e["x"], y=e["y"], how=how)
    return f"已点击 {e['role']}「{e['label'] or e['value']}」({how})"


@mcp.tool()
def click(x: float, y: float, button: str = "left", count: int = 1, modifiers: str = "",
          space: str = "screenshot") -> str:
    """鼠标点击。button: left/right/middle；count=2 为双击；modifiers 例 "cmd" / "shift+cmd"。
    space="screenshot"（默认，用最近截图的像素坐标）或 "points"。"""
    _guard("click")
    px, py = _to_points(x, y, space)
    _click_pts(px, py, button, count, modifiers)
    _log("click", x=px, y=py, button=button, count=count, modifiers=modifiers)
    return f"已{'双' if count == 2 else ''}点击 ({px:.0f},{py:.0f}) points"


@mcp.tool()
def move_mouse(x: float, y: float, space: str = "screenshot") -> str:
    """移动鼠标（用于悬停显示菜单/提示）。"""
    px, py = _to_points(x, y, space)
    _move(px, py)
    return f"鼠标已移至 ({px:.0f},{py:.0f})"


@mcp.tool()
def drag(x1: float, y1: float, x2: float, y2: float, space: str = "screenshot", duration_ms: int = 400) -> str:
    """从 (x1,y1) 拖拽到 (x2,y2)。"""
    _guard("drag")
    a, b = _to_points(x1, y1, space), _to_points(x2, y2, space)
    _move(*a)
    _post(Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseDown, a, Quartz.kCGMouseButtonLeft))
    steps = max(5, duration_ms // 20)
    for i in range(1, steps + 1):
        p = (a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps)
        _post(Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseDragged, p, Quartz.kCGMouseButtonLeft))
        time.sleep(duration_ms / 1000 / steps)
    _post(Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseUp, b, Quartz.kCGMouseButtonLeft))
    _log("drag", start=a, end=b)
    return f"已拖拽 {a} → {b}"


@mcp.tool()
def scroll(direction: str = "down", amount: int = 5, x: float | None = None, y: float | None = None,
           space: str = "screenshot") -> str:
    """滚动。direction: up/down/left/right；amount 为行数；可指定 x,y 先把鼠标移到要滚动的区域。"""
    if x is not None and y is not None:
        _move(*_to_points(x, y, space))
        time.sleep(0.05)
    dy = {"up": amount, "down": -amount}.get(direction, 0)
    dx = {"left": amount, "right": -amount}.get(direction, 0)
    _post(Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 2, int(dy), int(dx)))
    return f"已滚动 {direction} {amount}"


@mcp.tool()
def type_text(text: str, method: str = "paste", press_enter: bool = False) -> str:
    """在当前光标处输入文字。method="paste"（默认，经剪贴板粘贴，支持中文/emoji，完成后恢复原剪贴板）
    或 "keystroke"（逐字键入，仅 ASCII，用于禁止粘贴的输入框）。密码框会拦截合成输入，需用户手动输入。"""
    _guard("type_text")
    if method == "keystroke":
        _osa(f'tell application "System Events" to keystroke {_q(text)}')
    else:
        old = _pb_get()
        _pb_set(text)
        time.sleep(0.05)
        _press("cmd+v")
        time.sleep(0.35)
        if old is not None:
            _pb_set(str(old))
    if press_enter:
        _press("return")
    _log("type_text", chars=len(text), method=method, enter=press_enter)
    return f"已输入 {len(text)} 个字符"


@mcp.tool()
def press_key(keys: str) -> str:
    """按键或组合键，如 "return"、"esc"、"tab"、"cmd+s"、"cmd+shift+4"、"down"。"""
    _guard("press_key")
    _press(keys)
    _log("press_key", keys=keys)
    return f"已按下 {keys}"


@mcp.tool()
def open_app(name: str) -> str:
    """启动应用并切到前台（已运行则直接激活）。中文/英文应用名均可，如 "备忘录"、"Notes"、"Microsoft Excel"。"""
    try:
        _run(["/usr/bin/open", "-a", name])
    except RuntimeError:
        ra = _find_app(name)
        if ra is None:
            raise
        ra.activateWithOptions_(1 << 1)
    time.sleep(1.0)
    _log("open_app", name=name)
    return f"已打开/激活 {name}，当前前台: {_frontmost_name()}"


@mcp.tool()
def list_windows(app: str = "") -> str:
    """列出屏幕上可见窗口（应用、标题、位置大小 points）。"""
    info = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID)
    rows = []
    for w in info:
        if w.get("kCGWindowLayer", 0) != 0:
            continue
        owner = str(w.get("kCGWindowOwnerName", "") or "")
        if app and app.lower() not in owner.lower():
            continue
        b = w["kCGWindowBounds"]
        rows.append({"app": owner, "title": str(w.get("kCGWindowName", "") or ""),
                     "id": int(w["kCGWindowNumber"]),
                     "bounds": [b["X"], b["Y"], b["Width"], b["Height"]]})
    return json.dumps({"frontmost": _frontmost_name(), "windows": rows}, ensure_ascii=False)


@mcp.tool()
def click_menu(app: str, path: str) -> str:
    """点击菜单栏菜单项，path 用 " > " 分隔，如 "文件 > 导出为 > PDF…" 或 "File > Save As..."。"""
    _guard("click_menu")
    items = [p.strip() for p in path.split(">") if p.strip()]
    if len(items) < 2:
        raise ValueError("path 至少两级，如 'File > Save'")
    ref = f"menu bar item {_q(items[0])} of menu bar 1"
    ref = f"menu {_q(items[0])} of {ref}"
    for mid in items[1:-1]:
        ref = f"menu {_q(mid)} of menu item {_q(mid)} of {ref}"
    ref = f"menu item {_q(items[-1])} of {ref}"
    ra = _find_app(app)
    proc = str(ra.localizedName()) if ra else app
    _osa(f'tell application "System Events" to tell process {_q(proc)}\n'
         f'set frontmost to true\nclick {ref}\nend tell')
    _log("click_menu", app=proc, path=path)
    return f"已点击菜单 {proc}: {path}"


@mcp.tool()
def clipboard(action: str = "read", text: str = "") -> str:
    """读取或写入剪贴板。action="read" | "write"。"""
    if action == "write":
        _pb_set(text)
        return "已写入剪贴板"
    v = _pb_get()
    return "" if v is None else str(v)


@mcp.tool()
def wait(ms: int = 800) -> str:
    """等待界面加载/动画完成（0-10000 毫秒）。"""
    time.sleep(max(0, min(ms, 10000)) / 1000)
    return f"已等待 {ms}ms"


# ---------------------------------------------------------------- 入口
if __name__ == "__main__":
    if "--selftest" in sys.argv:
        print(check_permissions(request=True))
        try:
            print(screenshot(return_image=False)[0])
        except Exception as e:
            print("截图失败:", e)
        sys.exit(0)
    _log("server_start", python=sys.executable, pid=os.getpid(), parent=os.getppid(),
         ax=bool(AS.AXIsProcessTrusted()))
    mcp.run()
