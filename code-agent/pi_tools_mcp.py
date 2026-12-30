#!/usr/bin/env python3
"""
pi-tools-mcp — 一个零依赖的本地 MCP 服务器（stdio 传输），
复刻 Pi coding agent 的 4 个核心工具：read / write / edit / bash。

用法:
    python3 pi_tools_mcp.py --root /path/to/project            # 作为 MCP 服务运行
    python3 pi_tools_mcp.py --root /path/to/project --restrict # 限制只能访问 root 内的文件
    python3 pi_tools_mcp.py --selftest                         # 本地自检

环境变量（与命令行参数等价，参数优先）:
    PI_MCP_ROOT                 工作目录（相对路径和 bash 的 cwd 都基于它），默认当前目录
    PI_MCP_RESTRICT=1           只允许读写 root 目录内的路径
    PI_MCP_BASH_TIMEOUT=300     bash 默认超时（秒）；0 表示不设超时（与 Pi 原版一致）
    PI_MCP_SHELL=/bin/bash      执行命令用的 shell

只依赖 Python 3.8+ 标准库。
"""

from __future__ import annotations

import argparse
import base64
import codecs
import difflib
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback

SERVER_NAME = "pi-tools"
SERVER_VERSION = "0.2.0"
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]

DEFAULT_READ_LINES = 2000          # read 默认最多读 2000 行（同 Pi）
MAX_LINE_CHARS = 2000              # 单行超长截断
MAX_OUTPUT_BYTES = 50 * 1024       # 单次返回给模型的文本上限 50KB（同 Pi）
BASH_MAX_LINES = 2000              # bash 输出保留尾部 2000 行（同 Pi）
LOG_DIR = os.path.join(tempfile.gettempdir(), "pi-tools-mcp")   # bash 输出日志目录
LOG_MAX_AGE = 24 * 3600            # 启动时清理超过 1 天的旧日志
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

# 写给模型的使用说明（参考 Pi 的系统提示词，通过 MCP initialize 的 instructions 下发）
SERVER_INSTRUCTIONS = """You have Pi-style coding tools: read, write, edit, bash.
Guidelines:
- Use bash for file operations like ls, grep (or rg), find, git, running tests and builds.
- Use read to examine files before editing. Large files: use offset/limit.
- Use edit for precise changes. oldText must match the file EXACTLY (including whitespace) and be unique; include surrounding lines to make it unique.
- Use write only for new files or complete rewrites.
- Relative paths are resolved against the project root; bash runs with the project root as its working directory.
- edit/write keep a file's original encoding (UTF-8, UTF-8 with BOM, GBK/GB18030, UTF-16) and line endings. edit refuses files it cannot decode losslessly; convert those with bash (e.g. iconv) first.
- bash returns as soon as the shell exits; jobs started with `&` keep running in the background. For long-running processes (dev servers, watchers, REPLs) prefer tmux so you can check their output later.
- Keep task state in files (e.g. TODO.md, PLAN.md) instead of memory.
- When summarizing your actions, answer in plain text; do not use cat/echo to display what you did."""


class ToolError(Exception):
    """工具执行失败（返回 isError=true 给模型，而不是 JSON-RPC 错误）。"""


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
class Config:
    root = os.getcwd()
    restrict = False
    bash_timeout: float | None = 300.0
    shell = "/bin/bash"


CFG = Config()
_UMASK = 0o022


def _augment_path() -> None:
    """GUI 应用拉起的进程 PATH 很短，补上常见目录，保证 brew/npm/uv 等命令可用。"""
    home = os.path.expanduser("~")
    extra = [
        "/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin",
        os.path.join(home, ".local", "bin"), os.path.join(home, ".cargo", "bin"),
        os.path.join(home, ".bun", "bin"), "/usr/bin", "/bin", "/usr/sbin", "/sbin",
    ]
    parts = os.environ.get("PATH", "").split(os.pathsep)
    for d in extra:
        if d not in parts and os.path.isdir(d):
            parts.append(d)
    os.environ["PATH"] = os.pathsep.join(p for p in parts if p)


def _ensure_utf8_locale() -> None:
    """GUI 应用拉起的进程通常没有 LANG/LC_*，命令会退回 C locale（按字节处理多字节字符）。
    没有任何 locale 变量时补一个 UTF-8 locale；用户已经设置的不覆盖。"""
    if any(os.environ.get(k) for k in ("LC_ALL", "LC_CTYPE", "LANG")):
        return
    os.environ["LANG"] = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"


def _prepare_env() -> None:
    global _UMASK
    _augment_path()
    _ensure_utf8_locale()
    _UMASK = os.umask(0)
    os.umask(_UMASK)


def resolve_path(p: str) -> str:
    if not isinstance(p, str) or not p.strip():
        raise ToolError("path is required")
    p = os.path.expanduser(p.strip())
    if not os.path.isabs(p):
        p = os.path.join(CFG.root, p)
    p = os.path.normpath(p)
    if CFG.restrict:
        real_root = os.path.realpath(CFG.root)
        real_p = os.path.realpath(p)
        if real_p != real_root and not real_p.startswith(real_root + os.sep):
            raise ToolError(f"Access denied: {p} is outside the project root {CFG.root}")
    return p


def _clip_bytes(text: str, limit: int) -> str:
    b = text.encode("utf-8")
    if len(b) <= limit:
        return text
    return b[:limit].decode("utf-8", errors="ignore")


# --------------------------------------------------------------------------- #
# 文本编码：只接受能无损往返的解码，保证 edit/write 不会破坏没改动的部分
# --------------------------------------------------------------------------- #
_BOMS = [
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
]


def _decode_text(raw: bytes):
    """返回 (text, encoding, bom)。无法无损解码时返回 None。

    依次尝试：带 BOM 的 UTF-8/UTF-16 → UTF-8 → GB18030（兼容 GBK/GB2312）。
    GB18030 必须解码后再编码回去与原始字节完全一致才算成功。"""
    for bom, enc in _BOMS:
        if raw.startswith(bom):
            try:
                text = raw[len(bom):].decode(enc)
            except UnicodeDecodeError:
                return None
            return text, enc, bom
    try:
        return raw.decode("utf-8"), "utf-8", b""
    except UnicodeDecodeError:
        pass
    try:
        text = raw.decode("gb18030")
        if text.encode("gb18030") == raw:
            return text, "gb18030", b""
    except (UnicodeDecodeError, UnicodeEncodeError):
        pass
    return None


def _encoding_label(enc: str, bom: bytes) -> str:
    if enc == "utf-8":
        return "UTF-8 with BOM" if bom else "UTF-8"
    if enc == "gb18030":
        return "GB18030/GBK"
    return enc.upper() + (" with BOM" if bom else "")


def _encode_text(text: str, enc: str, bom: bytes, path: str) -> bytes:
    try:
        return bom + text.encode(enc)
    except UnicodeEncodeError as e:
        bad = text[e.start:e.end]
        raise ToolError(
            f"{path} is encoded as {_encoding_label(enc, bom)}, which cannot represent {bad!r}. "
            f"Nothing was written. Use characters that exist in this encoding, or convert the file "
            f"to UTF-8 first (e.g. with iconv via bash).")


def _atomic_write(path: str, data: bytes) -> None:
    """先写同目录临时文件再 os.replace，避免中途失败留下半个文件；保留原文件权限；
    路径是符号链接时写到链接指向的文件，不替换链接本身。"""
    target = os.path.realpath(path) if os.path.islink(path) else path
    parent = os.path.dirname(target) or "."
    os.makedirs(parent, exist_ok=True)
    mode = stat.S_IMODE(os.stat(target).st_mode) if os.path.exists(target) else (0o666 & ~_UMASK)
    fd, tmp = tempfile.mkstemp(prefix=".pi-tmp-", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------- #
# 工具实现
# --------------------------------------------------------------------------- #
def tool_read(args: dict) -> list:
    path = resolve_path(args.get("path", ""))
    if not os.path.exists(path):
        raise ToolError(f"File not found: {path}")
    if os.path.isdir(path):
        raise ToolError(f"{path} is a directory. Use bash (e.g. `ls -la`) to list it.")

    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_TYPES:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) > 5 * 1024 * 1024:
            raise ToolError(f"Image too large ({len(data)} bytes, max 5MB): {path}")
        return [
            {"type": "text", "text": f"Read image file [{IMAGE_TYPES[ext]}]: {path}"},
            {"type": "image", "data": base64.b64encode(data).decode("ascii"),
             "mimeType": IMAGE_TYPES[ext]},
        ]

    with open(path, "rb") as f:
        raw = f.read()
    utf16 = raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    if not utf16 and b"\x00" in raw[:8192]:
        raise ToolError(f"{path} looks like a binary file; use bash (e.g. `file`, `xxd | head`) instead.")
    decoded = _decode_text(raw)
    enc_note = ""
    if decoded is None:
        text = raw.decode("utf-8", errors="replace")
        enc_note = ("File is not valid UTF-8 or GBK; undecodable bytes are shown as U+FFFD and "
                    "edit will refuse this file.")
    else:
        text, enc, bom = decoded
        if enc != "utf-8" or bom:
            enc_note = f"File encoding: {_encoding_label(enc, bom)} (edit/write keep it)."
    lines = text.splitlines()
    total = len(lines)
    if total == 0:
        return [{"type": "text", "text": "[File is empty]"}]

    offset = int(args.get("offset") or 1)
    offset = max(offset, 1)
    if offset > total:
        raise ToolError(f"offset {offset} is beyond end of file ({total} lines)")
    limit = int(args.get("limit") or DEFAULT_READ_LINES)
    limit = max(limit, 1)

    start, end = offset - 1, min(total, offset - 1 + limit)
    out, size, long_lines = [], 0, 0
    for i in range(start, end):
        line = lines[i]
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS] + " ... [line truncated]"
            long_lines += 1
        size += len(line.encode("utf-8")) + 1
        if size > MAX_OUTPUT_BYTES and out:
            end = i
            break
        out.append(line)

    result = "\n".join(out)
    notes = []
    if end < total:
        notes.append(f"Showing lines {offset}-{end} of {total}. Use offset={end + 1} to continue.")
    if long_lines:
        notes.append(f"{long_lines} long line(s) were truncated to {MAX_LINE_CHARS} chars.")
    if enc_note:
        notes.append(enc_note)
    if notes:
        result += "\n\n[" + " ".join(notes) + "]"
    return [{"type": "text", "text": result}]


def tool_write(args: dict) -> list:
    path = resolve_path(args.get("path", ""))
    content = args.get("content")
    if not isinstance(content, str):
        raise ToolError("content (string) is required")
    if os.path.isdir(path):
        raise ToolError(f"{path} is a directory")
    existed = os.path.exists(path)
    enc, bom = "utf-8", b""
    if existed and os.path.isfile(path):
        with open(path, "rb") as f:
            decoded = _decode_text(f.read())
        if decoded is not None:          # 覆盖已有文件时沿用它的编码和 BOM
            enc, bom = decoded[1], decoded[2]
    data = _encode_text(content, enc, bom, path)
    _atomic_write(path, data)
    n_lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
    verb = "Overwrote" if existed else "Created"
    note = "" if (enc == "utf-8" and not bom) else f", kept encoding {_encoding_label(enc, bom)}"
    return [{"type": "text", "text": f"{verb} {path} ({len(data)} bytes, {n_lines} lines{note})"}]


def tool_edit(args: dict) -> list:
    path = resolve_path(args.get("path", ""))
    old = args.get("oldText")
    new = args.get("newText")
    if not isinstance(old, str) or old == "":
        raise ToolError("oldText (non-empty string) is required")
    if not isinstance(new, str):
        raise ToolError("newText (string) is required")
    if not os.path.isfile(path):
        raise ToolError(f"File not found: {path}")

    with open(path, "rb") as f:
        raw = f.read()
    decoded = _decode_text(raw)
    if decoded is None:
        raise ToolError(
            f"{path} is not valid UTF-8, UTF-16 or GBK/GB18030 text, so edit refused it to avoid "
            f"corrupting the file. Check the encoding with bash (`file -I {os.path.basename(path)}`), "
            f"convert it with iconv, or change it with a script that handles the encoding.")
    content, enc, bom = decoded

    # 文件是 CRLF 而模型给的是 LF 时，自动对齐换行符
    if "\r\n" in content and "\r\n" not in old and "\n" in old:
        old = old.replace("\n", "\r\n")
        new = new.replace("\n", "\r\n")

    count = content.count(old)
    if count == 0:
        hint = ""
        first = old.strip().splitlines()[0].strip() if old.strip() else ""
        if first:
            cand = [ln.strip() for ln in content.splitlines()]
            close = difflib.get_close_matches(first, cand, n=3, cutoff=0.6)
            if close:
                hint = "\nClosest lines in file:\n" + "\n".join(f"  {c}" for c in close)
        raise ToolError(
            f"Could not find oldText in {path}. It must match exactly, including whitespace "
            f"and indentation. Read the file again and copy the exact text.{hint}")
    if count > 1:
        raise ToolError(
            f"Found {count} occurrences of oldText in {path}. Include more surrounding "
            f"context so it matches exactly one location.")
    if old == new:
        raise ToolError("oldText and newText are identical; nothing to change.")

    updated = content.replace(old, new, 1)
    _atomic_write(path, _encode_text(updated, enc, bom, path))

    # 生成 diff，方便模型和用户确认改动
    line_no = content[: content.index(old)].count("\n") + 1
    diff = list(difflib.unified_diff(
        content.splitlines(), updated.splitlines(),
        fromfile=f"a/{os.path.basename(path)}", tofile=f"b/{os.path.basename(path)}",
        n=3, lineterm=""))
    if len(diff) > 200:
        diff = diff[:200] + [f"... ({len(diff) - 200} more diff lines)"]
    enc_note = "" if (enc == "utf-8" and not bom) else f" Kept encoding {_encoding_label(enc, bom)}."
    text = f"Edited {path} (change starts at line {line_no}).{enc_note}\n" + "\n".join(diff)
    return [{"type": "text", "text": _clip_bytes(text, MAX_OUTPUT_BYTES)}]


_running: dict = {}            # request id -> Popen，用于取消
_running_lock = threading.Lock()


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _cleanup_logs() -> None:
    """删除 LOG_DIR 里超过 LOG_MAX_AGE 的 bash 输出日志。"""
    try:
        cutoff = time.time() - LOG_MAX_AGE
        for name in os.listdir(LOG_DIR):
            p = os.path.join(LOG_DIR, name)
            if name.startswith("bash-") and os.path.getmtime(p) < cutoff:
                os.unlink(p)
    except OSError:
        pass


def _read_log_tail(path: str):
    """返回 (保留的尾部文本, 总行数, 是否截断)。不把整个日志读进内存。"""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size <= MAX_OUTPUT_BYTES:
            data = f.read()
            total = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
            if total <= BASH_MAX_LINES:
                return data.decode("utf-8", errors="replace"), total, False
            tail, partial_first = data, False
        else:
            total, last = 0, b""
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                total += chunk.count(b"\n")
                last = chunk[-1:]
            if last and last != b"\n":
                total += 1
            f.seek(size - MAX_OUTPUT_BYTES)
            tail, partial_first = f.read(MAX_OUTPUT_BYTES), True
    lines = tail.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    if partial_first and len(lines) > 1:
        lines = lines[1:]                 # 第一行多半是从中间截断的半行
    kept = b"\n".join(lines[-BASH_MAX_LINES:])
    if len(kept) > MAX_OUTPUT_BYTES:
        kept = kept[-MAX_OUTPUT_BYTES:]
    return kept.decode("utf-8", errors="replace").lstrip("\ufffd"), total, True


def tool_bash(args: dict, request_id=None) -> tuple:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command is required")
    timeout = args.get("timeout")
    if timeout in (None, "", 0):
        timeout = CFG.bash_timeout
    else:
        timeout = float(timeout)

    # 输出直接写到日志文件而不是管道：
    # 1) shell 退出就返回，不会被仍在运行的后台进程（cmd &）卡住；
    # 2) 输出再大也不占内存，只读尾部返回给模型。
    os.makedirs(LOG_DIR, exist_ok=True)
    fd, log_path = tempfile.mkstemp(prefix="bash-", suffix=".log", dir=LOG_DIR)
    try:
        proc = subprocess.Popen(
            [CFG.shell, "-c", command],
            cwd=CFG.root,
            stdin=subprocess.DEVNULL,
            stdout=fd,
            stderr=subprocess.STDOUT,
            start_new_session=True,      # 独立进程组，超时/取消时整组杀掉
            env=os.environ.copy(),
        )
    except OSError as e:
        os.close(fd)
        os.unlink(log_path)
        raise ToolError(f"Failed to start {CFG.shell}: {e}")
    os.close(fd)
    if request_id is not None:
        with _running_lock:
            _running[request_id] = proc

    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        proc.wait()
    finally:
        if request_id is not None:
            with _running_lock:
                _running.pop(request_id, None)

    text, total_lines, truncated = _read_log_tail(log_path)
    if not truncated:
        try:
            os.unlink(log_path)
        except OSError:
            pass

    if not text.strip():
        text = "(no output)"
    notes = []
    if truncated:
        notes.append(f"Output truncated to the last part ({total_lines} lines total). "
                     f"Full output saved to {log_path}")
    if timed_out:
        notes.append(f"Command timed out after {timeout:g}s and was killed.")
    elif proc.returncode not in (0, None):
        notes.append(f"Command exited with code {proc.returncode}.")
    if notes:
        text += "\n\n[" + " ".join(notes) + "]"
    is_error = timed_out or (proc.returncode not in (0, None))
    return [{"type": "text", "text": text}], is_error


# --------------------------------------------------------------------------- #
# 工具定义（JSON Schema 与 Pi 原版参数保持一致）
# --------------------------------------------------------------------------- #
TOOLS = [
    {
        "name": "read",
        "description": (
            "Read the contents of a file. Supports text files and images (jpg, png, gif, webp). "
            "Images are sent as attachments. For text files, defaults to the first 2000 lines. "
            "Use offset/limit for large files."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the file to read (relative or absolute)"},
                "offset": {"type": "integer", "description": "Line number to start reading from (1-indexed)"},
                "limit": {"type": "integer", "description": "Maximum number of lines to read"},
            },
            "required": ["path"],
        },
        "annotations": {"title": "Read file", "readOnlyHint": True},
    },
    {
        "name": "write",
        "description": (
            "Write content to a file. Creates the file if it doesn't exist, overwrites if it does. "
            "Automatically creates parent directories. Use only for new files or complete rewrites. "
            "New files are UTF-8; overwriting keeps the existing file's encoding."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the file to write (relative or absolute)"},
                "content": {"type": "string", "description": "Content to write to the file"},
            },
            "required": ["path", "content"],
        },
        "annotations": {"title": "Write file", "destructiveHint": True},
    },
    {
        "name": "edit",
        "description": (
            "Edit a file by replacing exact text. The oldText must match exactly (including whitespace) "
            "and must be unique in the file. Use this for precise, surgical edits."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the file to edit (relative or absolute)"},
                "oldText": {"type": "string", "description": "Exact text to find and replace (must match exactly)"},
                "newText": {"type": "string", "description": "New text to replace the old text with"},
            },
            "required": ["path", "oldText", "newText"],
        },
        "annotations": {"title": "Edit file", "destructiveHint": True},
    },
    {
        "name": "bash",
        "description": (
            "Execute a bash command in the project root directory. Returns combined stdout and stderr "
            "(tail-truncated to 2000 lines / 50KB; full output saved to a temp file). "
            "Returns when the shell exits; background jobs (cmd &) keep running. "
            "Optionally provide a timeout in seconds."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Bash command to execute"},
                "timeout": {"type": "number", "description": "Timeout in seconds (optional)"},
            },
            "required": ["command"],
        },
        "annotations": {"title": "Run bash", "destructiveHint": True, "openWorldHint": True},
    },
]


def call_tool(name: str, args: dict, request_id=None) -> dict:
    try:
        if name == "read":
            content, is_error = tool_read(args), False
        elif name == "write":
            content, is_error = tool_write(args), False
        elif name == "edit":
            content, is_error = tool_edit(args), False
        elif name == "bash":
            content, is_error = tool_bash(args, request_id)
        else:
            return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
        return {"content": content, "isError": is_error}
    except ToolError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception as e:  # 兜底，避免整个服务崩掉
        log(traceback.format_exc())
        return {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}


# --------------------------------------------------------------------------- #
# MCP / JSON-RPC over stdio
# --------------------------------------------------------------------------- #
_stdout_lock = threading.Lock()


def log(msg: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


def send(obj: dict) -> None:
    data = json.dumps(obj, ensure_ascii=False) + "\n"
    with _stdout_lock:
        sys.stdout.write(data)
        sys.stdout.flush()


def reply(req_id, result=None, error=None) -> None:
    msg = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    send(msg)


def handle(msg: dict) -> None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method is None:          # 客户端发来的 response，忽略
        return

    if method == "initialize":
        client_ver = params.get("protocolVersion")
        ver = client_ver if client_ver in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        reply(req_id, {
            "protocolVersion": ver,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": SERVER_INSTRUCTIONS + f"\nProject root: {CFG.root}",
        })
    elif method in ("notifications/initialized", "initialized"):
        log(f"client initialized; root={CFG.root} restrict={CFG.restrict}")
    elif method == "ping":
        reply(req_id, {})
    elif method == "tools/list":
        reply(req_id, {"tools": TOOLS})
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}

        def worker():
            result = call_tool(name, args, req_id)
            reply(req_id, result)

        threading.Thread(target=worker, daemon=True).start()
    elif method == "notifications/cancelled":
        rid = params.get("requestId")
        with _running_lock:
            proc = _running.get(rid)
        if proc:
            log(f"cancel request {rid}")
            _kill_tree(proc)
    elif method == "resources/list":
        reply(req_id, {"resources": []})
    elif method == "resources/templates/list":
        reply(req_id, {"resourceTemplates": []})
    elif method == "prompts/list":
        reply(req_id, {"prompts": []})
    elif req_id is not None:
        reply(req_id, error={"code": -32601, "message": f"Method not found: {method}"})


def serve() -> None:
    log(f"starting v{SERVER_VERSION}; root={CFG.root}; restrict={CFG.restrict}; "
        f"bash_timeout={CFG.bash_timeout}; LANG={os.environ.get('LANG', '')}")
    stdin = sys.stdin.buffer
    while True:
        line = stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line.decode("utf-8"))
        except Exception as e:
            send({"jsonrpc": "2.0", "id": None,
                  "error": {"code": -32700, "message": f"Parse error: {e}"}})
            continue
        try:
            if isinstance(msg, list):
                for m in msg:
                    handle(m)
            else:
                handle(msg)
        except Exception as e:
            log(traceback.format_exc())
            if isinstance(msg, dict) and msg.get("id") is not None:
                reply(msg["id"], error={"code": -32603, "message": str(e)})


# --------------------------------------------------------------------------- #
# 自检
# --------------------------------------------------------------------------- #
def selftest() -> int:
    tmp = tempfile.mkdtemp(prefix="pi-mcp-test-")
    CFG.root = os.path.realpath(tmp)
    ok = True

    def check(label, res, expect_error=False, extra=True, detail=""):
        nonlocal ok
        good = bool(res.get("isError")) == expect_error and bool(extra)
        ok &= good
        first = detail or res["content"][0].get("text", "")[:160].replace("\n", " | ")
        print(f"[{'PASS' if good else 'FAIL'}] {label}: {first}")

    def raw(name):
        with open(os.path.join(CFG.root, name), "rb") as f:
            return f.read()

    def put(name, data):
        with open(os.path.join(CFG.root, name), "wb") as f:
            f.write(data)

    # 基本功能
    check("write", call_tool("write", {"path": "src/hello.py", "content": "def hi():\n    return 'hi'\n\nprint(hi())\n"}))
    check("read", call_tool("read", {"path": "src/hello.py"}))
    check("read offset", call_tool("read", {"path": "src/hello.py", "offset": 4, "limit": 1}))
    check("edit", call_tool("edit", {"path": "src/hello.py", "oldText": "return 'hi'", "newText": "return 'hello pi'"}))
    check("edit not found", call_tool("edit", {"path": "src/hello.py", "oldText": "return 'nope'", "newText": "x"}), True)
    call_tool("write", {"path": "dup.txt", "content": "a\na\n"})
    check("edit ambiguous", call_tool("edit", {"path": "dup.txt", "oldText": "a", "newText": "b"}), True)

    # 编码保护
    put("gbk.c", "// 车辆控制模块\nint speed = 0;\n".encode("gbk"))
    r = call_tool("read", {"path": "gbk.c"})
    check("read GBK", r, extra="车辆控制模块" in r["content"][0]["text"])
    r = call_tool("edit", {"path": "gbk.c", "oldText": "int speed = 0;", "newText": "int speed = 1; // 车速"})
    check("edit GBK keeps encoding", r,
          extra=raw("gbk.c") == "// 车辆控制模块\nint speed = 1; // 车速\n".encode("gbk"))
    r = call_tool("edit", {"path": "gbk.c", "oldText": "int speed = 1;", "newText": "int speed = 2; // \U0001F697"})
    check("edit GBK keeps bytes on fallback", r, extra=raw("gbk.c").decode("gb18030").count("\U0001F697") == 1)
    r = call_tool("write", {"path": "gbk.c", "content": "// 重写\n"})
    check("write keeps GBK", r, extra=raw("gbk.c") == "// 重写\n".encode("gbk"))
    put("bom.txt", codecs.BOM_UTF8 + "名称,值\r\na,1\r\n".encode("utf-8"))
    r = call_tool("edit", {"path": "bom.txt", "oldText": "a,1\n", "newText": "a,2\n"})
    check("edit keeps BOM + CRLF", r, extra=raw("bom.txt") == codecs.BOM_UTF8 + "名称,值\r\na,2\r\n".encode("utf-8"))
    put("u16.txt", codecs.BOM_UTF16_LE + "版本 1\n".encode("utf-16-le"))
    r = call_tool("edit", {"path": "u16.txt", "oldText": "版本 1", "newText": "版本 2"})
    check("edit UTF-16", r, extra=raw("u16.txt") == codecs.BOM_UTF16_LE + "版本 2\n".encode("utf-16-le"))
    put("latin1.txt", b"caf\xe9\nx = 1\n")
    r = call_tool("edit", {"path": "latin1.txt", "oldText": "x = 1", "newText": "x = 2"})
    check("edit refuses undecodable", r, True, extra=raw("latin1.txt") == b"caf\xe9\nx = 1\n")

    # 原子写入保留权限
    os.chmod(os.path.join(CFG.root, "src/hello.py"), 0o755)
    call_tool("write", {"path": "src/hello.py", "content": "print('x')\n"})
    mode = stat.S_IMODE(os.stat(os.path.join(CFG.root, "src/hello.py")).st_mode)
    check("write keeps file mode", {"isError": False, "content": [{}]}, extra=mode == 0o755, detail=oct(mode))

    # bash
    check("bash", call_tool("bash", {"command": "python3 -c 'print(1+1)' && ls src"}))
    check("bash exit code", call_tool("bash", {"command": "exit 3"}), True)
    check("bash timeout", call_tool("bash", {"command": "sleep 5", "timeout": 1}), True)
    t0 = time.time()
    r = call_tool("bash", {"command": "sleep 20 & echo started", "timeout": 10})
    took = time.time() - t0
    check("bash background job returns", r, extra=took < 3 and "started" in r["content"][0]["text"],
          detail=f"{took:.2f}s")
    r = call_tool("bash", {"command": "seq 1 5000"})
    txt = r["content"][0]["text"]
    saved = txt.rsplit("Full output saved to ", 1)[-1].rstrip("]") if "Full output saved to " in txt else ""
    full_ok = bool(saved) and os.path.isfile(saved) and raw(saved).count(b"\n") == 5000
    check("bash big output", r, extra=full_ok and "5000 lines total" in txt and txt.startswith("3001"))
    if saved and os.path.isfile(saved):
        os.unlink(saved)
    r = call_tool("bash", {"command": "head -c 3000000 /dev/zero | tr '\\0' 'a' | fold -w 100"})
    txt = r["content"][0]["text"]
    saved = txt.rsplit("Full output saved to ", 1)[-1].rstrip("]") if "Full output saved to " in txt else ""
    check("bash huge output", r, extra="30000 lines total" in txt and len(txt.encode()) <= MAX_OUTPUT_BYTES + 300)
    if saved and os.path.isfile(saved):
        os.unlink(saved)
    r = call_tool("bash", {"command": "printf '车辆' | wc -m"})
    check("bash UTF-8 locale", r, extra=r["content"][0]["text"].strip() == "2",
          detail=f"wc -m 车辆 = {r['content'][0]['text'].strip()}, LANG={os.environ.get('LANG', '')}")

    # restrict
    CFG.restrict = True
    check("restrict blocks outside root", call_tool("read", {"path": "/etc/hosts"}), True)
    CFG.restrict = False

    print("\nALL PASS" if ok else "\nSOME TESTS FAILED")
    return 0 if ok else 1


def main() -> None:
    ap = argparse.ArgumentParser(description="Pi-style read/write/edit/bash MCP server (stdio)")
    ap.add_argument("--root", default=os.environ.get("PI_MCP_ROOT") or os.getcwd(),
                    help="project root (cwd for bash, base for relative paths)")
    ap.add_argument("--restrict", action="store_true",
                    default=os.environ.get("PI_MCP_RESTRICT", "") in ("1", "true", "yes"),
                    help="deny paths outside the project root")
    ap.add_argument("--bash-timeout", type=float,
                    default=float(os.environ.get("PI_MCP_BASH_TIMEOUT", "300")),
                    help="default bash timeout in seconds, 0 = none")
    ap.add_argument("--shell", default=os.environ.get("PI_MCP_SHELL", "/bin/bash"))
    ap.add_argument("--selftest", action="store_true", help="run a local self test and exit")
    a = ap.parse_args()

    CFG.root = os.path.realpath(os.path.expanduser(a.root))
    CFG.restrict = a.restrict
    CFG.bash_timeout = a.bash_timeout if a.bash_timeout and a.bash_timeout > 0 else None
    CFG.shell = a.shell
    _prepare_env()
    _cleanup_logs()

    if a.selftest:
        sys.exit(selftest())
    if not os.path.isdir(CFG.root):
        log(f"root does not exist: {CFG.root}")
        sys.exit(2)
    serve()


if __name__ == "__main__":
    main()
