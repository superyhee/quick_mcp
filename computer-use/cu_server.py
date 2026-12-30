#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "mcp>=1.10,<2",
#   "anyio>=4",
#   "pyobjc-framework-Quartz>=10",
#   "pyobjc-framework-ApplicationServices>=10",
#   "pillow>=10.1",
# ]
# ///
"""
Quick Computer Use —— macOS 本地 MCP 服务（stdio）

让 AWS Quick 看到并操作 Mac 上的原生应用：截图、读取 UI 元素、鼠标、键盘、菜单、剪贴板。

运行:   uv run --script ~/QuickComputerUse/cu_server.py
自检:   uv run --script ~/QuickComputerUse/cu_server.py --selftest   （会申请权限、真实截图）
测试:   uv run --script ~/QuickComputerUse/cu_server.py --test       （纯逻辑测试，不弹窗、不操作电脑）

环境变量（可选）:
  CU_HOME            工作目录，默认 ~/QuickComputerUse（截图、日志存这里）
  CU_MAX_WIDTH       返回给模型的截图最大宽度，默认 1280
  CU_ALLOWED_APPS    逗号分隔的应用白名单，按应用名或 bundle id 完全匹配（不区分大小写），
                     如 "备忘录,Keynote,com.microsoft.Excel"。设置后：点击/拖拽/滚动看坐标落在哪个应用，
                     菜单/打开应用看目标应用，输入/按键看当前焦点应用，不在名单中一律拒绝。
  CU_CLIPBOARD_READ  设置了白名单时默认禁止读取剪贴板；设为 1 允许
  CU_KEEP_SHOTS      保留多少张历史截图，默认 40；0 表示截图不落盘
  CU_LOG_MAX_MB      actions.log 超过多少 MB 轮转一次，默认 5
  CU_PASTE_DELAY_MS  type_text 粘贴后多久恢复剪贴板，默认 500
  CU_AX_TIMEOUT      单次辅助功能查询超时（秒），默认 2
  CU_AX_BUDGET       一次读取 UI 元素的总时长上限（秒），默认 8
  CU_FAILSAFE        紧急停止，默认开启：鼠标在任一屏幕角落时拒绝所有鼠标/键盘操作；设为 0 关闭
  CU_INPROC_APPLESCRIPT  按键/粘贴/菜单的 AppleScript 在本进程内执行（默认 1），不可用时自动回退 osascript
  CU_INPROC_CAPTURE  截图在本进程内完成（默认 1），不可用时自动回退 screencapture
  CU_JPEG_QUALITY    返回给模型的截图 JPEG 质量，默认 72
  CU_OBSERVE_DELAY_MS  observe 截图/读元素前等待界面刷新的时间，默认 300
  CU_OPEN_APP_TIMEOUT  open_app 最多等应用切到前台的秒数，默认 5

坐标约定:
  - space="screenshot"（默认）：坐标为最近一次 screenshot 返回图片上的像素坐标，服务自动换算。
  - space="points"：macOS 全局逻辑坐标（点），左上角为主屏原点；get_ui_elements 返回的就是这种坐标。

所需系统权限（授予启动本服务的应用，通常是 Quick）:
  辅助功能（鼠标/键盘/读UI）、屏幕录制（截图）、自动化→System Events（快捷键/菜单/输入）。
"""
from __future__ import annotations

import contextlib
import datetime
import functools
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import anyio
import anyio.to_thread
import ApplicationServices as AS
import Quartz
import objc
from AppKit import (NSDate, NSPasteboard, NSPasteboardItem, NSPasteboardTypeString, NSRunLoop,
                    NSRunningApplication, NSWorkspace)
from Foundation import NSAppleScript
from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from PIL import Image as PILImage
from PIL import ImageDraw, ImageFont

VERSION = "0.3.1"


# ---------------------------------------------------------------- 配置
def _env_num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


def _env_flag(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


HOME = Path(os.environ.get("CU_HOME", str(Path.home() / "QuickComputerUse"))).expanduser()
SHOT_DIR = HOME / "screenshots"
LOG_DIR = HOME / "logs"
MAX_W = int(_env_num("CU_MAX_WIDTH", 1280))
ALLOWED = {a.strip().lower() for a in os.environ.get("CU_ALLOWED_APPS", "").split(",") if a.strip()}
CLIPBOARD_READ = _env_flag("CU_CLIPBOARD_READ", False)
KEEP_SHOTS = max(0, int(_env_num("CU_KEEP_SHOTS", 40)))
LOG_MAX_BYTES = int(_env_num("CU_LOG_MAX_MB", 5) * 1024 * 1024)
PASTE_DELAY = max(0.1, _env_num("CU_PASTE_DELAY_MS", 500) / 1000)
AX_TIMEOUT = max(0.2, _env_num("CU_AX_TIMEOUT", 2))
AX_BUDGET = max(0.5, _env_num("CU_AX_BUDGET", 8))
AX_MAX_NODES = 20000
FAILSAFE = _env_flag("CU_FAILSAFE", True)
INPROC_OSA = _env_flag("CU_INPROC_APPLESCRIPT", True)
INPROC_CAPTURE = _env_flag("CU_INPROC_CAPTURE", True)
JPEG_QUALITY = int(min(95, max(30, _env_num("CU_JPEG_QUALITY", 72))))
OBSERVE_DELAY = max(0.0, _env_num("CU_OBSERVE_DELAY_MS", 300) / 1000)
OPEN_APP_TIMEOUT = max(0.5, _env_num("CU_OPEN_APP_TIMEOUT", 5))
BATCH_MAX = 30
BATCH_MAX_SHOTS = 5                # run_actions 一批里最多截几张图
CORNER = 3.0                       # 紧急停止的角落判定范围（点）
for _d in (SHOT_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

INSTRUCTIONS = """Tools to see and operate native macOS apps.
- Prefer get_ui_elements / screenshot(mark=true) + click_element(index) over clicking raw coordinates: it is more accurate and cheaper.
- After an action that changes the UI, use wait_for (wait until an element appears/disappears) instead of fixed waits, then look again.
- Every round trip costs seconds. When you already know the next few steps, send them together with run_actions (e.g. click a field, type, press return, wait_for the result) instead of one call per step.
- Action tools accept observe="elements" (cheapest), "marks" or "screenshot" to return the UI state right after the action, so you do not need a separate screenshot call.
- Coordinates default to the pixels of the latest screenshot; elements report macOS points (use space="points").
- If an action is refused with 紧急停止 (emergency stop), the user parked the mouse in a screen corner: stop and ask the user.
- If refused by CU_ALLOWED_APPS, do not try to work around it; tell the user which app was blocked."""

mcp = FastMCP("computer-use", instructions=INSTRUCTIONS)
_state: dict = {"factor": 1.0, "origin": (0.0, 0.0), "elements": [], "elements_app": ""}
_log_lock = threading.Lock()
_input_lock = threading.Lock()     # 鼠标/键盘类操作串行执行，避免互相穿插
_SYSWIDE = AS.AXUIElementCreateSystemWide()
_PB_OVERRIDE = None                # 测试时替换为私有剪贴板


# ---------------------------------------------------------------- 工具函数
def _log(action: str, **kw) -> None:
    rec = {"t": datetime.datetime.now().isoformat(timespec="seconds"), "action": action, **kw}
    line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
    with _log_lock:
        path = LOG_DIR / "actions.log"
        try:
            if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
                os.replace(path, LOG_DIR / "actions.log.1")
        except OSError:
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write(line)


def _run(cmd: list[str], timeout: int = 20) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"{Path(cmd[0]).name} 失败: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


_OSA_CACHE: dict = {}
_OSA_LOCK = threading.Lock()
_OSA_MAX_CACHE = 256
# 未授权、目标应用没运行等错误交给 osascript 再试一次（权限可能按进程记录）；其他脚本错误直接报出
_OSA_FALLBACK_CODES = {-1743, -1744, -10004, -600, -609}
_osa_stats = {"inproc": 0, "osascript": 0}


class _OsaUnavailable(Exception):
    pass


def _osa_inproc(script: str) -> str:
    with _OSA_LOCK, objc.autorelease_pool():
        s = _OSA_CACHE.get(script)
        if s is None:
            s = NSAppleScript.alloc().initWithSource_(script)
            ok, err = s.compileAndReturnError_(None)
            if not ok:
                raise _OsaUnavailable(str(err))
            if len(_OSA_CACHE) < _OSA_MAX_CACHE and len(script) <= 2000:
                _OSA_CACHE[script] = s
        res, err = s.executeAndReturnError_(None)
        if res is None:
            err = err or {}
            code = int(err.get("NSAppleScriptErrorNumber", 0) or 0)
            msg = str(err.get("NSAppleScriptErrorMessage") or err.get("NSAppleScriptErrorBriefMessage") or "未知错误")
            if code == 0 or code in _OSA_FALLBACK_CODES:
                raise _OsaUnavailable(f"{code} {msg}")
            raise RuntimeError(f"osascript 失败: {msg} ({code})")
        v = res.stringValue()
        return "" if v is None else str(v).strip()


def _osa_compile(script: str) -> bool:
    """只编译并缓存，不执行（用于预热，不会发出任何按键）"""
    with _OSA_LOCK, objc.autorelease_pool():
        if script in _OSA_CACHE:
            return True
        s = NSAppleScript.alloc().initWithSource_(script)
        ok, _ = s.compileAndReturnError_(None)
        if ok and len(_OSA_CACHE) < _OSA_MAX_CACHE:
            _OSA_CACHE[script] = s
        return bool(ok)


def _key_script(code_or_char: str, using: str = "") -> str:
    return f'tell application "System Events" to {code_or_char}{using}'


def _paste_script(enter: bool) -> str:
    return 'tell application "System Events"\nkeystroke "v" using {command down}\n' + ("key code 36\n" if enter else "") + "end tell"


def _warm_up() -> None:
    """服务启动后在后台预热：第一次编译脚本、连接 System Events 要 0.7-1 秒，提前做掉。
    只编译常用脚本，再执行一次只读查询（获取前台进程名），不会发出按键。"""
    if not INPROC_OSA:
        return
    t0 = time.monotonic()
    try:
        for enter in (False, True):
            _osa_compile(_paste_script(enter))
        for k in ("return", "tab", "esc", "space", "delete", "up", "down", "left", "right"):
            _osa_compile(_key_script(f"key code {_KEYCODES[k]}"))
        _osa_inproc('tell application "System Events" to get name of first process whose frontmost is true')
        _log("warm_up", ms=round((time.monotonic() - t0) * 1000), cached=len(_OSA_CACHE))
    except Exception as e:
        _log("warm_up_failed", error=str(e)[:200])


def _osa(script: str) -> str:
    """执行 AppleScript。默认在本进程内执行并缓存编译结果，省掉每次启动 osascript 进程的开销；
    权限不足或进程内执行不可用时回退到 /usr/bin/osascript。"""
    if INPROC_OSA:
        try:
            out = _osa_inproc(script)
            _osa_stats["inproc"] += 1
            return out
        except _OsaUnavailable:
            pass
    _osa_stats["osascript"] += 1
    return _run(["/usr/bin/osascript", "-e", script])


def _q(s: str) -> str:
    """AppleScript 字符串转义"""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _pump() -> None:
    """处理一次 Cocoa 事件循环。服务不跑 NSRunLoop 时，NSWorkspace 的前台应用、运行中应用列表
    会一直停留在启动时的值；每次工具调用前在主线程处理一下，让它们保持最新。"""
    if threading.current_thread() is threading.main_thread():
        try:
            NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.01))
        except Exception:
            pass


def _windows() -> list:
    """屏幕上的窗口，从前到后排列"""
    return list(Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID) or [])


_MIN_WIN_W, _MIN_WIN_H = 200, 120     # 小于这个尺寸的窗口（标题栏条、悬浮小窗）不当作主窗口


def _win_size(w) -> tuple:
    b = w.get("kCGWindowBounds") or {}
    return float(b.get("Width", 0)), float(b.get("Height", 0))


def _app_windows(ra=None, app: str = "") -> list:
    """屏幕上属于某个应用的普通窗口（第 0 层、不透明），从前到后。
    ra 给定时按进程号匹配，这样中文名、英文名、bundle id 都能对上；否则按窗口所属程序名包含 app 匹配。"""
    pid = ra.processIdentifier() if ra is not None else None
    out = []
    for w in _windows():
        if w.get("kCGWindowLayer", 0) != 0 or w.get("kCGWindowAlpha", 1) <= 0:
            continue
        if pid is not None:
            if w.get("kCGWindowOwnerPID") != pid:
                continue
        elif app and app.lower() not in str(w.get("kCGWindowOwnerName", "") or "").lower():
            continue
        out.append(w)
    return out


def _visible_windows(ra) -> list:
    """应用在屏幕上的主窗口（排除标题栏条之类的小窗口）"""
    return [w for w in _app_windows(ra) if _win_size(w)[0] >= _MIN_WIN_W and _win_size(w)[1] >= _MIN_WIN_H]


def _pick_window(app: str, window_title: str = ""):
    """返回 (窗口信息, NSRunningApplication)。找不到时报错并说明原因和下一步。"""
    ra = _find_app(app) if app else None
    if app:
        cand = _app_windows(ra, app) if ra is not None else _app_windows(None, app)
        if ra is None and not cand:
            raise RuntimeError(f"没有找到正在运行的应用「{app}」。先用 open_app 打开它，或用 list_windows 查看应用名")
    else:
        cand = _app_windows()
    if window_title:
        titled = [w for w in cand if window_title.lower() in str(w.get("kCGWindowName", "") or "").lower()]
        if not titled:
            names = sorted({str(w.get("kCGWindowName", "") or "") for w in cand} - {""})
            where = f"「{_app_name(ra) or app}」的窗口里" if app else "屏幕上"
            raise RuntimeError(f"{where}没有标题包含「{window_title}」的窗口" + (f"，现有标题: {names}" if names else ""))
        cand = titled
    if not cand:
        name = _app_name(ra) or app
        raise RuntimeError(f"「{name}」在运行，但当前屏幕上没有它的窗口（可能已关闭到后台、最小化、隐藏，或在其他桌面）。"
                           f"先调用 open_app(\"{app}\") 把窗口叫出来，再截图")
    big = [w for w in cand if _win_size(w)[0] >= _MIN_WIN_W and _win_size(w)[1] >= _MIN_WIN_H] or cand
    w = max(big, key=lambda w: (_win_size(w)[0] * _win_size(w)[1], bool(w.get("kCGWindowName"))))
    if ra is None:
        ra = _app_by_pid(w.get("kCGWindowOwnerPID", 0))
    return w, ra


def _app_by_pid(pid):
    try:
        return NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
    except Exception:
        return None


def _ax_pid(el):
    try:
        err, pid = AS.AXUIElementGetPid(el, None)
        return pid if err == 0 else None
    except Exception:
        return None


def _frontmost_app():
    """当前焦点应用：优先用辅助功能查询，其次取最前面的普通窗口，最后才用 NSWorkspace（可能过期）。"""
    _pump()
    try:
        err, app = AS.AXUIElementCopyAttributeValue(_SYSWIDE, "AXFocusedApplication", None)
        if err == 0 and app is not None:
            ra = _app_by_pid(_ax_pid(app)) if _ax_pid(app) else None
            if ra is not None:
                return ra
    except Exception:
        pass
    for w in _windows():
        if w.get("kCGWindowLayer", 0) == 0 and w.get("kCGWindowAlpha", 1) > 0:
            ra = _app_by_pid(w.get("kCGWindowOwnerPID", 0))
            if ra is not None:
                return ra
    return NSWorkspace.sharedWorkspace().frontmostApplication()


def _app_name(ra) -> str:
    try:
        return str(ra.localizedName() or "") if ra is not None else ""
    except Exception:
        return ""


def _frontmost_name() -> str:
    return _app_name(_frontmost_app())


def _app_keys(ra) -> set:
    keys = set()
    if ra is None:
        return keys
    for getter in ("localizedName", "bundleIdentifier"):
        try:
            v = getattr(ra, getter)()
            if v:
                keys.add(str(v).lower())
        except Exception:
            pass
    return keys


def _is_allowed(ra) -> bool:
    if not ALLOWED:
        return True
    if _app_keys(ra) & ALLOWED:
        return True
    try:
        return bool(_app_aliases(ra) & ALLOWED)       # 白名单里写中文名「飞书」也能放行 Feishu
    except Exception:
        return False


def _deny(action: str, who: str) -> None:
    raise PermissionError(f"「{who or '未知应用/系统界面'}」不在 CU_ALLOWED_APPS 白名单中，已拒绝 {action}")


def _guard_app(ra, action: str, fallback: str = "") -> None:
    if ALLOWED and not _is_allowed(ra):
        _deny(action, _app_name(ra) or fallback)


def _guard_focus(action: str) -> None:
    if ALLOWED:
        _guard_app(_frontmost_app(), action)


def _app_at_point(x: float, y: float):
    """坐标 (points) 下实际会接收点击的应用"""
    try:
        err, el = AS.AXUIElementCopyElementAtPosition(_SYSWIDE, float(x), float(y), None)
        if err == 0 and el is not None:
            pid = _ax_pid(el)
            ra = _app_by_pid(pid) if pid else None
            if ra is not None:
                return ra
    except Exception:
        pass
    for w in _windows():
        b = w.get("kCGWindowBounds") or {}
        if w.get("kCGWindowAlpha", 1) <= 0 or not b:
            continue
        if b["X"] <= x < b["X"] + b["Width"] and b["Y"] <= y < b["Y"] + b["Height"]:
            return _app_by_pid(w.get("kCGWindowOwnerPID", 0))
    return None


def _guard_point(x: float, y: float, action: str) -> None:
    if ALLOWED:
        ra = _app_at_point(x, y)
        if not _is_allowed(ra):
            _deny(f"{action}（坐标 {x:.0f},{y:.0f}）", _app_name(ra))


def _mouse_pos() -> tuple[float, float]:
    p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return float(p.x), float(p.y)


def _displays() -> list:
    """[(display_id, bounds)]，主屏在第一位"""
    err, ids, n = Quartz.CGGetActiveDisplayList(16, None, None)
    ids = list(ids[:n]) if not err and ids else [Quartz.CGMainDisplayID()]
    main = Quartz.CGMainDisplayID()
    ids.sort(key=lambda d: d != main)
    return [(d, Quartz.CGDisplayBounds(d)) for d in ids]


def _failsafe() -> None:
    """紧急停止：鼠标停在任一屏幕角落时拒绝鼠标/键盘操作（同 pyautogui 的 failsafe）"""
    if not FAILSAFE:
        return
    x, y = _mouse_pos()
    for _, b in _displays():
        x0, y0 = b.origin.x, b.origin.y
        x1, y1 = x0 + b.size.width - 1, y0 + b.size.height - 1
        for cx, cy in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
            if abs(x - cx) <= CORNER and abs(y - cy) <= CORNER:
                _log("failsafe", mouse=(x, y))
                raise RuntimeError("紧急停止：鼠标停在屏幕角落，已拒绝操作。请用户把鼠标移开后再继续"
                                   "（可设置 CU_FAILSAFE=0 关闭）")


def _to_points(x: float, y: float, space: str) -> tuple[float, float]:
    if space == "points":
        return float(x), float(y)
    f = _state["factor"]
    ox, oy = _state["origin"]
    return ox + float(x) * f, oy + float(y) * f


_ALIAS_CACHE: dict = {}
_ALIAS_LOCK = threading.Lock()


def _norm_name(name: str) -> str:
    n = (name or "").strip().lower()
    return n[:-4] if n.endswith(".app") else n


def _bundle_aliases(path: str) -> set:
    """一个 .app 在各语言下的名称：Info.plist 里的 CFBundleName/CFBundleDisplayName，加上各 .lproj/InfoPlist.strings
    和 InfoPlist.loctable 里的本地化名。系统语言是英文时，飞书报告的名字是 Feishu，「飞书」只写在中文本地化文件里。"""
    with _ALIAS_LOCK:
        if path in _ALIAS_CACHE:
            return _ALIAS_CACHE[path]
    names = set()
    try:
        from Foundation import NSDictionary
        res = os.path.join(path, "Contents", "Resources")

        def add(d):
            if d is None:
                return
            for k in ("CFBundleDisplayName", "CFBundleName"):
                v = d.get(k)
                if isinstance(v, str) and v.strip():
                    names.add(_norm_name(v))
        add(NSDictionary.dictionaryWithContentsOfFile_(os.path.join(path, "Contents", "Info.plist")))
        if os.path.isdir(res):
            for entry in os.listdir(res):
                if entry.endswith(".lproj"):
                    f = os.path.join(res, entry, "InfoPlist.strings")
                    if os.path.isfile(f):
                        add(NSDictionary.dictionaryWithContentsOfFile_(f))
            lt = os.path.join(res, "InfoPlist.loctable")
            if os.path.isfile(lt):
                d = NSDictionary.dictionaryWithContentsOfFile_(lt) or {}
                for loc in d.keys():
                    add(d.get(loc))
    except Exception:
        pass
    names.discard("")
    with _ALIAS_LOCK:
        _ALIAS_CACHE[path] = names
    return names


def _app_aliases(ra) -> set:
    """应用的所有可用名称：当前显示名、bundle id、.app 文件名、各语言本地化名（小写）"""
    keys = {_norm_name(k) for k in _app_keys(ra)}
    try:
        url = ra.bundleURL()
        if url is not None:
            keys.add(_norm_name(str(url.lastPathComponent())))
            keys |= _bundle_aliases(str(url.path()))
    except Exception:
        pass
    keys.discard("")
    return keys


def _find_app(name: str):
    """按名称找正在运行的应用，返回 NSRunningApplication。
    依次匹配：显示名/bundle id 完全一致 → 任一语言的本地化名或 .app 文件名完全一致（如「飞书」「Lark」）
    → 显示名包含 name。每一步都优先普通应用，避免匹配到「Lark Helper」这类辅助进程。"""
    if not name:
        return _frontmost_app()
    _pump()
    n = _norm_name(name)
    apps = [a for a in NSWorkspace.sharedWorkspace().runningApplications() if a.localizedName()]
    apps.sort(key=lambda a: a.activationPolicy() != 0)        # 普通应用（有程序坞图标）排前面
    for a in apps:
        if _norm_name(str(a.localizedName())) == n or str(a.bundleIdentifier() or "").lower() == n:
            return a
    for a in apps:
        if a.activationPolicy() == 0 and n in _app_aliases(a):
            return a
    for a in apps:
        if n in str(a.localizedName()).lower():
            return a
    fr = _frontmost_app()               # 工作线程里应用列表可能没刷新，刚启动的应用用焦点应用兜底
    return fr if _app_matches(fr, name) else None


def _app_matches(ra, name: str) -> bool:
    """应用是否就是 name：比较显示名、bundle id、.app 文件名、各语言本地化名（不区分大小写）"""
    if ra is None or not name:
        return False
    n = _norm_name(name)
    if n in {_norm_name(k) for k in _app_keys(ra)}:
        return True
    return n in _app_aliases(ra)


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
    if button not in _BTN:
        raise ValueError(f"不支持的按钮: {button}")
    down, up, b = _BTN[button]
    flags = 0
    for m in [m.strip().lower() for m in modifiers.split("+") if m.strip()]:
        if m not in _FLAG:
            raise ValueError(f"不支持的修饰键: {m}")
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
    for m in mods:
        if m not in _MODS:
            raise ValueError(f"不支持的修饰键: {m}")
    using = ""
    if mods:
        using = " using {" + ", ".join(_MODS[m] for m in mods) + "}"
    k = key.lower()
    if k in _KEYCODES:
        _osa(_key_script(f"key code {_KEYCODES[k]}", using))
    elif len(key) == 1:
        _osa(f'tell application "System Events" to keystroke {_q(key.lower() if mods else key)}{using}')
    else:
        raise ValueError(f"不支持的按键: {key}")


# ---------------------------------------------------------------- 剪贴板
_PASTE_POLL = 0.025
_PASTE_MARGIN = 0.03


def _focused_value():
    """当前焦点输入框的文字内容；没有焦点元素或它不提供文字时返回 None"""
    try:
        err, el = AS.AXUIElementCopyAttributeValue(_SYSWIDE, "AXFocusedUIElement", None)
        if err != 0 or el is None:
            return None
        v = _ax(el, "AXValue")
        return str(v) if isinstance(v, str) else None
    except Exception:
        return None


_TRANSIENT_TYPES = ("org.nspasteboard.TransientType", "org.nspasteboard.ConcealedType",
                    "org.nspasteboard.AutoGeneratedType")


def _pb():
    return _PB_OVERRIDE or NSPasteboard.generalPasteboard()


def _pb_get():
    return _pb().stringForType_(NSPasteboardTypeString)


def _pb_set(s: str, transient: bool = False) -> None:
    pb = _pb()
    pb.clearContents()
    it = NSPasteboardItem.alloc().init()
    it.setString_forType_(s, NSPasteboardTypeString)
    if transient:              # 告诉剪贴板管理工具：这是临时内容，不要记录
        for t in _TRANSIENT_TYPES:
            it.setString_forType_("", t)
    pb.writeObjects_([it])


def _pb_snapshot() -> list:
    """完整保存剪贴板：每个条目的所有类型（图片、富文本、文件等）"""
    out = []
    for it in (_pb().pasteboardItems() or []):
        d = {}
        for t in (it.types() or []):
            data = it.dataForType_(t)
            if data is not None:
                d[str(t)] = data
        if d:
            out.append(d)
    return out


def _pb_restore(snap: list) -> None:
    pb = _pb()
    pb.clearContents()
    if not snap:
        return
    items = []
    for d in snap:
        it = NSPasteboardItem.alloc().init()
        for t, data in d.items():
            it.setData_forType_(data, t)
        items.append(it)
    pb.writeObjects_(items)


# ---------------------------------------------------------------- 无障碍（AX）
_PT = getattr(AS, "kAXValueCGPointType", 1)
_SZ = getattr(AS, "kAXValueCGSizeType", 2)
INTERACTIVE_ROLES = ("AXButton,AXTextField,AXTextArea,AXCheckBox,AXRadioButton,AXPopUpButton,AXComboBox,"
                     "AXMenuButton,AXMenuItem,AXLink,AXTab,AXSlider,AXIncrementor,AXDisclosureTriangle,"
                     "AXRow,AXCell")
try:                                   # 全局辅助功能消息超时，避免卡死的应用让查询无限等待
    AS.AXUIElementSetMessagingTimeout(_SYSWIDE, AX_TIMEOUT)
except Exception:
    pass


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


def _geom(el):
    """元素当前的 (left, top, width, height)，读不到返回 None"""
    p = _ax_val(_ax(el, "AXPosition"), _PT)
    s = _ax_val(_ax(el, "AXSize"), _SZ)
    if p is None or s is None:
        return None
    return float(p.x), float(p.y), float(s.width), float(s.height)


# 这些角色自身常常没有标题，文字放在子元素里（如 Finder 侧边栏：行 → 单元格 → 静态文字）
_TEXT_FROM_CHILDREN_ROLES = {"AXRow", "AXCell", "AXButton", "AXLink", "AXMenuButton", "AXMenuItem",
                             "AXRadioButton", "AXCheckBox", "AXPopUpButton", "AXTab", "AXOutlineRow"}
_CHILD_TEXT_DEPTH = 3
_CHILD_TEXT_NODES = 12


def _child_text(el, ctx=None) -> str:
    """元素自身没有文字时，按广度优先在子元素里找第一段文字（静态文字的值，或子元素的标题/描述）。
    最多向下 3 层、查看 12 个节点，计入总节点数，避免拖慢整次遍历。"""
    queue = [(c, 1) for c in (_ax(el, "AXChildren") or [])]
    seen = 0
    while queue and seen < _CHILD_TEXT_NODES:
        node, d = queue.pop(0)
        seen += 1
        if ctx is not None:
            ctx["nodes"] += 1
        role = str(_ax(node, "AXRole") or "")
        for attr in (("AXValue", "AXTitle") if role == "AXStaticText" else ("AXTitle", "AXDescription")):
            v = _ax(node, attr)
            if v is not None and isinstance(v, str) and v.strip():
                return v.strip()[:120]
        if d < _CHILD_TEXT_DEPTH:
            queue.extend((c, d + 1) for c in (_ax(node, "AXChildren") or []))
    return ""


def _walk(el, depth, ctx, out):
    if len(out) >= ctx["limit"] or depth > ctx["max_depth"]:
        return
    if time.monotonic() > ctx["deadline"] or ctx["nodes"] >= AX_MAX_NODES:
        ctx["truncated"] = True
        return
    ctx["nodes"] += 1
    role = _ax(el, "AXRole")
    title = _ax(el, "AXTitle")
    desc = _ax(el, "AXDescription")
    val = _ax(el, "AXValue")
    label = " / ".join(str(s) for s in (title, desc) if s)
    vstr = "" if val is None else str(val)[:120]
    if not label and not vstr and str(role) in _TEXT_FROM_CHILDREN_ROLES:
        label = _child_text(el, ctx)
    roles, text_f = ctx["roles"], ctx["text"]
    ok_role = (not roles) or (role and any(r in str(role).lower() for r in roles))
    ok_text = (not text_f) or (text_f in label.lower()) or (text_f in vstr.lower())
    if ok_role and ok_text and role:
        g = _geom(el)
        if g is not None and g[2] > 0 and g[3] > 0:
            en = _ax(el, "AXEnabled")
            out.append({
                "role": str(role), "label": label, "value": vstr,
                "enabled": bool(en) if en is not None else None,
                "x": round(g[0] + g[2] / 2, 1), "y": round(g[1] + g[3] / 2, 1),
                "w": round(g[2], 1), "h": round(g[3], 1), "pid": ctx["pid"], "_el": el,
            })
    for c in (_ax(el, "AXChildren") or []):
        if len(out) >= ctx["limit"] or ctx["truncated"]:
            break
        _walk(c, depth + 1, ctx, out)


def _query_elements(app, role, text, max_depth, limit, include_menu_bar, store=True):
    """返回 (应用名, 元素列表, 是否因超时/节点上限被截断)"""
    ra = _find_app(app)
    if ra is None:
        raise RuntimeError(f"找不到正在运行的应用: {app}")
    pid = ra.processIdentifier()
    root = AS.AXUIElementCreateApplication(pid)
    try:
        AS.AXUIElementSetMessagingTimeout(root, AX_TIMEOUT)
    except Exception:
        pass
    roots = list(_ax(root, "AXWindows") or [])
    if include_menu_bar:
        mb = _ax(root, "AXMenuBar")
        if mb is not None:
            roots.append(mb)
    if not roots:
        roots = [root]
    ctx = {"limit": max(1, int(limit)), "max_depth": int(max_depth), "deadline": time.monotonic() + AX_BUDGET,
           "nodes": 0, "truncated": False, "pid": pid,
           "roles": [r.strip().lower() for r in (role or "").split(",") if r.strip()],
           "text": (text or "").lower()}
    out: list = []
    for r in roots:
        _walk(r, 0, ctx, out)
    if store:
        _state["elements"] = out
        _state["elements_app"] = _app_name(ra)
    return _app_name(ra), out, ctx["truncated"]


def _rows(els) -> list:
    return [{"index": i, **{k: v for k, v in e.items() if k not in ("_el", "pid")}} for i, e in enumerate(els)]


# ---------------------------------------------------------------- 截图标号
_PALETTE = ["#E8453C", "#1E88E5", "#43A047", "#FB8C00", "#8E24AA", "#00897B", "#D81B60", "#3949AB"]


def _font(size: int):
    for p in ("/System/Library/Fonts/Helvetica.ttc", "/System/Library/Fonts/SFNS.ttf"):
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            pass
    return ImageFont.load_default(size=size)


def _draw_marks(im, els, origin, factor) -> list:
    """把元素框和编号画到截图上，返回图上可见元素的图例"""
    d = ImageDraw.Draw(im)
    font = _font(13)
    legend = []
    for i, e in enumerate(els):
        l = (e["x"] - e["w"] / 2 - origin[0]) / factor
        t = (e["y"] - e["h"] / 2 - origin[1]) / factor
        r, b = l + e["w"] / factor, t + e["h"] / factor
        if r < 0 or b < 0 or l >= im.width or t >= im.height:
            continue
        color = _PALETTE[i % len(_PALETTE)]
        d.rectangle([l, t, r, b], outline=color, width=2)
        tag = str(i)
        x0, y0, x1, y1 = d.textbbox((0, 0), tag, font=font)
        tw, th = x1 - x0, y1 - y0
        bx = min(max(0, l), im.width - tw - 6)
        by = t - th - 4 if t - th - 4 >= 0 else max(0, t)
        d.rectangle([bx, by, bx + tw + 6, by + th + 4], fill=color)
        d.text((bx + 3, by + 2 - y0), tag, fill="white", font=font)
        legend.append({"index": i, "role": e["role"].replace("AX", ""),
                       "label": (e["label"] or e["value"])[:40]})
    return legend


def _cg_to_pil(img):
    """CGImage → PIL RGB 图片；不认识的像素格式返回 None（调用方回退 screencapture）"""
    if img is None:
        return None
    w, h = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    if not w or not h or Quartz.CGImageGetBitsPerPixel(img) != 32:
        return None
    info = Quartz.CGImageGetBitmapInfo(img)
    order = info & Quartz.kCGBitmapByteOrderMask
    alpha = info & Quartz.kCGBitmapAlphaInfoMask
    first = (Quartz.kCGImageAlphaPremultipliedFirst, Quartz.kCGImageAlphaNoneSkipFirst, Quartz.kCGImageAlphaFirst)
    last = (Quartz.kCGImageAlphaPremultipliedLast, Quartz.kCGImageAlphaNoneSkipLast, Quartz.kCGImageAlphaLast)
    big = (Quartz.kCGBitmapByteOrderDefault, Quartz.kCGBitmapByteOrder32Big)
    if order == Quartz.kCGBitmapByteOrder32Little and alpha in first:
        mode = "BGRA"
    elif order == Quartz.kCGBitmapByteOrder32Little and alpha in last:
        mode = "ABGR"
    elif order in big and alpha in last:
        mode = "RGBA"
    elif order in big and alpha in first:
        mode = "ARGB"
    else:
        return None
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(img))
    bpr = Quartz.CGImageGetBytesPerRow(img)
    return PILImage.frombuffer("RGBA", (w, h), bytes(data), "raw", mode, bpr, 1).convert("RGB")


def _capture_inproc(rect=None, window_id=None):
    """在本进程内截图（比启动 screencapture 快一倍多）。没有屏幕录制权限、接口不可用或出错时返回 None。"""
    if not INPROC_CAPTURE or not hasattr(Quartz, "CGWindowListCreateImage"):
        return None
    try:
        if not Quartz.CGPreflightScreenCaptureAccess():
            return None
        with objc.autorelease_pool():
            if window_id is not None:
                img = Quartz.CGWindowListCreateImage(
                    Quartz.CGRectNull, Quartz.kCGWindowListOptionIncludingWindow, int(window_id),
                    Quartz.kCGWindowImageBoundsIgnoreFraming)
            else:
                img = Quartz.CGWindowListCreateImage(
                    rect, Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID,
                    Quartz.kCGWindowImageDefault)
            return _cg_to_pil(img)
    except Exception:
        return None


def _prune_shots(folder: Path, keep: int) -> None:
    shots = sorted(folder.glob("shot_*.jpg"))
    for old in shots[:len(shots) - keep] if keep > 0 else shots:
        old.unlink(missing_ok=True)


# ---------------------------------------------------------------- MCP 工具注册
_RUN_SYNC_KW = "abandon_on_cancel" if "abandon_on_cancel" in inspect.signature(
    anyio.to_thread.run_sync).parameters else "cancellable"


async def _to_thread(fn):
    return await anyio.to_thread.run_sync(fn, **{_RUN_SYNC_KW: True})


OBSERVE_CHOICES = ("", "none", "elements", "marks", "screenshot")
_OBSERVE_DOC = ('\n    observe：操作完成后直接返回界面状态，省掉一次单独的调用。"elements" 返回前台应用的可交互元素列表'
                '（最省 token，之后可直接 click_element(index)），"marks" 返回带编号框的全屏截图，"screenshot" 返回全屏截图；默认不返回。')


def _check_observe(kind: str) -> str:
    k = (kind or "").strip().lower()
    if k not in OBSERVE_CHOICES:
        raise ValueError('observe 只能是 "elements"、"marks"、"screenshot" 或留空')
    return "" if k == "none" else k


def _observe(kind: str) -> list:
    """动作执行后的界面状态（等界面刷新 OBSERVE_DELAY 后再看）"""
    kind = _check_observe(kind)
    if not kind:
        return []
    if OBSERVE_DELAY:
        time.sleep(OBSERVE_DELAY)
    if kind == "elements":
        return ["界面状态: " + get_ui_elements(role=INTERACTIVE_ROLES, limit=40)]
    return screenshot(mark=(kind == "marks"), mark_limit=40)


def _tool(title: str, readonly: bool = False, destructive: bool = False, observable: bool = False):
    """注册为异步 MCP 工具：实际工作放到线程里，不阻塞其他请求，也能被客户端取消；
    非只读工具（鼠标/键盘等）共用一把锁，按顺序执行。observable=True 时多一个 observe 参数，
    动作完成后顺带返回界面状态。返回原同步函数，便于测试和 run_actions 直接调用。"""
    ann = ToolAnnotations(title=title, readOnlyHint=readonly,
                          destructiveHint=None if readonly else destructive, openWorldHint=False)

    def deco(fn):
        def runner(kw, observe=""):
            obs = _check_observe(observe)          # 先校验，避免动作做完了才报参数错
            if readonly:
                return fn(**kw)
            with _input_lock:
                res = fn(**kw)
                if not obs:
                    return res
                return [res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)] + _observe(obs)

        @functools.wraps(fn)
        async def wrapper(**kw):
            obs = kw.pop("observe", "") if observable else ""
            _pump()
            return await _to_thread(functools.partial(runner, kw, obs))

        if observable:
            sig = inspect.signature(fn)
            params = list(sig.parameters.values()) + [
                inspect.Parameter("observe", inspect.Parameter.KEYWORD_ONLY, default="", annotation=str)]
            wrapper.__signature__ = sig.replace(parameters=params, return_annotation=inspect.Signature.empty)
            wrapper.__doc__ = (fn.__doc__ or "") + _OBSERVE_DOC
        mcp.tool(annotations=ann)(wrapper)
        return fn
    return deco


# ---------------------------------------------------------------- MCP 工具
@_tool("检查权限", readonly=True)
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
    displays = [{"display": i + 1, "main": i == 0, "bounds_points": [b.origin.x, b.origin.y, b.size.width, b.size.height]}
                for i, (_, b) in enumerate(_displays())]
    res = {
        "version": VERSION,
        "accessibility(辅助功能)": ax,
        "screen_recording(屏幕录制)": sr,
        "automation_system_events(自动化)": auto,
        "python": sys.executable,
        "displays": displays,
        "frontmost_app": _frontmost_name(),
        "allowed_apps": sorted(ALLOWED) or "未限制",
        "clipboard_read": (not ALLOWED) or CLIPBOARD_READ,
        "failsafe(紧急停止)": FAILSAFE,
        "speed": {"inproc_applescript": INPROC_OSA, "inproc_capture": INPROC_CAPTURE, "jpeg_quality": JPEG_QUALITY,
                  "applescript_calls": dict(_osa_stats)},
        "keep_screenshots": KEEP_SHOTS,
        "work_dir": str(HOME),
    }
    return json.dumps(res, ensure_ascii=False, indent=1)


@_tool("截图", readonly=True)
def screenshot(app: str = "", window_title: str = "", region: list[float] | None = None, display: int = 0,
               mark: bool = False, mark_role: str = "", mark_limit: int = 60,
               return_image: bool = True, max_width: int = 0) -> list:
    """截图（默认主屏）。可按 app/window_title 截单个窗口，region=[x,y,w,h]（点）截区域，display=n 截第 n 块屏幕。
    mark=true 时把可交互元素（按钮、输入框、菜单项……）的框和编号画在图上，并返回编号图例；
    之后直接 click_element(index) 点击对应编号，比按坐标点击更准。mark_role 可指定角色（逗号分隔）。
    之后 click 等工具的默认坐标即为这张图上的像素坐标。"""
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    origin, width_pts, target = (0.0, 0.0), None, "main_display"
    mark_app = app
    win_id, rect, sc_args = None, None, []
    if app or window_title:
        w, ra = _pick_window(app, window_title)
        bd = w["kCGWindowBounds"]
        origin, width_pts = (float(bd["X"]), float(bd["Y"])), float(bd["Width"])
        target = f'{w.get("kCGWindowOwnerName")} - {w.get("kCGWindowName")}'
        mark_app = _app_name(ra) or mark_app or str(w.get("kCGWindowOwnerName", ""))
        win_id = int(w["kCGWindowNumber"])
        sc_args = ["-o", "-l", str(win_id)]
    elif region:
        x, y, rw, rh = [float(v) for v in region]
        origin, width_pts, target = (x, y), rw, f"region {region}"
        rect = Quartz.CGRectMake(x, y, rw, rh)
        sc_args = ["-R", f"{x},{y},{rw},{rh}"]
    elif display and display > 0:
        ds = _displays()
        if display > len(ds):
            raise ValueError(f"只有 {len(ds)} 块屏幕，display 取 1-{len(ds)}")
        b = ds[display - 1][1]
        origin, width_pts, target = (float(b.origin.x), float(b.origin.y)), float(b.size.width), f"display {display}"
        rect = b
        sc_args = ["-D", str(display)]
    else:
        b = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        width_pts = float(b.size.width)
        rect = b
        sc_args = ["-m"]
    t_cap = time.perf_counter()
    im = _capture_inproc(rect=rect, window_id=win_id)
    capture = "inproc"
    if im is None:
        capture = "screencapture"
        fd, raw_s = tempfile.mkstemp(prefix="cu_raw_", suffix=".png")
        os.close(fd)
        raw = Path(raw_s)
        try:
            _run(["/usr/sbin/screencapture", "-x", *sc_args, str(raw)])
            if not raw.exists() or raw.stat().st_size == 0:
                raise RuntimeError("截图失败：请检查「屏幕录制」权限（check_permissions）")
            im = PILImage.open(raw).convert("RGB")
        finally:
            raw.unlink(missing_ok=True)
    capture_ms = round((time.perf_counter() - t_cap) * 1000)
    tw = max(1, min(max_width or MAX_W, int(width_pts)))
    th = round(im.height * tw / im.width)
    if (tw, th) != im.size:
        im = im.resize((tw, th), PILImage.BILINEAR)
    _state["factor"] = width_pts / tw
    _state["origin"] = origin
    meta = {"target": target, "image_size": [tw, th], "points_per_pixel": round(_state["factor"], 4),
            "origin_points": origin, "capture": capture, "capture_ms": capture_ms}
    if mark:
        name, els, truncated = _query_elements(mark_app, mark_role or INTERACTIVE_ROLES, "", 14,
                                               max(1, min(int(mark_limit), 200)), False)
        meta["marks_app"] = name
        meta["marks"] = _draw_marks(im, els, origin, _state["factor"])
        if truncated:
            meta["marks_truncated"] = True
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=JPEG_QUALITY)
    data = buf.getvalue()
    if KEEP_SHOTS > 0:
        (SHOT_DIR / "latest.jpg").write_bytes(data)
        (SHOT_DIR / f"shot_{ts}.jpg").write_bytes(data)
        _prune_shots(SHOT_DIR, KEEP_SHOTS)
        meta["file"] = str(SHOT_DIR / "latest.jpg")
    meta["frontmost_app"] = _frontmost_name()
    _log("screenshot", **{k: v for k, v in meta.items() if k != "marks"}, marks=len(meta.get("marks", [])))
    meta_s = json.dumps(meta, ensure_ascii=False)
    return [meta_s, Image(data=data, format="jpeg")] if return_image else [meta_s]


@_tool("读取界面元素", readonly=True)
def get_ui_elements(app: str = "", role: str = "", text: str = "", max_depth: int = 12,
                    limit: int = 80, include_menu_bar: bool = False) -> str:
    """通过无障碍接口列出应用窗口中的 UI 元素（按钮、输入框、列表项……）。
    role 例: AXButton / AXTextField / AXTextArea / AXStaticText / AXRow / AXMenuItem，多个用逗号分隔；
    text 按标题/描述/值模糊匹配。返回的 x,y 为元素中心（points 坐标），可直接 click_element(index)。
    比截图识别更准更省 token，优先使用。"""
    name, els, truncated = _query_elements(app, role, text, max_depth, limit, include_menu_bar)
    res = {"app": name, "count": len(els), "elements": _rows(els)}
    if truncated:
        res["truncated"] = f"界面元素太多或应用响应慢，只读取了 {AX_BUDGET:g} 秒内的部分结果，可用 role/text 缩小范围"
    return json.dumps(res, ensure_ascii=False)


@_tool("点击界面元素", destructive=True, observable=True)
def click_element(index: int = -1, app: str = "", role: str = "", text: str = "", action: str = "press") -> str:
    """点击 UI 元素：传 index（来自最近一次 get_ui_elements / screenshot(mark=true) / wait_for），或传 role/text 自动查找第一个匹配项。
    点击前会重新读取元素：已消失则拒绝并要求重新获取，位置变化则按新位置点击。
    action="press" 优先用无障碍 AXPress（不移动鼠标，最稳），失败时回退为鼠标点击中心；action="click" 直接鼠标点击。"""
    _failsafe()
    if index >= 0:
        els = _state["elements"]
        if index >= len(els):
            raise IndexError("index 超出范围，请重新调用 get_ui_elements")
        e = els[index]
    else:
        _, els, _ = _query_elements(app, role, text, 14, 30, False)
        if not els:
            raise RuntimeError(f"没找到匹配元素 role={role} text={text}")
        e = els[0]
    _guard_app(_app_by_pid(e["pid"]) if e.get("pid") else None, "click_element", _state.get("elements_app", ""))
    role_now, g = _ax(e["_el"], "AXRole"), _geom(e["_el"])
    if role_now is None or g is None or g[2] <= 0 or g[3] <= 0:
        raise RuntimeError("元素已失效（界面可能已变化），请重新调用 get_ui_elements 或 screenshot(mark=true)")
    if str(role_now) != e["role"]:
        raise RuntimeError(f"元素已变化（原来是 {e['role']}，现在是 {role_now}），请重新获取元素")
    cx, cy = g[0] + g[2] / 2, g[1] + g[3] / 2
    moved = abs(cx - e["x"]) > 2 or abs(cy - e["y"]) > 2
    how = "mouse"
    if action == "press":
        try:
            if AS.AXUIElementPerformAction(e["_el"], "AXPress") == 0:
                how = "AXPress"
        except Exception:
            pass
    if how == "mouse":
        _guard_point(cx, cy, "click_element")
        _click_pts(cx, cy)
    _log("click_element", label=e["label"], role=e["role"], x=cx, y=cy, how=how, moved=moved)
    note = f"，元素位置已变化，按新位置 ({cx:.0f},{cy:.0f}) 点击" if moved and how == "mouse" else ""
    return f"已点击 {e['role']}「{e['label'] or e['value']}」({how}){note}"


@_tool("鼠标点击", destructive=True, observable=True)
def click(x: float, y: float, button: str = "left", count: int = 1, modifiers: str = "",
          space: str = "screenshot") -> str:
    """鼠标点击。button: left/right/middle；count=2 为双击；modifiers 例 "cmd" / "shift+cmd"。
    space="screenshot"（默认，用最近截图的像素坐标）或 "points"。"""
    _failsafe()
    px, py = _to_points(x, y, space)
    _guard_point(px, py, "click")
    _click_pts(px, py, button, count, modifiers)
    _log("click", x=px, y=py, button=button, count=count, modifiers=modifiers)
    return f"已{'双' if count == 2 else ''}点击 ({px:.0f},{py:.0f}) points"


@_tool("移动鼠标", observable=True)
def move_mouse(x: float, y: float, space: str = "screenshot") -> str:
    """移动鼠标（用于悬停显示菜单/提示）。"""
    _failsafe()
    px, py = _to_points(x, y, space)
    _move(px, py)
    return f"鼠标已移至 ({px:.0f},{py:.0f})"


@_tool("拖拽", destructive=True, observable=True)
def drag(x1: float, y1: float, x2: float, y2: float, space: str = "screenshot", duration_ms: int = 400) -> str:
    """从 (x1,y1) 拖拽到 (x2,y2)。"""
    _failsafe()
    a, b = _to_points(x1, y1, space), _to_points(x2, y2, space)
    _guard_point(*a, "drag")
    _guard_point(*b, "drag")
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


@_tool("滚动", observable=True)
def scroll(direction: str = "down", amount: int = 5, x: float | None = None, y: float | None = None,
           space: str = "screenshot") -> str:
    """滚动。direction: up/down/left/right；amount 为行数；可指定 x,y 先把鼠标移到要滚动的区域。"""
    _failsafe()
    if x is not None and y is not None:
        px, py = _to_points(x, y, space)
        _guard_point(px, py, "scroll")
        _move(px, py)
        time.sleep(0.05)
    else:
        _guard_point(*_mouse_pos(), "scroll")
    dy = {"up": amount, "down": -amount}.get(direction, 0)
    dx = {"left": amount, "right": -amount}.get(direction, 0)
    _post(Quartz.CGEventCreateScrollWheelEvent(None, Quartz.kCGScrollEventUnitLine, 2, int(dy), int(dx)))
    return f"已滚动 {direction} {amount}"


@_tool("输入文字", destructive=True, observable=True)
def type_text(text: str, method: str = "paste", press_enter: bool = False) -> str:
    """在当前光标处输入文字。method="paste"（默认，经剪贴板粘贴，支持中文/emoji；完成后完整恢复原剪贴板，
    包括图片和富文本）或 "keystroke"（逐字键入，仅 ASCII，用于禁止粘贴的输入框）。密码框会拦截合成输入，需用户手动输入。"""
    _failsafe()
    _guard_focus("type_text")
    note = ""
    enter = "key code 36\n" if press_enter else ""
    waited_ms, confirmed = 0, None
    if method == "keystroke":
        _osa(f'tell application "System Events"\nkeystroke {_q(text)}\n{enter}end tell')
    else:
        snap = _pb_snapshot()
        before = _focused_value()
        _pb_set(text, transient=True)
        mine = _pb().changeCount()
        # 粘贴和回车放在同一段脚本里，少一次调用
        _osa(_paste_script(press_enter))
        t0 = time.monotonic()
        confirmed = False
        if before is not None:
            # 输入框的内容变了，说明目标应用已经读走剪贴板，可以马上恢复；最多等 PASTE_DELAY
            deadline = t0 + PASTE_DELAY
            while time.monotonic() < deadline:
                v = _focused_value()
                if v is not None and v != before:
                    confirmed = True
                    break
                time.sleep(_PASTE_POLL)
            if confirmed:
                time.sleep(_PASTE_MARGIN)
        else:
            time.sleep(PASTE_DELAY)            # 读不到输入框内容的应用（部分 Electron/Office 画布），按固定时间等
        waited_ms = round((time.monotonic() - t0) * 1000)
        if _pb().changeCount() == mine:
            _pb_restore(snap)
        else:
            note = "（输入期间剪贴板被其他程序修改，为避免覆盖，没有恢复原剪贴板）"
    _log("type_text", chars=len(text), method=method, enter=press_enter, clipboard_restored=not note,
         waited_ms=waited_ms, paste_confirmed=confirmed)
    return f"已输入 {len(text)} 个字符{note}"


@_tool("按键", destructive=True, observable=True)
def press_key(keys: str) -> str:
    """按键或组合键，如 "return"、"esc"、"tab"、"cmd+s"、"cmd+shift+4"、"down"。"""
    _failsafe()
    _guard_focus("press_key")
    _press(keys)
    _log("press_key", keys=keys)
    return f"已按下 {keys}"


def _wait_windows(ra, timeout: float) -> bool:
    t0 = time.monotonic()
    while True:
        if _visible_windows(ra):
            return True
        if time.monotonic() - t0 >= timeout:
            return False
        time.sleep(0.05)


def _dock_item(ra):
    """程序坞里这个应用的图标（无障碍元素）"""
    dock = next((a for a in NSWorkspace.sharedWorkspace().runningApplications()
                 if str(a.bundleIdentifier() or "") == "com.apple.dock"), None)
    if dock is None:
        return None
    root = AS.AXUIElementCreateApplication(dock.processIdentifier())
    for lst in (_ax(root, "AXChildren") or []):
        for it in (_ax(lst, "AXChildren") or []):
            t = _ax(it, "AXTitle")
            if t and _app_matches(ra, str(t)):
                return it
    return None


def _reopen_windows(ra) -> str:
    """应用在运行但没有可见窗口时，依次尝试：取消隐藏 → 恢复最小化窗口 → 点程序坞图标（等同用户点击，
    会让应用重新打开关闭的主窗口）→ 激活全部窗口。返回奏效的方式，都不行返回空字符串。"""
    try:
        if ra.isHidden():
            ra.unhide()
            if _wait_windows(ra, 1.0):
                return "取消隐藏"
    except Exception:
        pass
    try:
        app_el = AS.AXUIElementCreateApplication(ra.processIdentifier())
        mins = [w for w in (_ax(app_el, "AXWindows") or []) if _ax(w, "AXMinimized")]
        for w in mins:
            AS.AXUIElementSetAttributeValue(w, "AXMinimized", False)
        if mins and _wait_windows(ra, 1.5):
            return "恢复最小化的窗口"
    except Exception:
        pass
    try:
        it = _dock_item(ra)
        if it is not None and AS.AXUIElementPerformAction(it, "AXPress") == 0 and _wait_windows(ra, 2.5):
            return "点击程序坞图标"
    except Exception:
        pass
    try:
        ra.activateWithOptions_((1 << 0) | (1 << 1))     # 激活全部窗口 + 忽略其他应用
        if _wait_windows(ra, 1.0):
            return "激活全部窗口"
    except Exception:
        pass
    return ""


@_tool("打开应用", observable=True)
def open_app(name: str) -> str:
    """启动应用并切到前台（已运行则直接激活）。中文/英文应用名均可，如 "备忘录"、"Notes"、"Microsoft Excel"。
    应用在运行但窗口已关闭（如飞书点了关闭只是收到后台）、最小化或隐藏时，会把窗口叫回来。"""
    _failsafe()
    if ALLOWED and _norm_name(name) not in ALLOWED:
        ra = _find_app(name)
        if not (ra is not None and _is_allowed(ra)):
            _deny("open_app", name)
    before = _frontmost_app()
    before_pid = before.processIdentifier() if before is not None else None
    try:
        _run(["/usr/bin/open", "-a", name])
    except RuntimeError:
        ra = _find_app(name)
        if ra is None:
            raise
        ra.activateWithOptions_(1 << 1)
    # 不再固定等 1 秒：应用切到前台（名称匹配，或前台换成了别的应用）就返回，最多等 OPEN_APP_TIMEOUT
    t0 = time.monotonic()
    ok, fr, ra = False, None, None
    while time.monotonic() - t0 < OPEN_APP_TIMEOUT:
        fr = _frontmost_app()
        pid = fr.processIdentifier() if fr is not None else None
        if _app_matches(fr, name) or (pid is not None and pid != before_pid and time.monotonic() - t0 > 0.1):
            ok = True
            break
        if time.monotonic() - t0 > 0.8:
            # 应用已在运行却一直不出来，多半是窗口关掉了：open -a 不会重新打开它，不用干等到超时
            ra = _find_app(name)
            if ra is not None and not _visible_windows(ra):
                break
        time.sleep(0.05)
    if ra is None:
        ra = fr if _app_matches(fr, name) else _find_app(name)
    reopened = ""
    if ra is not None and not _visible_windows(ra):
        reopened = _reopen_windows(ra)
        if reopened:
            fr = _frontmost_app()
            ok = True
    has_win = ra is not None and bool(_visible_windows(ra))
    if ok:
        time.sleep(0.15)                       # 等窗口激活、拿到键盘焦点
    waited = round((time.monotonic() - t0) * 1000)
    _log("open_app", name=name, waited_ms=waited, ok=ok, reopened=reopened, windows=has_win)
    front = _app_name(fr) or _frontmost_name()
    if not ok:
        return f"已请求打开 {name}，但 {OPEN_APP_TIMEOUT:g} 秒内没有切到前台（当前前台: {front}），请截图确认"
    if ra is not None and not has_win:
        return (f"已激活 {name}，但它没有可见窗口（可能是只在菜单栏的应用，或窗口在其他桌面），"
                f"当前前台: {front}（{waited}ms）")
    note = f"，窗口原本是关着的，已通过{reopened}叫回来" if reopened else ""
    return f"已打开/激活 {name}，当前前台: {front}（{waited}ms{note}）"


@_tool("列出窗口", readonly=True)
def list_windows(app: str = "") -> str:
    """列出屏幕上可见窗口（应用、标题、位置大小 points）。"""
    rows = []
    ra = _find_app(app) if app else None
    for w in (_app_windows(ra, app) if app else _windows()):
        if w.get("kCGWindowLayer", 0) != 0:
            continue
        owner = str(w.get("kCGWindowOwnerName", "") or "")
        b = w["kCGWindowBounds"]
        rows.append({"app": owner, "title": str(w.get("kCGWindowName", "") or ""),
                     "id": int(w["kCGWindowNumber"]),
                     "bounds": [b["X"], b["Y"], b["Width"], b["Height"]]})
    res = {"frontmost": _frontmost_name(), "windows": rows}
    if app and not rows:
        res["note"] = (f"「{_app_name(ra)}」在运行，但屏幕上没有它的窗口，可用 open_app 叫出来" if ra is not None
                       else f"没有找到正在运行的应用「{app}」")
    return json.dumps(res, ensure_ascii=False)


@_tool("点击菜单", destructive=True, observable=True)
def click_menu(app: str, path: str) -> str:
    """点击菜单栏菜单项，path 用 " > " 分隔，如 "文件 > 导出为 > PDF…" 或 "File > Save As..."。"""
    _failsafe()
    items = [p.strip() for p in path.split(">") if p.strip()]
    if len(items) < 2:
        raise ValueError("path 至少两级，如 'File > Save'")
    ra = _find_app(app)
    _guard_app(ra, "click_menu", app)
    ref = f"menu bar item {_q(items[0])} of menu bar 1"
    ref = f"menu {_q(items[0])} of {ref}"
    for mid in items[1:-1]:
        ref = f"menu {_q(mid)} of menu item {_q(mid)} of {ref}"
    ref = f"menu item {_q(items[-1])} of {ref}"
    proc = _app_name(ra) or app
    _osa(f'tell application "System Events" to tell process {_q(proc)}\n'
         f'set frontmost to true\nclick {ref}\nend tell')
    _log("click_menu", app=proc, path=path)
    return f"已点击菜单 {proc}: {path}"


@_tool("剪贴板")
def clipboard(action: str = "read", text: str = "") -> str:
    """读取或写入剪贴板。action="read" | "write"。设置了应用白名单时，默认禁止读取（CU_CLIPBOARD_READ=1 放开）。"""
    if action == "write":
        _pb_set(text)
        _log("clipboard_write", chars=len(text))
        return "已写入剪贴板"
    if ALLOWED and not CLIPBOARD_READ:
        raise PermissionError("已设置 CU_ALLOWED_APPS，默认禁止读取剪贴板（可能含密码等敏感内容）；"
                              "需要时请用户设置 CU_CLIPBOARD_READ=1")
    v = _pb_get()
    _log("clipboard_read", chars=0 if v is None else len(v))
    return "" if v is None else str(v)


@mcp.tool(annotations=ToolAnnotations(title="等待", readOnlyHint=True, openWorldHint=False))
async def wait(ms: int = 800) -> str:
    """等待固定时间（0-10000 毫秒）。等界面出现某个元素时，优先用 wait_for。"""
    ms = max(0, min(int(ms), 10000))
    await anyio.sleep(ms / 1000)
    return f"已等待 {ms}ms"


def _wait_for_sync(text: str = "", role: str = "", app: str = "", gone: bool = False,
                   timeout_ms: int = 10000, interval_ms: int = 400, _stop=None) -> str:
    if not text and not role:
        raise ValueError("text 和 role 至少传一个")
    t0 = time.monotonic()
    deadline = t0 + max(0, min(int(timeout_ms), 60000)) / 1000
    while True:
        name, els, _ = _query_elements(app, role, text, 14, 20, False, store=not gone)
        if bool(els) != gone:
            res = {"app": name, "found": not gone, "elapsed_ms": round((time.monotonic() - t0) * 1000)}
            if not gone:
                res["elements"] = _rows(els)
            return json.dumps(res, ensure_ascii=False)
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{timeout_ms}ms 内元素仍{'存在' if gone else '没有出现'}（{app or '前台应用'} role={role} text={text}）")
        pause = max(0.1, interval_ms / 1000)
        if _stop is not None:
            if _stop.wait(pause):
                raise RuntimeError("已取消")
        else:
            time.sleep(pause)


def _wait_sync(ms: int = 800, _stop=None) -> str:
    ms = max(0, min(int(ms), 10000))
    if _stop is not None:
        if _stop.wait(ms / 1000):
            raise RuntimeError("已取消")
    else:
        time.sleep(ms / 1000)
    return f"已等待 {ms}ms"


@mcp.tool(annotations=ToolAnnotations(title="等待界面元素", readOnlyHint=True, openWorldHint=False))
async def wait_for(text: str = "", role: str = "", app: str = "", gone: bool = False,
                   timeout_ms: int = 10000, interval_ms: int = 400) -> str:
    """等到界面上出现（gone=false）或消失（gone=true）匹配 text/role 的元素再返回，最长 timeout_ms（≤60000）。
    比固定时长的 wait 更快更稳。出现时返回匹配的元素，可直接 click_element(index)。"""
    stop = threading.Event()
    _pump()
    try:
        return await _to_thread(functools.partial(_wait_for_sync, text, role, app, gone, timeout_ms,
                                                  interval_ms, stop))
    except anyio.get_cancelled_exc_class():
        stop.set()
        raise


_BATCH_FUNCS = {
    "click": click, "click_element": click_element, "move_mouse": move_mouse, "drag": drag, "scroll": scroll,
    "type_text": type_text, "press_key": press_key, "open_app": open_app, "click_menu": click_menu,
    "get_ui_elements": get_ui_elements, "wait": _wait_sync, "wait_for": _wait_for_sync, "screenshot": screenshot,
}


def _short(r, limit: int = 1500) -> str:
    t = r if isinstance(r, str) else json.dumps(r, ensure_ascii=False, default=str)
    return t if len(t) <= limit else t[:limit] + f"…（共 {len(t)} 字符，已截断）"


def _run_actions(actions, observe: str, stop) -> list:
    obs = _check_observe(observe)
    if not isinstance(actions, list) or not actions:
        raise ValueError('actions 不能为空，例如 [{"action": "click", "x": 100, "y": 200}]')
    if len(actions) > BATCH_MAX:
        raise ValueError(f"一次最多 {BATCH_MAX} 步，当前 {len(actions)} 步，请拆成几批")
    plan = []
    for i, a in enumerate(actions, 1):            # 先检查全部步骤，有错一步都不执行
        if not isinstance(a, dict):
            raise ValueError(f'第 {i} 步必须是对象，例如 {{"action": "press_key", "keys": "return"}}')
        a = dict(a)
        name = a.pop("action", None) or a.pop("tool", None)
        args = a.pop("args", None)
        if args is None:
            args = a
        elif a:
            raise ValueError(f"第 {i} 步：参数要么都放在 args 里，要么直接写在步骤里，不要混用")
        if name not in _BATCH_FUNCS:
            raise ValueError(f"第 {i} 步：不支持的 action「{name}」，可用: {', '.join(_BATCH_FUNCS)}")
        if not isinstance(args, dict):
            raise ValueError(f"第 {i} 步：args 必须是对象")
        if "observe" in args or "_stop" in args:
            raise ValueError(f"第 {i} 步：步骤里不能用 observe，请用 run_actions 的 observe 参数")
        fn = _BATCH_FUNCS[name]
        try:
            inspect.signature(fn).bind(**args)
        except TypeError as e:
            raise ValueError(f"第 {i} 步（{name}）参数不对: {e}")
        plan.append((name, fn, args))
    n_shots = sum(1 for n, _, _ in plan if n == "screenshot")
    if n_shots > BATCH_MAX_SHOTS:
        raise ValueError(f"一批里最多截 {BATCH_MAX_SHOTS} 张图，当前 {n_shots} 张，请拆成几批")
    results, t0, status, shots = [], time.monotonic(), "ok", []
    for i, (name, fn, args) in enumerate(plan, 1):
        if stop.is_set():
            status = "cancelled"
            break
        ts = time.monotonic()
        try:
            kw = dict(args, _stop=stop) if fn in (_wait_sync, _wait_for_sync) else args
            r = fn(**kw)
            if name == "screenshot":               # 图片放到最后统一返回，结果里只留元信息
                shots.append((i, r[0], list(r[1:])))
                r = r[0]
            results.append({"step": i, "action": name, "ok": True, "ms": round((time.monotonic() - ts) * 1000),
                            "result": _short(r, 6000 if name in ("get_ui_elements", "wait_for", "screenshot") else 1500)})
        except Exception as e:
            results.append({"step": i, "action": name, "ok": False, "ms": round((time.monotonic() - ts) * 1000),
                            "error": f"{type(e).__name__}: {e}"[:600]})
            status = "cancelled" if stop.is_set() else "failed"
            break
    done = sum(1 for r in results if r["ok"])
    summary = {"status": status, "steps": len(plan), "done": done,
               "elapsed_ms": round((time.monotonic() - t0) * 1000), "results": results}
    if done + (status == "failed") < len(plan):
        summary["skipped"] = len(plan) - done - (1 if status == "failed" else 0)
    _log("run_actions", steps=len(plan), done=done, status=status, ms=summary["elapsed_ms"],
         actions=[n for n, _, _ in plan])
    out = [json.dumps(summary, ensure_ascii=False)]
    for i, meta, imgs in shots:
        if imgs:
            out.append(f"第 {i} 步截图")
            out.extend(imgs)
    if obs and status != "cancelled":
        out += _observe(obs)                      # 失败时也看一眼界面，方便判断原因
    return out


@mcp.tool(annotations=ToolAnnotations(title="批量执行", readOnlyHint=False, destructiveHint=True, openWorldHint=False))
async def run_actions(actions: list[dict], observe: str = "") -> list:
    """一次调用按顺序执行多个动作，省掉每步之间的来回调用（每次来回都要等模型几秒）。
    每一步是一个对象：{"action": 工具名, ...该工具的参数}，例如
    [{"action": "click_element", "index": 3}, {"action": "type_text", "text": "季度汇报"},
     {"action": "press_key", "keys": "return"}, {"action": "wait_for", "text": "已保存", "timeout_ms": 5000}]
    可用的 action：click、click_element、move_mouse、drag、scroll、type_text、press_key、open_app、click_menu、
    get_ui_elements、wait、wait_for、screenshot。最多 30 步，其中截图最多 5 张（翻聊天记录、长文档时可以「滚动 → 截图」交替排在一批里）；执行前先检查全部步骤，任何一步出错就停下，后面的步骤不执行，
    结果里会写明第几步失败、原因和每步耗时。白名单、紧急停止对每一步照常生效。
    observe="elements" / "marks" / "screenshot"：全部执行完后直接返回界面状态。"""
    stop = threading.Event()
    _pump()

    def work():
        with _input_lock:
            return _run_actions(actions, observe, stop)
    try:
        return await _to_thread(work)
    except anyio.get_cancelled_exc_class():
        stop.set()
        raise


# ---------------------------------------------------------------- 纯逻辑测试（--test）
def _unit_tests() -> int:
    """不申请权限、不截图、不发出任何鼠标键盘事件、不碰系统剪贴板。"""
    from AppKit import NSPasteboardTypePNG, NSPasteboardTypeRTF

    g = globals()
    results = []

    @contextlib.contextmanager
    def patch(**kw):
        old = {k: g[k] for k in kw}
        g.update(kw)
        try:
            yield
        finally:
            g.update(old)

    class FakeApp:
        def __init__(self, name, bundle="", pid=1):
            self._n, self._b, self._p = name, bundle, pid
        def localizedName(self): return self._n
        def bundleIdentifier(self): return self._b
        def processIdentifier(self): return self._p
        def activateWithOptions_(self, _): pass

    def check(label, cond, detail=""):
        results.append(bool(cond))
        print(f"[{'PASS' if cond else 'FAIL'}] {label}{(': ' + str(detail)) if detail else ''}")

    def raises(fn, exc=Exception, contains=""):
        try:
            fn()
        except exc as e:
            return contains in str(e)
        return False

    events, scripts, runs = [], [], []
    quick, finder, textedit = FakeApp("AWS Quick", "com.amazon.quick"), FakeApp("Finder", "com.apple.finder"), \
        FakeApp("TextEdit", "com.apple.TextEdit", 7)
    base = dict(_post=lambda ev: events.append(ev), _osa=lambda s: scripts.append(s) or "",
                _run=lambda cmd, timeout=20: runs.append(cmd) or "", _mouse_pos=lambda: (500.0, 400.0),
                _log=lambda *a, **k: None, PASTE_DELAY=0.1)

    with patch(**base):
        # 坐标与按键
        with patch(_state={"factor": 2.0, "origin": (100.0, 50.0), "elements": [], "elements_app": ""}):
            check("坐标换算 screenshot→points", _to_points(10, 10, "screenshot") == (120.0, 70.0))
            check("坐标换算 points 原样", _to_points(10, 10, "points") == (10.0, 10.0))
        scripts.clear(); _press("cmd+shift+s")
        check("组合键解析", scripts[-1].endswith('keystroke "s" using {command down, shift down}'), scripts[-1])
        _press("return")
        check("特殊键解析", scripts[-1].endswith("key code 36"))
        check("未知按键报错", raises(lambda: _press("cmd+nokey"), ValueError))
        check("未知修饰键报错", raises(lambda: _press("hyper+a"), ValueError))
        check("AppleScript 转义", _q('a"b\\c') == '"a\\"b\\\\c"')

        # 白名单：完全匹配名称或 bundle id
        with patch(ALLOWED={"textedit", "com.apple.finder"}):
            check("白名单按应用名完全匹配", _is_allowed(textedit))
            check("白名单按 bundle id 匹配", _is_allowed(finder))
            check("白名单不再做子串匹配", not _is_allowed(FakeApp("TextEdit Pro", "x.y")))

        with patch(ALLOWED={"textedit"}, _frontmost_app=lambda: textedit, _find_app=lambda n: finder if n else textedit,
                   _app_at_point=lambda x, y: finder):
            events.clear()
            check("click 坐标落在非白名单应用 → 拒绝", raises(lambda: click(10, 10, space="points"), PermissionError, "Finder"))
            check("被拒绝时没有发出鼠标事件", not events)
            check("drag 终点在非白名单应用 → 拒绝", raises(lambda: drag(1, 1, 2, 2, space="points"), PermissionError))
            check("scroll 在非白名单应用 → 拒绝", raises(lambda: scroll("down", 3), PermissionError))
            scripts.clear()
            check("click_menu 目标应用不在白名单 → 拒绝", raises(lambda: click_menu("Finder", "File > New"), PermissionError))
            check("被拒绝时没有执行 AppleScript", not scripts)
            runs.clear()
            check("open_app 打开非白名单应用 → 拒绝", raises(lambda: open_app("Terminal"), PermissionError))
            check("被拒绝时没有启动应用", not runs)
            check("设置白名单后默认禁止读剪贴板", raises(lambda: clipboard("read"), PermissionError))
        with patch(ALLOWED={"textedit"}, _frontmost_app=lambda: finder):
            check("type_text 焦点不在白名单应用 → 拒绝", raises(lambda: type_text("x"), PermissionError))
            check("press_key 焦点不在白名单应用 → 拒绝", raises(lambda: press_key("return"), PermissionError))
        with patch(ALLOWED={"textedit"}, _app_at_point=lambda x, y: textedit):
            events.clear(); click(10, 10, space="points")
            check("click 坐标落在白名单应用 → 放行", len(events) > 0)
        with patch(ALLOWED=set(), _find_app=lambda n: finder):
            scripts.clear(); click_menu("Finder", "File > New Window")
            check("未设置白名单时正常执行", 'tell process "Finder"' in scripts[-1])

        # 紧急停止
        with patch(_mouse_pos=lambda: (0.0, 0.0), ALLOWED=set()):
            events.clear()
            check("鼠标在左上角 → 紧急停止", raises(lambda: click(5, 5, space="points"), RuntimeError, "紧急停止") and not events)
            with patch(FAILSAFE=False):
                click(5, 5, space="points")
                check("CU_FAILSAFE=0 时不拦截", len(events) > 0)
        ds = _displays()
        b = ds[0][1]
        with patch(_mouse_pos=lambda: (b.origin.x + b.size.width - 1, b.origin.y + b.size.height - 1), ALLOWED=set()):
            check("鼠标在右下角 → 紧急停止", raises(lambda: press_key("a"), RuntimeError, "紧急停止"))

        # 剪贴板完整保存/恢复（私有剪贴板，不碰系统剪贴板）
        pb = NSPasteboard.pasteboardWithUniqueName()
        try:
            png = PILImage.new("RGB", (4, 4), "red")
            bio = io.BytesIO(); png.save(bio, "PNG")
            from Foundation import NSData
            pb.clearContents()
            it = NSPasteboardItem.alloc().init()
            it.setData_forType_(NSData.dataWithBytes_length_(bio.getvalue(), len(bio.getvalue())), NSPasteboardTypePNG)
            it.setData_forType_(NSData.dataWithBytes_length_(b"{\\rtf1 hi}", 10), NSPasteboardTypeRTF)
            it.setString_forType_("原文字", NSPasteboardTypeString)
            pb.writeObjects_([it])
            before = {t: bytes(pb.dataForType_(t)) for t in (NSPasteboardTypePNG, NSPasteboardTypeRTF, NSPasteboardTypeString)}
            seen = {}

            def fake_osa(s):
                if "keystroke \"v\"" in s:
                    seen["types"] = [str(t) for t in pb.types()]
                    seen["text"] = pb.stringForType_(NSPasteboardTypeString)
                return ""
            with patch(_PB_OVERRIDE=pb, _osa=fake_osa, ALLOWED=set(), _focused_value=lambda: None):
                r = type_text("你好 🚗")
            after = {t: (bytes(pb.dataForType_(t)) if pb.dataForType_(t) is not None else None) for t in before}
            check("粘贴时剪贴板里是要输入的文字", seen.get("text") == "你好 🚗")
            check("临时内容带 Transient/Concealed 标记", "org.nspasteboard.ConcealedType" in seen.get("types", []))
            check("输入后图片、富文本、文字全部恢复", after == before, r)

            def user_copies(s):
                if "keystroke \"v\"" in s:
                    pb.clearContents(); pb.setString_forType_("用户新复制的", NSPasteboardTypeString)
                return ""
            with patch(_PB_OVERRIDE=pb, _osa=user_copies, ALLOWED=set(), _focused_value=lambda: None):
                r = type_text("abc")
            check("期间用户复制了新内容 → 不覆盖", pb.stringForType_(NSPasteboardTypeString) == "用户新复制的", r)
        finally:
            pb.releaseGlobally()

        # 元素缓存校验
        class El: pass
        el = El()
        cached = {"role": "AXButton", "label": "保存", "value": "", "x": 100.0, "y": 100.0, "w": 20.0, "h": 10.0,
                  "pid": 7, "_el": el}
        with patch(ALLOWED=set(), _state={"factor": 1.0, "origin": (0, 0), "elements": [cached], "elements_app": "TextEdit"},
                   _ax=lambda e, a: "AXButton" if a == "AXRole" else None, _geom=lambda e: (380.0, 290.0, 40.0, 20.0)):
            events.clear(); r = click_element(0, action="click")
            loc = Quartz.CGEventGetLocation(events[-1])
            check("元素移动后按新位置点击", (loc.x, loc.y) == (400.0, 300.0), r)
        with patch(ALLOWED=set(), _state={"factor": 1.0, "origin": (0, 0), "elements": [cached], "elements_app": "TextEdit"},
                   _ax=lambda e, a: None, _geom=lambda e: None):
            events.clear()
            check("元素已消失 → 拒绝点击", raises(lambda: click_element(0), RuntimeError, "失效") and not events)
        with patch(ALLOWED=set(), _state={"factor": 1.0, "origin": (0, 0), "elements": [cached], "elements_app": "TextEdit"},
                   _ax=lambda e, a: "AXStaticText", _geom=lambda e: (90.0, 95.0, 20.0, 10.0)):
            check("元素角色变化 → 拒绝点击", raises(lambda: click_element(0), RuntimeError, "已变化"))
        with patch(ALLOWED={"textedit"}, _app_by_pid=lambda pid: finder,
                   _state={"factor": 1.0, "origin": (0, 0), "elements": [cached], "elements_app": "Finder"}):
            check("click_element 元素属于非白名单应用 → 拒绝", raises(lambda: click_element(0), PermissionError))

    # 进程内 AppleScript：成功、权限不足回退 osascript、脚本错误直接报出
    real_osa = g["_osa"]

    class FakeRes:
        def __init__(self, v): self.v = v
        def stringValue(self): return self.v

    class FakeScript:
        outcome = (FakeRes(" ok "), None)
        made = 0
        @classmethod
        def alloc(cls):
            cls.made += 1
            return cls()
        def initWithSource_(self, src): return self
        def compileAndReturnError_(self, e): return (True, None)
        def executeAndReturnError_(self, e): return FakeScript.outcome

    runs2 = []
    with patch(NSAppleScript=FakeScript, _OSA_CACHE={}, INPROC_OSA=True,
               _run=lambda cmd, timeout=20: runs2.append(cmd) or "from osascript"):
        check("进程内 AppleScript 执行成功", real_osa("x") == "ok" and not runs2)
        real_osa("x")
        check("同一段脚本只编译一次（缓存）", FakeScript.made == 1)
        FakeScript.outcome = (None, {"NSAppleScriptErrorNumber": -1743, "NSAppleScriptErrorMessage": "Not authorized"})
        check("权限不足 → 回退 osascript", real_osa("y") == "from osascript" and len(runs2) == 1)
        FakeScript.outcome = (None, {"NSAppleScriptErrorNumber": -1728, "NSAppleScriptErrorMessage": "Can't get menu item"})
        check("脚本本身出错 → 直接报错，不重复执行", raises(lambda: real_osa("z"), RuntimeError, "Can't get menu item")
              and len(runs2) == 1)
    with patch(INPROC_OSA=False, _run=lambda cmd, timeout=20: runs2.append(cmd) or "sub"):
        check("CU_INPROC_APPLESCRIPT=0 → 用 osascript", real_osa("w") == "sub")

    # 进程内截图：CGImage → PIL（两种像素排列）
    cs = Quartz.CGColorSpaceCreateDeviceRGB()
    ok_px = True
    for info, rgb in ((Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little, (1, 0, 0)),
                      (Quartz.kCGImageAlphaPremultipliedLast | Quartz.kCGBitmapByteOrderDefault, (0, 1, 0))):
        ctx = Quartz.CGBitmapContextCreate(None, 5, 3, 8, 20, cs, info)
        Quartz.CGContextSetRGBFillColor(ctx, *rgb, 1)
        Quartz.CGContextFillRect(ctx, Quartz.CGRectMake(0, 0, 5, 3))
        pil = _cg_to_pil(Quartz.CGBitmapContextCreateImage(ctx))
        ok_px &= pil is not None and pil.size == (5, 3) and pil.getpixel((2, 1)) == tuple(255 * c for c in rgb)
    check("进程内截图像素转换（BGRA / RGBA）", ok_px)
    check("截图接口不可用 → 返回 None（回退 screencapture）", _cg_to_pil(None) is None)

    # open_app：切到前台就返回；一直没切过去则按超时返回提示
    class App2(FakeApp):
        def bundleURL(self): return None
    seq = {"n": 0}

    def front():
        seq["n"] += 1
        return App2("AWS Quick", "com.amazon.quick", 1) if seq["n"] <= 3 else App2("TextEdit", "com.apple.TextEdit", 7)
    with patch(_run=lambda cmd, timeout=20: "", _frontmost_app=front, ALLOWED=set(), _log=lambda *a, **k: None,
               _mouse_pos=lambda: (500.0, 400.0), _visible_windows=lambda ra: [{}]):
        t0 = time.monotonic(); r = open_app("TextEdit"); el = time.monotonic() - t0
        check("open_app 切到前台就返回（不再固定等 1 秒）", el < 0.6 and "TextEdit" in r, f"{el:.2f}s {r}")
    with patch(_run=lambda cmd, timeout=20: "", _frontmost_app=lambda: App2("AWS Quick", "com.amazon.quick", 1),
               ALLOWED=set(), _log=lambda *a, **k: None, _mouse_pos=lambda: (500.0, 400.0), OPEN_APP_TIMEOUT=0.3):
        r = open_app("Nothing")
        check("open_app 超时 → 返回提示而不是假装成功", "没有切到前台" in r, r)
    check("应用名匹配 .app 文件名、bundle id", _app_matches(App2("AWS Quick", "com.amazon.quick"), "com.amazon.quick")
          and not _app_matches(App2("AWS Quick", "x"), "Finder"))

    # run_actions
    with patch(**base, _focused_value=lambda: None, ALLOWED=set()):
        stop = threading.Event()
        scripts.clear(); events.clear()
        out = _run_actions([{"action": "press_key", "keys": "tab"},
                            {"action": "click", "x": 5, "y": 5, "space": "points"},
                            {"action": "wait", "args": {"ms": 10}}], "", stop)
        summ = json.loads(out[0])
        check("run_actions 按顺序执行全部步骤", summ["status"] == "ok" and summ["done"] == 3 and scripts and events, summ["status"])
        scripts.clear()
        out = _run_actions([{"action": "press_key", "keys": "tab"}, {"action": "press_key", "keys": "cmd+nokey"},
                            {"action": "press_key", "keys": "return"}], "", stop)
        summ = json.loads(out[0])
        check("中途失败就停下，后面的步骤不执行", summ["status"] == "failed" and summ["done"] == 1 and summ["skipped"] == 1
              and summ["results"][1]["step"] == 2 and len(scripts) == 1, summ)
        scripts.clear()
        check("有不支持的 action → 一步都不执行", raises(lambda: _run_actions(
            [{"action": "press_key", "keys": "a"}, {"action": "rm_rf"}], "", stop), ValueError, "rm_rf") and not scripts)
        check("参数不对 → 一步都不执行", raises(lambda: _run_actions(
            [{"action": "press_key", "keys": "a"}, {"action": "click", "x": 1}], "", stop), ValueError, "第 2 步")
            and not scripts)
        check("步骤里不能用 observe", raises(lambda: _run_actions(
            [{"action": "press_key", "keys": "a", "observe": "elements"}], "", stop), ValueError))
        check("超过 30 步 → 拒绝", raises(lambda: _run_actions([{"action": "wait", "ms": 0}] * 31, "", stop), ValueError))
        stop.set()
        summ = json.loads(_run_actions([{"action": "press_key", "keys": "a"}], "", stop)[0])
        check("已取消 → 不再执行", summ["status"] == "cancelled" and summ["done"] == 0 and not scripts)
        stop2 = threading.Event()
        threading.Timer(0.2, stop2.set).start()
        t0 = time.monotonic()
        summ = json.loads(_run_actions([{"action": "wait", "ms": 5000}, {"action": "press_key", "keys": "a"}], "", stop2)[0])
        check("执行中取消 → wait 立即中断，后面不执行", summ["status"] == "cancelled" and time.monotonic() - t0 < 1
              and not scripts, summ["status"])
        with patch(_observe=lambda k: ["OBS:" + k]):
            out = _run_actions([{"action": "press_key", "keys": "a"}], "marks", threading.Event())
            check("run_actions 执行完返回界面状态", out[-1] == "OBS:marks")

    # type_text：输入框内容变了就恢复剪贴板，不再固定等 500ms
    pb2 = NSPasteboard.pasteboardWithUniqueName()
    try:
        pb2.clearContents(); pb2.setString_forType_("原内容", NSPasteboardTypeString)
        vals = iter(["", "", "", "你好"])
        with patch(**base), patch(_PB_OVERRIDE=pb2, ALLOWED=set(), PASTE_DELAY=1.0,
                                  _focused_value=lambda: next(vals, "你好")):
            scripts.clear(); t0 = time.monotonic(); type_text("你好", press_enter=True); el = time.monotonic() - t0
        check("粘贴确认后马上恢复剪贴板", el < 0.4 and pb2.stringForType_(NSPasteboardTypeString) == "原内容", f"{el:.2f}s")
        check("粘贴和回车合并成一次调用", len(scripts) == 1 and 'keystroke "v"' in scripts[0] and "key code 36" in scripts[0])
        with patch(**base), patch(_PB_OVERRIDE=pb2, ALLOWED=set(), PASTE_DELAY=0.3, _focused_value=lambda: None):
            t0 = time.monotonic(); type_text("abc"); el = time.monotonic() - t0
        check("读不到输入框内容 → 按 CU_PASTE_DELAY_MS 等待", el >= 0.3 and pb2.stringForType_(NSPasteboardTypeString) == "原内容",
              f"{el:.2f}s")
    finally:
        pb2.releaseGlobally()

    # 应用别名：读取 .app 各语言的本地化名
    with tempfile.TemporaryDirectory() as td:
        app_dir = Path(td) / "Lark.app" / "Contents"
        (app_dir / "Resources" / "zh_CN.lproj").mkdir(parents=True)
        (app_dir / "Resources" / "en.lproj").mkdir(parents=True)
        (app_dir / "Info.plist").write_text('<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
                                             '<key>CFBundleDisplayName</key><string>Lark</string></dict></plist>')
        (app_dir / "Resources" / "zh_CN.lproj" / "InfoPlist.strings").write_text('"CFBundleDisplayName" = "飞书";\n', "utf-16")
        (app_dir / "Resources" / "en.lproj" / "InfoPlist.strings").write_text('"CFBundleName" = "Feishu";\n', "utf-8")
        al = _bundle_aliases(str(Path(td) / "Lark.app"))
        check("读取各语言的本地化名（中文「飞书」、英文 Feishu、Info.plist 里的 Lark）", {"飞书", "feishu", "lark"} <= al, sorted(al))

    # 截图找窗口：按进程匹配、优先主窗口、说清原因
    feishu, other = FakeApp("Feishu", "com.electron.lark", 9), FakeApp("Finder", "com.apple.finder", 5)

    def win(pid, owner, title, w, h, n):
        return {"kCGWindowOwnerPID": pid, "kCGWindowOwnerName": owner, "kCGWindowName": title, "kCGWindowLayer": 0,
                "kCGWindowAlpha": 1.0, "kCGWindowNumber": n, "kCGWindowBounds": {"X": 0, "Y": 0, "Width": w, "Height": h}}
    wins = [win(9, "Feishu", "", 1512, 33, 1), win(9, "Feishu", "", 1274, 878, 2), win(9, "Feishu", "飞书", 1274, 878, 3),
            win(5, "Finder", "下载", 900, 500, 4)]
    names = {"feishu": feishu, "飞书": feishu, "lark": feishu, "com.electron.lark": feishu, "finder": other}
    with patch(_windows=lambda: wins, _find_app=lambda n: names.get(n.lower()), _app_by_pid=lambda pid: None):
        w, ra = _pick_window("飞书")
        check("中文名「飞书」也能找到飞书的窗口", ra is feishu and w["kCGWindowNumber"] == 3, w["kCGWindowNumber"])
        check("bundle id / 英文别名也能匹配", _pick_window("com.electron.lark")[0]["kCGWindowNumber"] == 3
              and _pick_window("Lark")[0]["kCGWindowNumber"] == 3)
        check("不会选中 1512×33 的细长条窗口", _pick_window("Feishu")[0]["kCGWindowBounds"]["Height"] == 878)
        check("按标题找窗口", _pick_window("Finder", "下载")[0]["kCGWindowNumber"] == 4)
        check("标题对不上 → 报错并列出现有标题", raises(lambda: _pick_window("Feishu", "日历"), RuntimeError, "飞书"))
        check("应用没运行 → 说明没运行", raises(lambda: _pick_window("Keynote"), RuntimeError, "没有找到正在运行"))
        lw = json.loads(list_windows("飞书"))
        check("list_windows 也认中文名", len(lw["windows"]) == 3, len(lw["windows"]))
    with patch(_windows=lambda: wins[3:], _find_app=lambda n: names.get(n.lower()), _app_by_pid=lambda pid: None):
        check("在运行但没有可见窗口 → 提示先 open_app", raises(lambda: _pick_window("飞书"), RuntimeError, "open_app"))
        check("list_windows 说明窗口不可见", "没有它的窗口" in json.loads(list_windows("飞书")).get("note", ""))
    with patch(_windows=lambda: wins):
        check("主窗口判断排除细长条", len(_visible_windows(feishu)) == 2)

    # open_app：应用在运行但窗口关了 → 叫回来，而且不用干等 5 秒
    st2 = {"reopened": False}

    def reopen(ra):
        st2["reopened"] = True
        return "点击程序坞图标"
    with patch(_run=lambda cmd, timeout=20: "", ALLOWED=set(), _log=lambda *a, **k: None, _mouse_pos=lambda: (500.0, 400.0),
               _find_app=lambda n: feishu, _reopen_windows=reopen,
               _frontmost_app=lambda: feishu if st2["reopened"] else FakeApp("AWS Quick", "com.amazon.quick", 1),
               _visible_windows=lambda ra: [{}] if st2["reopened"] else []):
        t0 = time.monotonic(); r = open_app("Feishu"); el = time.monotonic() - t0
        check("窗口关着 → 叫回窗口，约 1 秒内返回", st2["reopened"] and "叫回来" in r and el < 1.5, f"{el:.2f}s {r}")
    with patch(_run=lambda cmd, timeout=20: "", ALLOWED=set(), _log=lambda *a, **k: None, _mouse_pos=lambda: (500.0, 400.0),
               _find_app=lambda n: feishu, _reopen_windows=lambda ra: "", _frontmost_app=lambda: feishu,
               _visible_windows=lambda ra: []):
        r = open_app("Feishu")
        check("叫不回窗口 → 如实说明没有可见窗口", "没有可见窗口" in r, r)

    # run_actions：截图步骤
    fake_shots = []

    def fake_shot(**kw):
        fake_shots.append(kw)
        return [json.dumps({"target": f"shot{len(fake_shots)}"}), f"IMG{len(fake_shots)}"]
    with patch(**base, ALLOWED=set(), _BATCH_FUNCS={**_BATCH_FUNCS, "screenshot": fake_shot}):
        out = _run_actions([{"action": "screenshot", "app": "Feishu"}, {"action": "wait", "ms": 0},
                            {"action": "screenshot", "app": "Feishu"}], "", threading.Event())
        summ = json.loads(out[0])
        check("run_actions 里截图，图片按顺序放在结果后面",
              summ["status"] == "ok" and out[1:] == ["第 1 步截图", "IMG1", "第 3 步截图", "IMG2"]
              and "IMG" not in out[0], out[1:])
        check("一批超过 5 张截图 → 拒绝", raises(lambda: _run_actions([{"action": "screenshot"}] * 6, "", threading.Event()),
                                           ValueError, "最多截 5 张"))

    # AX 遍历总时长上限
    ctx = {"limit": 10, "max_depth": 5, "deadline": time.monotonic() - 1, "nodes": 0, "truncated": False,
           "pid": 1, "roles": [], "text": ""}
    out = []
    _walk(object(), 0, ctx, out)
    check("AX 遍历超出时长上限 → 停止并标记 truncated", ctx["truncated"] and not out)

    # 名称从子元素取（Finder 侧边栏：行 → 单元格 → 静态文字）
    tree = {"row": {"AXRole": "AXRow", "AXChildren": ["cell"]},
            "cell": {"AXRole": "AXCell", "AXChildren": ["text", "img"]},
            "text": {"AXRole": "AXStaticText", "AXValue": "Downloads"},
            "img": {"AXRole": "AXImage", "AXDescription": "folder"},
            "btn": {"AXRole": "AXButton", "AXChildren": ["icon"]},
            "icon": {"AXRole": "AXImage", "AXDescription": "关闭"},
            "empty": {"AXRole": "AXRow", "AXChildren": ["img2"]},
            "img2": {"AXRole": "AXImage"}}
    with patch(_ax=lambda el, a: tree.get(el, {}).get(a)):
        check("行本身没有文字 → 取子元素静态文字", _child_text("row") == "Downloads")
        check("按钮只有图标 → 取图标描述", _child_text("btn") == "关闭")
        check("子元素也没有文字 → 返回空", _child_text("empty") == "")
        ctx = {"limit": 10, "max_depth": 0, "deadline": time.monotonic() + 5, "nodes": 0, "truncated": False,
               "pid": 1, "roles": ["axrow"], "text": "download"}
        out = []
        with patch(_geom=lambda el: (0.0, 0.0, 10.0, 10.0)):
            _walk("row", 0, ctx, out)
        check("按 text 过滤时能匹配子元素文字", len(out) == 1 and out[0]["label"] == "Downloads",
              [o["label"] for o in out])

    # 截图标号
    im = PILImage.new("RGB", (200, 100), "white")
    els = [{"role": "AXButton", "label": "确定", "value": "", "x": 50.0, "y": 50.0, "w": 40.0, "h": 20.0},
           {"role": "AXTextField", "label": "", "value": "abc", "x": 900.0, "y": 50.0, "w": 40.0, "h": 20.0}]
    legend = _draw_marks(im, els, (0.0, 0.0), 1.0)
    check("截图标号：画出图内元素、跳过图外元素", [m["index"] for m in legend] == [0] and im.getpixel((30, 50)) != (255, 255, 255),
          legend)

    # 截图留存与日志轮转
    with tempfile.TemporaryDirectory() as td:
        tdp = Path(td)
        for i in range(5):
            (tdp / f"shot_{i}.jpg").write_bytes(b"x")
        _prune_shots(tdp, 2)
        check("CU_KEEP_SHOTS：只保留最新 N 张", sorted(p.name for p in tdp.glob("shot_*")) == ["shot_3.jpg", "shot_4.jpg"])
        _prune_shots(tdp, 0)
        check("CU_KEEP_SHOTS=0：不保留截图", not list(tdp.glob("shot_*")))
        with patch(LOG_DIR=tdp, LOG_MAX_BYTES=50):
            _log("a", pad="x" * 60); _log("b")
            check("actions.log 超过上限时轮转", (tdp / "actions.log.1").exists() and (tdp / "actions.log").stat().st_size < 60)

    # MCP 层：只读标注、不阻塞
    async def mcp_checks():
        tools = {t.name: t for t in await mcp.list_tools()}
        ro = {n for n, t in tools.items() if t.annotations and t.annotations.readOnlyHint}
        check("全部 17 个工具都有标注", len(tools) == 17 and all(t.annotations for t in tools.values()), len(tools))
        obs_tools = {n for n, t in tools.items() if "observe" in (t.inputSchema.get("properties") or {})}
        check("9 个动作工具和 run_actions 支持 observe", obs_tools == {"click", "click_element", "move_mouse", "drag", "scroll",
              "type_text", "press_key", "open_app", "click_menu", "run_actions"}, sorted(obs_tools))
        ra = tools["run_actions"].inputSchema
        check("run_actions 参数", ra.get("required") == ["actions"] and ra["properties"]["actions"].get("type") == "array")

        def contents(res):
            return res[0] if isinstance(res, tuple) else res
        with patch(_osa=lambda s: scripts.append(s) or "", _log=lambda *a, **k: None, ALLOWED=set(),
                   _mouse_pos=lambda: (500.0, 400.0), OBSERVE_DELAY=0,
                   get_ui_elements=lambda **k: '{"app": "TextEdit", "count": 0, "elements": []}'):
            scripts.clear()
            res = contents(await mcp.call_tool("press_key", {"keys": "a", "observe": "elements"}))
            texts = [getattr(c, "text", "") for c in res]
            check("observe=elements：动作后直接返回界面状态", len(res) == 2 and texts[0] == "已按下 a"
                  and texts[1].startswith("界面状态:") and len(scripts) == 1, texts)
            scripts.clear()
            bad = False
            try:
                await mcp.call_tool("press_key", {"keys": "a", "observe": "bogus"})
            except Exception:
                bad = True
            check("observe 取值不对 → 报错且不执行动作", bad and not scripts)
            res = contents(await mcp.call_tool("run_actions", {"actions": [
                {"action": "press_key", "keys": "tab"}, {"action": "wait", "ms": 10}], "observe": "elements"}))
            summ = json.loads(res[0].text)
            check("通过 MCP 调用 run_actions", summ["status"] == "ok" and summ["done"] == 2 and len(res) == 2, summ)
        check("只读标注正确", ro == {"check_permissions", "screenshot", "get_ui_elements", "list_windows", "wait", "wait_for"},
              sorted(ro))
        with patch(_run=lambda cmd, timeout=20: time.sleep(1.5) or "", _log=lambda *a, **k: None, ALLOWED=set(),
                   _mouse_pos=lambda: (500.0, 400.0), _find_app=lambda n: None):
            done = {}

            async def slow():
                await mcp.call_tool("open_app", {"name": "Nothing"})
                done["slow"] = time.monotonic()

            async def fast():
                await anyio.sleep(0.2)
                t = time.monotonic()
                await mcp.call_tool("list_windows", {})
                done["fast"] = time.monotonic() - t
                done["fast_at"] = time.monotonic()
            async with anyio.create_task_group() as tg:
                tg.start_soon(slow)
                tg.start_soon(fast)
            check("耗时操作执行期间，其他工具不被阻塞", done["fast"] < 0.5 and done["fast_at"] < done["slow"],
                  f"list_windows 用时 {done['fast']:.2f}s")
    anyio.run(mcp_checks)

    ok = all(results)
    print(f"\n{sum(results)}/{len(results)} 通过")
    print("ALL PASS" if ok else "SOME TESTS FAILED")
    return 0 if ok else 1


# ---------------------------------------------------------------- 入口
if __name__ == "__main__":
    if "--test" in sys.argv:
        sys.exit(_unit_tests())
    if "--selftest" in sys.argv:
        print(check_permissions(request=True))
        try:
            print(screenshot(return_image=False)[0])
        except Exception as e:
            print("截图失败:", e)
        sys.exit(0)
    threading.Thread(target=_warm_up, name="warm-up", daemon=True).start()
    _log("server_start", version=VERSION, python=sys.executable, pid=os.getpid(), parent=os.getppid(),
         ax=bool(AS.AXIsProcessTrusted()), allowed=sorted(ALLOWED))
    mcp.run()
