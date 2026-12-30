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
import difflib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import traceback

SERVER_NAME = "pi-tools"
SERVER_VERSION = "0.1.0"
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]

DEFAULT_READ_LINES = 2000          # read 默认最多读 2000 行（同 Pi）
MAX_LINE_CHARS = 2000              # 单行超长截断
MAX_OUTPUT_BYTES = 50 * 1024       # 单次返回给模型的文本上限 50KB（同 Pi）
BASH_MAX_LINES = 2000              # bash 输出保留尾部 2000 行（同 Pi）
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
- bash runs synchronously. For long-running processes (dev servers, watchers, REPLs) use tmux.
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
    if b"\x00" in raw[:8192]:
        raise ToolError(f"{path} looks like a binary file; use bash (e.g. `file`, `xxd | head`) instead.")
    text = raw.decode("utf-8", errors="replace")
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
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    existed = os.path.exists(path)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(content)
    n = len(content.encode("utf-8"))
    verb = "Overwrote" if existed else "Created"
    return [{"type": "text", "text": f"{verb} {path} ({n} bytes, {content.count(chr(10)) + (1 if content and not content.endswith(chr(10)) else 0)} lines)"}]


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

    with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
        content = f.read()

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
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(updated)

    # 生成 diff，方便模型和用户确认改动
    line_no = content[: content.index(old)].count("\n") + 1
    diff = list(difflib.unified_diff(
        content.splitlines(), updated.splitlines(),
        fromfile=f"a/{os.path.basename(path)}", tofile=f"b/{os.path.basename(path)}",
        n=3, lineterm=""))
    if len(diff) > 200:
        diff = diff[:200] + [f"... ({len(diff) - 200} more diff lines)"]
    text = f"Edited {path} (change starts at line {line_no}).\n" + "\n".join(diff)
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


def tool_bash(args: dict, request_id=None) -> tuple:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command is required")
    timeout = args.get("timeout")
    if timeout in (None, "", 0):
        timeout = CFG.bash_timeout
    else:
        timeout = float(timeout)

    proc = subprocess.Popen(
        [CFG.shell, "-c", command],
        cwd=CFG.root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,      # 独立进程组，超时/取消时整组杀掉
        env=os.environ.copy(),
    )
    if request_id is not None:
        with _running_lock:
            _running[request_id] = proc

    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        out, _ = proc.communicate()
    finally:
        if request_id is not None:
            with _running_lock:
                _running.pop(request_id, None)

    text = (out or b"").decode("utf-8", errors="replace")
    lines = text.splitlines()
    full_path = None
    truncated = False
    if len(lines) > BASH_MAX_LINES or len(text.encode("utf-8")) > MAX_OUTPUT_BYTES:
        # 和 Pi 一样：保留尾部，完整输出写到临时文件，模型需要时可以再 read
        fd, full_path = tempfile.mkstemp(prefix="pi-bash-", suffix=".log")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        tail = lines[-BASH_MAX_LINES:]
        kept = "\n".join(tail)
        b = kept.encode("utf-8")
        if len(b) > MAX_OUTPUT_BYTES:
            kept = b[-MAX_OUTPUT_BYTES:].decode("utf-8", errors="ignore")
        text = kept
        truncated = True

    if not text.strip():
        text = "(no output)"
    notes = []
    if truncated:
        notes.append(f"Output truncated to the last part ({len(lines)} lines total). "
                     f"Full output saved to {full_path}")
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
            "Automatically creates parent directories. Use only for new files or complete rewrites."),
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
        f"bash_timeout={CFG.bash_timeout}")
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
    CFG.root = tmp
    ok = True

    def check(label, res, expect_error=False):
        nonlocal ok
        good = bool(res.get("isError")) == expect_error
        ok &= good
        first = res["content"][0].get("text", "")[:160].replace("\n", " | ")
        print(f"[{'PASS' if good else 'FAIL'}] {label}: {first}")

    check("write", call_tool("write", {"path": "src/hello.py", "content": "def hi():\n    return 'hi'\n\nprint(hi())\n"}))
    check("read", call_tool("read", {"path": "src/hello.py"}))
    check("read offset", call_tool("read", {"path": "src/hello.py", "offset": 4, "limit": 1}))
    check("edit", call_tool("edit", {"path": "src/hello.py", "oldText": "return 'hi'", "newText": "return 'hello pi'"}))
    check("edit not found", call_tool("edit", {"path": "src/hello.py", "oldText": "return 'nope'", "newText": "x"}), True)
    call_tool("write", {"path": "dup.txt", "content": "a\na\n"})
    check("edit ambiguous", call_tool("edit", {"path": "dup.txt", "oldText": "a", "newText": "b"}), True)
    check("bash", call_tool("bash", {"command": "python3 src/hello.py && ls src"}))
    check("bash exit code", call_tool("bash", {"command": "exit 3"}), True)
    check("bash timeout", call_tool("bash", {"command": "sleep 5", "timeout": 1}), True)
    check("bash big output", call_tool("bash", {"command": "seq 1 5000"}))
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
    _augment_path()

    if a.selftest:
        sys.exit(selftest())
    if not os.path.isdir(CFG.root):
        log(f"root does not exist: {CFG.root}")
        sys.exit(2)
    serve()


if __name__ == "__main__":
    main()
