#!/usr/bin/env python3
"""
pi-tools-mcp — 一个零依赖的本地 MCP 服务器（stdio 传输），
复刻 Pi coding agent 的 4 个核心工具：read / write / edit / bash。

用法:
    python3 pi_tools_mcp.py --root /path/to/project            # 作为 MCP 服务运行
    python3 pi_tools_mcp.py --root /path/to/project --restrict # 限制只能访问 root 内的文件
    python3 pi_tools_mcp.py --root /path/a --root /path/b      # 多个项目目录，第一个是主目录
    python3 pi_tools_mcp.py --selftest                         # 本地自检
    python3 pi_tools_mcp.py --root /srv/ws --http 0.0.0.0:8080 --token-file /run/token  # 远程 MCP（Streamable HTTP）

环境变量（与命令行参数等价，参数优先）:
    PI_MCP_ROOT                 项目根目录，多个用 ":" 分隔；第一个是主目录（相对路径和 bash 默认 cwd 基于它），默认当前目录
    PI_MCP_RESTRICT=1           只允许读写这些根目录内的路径（bash 的 cwd 也必须在根目录内）
    PI_MCP_BASH_TIMEOUT=300     bash 默认超时（秒）；0 表示不设超时（与 Pi 原版一致）
    PI_MCP_SHELL=/bin/bash      执行命令用的 shell
    PI_MCP_AUDIT_LOG            write/edit/bash 审计日志，默认 ~/.pi-tools-mcp/audit.log；设为 0 关闭
    PI_MCP_SHUTDOWN_GRACE=30    客户端断开或收到 SIGTERM 后，等待正在执行的调用完成的秒数
    PI_MCP_HTTP=HOST:PORT       以 Streamable HTTP 方式提供远程 MCP（不设则用 stdio）
    PI_MCP_TOKEN                HTTP 模式的访问令牌（Authorization: Bearer <token> 或 X-API-Key）；也可用 --token-file

只依赖 Python 3.8+ 标准库。
"""

from __future__ import annotations

import argparse
import base64
import codecs
import difflib
import fnmatch
import hmac
import http.server
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid

SERVER_NAME = "pi-tools"
SERVER_VERSION = "0.6.1"
SUPPORTED_PROTOCOLS = ["2025-06-18", "2025-03-26", "2024-11-05"]

DEFAULT_READ_LINES = 2000          # read 默认最多读 2000 行（同 Pi）
MAX_LINE_CHARS = 2000              # 单行超长截断
MAX_OUTPUT_BYTES = 50 * 1024       # 单次返回给模型的文本上限 50KB（同 Pi）
BASH_MAX_LINES = 2000              # bash 输出保留尾部 2000 行（同 Pi）
LOG_DIR = os.path.join(tempfile.gettempdir(), "pi-tools-mcp")   # bash 输出日志目录
LOG_MAX_AGE = 24 * 3600            # 启动时清理超过 1 天的旧日志
AUDIT_MAX_BYTES = 5 * 1024 * 1024  # 审计日志超过 5MB 轮转为 .1
AUDITED_TOOLS = ("write", "edit", "bash", "read", "search")
CHECK_TIMEOUT = 10                 # 改完自动检查：单个检查命令的超时秒数
CHECK_MAX_LINES = 20               # 检查结果最多返回多少行
RULE_FILES = ("AGENTS.md", "CLAUDE.md", "AGENT.md", ".cursorrules", os.path.join(".github", "copilot-instructions.md"))
RULES_FILE_MAX = 8 * 1024          # 单个规矩文件最多附带多少字节
RULES_TOTAL_MAX = 16 * 1024        # 一次最多附带多少字节
SEARCH_MAX_RESULTS = 500
SEARCH_IGNORE_DIRS = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", "env", "dist", "build",
                      ".next", ".nuxt", ".cache", "target", ".idea", ".vscode", ".tox", ".mypy_cache",
                      ".pytest_cache", ".ruff_cache", ".gradle", "Pods", "DerivedData", "coverage", ".terraform"}
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

# 写给模型的使用说明（参考 Pi 的系统提示词，通过 MCP initialize 的 instructions 下发）
SERVER_INSTRUCTIONS = """You have Pi-style coding tools: read, write, edit, bash, search.
Guidelines:
- Use search to find code (it respects .gitignore and skips node_modules/build output, results have file:line). Use bash for ls, find, git, running tests and builds.
- After write/edit the server checks the file automatically (syntax, and ruff/node when available) and appends the result. If it reports problems, fix them before moving on.
- The first time you work in a directory, the server attaches the project's instruction files (AGENTS.md, CLAUDE.md, ...). Follow them.
- Use read to examine files before editing. Large files: use offset/limit.
- Use edit for precise changes. oldText must match the file EXACTLY (including whitespace) and be unique; include surrounding lines to make it unique.
- To change several places in the same file, call edit once with `edits` (a list of {oldText, newText}) instead of calling edit repeatedly. All edits are matched against the file as it was before the call and are applied together; if any edit does not match, nothing is written.
- Use write only for new files or complete rewrites.
- Relative paths are resolved against the primary project root; bash runs there by default. To run a command in another project root, pass bash `cwd` instead of `cd`-ing out of the project.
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
    root = os.getcwd()          # 主目录：相对路径基准、bash 默认 cwd
    roots: list = []            # 所有项目根目录（第一个是主目录）
    restrict = False
    audit_log: str | None = None
    shutdown_grace = 30.0
    check = True                # write/edit 后自动检查
    rules = True                # 自动附带项目规矩文件
    rules_ttl = 1800.0          # 同一个规矩文件多久后再附带一次（服务进程可能跨多次对话）
    global_rules = os.path.join("~", ".pi-tools-mcp", "AGENTS.md")
    http = ""                   # "HOST:PORT"；为空表示 stdio
    http_path = "/mcp"
    token = ""
    allowed_origins: list = []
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
        os.path.join(home, ".bun", "bin"), "/Library/Frameworks/Python.framework/Versions/Current/bin",
        "/usr/bin", "/bin", "/usr/sbin", "/sbin",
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
    if CFG.restrict and not _within_roots(p):
        raise ToolError(f"Access denied: {p} is outside the project root(s): {', '.join(_all_roots())}")
    return p


def _all_roots() -> list:
    return CFG.roots or [CFG.root]


def _within_roots(p: str) -> bool:
    real_p = os.path.realpath(p)
    for r in _all_roots():
        real_r = os.path.realpath(r)
        if real_p == real_r or real_p.startswith(real_r.rstrip(os.sep) + os.sep):
            return True
    return False


# --------------------------------------------------------------------------- #
# 审计日志：只记录做了什么（路径、命令、退出码），不记录文件内容
# --------------------------------------------------------------------------- #
_audit_lock = threading.Lock()


def audit(tool: str, **kw) -> None:
    path = CFG.audit_log
    if not path:
        return
    rec = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "pid": os.getpid(), "tool": tool, **kw}
    line = json.dumps(rec, ensure_ascii=False, default=str) + "\n"
    try:
        with _audit_lock:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            try:
                if os.path.getsize(path) > AUDIT_MAX_BYTES:
                    os.replace(path, path + ".1")
            except OSError:
                pass
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError as e:
        log(f"audit log write failed: {e}")


def _audit_args(name: str, args: dict) -> dict:
    if name == "bash":
        return {"command": str(args.get("command", ""))[:2000], "cwd": args.get("cwd") or CFG.root}
    if name == "search":
        return {"pattern": str(args.get("pattern", ""))[:200], "path": args.get("path") or CFG.root}
    return {"path": args.get("path")}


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
# 改完自动检查：语法 + 可用的快速检查工具，结果附在 write/edit 的返回里
# --------------------------------------------------------------------------- #
def _run_check(cmd: list, cwd: str):
    """返回 (退出码, 输出)；命令不存在返回 None"""
    if not shutil.which(cmd[0]):
        return None
    try:
        p = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           timeout=CHECK_TIMEOUT)
    except subprocess.TimeoutExpired:
        return 0, ""                       # 超时不当成错误，只是没检查完
    except OSError:
        return None
    return p.returncode, p.stdout.decode("utf-8", errors="replace")


def _check_file(path: str, text: str):
    """检查刚写入的文件。返回 (用到的检查列表, 问题列表)；不认识的文件类型返回 ([], [])。"""
    if not CFG.check:
        return [], []
    ext = os.path.splitext(path)[1].lower()
    first = text.split("\n", 1)[0] if text.startswith("#!") else ""
    cwd = os.path.dirname(path) or CFG.root
    used, problems = [], []
    if ext in (".py", ".pyw") or ("python" in first):
        used.append("python syntax")
        try:
            compile(text, path, "exec", dont_inherit=True)
        except SyntaxError as e:
            problems.append(f"line {e.lineno}, col {e.offset}: SyntaxError: {e.msg}")
        except ValueError as e:
            problems.append(f"ValueError: {e}")
        if not problems:
            r = _run_check(["ruff", "check", "--isolated", "--no-cache", "--quiet", "--output-format", "concise",
                            "--select", "E9,F63,F7,F82", path], cwd)
            if r is not None:
                used.append("ruff (syntax errors, undefined names)")
                if r[0] not in (0,) and r[1].strip():
                    problems += [ln.replace(path + ":", "line ") for ln in r[1].strip().splitlines()
                                 if ln.strip() and not ln.startswith("Found ")]
    elif ext == ".json":
        used.append("json")
        try:
            json.loads(text)
        except ValueError as e:
            problems.append(str(e))
    elif ext == ".toml":
        try:
            import tomllib
            used.append("toml")
            try:
                tomllib.loads(text)
            except tomllib.TOMLDecodeError as e:
                problems.append(str(e))
        except ImportError:
            pass
    elif ext in (".yaml", ".yml"):
        try:
            import yaml
            used.append("yaml")
            try:
                list(yaml.safe_load_all(text))
            except yaml.YAMLError as e:
                problems.append(str(e).replace("\n", " "))
        except ImportError:
            pass
    elif ext in (".xml", ".plist", ".svg", ".xib", ".storyboard"):
        import xml.etree.ElementTree as ET
        used.append("xml")
        try:
            ET.parse(path)
        except ET.ParseError as e:
            problems.append(str(e))
    elif ext in (".js", ".mjs", ".cjs"):
        r = _run_check(["node", "--check", path], cwd)
        if r is not None:
            used.append("node --check")
            if r[0] != 0:
                problems += [ln for ln in r[1].strip().splitlines() if ln.strip() and not ln.startswith("Node.js v")]
    elif ext in (".sh", ".bash") or first.endswith(("bash", "/sh")):
        r = _run_check(["bash", "-n", path], cwd)
        if r is not None:
            used.append("bash -n")
            if r[0] != 0:
                problems += [ln.replace(path + ": ", "") for ln in r[1].strip().splitlines() if ln.strip()]
    elif ext == ".zsh":
        r = _run_check(["zsh", "-n", path], cwd)
        if r is not None:
            used.append("zsh -n")
            if r[0] != 0:
                problems += r[1].strip().splitlines()
    elif ext == ".rb":
        r = _run_check(["ruby", "-c", path], cwd)
        if r is not None:
            used.append("ruby -c")
            if r[0] != 0:
                problems += [ln for ln in r[1].strip().splitlines() if ln.strip()]
    elif ext == ".go":
        r = _run_check(["gofmt", "-e", "-l", path], cwd)
        if r is not None:
            used.append("gofmt -e")
            if r[0] != 0:
                problems += r[1].strip().splitlines()
    elif ext == ".php":
        r = _run_check(["php", "-l", path], cwd)
        if r is not None:
            used.append("php -l")
            if r[0] != 0:
                problems += [ln for ln in r[1].strip().splitlines() if ln.strip() and "No syntax errors" not in ln]
    if len(problems) > CHECK_MAX_LINES:
        problems = problems[:CHECK_MAX_LINES] + [f"... ({len(problems) - CHECK_MAX_LINES} more)"]
    return used, problems


def _check_note(used: list, problems: list) -> str:
    if not used:
        return ""
    if not problems:
        return f"\n\n[Check passed: {', '.join(used)}]"
    lines = "\n".join("  " + _sanitize(p)[0][:300] for p in problems)
    return (f"\n\n[Check found problems ({', '.join(used)}). The file WAS written; fix these before moving on:]\n"
            + lines)


# --------------------------------------------------------------------------- #
# 项目规矩：第一次在某个目录工作时，把那里的 AGENTS.md / CLAUDE.md 等附在结果里
# --------------------------------------------------------------------------- #
_rules_shown: dict = {}          # 规矩文件真实路径 -> (修改时间, 上次附带的时间)
_rules_lock = threading.Lock()


def _rule_dirs(target: str) -> list:
    """从项目根目录的上级（最多到 home）一直到 target 所在目录，由外到内"""
    target = os.path.realpath(target)
    if os.path.isfile(target):
        target = os.path.dirname(target)
    root = next((os.path.realpath(r) for r in _all_roots()
                 if target == os.path.realpath(r) or target.startswith(os.path.realpath(r).rstrip(os.sep) + os.sep)),
                None)
    if root is None:
        return []
    home = os.path.realpath(os.path.expanduser("~"))
    dirs, d = [], target
    while True:                                   # target → root
        dirs.append(d)
        if d == root:
            break
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    d = os.path.dirname(root)                     # root 的上级，到 home 为止，最多 4 层
    for _ in range(4):
        if not d or not (d == home or d.startswith(home + os.sep)) or d == os.path.dirname(d):
            break
        dirs.append(d)
        if d == home:
            break
        d = os.path.dirname(d)
    return list(reversed(dirs))


def _rules_banner(target):
    """返回需要附带的规矩说明文本；没有新的（或都在 TTL 内附带过）返回空字符串"""
    if not CFG.rules or not target:
        return ""
    files = []
    g = os.path.expanduser(CFG.global_rules) if CFG.global_rules else ""
    if g and os.path.isfile(g):
        files.append(g)
    for d in _rule_dirs(target):
        for name in RULE_FILES:
            f = os.path.join(d, name)
            if os.path.isfile(f):
                files.append(f)
    now = time.time()
    parts, total = [], 0
    with _rules_lock:
        for f in files:
            rp = os.path.realpath(f)
            try:
                mtime = os.path.getmtime(rp)
            except OSError:
                continue
            prev = _rules_shown.get(rp)
            if prev and prev[0] == mtime and now - prev[1] < CFG.rules_ttl:
                continue
            try:
                with open(rp, "rb") as fh:
                    raw = fh.read(RULES_FILE_MAX + 1)
            except OSError:
                continue
            body = raw[:RULES_FILE_MAX].decode("utf-8", errors="replace").strip()
            if len(raw) > RULES_FILE_MAX:
                body += f"\n... (truncated; read {rp} for the rest)"
            if total + len(body) > RULES_TOTAL_MAX and parts:
                break
            total += len(body)
            parts.append(f"--- {rp} ---\n{body}")
            _rules_shown[rp] = (mtime, now)
    if not parts:
        return ""
    return ("[Project instructions found for this directory. Follow them for all work here; "
            "they take precedence over general habits.]\n" + "\n\n".join(parts))


def _rules_target(name: str, args: dict):
    try:
        if name in ("read", "write", "edit"):
            return resolve_path(args.get("path", ""))
        if name == "bash":
            return resolve_path(str(args["cwd"])) if args.get("cwd") else CFG.root
        if name == "search":
            return resolve_path(str(args["path"])) if args.get("path") else CFG.root
    except ToolError:
        return None
    return None


# --------------------------------------------------------------------------- #
# 搜索：rg（如果装了）→ git grep（在 git 仓库里）→ Python 遍历；都会跳过 .gitignore / node_modules
# --------------------------------------------------------------------------- #
def _rel(p: str) -> str:
    for r in _all_roots():
        rr = os.path.realpath(r)
        rp = os.path.realpath(p)
        if rp == rr:
            return "."
        if rp.startswith(rr.rstrip(os.sep) + os.sep):
            rel = os.path.relpath(rp, rr)
            return rel if r == CFG.root else rp
    return p


def _git_root(d: str):
    try:
        p = subprocess.run(["git", "-C", d, "rev-parse", "--show-toplevel"], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=5)
        return p.stdout.decode().strip() if p.returncode == 0 and p.stdout.strip() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _search_rg(pattern, target, glob, icase, literal, context, files_only):
    cmd = ["rg", "--line-number", "--no-heading", "--color=never", "--max-columns", "300", "--max-columns-preview",
           "--max-filesize", "2M", "-i" if icase else "-s"]
    if literal:
        cmd.append("-F")
    if context and not files_only:
        cmd += ["-C", str(context)]
    if files_only:
        cmd.append("-l")
    if glob:
        cmd += ["-g", glob]
    cmd += ["-e", pattern, "--", target]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if p.returncode == 2:
        raise ToolError("rg: " + p.stderr.decode("utf-8", errors="replace").strip()[:500])
    return p.stdout.decode("utf-8", errors="replace").splitlines()


def _search_git(pattern, target, groot, glob, icase, literal, context, files_only):
    d = target if os.path.isdir(target) else os.path.dirname(target)
    cmd = ["git", "-C", d, "-c", "grep.lineNumber=true", "grep", "-n", "-I", "--no-color", "--untracked",
           "-F" if literal else "-E"]
    if icase:
        cmd.append("-i")
    if context and not files_only:
        cmd += ["-C", str(context)]
    if files_only:
        cmd.append("-l")
    cmd += ["-e", pattern, "--"]
    if os.path.isfile(target):
        cmd.append(os.path.basename(target))
    else:
        cmd += [f":(glob)**/{glob}", f":(glob){glob}"] if glob else ["."]
        # 没被 .gitignore 忽略的依赖、构建目录也跳过（和 rg / Python 后端一致）
        cmd += [f":(exclude,glob)**/{d}/**" for d in sorted(SEARCH_IGNORE_DIRS)]
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if p.returncode not in (0, 1):
        raise ToolError("git grep: " + p.stderr.decode("utf-8", errors="replace").strip()[:500])
    out = []
    for ln in p.stdout.decode("utf-8", errors="replace").splitlines():
        if ln == "--":
            out.append(ln)
            continue
        # 输出里的文件名是相对 d 的，换成绝对路径再统一处理
        if files_only:
            out.append(os.path.join(d, ln))
        else:
            m = re.match(r"^(.*?)([:-])(\d+)([:-])(.*)$", ln)
            out.append(f"{os.path.join(d, m.group(1))}{m.group(2)}{m.group(3)}{m.group(4)}{m.group(5)}" if m else ln)
    return out


def _search_py(pattern, target, glob, icase, literal, context, files_only, limit):
    flags = re.IGNORECASE if icase else 0
    try:
        rx = re.compile(re.escape(pattern) if literal else pattern, flags)
    except re.error as e:
        raise ToolError(f"Invalid regex: {e}")
    if os.path.isfile(target):
        paths = [target]
    else:
        paths = []
        for dp, dns, fns in os.walk(target):
            dns[:] = sorted(x for x in dns if x not in SEARCH_IGNORE_DIRS and not x.startswith("."))
            for fn in sorted(fns):
                if glob and not fnmatch.fnmatch(fn, glob) and not fnmatch.fnmatch(
                        os.path.relpath(os.path.join(dp, fn), target), glob):
                    continue
                paths.append(os.path.join(dp, fn))
    out, hits = [], 0
    for fp in paths:
        try:
            if os.path.getsize(fp) > 2 * 1024 * 1024:
                continue
            with open(fp, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            continue
        dec = _decode_text(raw)
        lines = (dec[0] if dec else raw.decode("utf-8", errors="replace")).splitlines()
        matched = [i for i, ln in enumerate(lines) if rx.search(ln)]
        if not matched:
            continue
        if files_only:
            out.append(fp)
            hits += 1
        else:
            shown = set()
            for i in matched:
                lo, hi = max(0, i - context), min(len(lines), i + context + 1)
                if context and out and lo not in shown and shown:
                    out.append("--")
                for j in range(lo, hi):
                    if j in shown:
                        continue
                    shown.add(j)
                    out.append(f"{fp}{':' if j == i or j in matched else '-'}{j + 1}{':' if j in matched else '-'}{lines[j]}")
                hits += 1
        if hits >= limit + 1:
            break
    return out


def tool_search(args: dict) -> list:
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ToolError("pattern (non-empty string) is required")
    target = resolve_path(args.get("path") or CFG.root)
    if not os.path.exists(target):
        raise ToolError(f"Path not found: {target}")
    glob = (args.get("glob") or "").strip() or None
    literal = bool(args.get("literal"))
    files_only = bool(args.get("files_only"))
    icase = args.get("ignore_case")
    if icase is None:                       # smart case：全小写时忽略大小写
        icase = pattern == pattern.lower()
    try:
        context = max(0, min(int(args.get("context") or 0), 5))
        limit = max(1, min(int(args.get("max_results") or 100), SEARCH_MAX_RESULTS))
    except (TypeError, ValueError):
        raise ToolError("context and max_results must be integers")
    if shutil.which("rg"):
        backend, lines = "rg", _search_rg(pattern, target, glob, icase, literal, context, files_only)
    else:
        groot = _git_root(target if os.path.isdir(target) else os.path.dirname(target))
        if groot:
            backend, lines = "git grep", _search_git(pattern, target, groot, glob, icase, literal, context, files_only)
        else:
            backend, lines = "python", _search_py(pattern, target, glob, icase, literal, context, files_only, limit)
    # 统计并截断：files_only 时每行一个文件；否则按 "路径:行号:" 的匹配行计数（上下文行用 "-" 分隔）
    out, hits, files = [], 0, set()
    match_rx = re.compile(r"^(.*?):(\d+):")
    ctx_rx = re.compile(r"^(.*?)-(\d+)-")
    truncated = False
    for ln in lines:
        if files_only:
            if hits >= limit:
                truncated = True
                break
            out.append(_rel(ln))
            hits += 1
            continue
        if ln == "--":
            out.append(ln)
            continue
        m = match_rx.match(ln)
        if m and os.path.exists(m.group(1)):
            if hits >= limit:
                truncated = True
                break
            hits += 1
            files.add(m.group(1))
            out.append(f"{_rel(m.group(1))}:{m.group(2)}:{ln[m.end():]}")
            continue
        m = ctx_rx.match(ln)
        if m and os.path.exists(m.group(1)):
            out.append(f"{_rel(m.group(1))}-{m.group(2)}-{ln[m.end():]}")
        else:
            out.append(ln)
    while out and out[-1] == "--":
        out.pop()
    if not hits:
        return [{"type": "text", "text": f"No matches for {pattern!r} in {_rel(target)} (backend: {backend})."}]
    body = "\n".join(out)
    body, _ = _sanitize(body)
    body = _clip_bytes(body, MAX_OUTPUT_BYTES)
    if files_only:
        head = f"{hits}{'+' if truncated else ''} file(s) match {pattern!r} (backend: {backend})"
    else:
        head = f"{hits}{'+' if truncated else ''} match(es) in {len(files)} file(s) for {pattern!r} (backend: {backend})"
    tail = (f"\n\n[Showing the first {limit} results. Narrow the search with path or glob, or raise max_results.]"
            if truncated else "")
    return [{"type": "text", "text": head + "\n" + body + tail}]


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
    used, problems = _check_file(path, content)
    audit("write", path=path, bytes=len(data), created=not existed, encoding=_encoding_label(enc, bom), ok=True,
          check=("fail" if problems else "ok") if used else None)
    n_lines = content.count("\n") + (1 if content and not content.endswith("\n") else 0)
    verb = "Overwrote" if existed else "Created"
    note = "" if (enc == "utf-8" and not bom) else f", kept encoding {_encoding_label(enc, bom)}"
    return [{"type": "text", "text": f"{verb} {path} ({len(data)} bytes, {n_lines} lines{note})"
             + _check_note(used, problems)}]


MAX_EDITS = 50


def _close_hint(old: str, content: str) -> str:
    first = old.strip().splitlines()[0].strip() if old.strip() else ""
    if not first:
        return ""
    cand = [ln.strip() for ln in content.splitlines()]
    close = difflib.get_close_matches(first, cand, n=3, cutoff=0.6)
    return ("\nClosest lines in file:\n" + "\n".join(f"  {c}" for c in close)) if close else ""


def _edit_list(args: dict) -> tuple:
    """返回 ([(oldText, newText)], 是否多处模式)。兼容单处的 oldText/newText 和多处的 edits。"""
    edits = args.get("edits")
    # 有的客户端会把 schema 里的字段都补上空字符串；和 edits 一起出现时，空的 oldText/newText 当作没传
    has_single = args.get("oldText") not in (None, "") or (edits is None and args.get("newText") is not None) \
        or (edits is not None and args.get("newText") not in (None, ""))
    if edits is None:
        old, new = args.get("oldText"), args.get("newText")
        if not isinstance(old, str) or old == "":
            raise ToolError("oldText (non-empty string) is required, or pass `edits` to change several places")
        if not isinstance(new, str):
            raise ToolError("newText (string) is required")
        return [(old, new)], False
    if has_single:
        raise ToolError("Pass either oldText/newText or edits, not both. Put every change into `edits`.")
    if not isinstance(edits, list) or not edits:
        raise ToolError("edits must be a non-empty list of {oldText, newText}")
    if len(edits) > MAX_EDITS:
        raise ToolError(f"Too many edits ({len(edits)}); at most {MAX_EDITS} per call. Split them or use write.")
    out = []
    for i, e in enumerate(edits, 1):
        if not isinstance(e, dict):
            raise ToolError(f"edits[{i}] must be an object with oldText and newText")
        old, new = e.get("oldText"), e.get("newText")
        if not isinstance(old, str) or old == "":
            raise ToolError(f"edits[{i}].oldText (non-empty string) is required")
        if not isinstance(new, str):
            raise ToolError(f"edits[{i}].newText (string) is required")
        out.append((old, new))
    return out, True


def tool_edit(args: dict) -> list:
    path = resolve_path(args.get("path", ""))
    edits, multi = _edit_list(args)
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
    crlf = "\r\n" in content

    # 所有改动都在原文上定位：先全部检查，任何一处不通过就整体拒绝，文件不动
    spans = []                      # (start, end, newText, 序号)
    problems = []
    for i, (old, new) in enumerate(edits, 1):
        tag = f"edits[{i}]: " if multi else ""
        if crlf and "\r\n" not in old and "\n" in old:   # 文件是 CRLF 而模型给的是 LF 时，自动对齐换行符
            old = old.replace("\n", "\r\n")
            new = new.replace("\n", "\r\n")
        if old == new:
            problems.append(f"{tag}oldText and newText are identical; nothing to change.")
            continue
        count = content.count(old)
        if count == 0:
            problems.append(
                f"{tag}Could not find oldText in {path}. It must match exactly, including whitespace "
                f"and indentation. Read the file again and copy the exact text.{_close_hint(old, content)}")
            continue
        if count > 1:
            problems.append(
                f"{tag}Found {count} occurrences of oldText in {path}. Include more surrounding "
                f"context so it matches exactly one location.")
            continue
        pos = content.index(old)
        spans.append((pos, pos + len(old), new, i))
    spans.sort()
    for (s1, e1, _, i1), (s2, e2, _, i2) in zip(spans, spans[1:]):
        if s2 < e1:
            problems.append(f"edits[{i1}] and edits[{i2}] overlap in the file. Merge them into one edit.")
    if problems:
        head = (f"No changes were written: {len(problems)} of {len(edits)} edit(s) failed. "
                f"Fix them and send all edits again.\n" if multi else "")
        raise ToolError(head + "\n".join(problems))

    parts, last = [], 0
    for st, en, new, _ in spans:
        parts.append(content[last:st])
        parts.append(new)
        last = en
    parts.append(content[last:])
    updated = "".join(parts)
    _atomic_write(path, _encode_text(updated, enc, bom, path))

    # 生成 diff，方便模型和用户确认改动
    lines = [content[:st].count("\n") + 1 for st, _, _, _ in spans]
    used, problems = _check_file(path, updated)
    audit("edit", path=path, line=lines[0], edits=len(spans), lines=lines,
          encoding=_encoding_label(enc, bom), ok=True, check=("fail" if problems else "ok") if used else None)
    diff = list(difflib.unified_diff(
        content.splitlines(), updated.splitlines(),
        fromfile=f"a/{os.path.basename(path)}", tofile=f"b/{os.path.basename(path)}",
        n=3, lineterm=""))
    if len(diff) > 200:
        diff = diff[:200] + [f"... ({len(diff) - 200} more diff lines)"]
    enc_note = "" if (enc == "utf-8" and not bom) else f" Kept encoding {_encoding_label(enc, bom)}."
    if len(spans) == 1:
        summary = f"Edited {path} (change starts at line {lines[0]})."
    else:
        summary = f"Edited {path}: applied {len(spans)} edits (lines {', '.join(map(str, lines))})."
    text = f"{summary}{enc_note}\n" + "\n".join(diff)
    note = _check_note(used, problems)
    return [{"type": "text", "text": _clip_bytes(text, MAX_OUTPUT_BYTES - len(note.encode("utf-8"))) + note}]


_running: dict = {}            # request id -> Popen，用于取消
_running_lock = threading.Lock()
_inflight: set = set()         # 正在执行的 tools/call 请求 id
_cancelled: set = set()        # 已被客户端取消的请求 id（不再回复）
_workers: set = set()          # 正在执行的工作线程，断开时等待它们结束
_workers_lock = threading.Lock()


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


# --------------------------------------------------------------------------- #
# bash 输出清理：去掉终端控制字符，识别二进制输出
# 原样返回 NUL、ANSI 转义等控制字符，会让模型读到乱码，也可能让 MCP 客户端处理结果失败
# --------------------------------------------------------------------------- #
_ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"              # CSI：颜色、光标移动、清屏
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"    # OSC：窗口标题、超链接
    r"|\x1b[PX^_][^\x1b]*\x1b\\"             # DCS/SOS/PM/APC
    r"|\x1b[@-Z\\-_]")                       # 其他两字节转义
_OVERSTRIKE_RE = re.compile(r".\x08")          # man 页面的加粗/下划线：x\bx、_\bx
_CTRL_RE = re.compile(r"[\x01-\x08\x0b\x0c\x0e-\x1f\x7f\x80-\x9f]")
_BINARY_SAMPLE = 8192
_BINARY_RATIO = 0.10
_BINARY_MIN = 256                  # 太短的输出不做二进制判断，按文本清理


def _log_sample(path: str) -> bytes:
    """日志开头和结尾各取一段，用来判断是不是二进制输出"""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(_BINARY_SAMPLE)
        if size <= 2 * _BINARY_SAMPLE:
            return head + f.read()
        f.seek(size - _BINARY_SAMPLE)
        return head + f.read()


def _looks_binary(sample: bytes) -> bool:
    """NUL、非文本控制字节、无效 UTF-8 合计超过 10% 时视为二进制（如 cat 了一个可执行文件或图片）"""
    if len(sample) < _BINARY_MIN:
        return False
    bad = sum(1 for b in sample if b < 0x20 and b not in (0x09, 0x0a, 0x0c, 0x0d, 0x1b) or b == 0x7f)
    bad += sample.decode("utf-8", errors="replace").count("\ufffd")
    return bad / len(sample) > _BINARY_RATIO


def _sanitize(text: str) -> tuple:
    """返回 (清理后的文本, 去掉的控制字符数)。ANSI 颜色等转义序列静默去掉，不计入。"""
    text = text.replace("\r\n", "\n")
    text = _ANSI_RE.sub("", text)
    if "\r" in text:                     # 进度条：一行里用 \r 反复覆盖，只保留最后显示的内容
        out = []
        for line in text.split("\n"):
            if "\r" in line:
                parts = [x for x in line.split("\r") if x]
                line = parts[-1] if parts else ""
            out.append(line)
        text = "\n".join(out)
    while "\x08" in text:
        new = _OVERSTRIKE_RE.sub("", text, count=0)
        if new == text:
            break
        text = new
    nul = text.count("\x00")
    text = text.replace("\x00", "\u2400")    # NUL 显示成 ␀（如 find -print0 的分隔符）
    text, removed = _CTRL_RE.subn("", text)
    return text, removed + nul


def tool_bash(args: dict, request_id=None) -> tuple:
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ToolError("command is required")
    timeout = args.get("timeout")
    if timeout in (None, "", 0):
        timeout = CFG.bash_timeout
    else:
        timeout = float(timeout)
    cwd = CFG.root
    if args.get("cwd"):
        cwd = resolve_path(str(args.get("cwd")))
        if not os.path.isdir(cwd):
            raise ToolError(f"cwd is not a directory: {cwd}")

    # 输出直接写到日志文件而不是管道：
    # 1) shell 退出就返回，不会被仍在运行的后台进程（cmd &）卡住；
    # 2) 输出再大也不占内存，只读尾部返回给模型。
    os.makedirs(LOG_DIR, exist_ok=True)
    fd, log_path = tempfile.mkstemp(prefix="bash-", suffix=".log", dir=LOG_DIR)
    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(
            [CFG.shell, "-c", command],
            cwd=cwd,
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

    notes = []
    if _looks_binary(_log_sample(log_path)):
        size = os.path.getsize(log_path)
        text = (f"(Output looks like binary data, {size} bytes; not shown.) Full output saved to {log_path}. "
                f"Inspect it with `file {log_path}` or `xxd {log_path} | head`, or redirect binary output to a file.")
    else:
        text, total_lines, truncated = _read_log_tail(log_path)
        if not truncated:
            try:
                os.unlink(log_path)
            except OSError:
                pass
        text, removed = _sanitize(text)
        if truncated:
            notes.append(f"Output truncated to the last part ({total_lines} lines total). "
                         f"Full output saved to {log_path}")
        if removed:
            notes.append(f"{removed} control character(s) removed or shown as \u2400 (NUL).")
    if not text.strip():
        text = "(no output)"
    if timed_out:
        notes.append(f"Command timed out after {timeout:g}s and was killed.")
    elif proc.returncode not in (0, None):
        notes.append(f"Command exited with code {proc.returncode}.")
    if notes:
        text += "\n\n[" + " ".join(notes) + "]"
    is_error = timed_out or (proc.returncode not in (0, None))
    audit("bash", command=command[:2000], cwd=cwd, exit=proc.returncode, timed_out=timed_out,
          ms=round((time.monotonic() - t0) * 1000), ok=not is_error)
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
            "New files are UTF-8; overwriting keeps the existing file's encoding. "
            "The file is checked afterwards (syntax; ruff/node when available) and problems are reported in the result."),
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
            "and must be unique in the file. Use this for precise, surgical edits. "
            "To change several places in one file, pass `edits` (a list of {oldText, newText}) instead of "
            "oldText/newText: every oldText is matched against the original file, edits must not overlap, "
            "and they are applied together in one write. If any edit fails, nothing is written. "
            "The file is checked afterwards (syntax; ruff/node when available) and problems are reported in the result."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to the file to edit (relative or absolute)"},
                "oldText": {"type": "string", "description": "Exact text to find and replace (must match exactly). "
                            "Omit when using edits."},
                "newText": {"type": "string", "description": "New text to replace the old text with. Omit when using edits."},
                "edits": {
                    "type": "array",
                    "description": f"Several replacements in the same file, applied together (max {MAX_EDITS}).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "oldText": {"type": "string", "description": "Exact text to find (unique in the original file)"},
                            "newText": {"type": "string", "description": "Replacement text"},
                        },
                        "required": ["oldText", "newText"],
                    },
                    "minItems": 1,
                    "maxItems": MAX_EDITS,
                },
            },
            "required": ["path"],
        },
        "annotations": {"title": "Edit file", "destructiveHint": True},
    },
    {
        "name": "search",
        "description": (
            "Search file contents with a regular expression (or a literal string). Respects .gitignore and skips "
            "node_modules, build output and binary files. Returns file:line:text, paths relative to the project root. "
            "Prefer this over grep/find in bash: results are smaller and more precise. "
            "Smart case: an all-lowercase pattern is case-insensitive."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regular expression to search for (or a literal string with literal=true)"},
                "path": {"type": "string", "description": "File or directory to search (relative or absolute). Defaults to the project root."},
                "glob": {"type": "string", "description": "Only search files matching this glob, e.g. *.py or src/**/*.ts"},
                "literal": {"type": "boolean", "description": "Treat pattern as a plain string, not a regex"},
                "ignore_case": {"type": "boolean", "description": "Force case-insensitive (true) or case-sensitive (false)"},
                "context": {"type": "integer", "description": "Lines of context around each match (0-5)"},
                "files_only": {"type": "boolean", "description": "Only list matching file paths"},
                "max_results": {"type": "integer", "description": f"Maximum matches to return (default 100, max {SEARCH_MAX_RESULTS})"},
            },
            "required": ["pattern"],
        },
        "annotations": {"title": "Search code", "readOnlyHint": True},
    },
    {
        "name": "bash",
        "description": (
            "Execute a bash command in the project root directory (or `cwd`). Returns combined stdout and stderr "
            "(tail-truncated to 2000 lines / 50KB; full output saved to a temp file). "
            "Returns when the shell exits; background jobs (cmd &) keep running. "
            "Optionally provide a timeout in seconds."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Bash command to execute"},
                "timeout": {"type": "number", "description": "Timeout in seconds (optional)"},
                "cwd": {"type": "string", "description": "Working directory (optional): absolute, or relative to the "
                        "primary project root. Defaults to the primary project root."},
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
        elif name == "search":
            content, is_error = tool_search(args), False
        else:
            return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
        if name in ("read", "search"):
            audit(name, **_audit_args(name, args), ok=True)
        banner = _rules_banner(_rules_target(name, args))
        if banner:
            content = [{"type": "text", "text": banner}] + list(content)
        return {"content": content, "isError": is_error}
    except ToolError as e:
        if name in AUDITED_TOOLS:
            # 只记第一行：后面的提示（如 edit 的“最相近的行”）含文件内容
            audit(name, **_audit_args(name, args), ok=False, error=str(e).splitlines()[0][:300] if str(e) else "")
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception as e:  # 兜底，避免整个服务崩掉
        log(traceback.format_exc())
        if name in AUDITED_TOOLS:
            audit(name, **_audit_args(name, args), ok=False, error=f"{type(e).__name__}: {e}".splitlines()[0][:300])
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
        try:
            sys.stdout.write(data)
            sys.stdout.flush()
        except (BrokenPipeError, OSError, ValueError):   # 客户端已断开
            pass


def reply(req_id, result=None, error=None) -> None:
    msg = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    send(msg)


def _initialize_result(params: dict) -> dict:
    client_ver = params.get("protocolVersion")
    ver = client_ver if client_ver in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
    return {
        "protocolVersion": ver,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "instructions": SERVER_INSTRUCTIONS + _roots_text(),
    }


_SIMPLE_RESULTS = {"ping": {}, "resources/list": {"resources": []},
                   "resources/templates/list": {"resourceTemplates": []}, "prompts/list": {"prompts": []}}


def handle(msg: dict) -> None:
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method is None:          # 客户端发来的 response，忽略
        return

    if method == "initialize":
        reply(req_id, _initialize_result(params))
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
            try:
                result = call_tool(name, args, req_id)
                with _running_lock:
                    cancelled = req_id in _cancelled
                    _cancelled.discard(req_id)
                    _inflight.discard(req_id)
                if not cancelled:          # MCP 规范：已取消的请求不再回复
                    reply(req_id, result)
            finally:
                with _workers_lock:
                    _workers.discard(threading.current_thread())

        t = threading.Thread(target=worker, daemon=True)
        with _running_lock:
            _inflight.add(req_id)
        with _workers_lock:
            _workers.add(t)
        t.start()
    elif method == "notifications/cancelled":
        rid = params.get("requestId")
        with _running_lock:
            if rid in _inflight:
                _cancelled.add(rid)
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


def _roots_text() -> str:
    text = f"\nProject root: {CFG.root}"
    others = _all_roots()[1:]
    if others:
        text += "\nOther project roots (use absolute paths, or bash cwd): " + ", ".join(others)
    return text


def _drain() -> None:
    """客户端断开（stdin 结束）或收到 SIGTERM 后，等待正在执行的调用完成，最多 shutdown_grace 秒；
    超时后结束仍在运行的命令。避免命令或文件写入执行到一半被丢掉。"""
    with _workers_lock:
        pending = list(_workers)
    if not pending:
        return
    log(f"shutting down; waiting up to {CFG.shutdown_grace:g}s for {len(pending)} running call(s)")
    deadline = time.monotonic() + CFG.shutdown_grace
    for t in pending:
        t.join(max(0.0, deadline - time.monotonic()))
    with _running_lock:
        procs = list(_running.values())
    for p in procs:
        log(f"grace period over; killing pid {p.pid}")
        _kill_tree(p)
    for t in pending:              # 给被结束的调用一点时间写完审计日志
        t.join(1.0)


def serve() -> None:
    log(f"starting v{SERVER_VERSION}; roots={_all_roots()}; restrict={CFG.restrict}; "
        f"bash_timeout={CFG.bash_timeout}; audit={CFG.audit_log or 'off'}; LANG={os.environ.get('LANG', '')}")
    try:
        _serve_loop()
    finally:
        _drain()


def _serve_loop() -> None:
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
# Streamable HTTP 传输（远程 MCP）：POST 发 JSON-RPC，直接返回 JSON；不提供 SSE 推送
# --------------------------------------------------------------------------- #
HTTP_MAX_BODY = 20 * 1024 * 1024
HTTP_SESSION_TTL = 7 * 24 * 3600
_http_sessions: dict = {}         # Mcp-Session-Id -> 最近一次使用时间
_http_lock = threading.Lock()


def _http_session_new() -> str:
    sid = uuid.uuid4().hex
    now = time.time()
    with _http_lock:
        for k in [k for k, t in _http_sessions.items() if now - t > HTTP_SESSION_TTL]:
            del _http_sessions[k]
        _http_sessions[sid] = now
    return sid


def _http_session_touch(sid: str) -> bool:
    with _http_lock:
        if sid not in _http_sessions:
            return False
        _http_sessions[sid] = time.time()
        return True


def _http_dispatch(msg, sid: str):
    """处理一条 JSON-RPC 消息，返回响应对象；通知、已取消的请求返回 None"""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    method, req_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method is None:                       # 客户端发来的 response
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    if method == "initialize":
        return ok(_initialize_result(params))
    if method in _SIMPLE_RESULTS:
        return ok(_SIMPLE_RESULTS[method]) if req_id is not None else None
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        key = f"{sid}:{req_id}"              # 不同会话的请求 id 会重复，加上会话前缀
        me = threading.current_thread()
        with _running_lock:
            _inflight.add(key)
        with _workers_lock:
            _workers.add(me)
        try:
            result = call_tool(params.get("name"), params.get("arguments") or {}, key)
        finally:
            with _workers_lock:
                _workers.discard(me)
        with _running_lock:
            cancelled = key in _cancelled
            _cancelled.discard(key)
            _inflight.discard(key)
        return None if cancelled else ok(result)
    if method == "notifications/cancelled":
        key = f"{sid}:{params.get('requestId')}"
        with _running_lock:
            if key in _inflight:
                _cancelled.add(key)
            proc = _running.get(key)
        if proc:
            log(f"cancel request {key}")
            _kill_tree(proc)
        return None
    if method.startswith("notifications/") or method == "initialized":
        return None
    if req_id is None:
        return None
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


class _MCPHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"pi-tools-mcp/{SERVER_VERSION}"
    sys_version = ""

    def log_message(self, fmt, *args):       # 只记方法、路径、状态码，不记请求头（里面有令牌）
        log("http " + (fmt % args))

    def parse_request(self):
        # 同一个处理器对象会处理一条长连接上的多个请求，每个新请求都要重置“请求体已读”标记
        self._body_done = False
        return super().parse_request()

    def _drain_body(self):
        """回复前把还没读的请求体读掉。长连接（比如 Caddy 复用的上游连接）里残留的请求体会被当成下一个请求的开头，
        导致后面的正常请求解析失败；读不掉的（太大、分块传输、长度不合法）就在回复后关闭连接。"""
        if getattr(self, "_body_done", False):
            return
        self._body_done = True
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self.close_connection = True
            return
        if n < 0 or n > HTTP_MAX_BODY:
            self.close_connection = True
        elif n:
            self.rfile.read(n)

    def _read_body(self):
        """读取请求体；返回 bytes，长度不合法或太大时返回 None（调用方回 413，并关闭连接）"""
        self._body_done = True
        if self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return None
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        if n < 0 or n > HTTP_MAX_BODY:
            self.close_connection = True
            return None
        return self.rfile.read(n) if n else b""

    def _reply(self, code, obj=None, headers=None):
        self._drain_body()
        body = b"" if obj is None else json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _path(self):
        return self.path.split("?", 1)[0].rstrip("/") or "/"

    def _guard(self) -> bool:
        """校验路径、Origin（防 DNS 重绑定）和令牌；不通过时已回复错误"""
        if self._path() != CFG.http_path.rstrip("/"):
            self._reply(404, {"error": "not found"})
            return False
        origin = self.headers.get("Origin")
        if origin and origin not in CFG.allowed_origins:
            self._reply(403, {"error": "origin not allowed"})
            return False
        if CFG.token:
            auth = self.headers.get("Authorization", "")
            given = auth[7:].strip() if auth.lower().startswith("bearer ") else self.headers.get("X-API-Key", "")
            if not given or not hmac.compare_digest(given.encode(), CFG.token.encode()):
                self._reply(401, {"error": "unauthorized"}, {"WWW-Authenticate": 'Bearer realm="pi-tools-mcp"'})
                return False
        return True

    def do_GET(self):
        if self._path() == "/healthz":
            self._reply(200, {"status": "ok", "server": SERVER_NAME, "version": SERVER_VERSION})
            return
        if self._guard():
            self._reply(405, {"error": "SSE stream not supported; use POST"}, {"Allow": "POST, DELETE"})

    def do_DELETE(self):
        if not self._guard():
            return
        sid = self.headers.get("Mcp-Session-Id", "")
        with _http_lock:
            existed = _http_sessions.pop(sid, None) is not None
        self._reply(200 if existed else 404, None if existed else {"error": "unknown session"})

    def do_POST(self):
        if not self._guard():
            return
        raw = self._read_body()
        if raw is None:
            self._reply(413, {"error": "request too large or unsupported transfer encoding"})
            return
        try:
            msg = json.loads(raw.decode("utf-8"))
        except Exception as e:
            self._reply(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}})
            return
        batch = isinstance(msg, list)
        msgs = msg if batch else [msg]
        headers = {}
        if any(isinstance(m, dict) and m.get("method") == "initialize" for m in msgs):
            sid = _http_session_new()
            headers["Mcp-Session-Id"] = sid
        else:
            sid = self.headers.get("Mcp-Session-Id", "")
            if sid and not _http_session_touch(sid):
                # 会话不存在（比如服务重启过）：按规范返回 404，客户端会重新 initialize
                self._reply(404, {"jsonrpc": "2.0", "id": None, "error": {"code": -32001, "message": "Session not found"}})
                return
            sid = sid or "-"
        out = []
        for m in msgs:
            try:
                r = _http_dispatch(m, sid)
            except Exception as e:
                log(traceback.format_exc())
                r = {"jsonrpc": "2.0", "id": m.get("id") if isinstance(m, dict) else None,
                     "error": {"code": -32603, "message": str(e)}}
            if r is not None:
                out.append(r)
        if not out:
            self._reply(202, None, headers)
        else:
            self._reply(200, out if batch else out[0], headers)


class _HTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _make_http_server(host: str, port: int):
    return _HTTPServer((host, port), _MCPHandler)


def serve_http() -> None:
    host, _, port = CFG.http.rpartition(":")
    host = host.strip("[]") or "127.0.0.1"
    httpd = _make_http_server(host, int(port))
    log(f"starting v{SERVER_VERSION} (Streamable HTTP) on http://{host}:{httpd.server_address[1]}{CFG.http_path}; "
        f"roots={_all_roots()}; restrict={CFG.restrict}; token={'set' if CFG.token else 'NONE'}; "
        f"audit={CFG.audit_log or 'off'}")
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        _drain()


# --------------------------------------------------------------------------- #
# 自检
# --------------------------------------------------------------------------- #
def selftest() -> int:
    tmp = tempfile.mkdtemp(prefix="pi-mcp-test-")
    CFG.root = os.path.realpath(tmp)
    CFG.roots = [CFG.root]
    audit_dir = tempfile.mkdtemp(prefix="pi-mcp-audit-")
    CFG.audit_log = os.path.join(audit_dir, "audit.log")
    CFG.global_rules = ""
    CFG.check, CFG.rules = True, True
    _rules_shown.clear()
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

    # 一次改多处
    call_tool("write", {"path": "multi.py", "content": "A = 1\nB = 2\n\ndef f():\n    return A + B\n\nC = 3\n"})
    r = call_tool("edit", {"path": "multi.py", "edits": [
        {"oldText": "C = 3", "newText": "C = 30"},
        {"oldText": "A = 1", "newText": "A = 10"},
        {"oldText": "    return A + B", "newText": "    return A + B + C"}]})
    check("multi edit", r, extra=raw("multi.py") == b"A = 10\nB = 2\n\ndef f():\n    return A + B + C\n\nC = 30\n"
          and "applied 3 edits (lines 1, 5, 7)" in r["content"][0]["text"])
    before = raw("multi.py")
    r = call_tool("edit", {"path": "multi.py", "edits": [
        {"oldText": "B = 2", "newText": "B = 20"}, {"oldText": "nope", "newText": "x"}]})
    check("multi edit all-or-nothing", r, True, extra=raw("multi.py") == before
          and "1 of 2 edit(s) failed" in r["content"][0]["text"] and "edits[2]" in r["content"][0]["text"])
    r = call_tool("edit", {"path": "multi.py", "edits": [
        {"oldText": "A = 10\nB = 2", "newText": "x"}, {"oldText": "B = 2\n", "newText": "y"}]})
    check("multi edit overlap refused", r, True, extra=raw("multi.py") == before and "overlap" in r["content"][0]["text"])
    r = call_tool("edit", {"path": "multi.py", "edits": [{"oldText": "B = 2", "newText": "B = A"},
                                                           {"oldText": "A = 10", "newText": "A = B"}]})
    check("multi edit matches original text", r, extra=raw("multi.py").startswith(b"A = B\nB = A\n"))
    check("edit rejects both forms", call_tool("edit", {"path": "multi.py", "oldText": "A", "newText": "Z",
                                                          "edits": [{"oldText": "B", "newText": "Y"}]}), True)
    r = call_tool("edit", {"path": "multi.py", "oldText": "", "newText": "",
                           "edits": [{"oldText": "B = A", "newText": "B = 1"}]})
    check("edits with empty oldText/newText placeholders", r, extra=b"B = 1" in raw("multi.py"))
    put("crlf.txt", b"one\r\ntwo\r\nthree\r\n")
    call_tool("edit", {"path": "crlf.txt", "edits": [{"oldText": "one\ntwo", "newText": "1\n2"},
                                                       {"oldText": "three", "newText": "3"}]})
    check("multi edit CRLF", {"isError": False, "content": [{}]}, extra=raw("crlf.txt") == b"1\r\n2\r\n3\r\n")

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
    r = call_tool("bash", {"command": r"printf '\033[1;31mred\033[0m \033]0;title\007ok\n'"})
    check("bash strips ANSI escapes", r, extra=r["content"][0]["text"].rstrip("\n") == "red ok")
    r = call_tool("bash", {"command": r"printf 'dl 10%%\rdl 55%%\rdl 100%%\r\ndone\r\n'"})
    check("bash collapses \\r progress", r, extra=r["content"][0]["text"].rstrip("\n") == "dl 100%\ndone")
    r = call_tool("bash", {"command": r"printf 'a\000b\001c\bd B\bBo\bold\n'"})
    t = r["content"][0]["text"]
    check("bash removes control chars", r, extra=t.startswith("a\u2400bd Bold") and "removed" in t, detail=t[:60])
    r = call_tool("bash", {"command": "head -c 20000 /bin/ls; echo"})
    t = r["content"][0]["text"]
    saved = t.split("Full output saved to ", 1)[1].split(". ", 1)[0] if "Full output saved to " in t else ""
    check("bash binary output not shown", r, extra=t.startswith("(Output looks like binary") and os.path.isfile(saved)
          and os.path.getsize(saved) >= 20000, detail=t[:70])
    if saved and os.path.isfile(saved):
        os.unlink(saved)
    r = call_tool("bash", {"command": "printf '车辆测试\\n中文输出不受影响\\n'"})
    check("bash keeps CJK text", r, extra=r["content"][0]["text"].rstrip("\n") == "车辆测试\n中文输出不受影响")
    r = call_tool("bash", {"command": "printf '车辆' | wc -m"})
    check("bash UTF-8 locale", r, extra=r["content"][0]["text"].strip() == "2",
          detail=f"wc -m 车辆 = {r['content'][0]['text'].strip()}, LANG={os.environ.get('LANG', '')}")

    # restrict
    CFG.restrict = True
    check("restrict blocks outside root", call_tool("read", {"path": "/etc/hosts"}), True)

    # 多个项目目录 + bash cwd
    other = os.path.realpath(tempfile.mkdtemp(prefix="pi-mcp-test2-"))
    CFG.roots = [CFG.root, other]
    check("restrict allows second root", call_tool("write", {"path": os.path.join(other, "b.txt"), "content": "second root\n"}))
    r = call_tool("bash", {"command": "pwd && cat b.txt", "cwd": other})
    check("bash cwd", r, extra=r["content"][0]["text"].startswith(other) and "second root" in r["content"][0]["text"])
    r = call_tool("bash", {"command": "pwd", "cwd": "src"})
    check("bash cwd relative to primary root", r,
          extra=r["content"][0]["text"].strip() == os.path.join(CFG.root, "src"))
    check("bash cwd outside roots denied", call_tool("bash", {"command": "pwd", "cwd": "/"}), True)
    CFG.restrict = False
    CFG.roots = [CFG.root]

    # 审计日志
    with open(CFG.audit_log, encoding="utf-8") as f:
        recs = [json.loads(x) for x in f]
    logged = {x["tool"] for x in recs} & {"write", "edit", "bash"}
    multi_logged = any(x["tool"] == "edit" and x.get("edits") == 3 and x.get("lines") == [1, 5, 7] for x in recs)
    has_exit = any(x["tool"] == "bash" and x.get("command") == "exit 3" and x.get("exit") == 3 for x in recs)
    denied = any(x["tool"] == "bash" and x.get("ok") is False and x.get("cwd") == "/" for x in recs)
    no_content = not any("hello pi" in json.dumps(x, ensure_ascii=False) or "content" in x for x in recs)
    check("audit log", {"isError": False, "content": [{}]},
          extra=logged == {"write", "edit", "bash"} and has_exit and denied and no_content and multi_logged,
          detail=f"{len(recs)} records, tools={sorted(logged)}")

    # 改完自动检查
    r = call_tool("write", {"path": "chk/bad.py", "content": "def f(:\n    return 1\n"})
    t = r["content"][0]["text"]
    check("check reports python syntax error (file still written)", r,
          extra="Check found problems" in t and "line 1" in t and os.path.exists(os.path.join(CFG.root, "chk/bad.py")),
          detail=t.splitlines()[-1][:80])
    r = call_tool("write", {"path": "chk/good.py", "content": "def f():\n    return 1\n"})
    check("check passes valid python", r, extra="[Check passed: python syntax" in r["content"][0]["text"])
    if shutil.which("ruff"):
        r = call_tool("write", {"path": "chk/undef.py", "content": "def f():\n    return missing_name\n"})
        check("ruff reports undefined name", r, extra="F821" in r["content"][0]["text"])
    call_tool("write", {"path": "chk/a.json", "content": '{"a": 1}\n'})
    r = call_tool("edit", {"path": "chk/a.json", "oldText": '"a": 1', "newText": '"a": 1,'})
    check("check reports invalid json after edit", r, extra="Check found problems (json)" in r["content"][0]["text"])
    if shutil.which("node"):
        r = call_tool("write", {"path": "chk/bad.js", "content": "function f( {\n"})
        check("node --check reports js syntax error", r, extra="Check found problems (node --check)" in r["content"][0]["text"])
    r = call_tool("write", {"path": "chk/s.sh", "content": "if then\n"})
    check("bash -n reports shell syntax error", r, extra="Check found problems (bash -n)" in r["content"][0]["text"])
    r = call_tool("write", {"path": "chk/notes.txt", "content": "hello\n"})
    check("no check for unknown file types", r, extra="Check" not in r["content"][0]["text"])
    CFG.check = False
    r = call_tool("write", {"path": "chk/bad2.py", "content": "def f(:\n"})
    check("check can be turned off", r, extra="Check" not in r["content"][0]["text"])
    CFG.check = True

    # 项目规矩
    _rules_shown.clear()
    call_tool("write", {"path": "AGENTS.md", "content": "Always use logging, never print.\n"})
    call_tool("write", {"path": "proj/CLAUDE.md", "content": "Run tests with make test.\n"})
    _rules_shown.clear()
    r = call_tool("read", {"path": "proj/CLAUDE.md"})
    t = r["content"][0]["text"]
    check("rules attached on first use (root + nested)", r,
          extra=len(r["content"]) == 2 and "never print" in t and "make test" in t and t.index("never print") < t.index("make test"))
    r = call_tool("bash", {"command": "true", "cwd": "proj"})
    check("rules not repeated", r, extra=len(r["content"]) == 1)
    time.sleep(0.01)
    with open(os.path.join(CFG.root, "proj/CLAUDE.md"), "a") as f:
        f.write("Use pytest.\n")
    os.utime(os.path.join(CFG.root, "proj/CLAUDE.md"), (time.time() + 5, time.time() + 5))
    r = call_tool("read", {"path": "proj/CLAUDE.md"})
    check("changed rules attached again", r, extra=len(r["content"]) == 2 and "pytest" in r["content"][0]["text"]
          and "never print" not in r["content"][0]["text"])
    CFG.rules_ttl, _ttl = 0.0, CFG.rules_ttl
    r = call_tool("bash", {"command": "true"})
    check("rules re-attached after TTL", r, extra=len(r["content"]) == 2)
    CFG.rules_ttl = _ttl
    CFG.rules = False
    _rules_shown.clear()
    check("rules can be turned off", call_tool("bash", {"command": "true"}),
          extra=len(call_tool("bash", {"command": "true"})["content"]) == 1)
    CFG.rules = True
    os.unlink(os.path.join(CFG.root, "AGENTS.md"))
    os.unlink(os.path.join(CFG.root, "proj/CLAUDE.md"))

    # 搜索（Python 后端：临时目录不是 git 仓库；有 rg 时 rg 优先，跳过这组）
    sd = os.path.join(CFG.root, "srch")
    for rel, txt in {"app.py": "def compute_total(x):\n    return x\n\nTOTAL = compute_total(1)\n",
                     "lib/util.py": "# Compute_Total helper\nVALUE = 2\n",
                     "node_modules/dep/index.js": "compute_total()\n",
                     "web/main.js": "compute_total(3)\n", ".hidden/x.py": "compute_total\n"}.items():
        os.makedirs(os.path.dirname(os.path.join(sd, rel)), exist_ok=True)
        with open(os.path.join(sd, rel), "w", encoding="utf-8") as f:
            f.write(txt)
    if not shutil.which("rg"):
        r = call_tool("search", {"pattern": "compute_total", "path": "srch"})
        t = r["content"][0]["text"]
        check("search finds matches, skips node_modules and hidden dirs", r,
              extra="srch/app.py:1:" in t and "srch/app.py:4:" in t and "web/main.js:1:" in t
              and "node_modules" not in t and ".hidden" not in t and "util.py" in t, detail=t.splitlines()[0])
        r = call_tool("search", {"pattern": "Compute_Total", "path": "srch"})
        check("search smart case", r, extra="util.py" in r["content"][0]["text"] and "app.py" not in r["content"][0]["text"])
        r = call_tool("search", {"pattern": "compute_total", "path": "srch", "glob": "*.js"})
        check("search glob", r, extra="main.js" in r["content"][0]["text"] and "app.py" not in r["content"][0]["text"])
        r = call_tool("search", {"pattern": "compute_total(", "path": "srch", "literal": True, "files_only": True})
        check("search literal + files_only", r, extra=r["content"][0]["text"].startswith("2 file(s)"))
        r = call_tool("search", {"pattern": "compute_total", "path": "srch", "max_results": 1})
        check("search truncation", r, extra="Showing the first 1 results" in r["content"][0]["text"])
        r = call_tool("search", {"pattern": "TOTAL =", "path": "srch/app.py", "context": 1})
        check("search context lines", r, extra="srch/app.py-3-" in r["content"][0]["text"] and "srch/app.py:4:" in r["content"][0]["text"])
        check("search no match", call_tool("search", {"pattern": "zzz_none", "path": "srch"}),
              extra=True)
        check("search invalid regex", call_tool("search", {"pattern": "(", "path": "srch"}), True)
    if shutil.which("git") and not shutil.which("rg"):
        subprocess.run(["git", "init", "-q", sd], check=True)
        with open(os.path.join(sd, ".gitignore"), "w") as f:
            f.write("lib/\n")
        r = call_tool("search", {"pattern": "total", "path": "srch"})
        t = r["content"][0]["text"]
        check("search in git repo uses git grep and respects .gitignore", r,
              extra="backend: git grep" in t and "srch/app.py:1:" in t and "util.py" not in t
              and "node_modules" not in t, detail=t.splitlines()[0])
    CFG.restrict = True
    check("search respects restrict", call_tool("search", {"pattern": "root", "path": "/etc"}), True)
    CFG.restrict = False
    with open(CFG.audit_log, encoding="utf-8") as f:
        recs2 = [json.loads(x) for x in f]
    check("read/search audited, check result logged", {"isError": False, "content": [{}]},
          extra=any(x["tool"] == "search" for x in recs2) and any(x["tool"] == "read" for x in recs2)
          and any(x.get("check") == "fail" for x in recs2))

    # Streamable HTTP
    import urllib.error
    import urllib.request
    CFG.token, CFG.http_path, CFG.allowed_origins = "t0k-selftest", "/mcp", ["https://allowed.example"]
    httpd = _make_http_server("127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"

    def http(method, path="/mcp", body=None, token="t0k-selftest", sid=None, extra=None, timeout=20):
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token:
            h["Authorization"] = "Bearer " + token
        if sid:
            h["Mcp-Session-Id"] = sid
        h.update(extra or {})
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, headers=h, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return r.status, dict(r.headers), (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, dict(e.headers), (json.loads(raw) if raw else None)

    def jcheck(label, cond, detail=""):
        check(label, {"isError": False, "content": [{}]}, extra=cond, detail=detail)

    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    st, _, b = http("GET", "/healthz", token=None)
    jcheck("http healthz without token", st == 200 and b["version"] == SERVER_VERSION)
    st, hd, _ = http("POST", body=init, token=None)
    jcheck("http rejects missing token", st == 401 and "Bearer" in hd.get("WWW-Authenticate", ""))
    st, _, _ = http("POST", body=init, token="wrong")
    jcheck("http rejects wrong token", st == 401)
    st, hd, b = http("POST", body=init)
    sid = hd.get("Mcp-Session-Id", "")
    jcheck("http initialize returns session id", st == 200 and len(sid) == 32 and b["result"]["serverInfo"]["version"]
           == SERVER_VERSION, detail=str(st))
    st, _, b = http("POST", body=init, token=None, extra={"X-API-Key": "t0k-selftest"})
    jcheck("http accepts X-API-Key", st == 200)
    st, _, b = http("POST", body={"jsonrpc": "2.0", "method": "notifications/initialized"}, sid=sid)
    jcheck("http notification -> 202", st == 202 and b is None)
    st, _, b = http("POST", body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid=sid)
    jcheck("http tools/list", st == 200 and {t["name"] for t in b["result"]["tools"]} >= {"read", "write", "edit", "bash", "search"})
    st, _, b = http("POST", body={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                  "params": {"name": "bash", "arguments": {"command": "echo via-http"}}}, sid=sid)
    jcheck("http tools/call bash", st == 200 and "via-http" in b["result"]["content"][-1]["text"])
    st, _, b = http("POST", body=[{"jsonrpc": "2.0", "id": 4, "method": "ping"},
                                  {"jsonrpc": "2.0", "method": "notifications/initialized"},
                                  {"jsonrpc": "2.0", "id": 5, "method": "tools/list"}], sid=sid)
    jcheck("http batch", st == 200 and isinstance(b, list) and [x["id"] for x in b] == [4, 5])
    st, _, _ = http("POST", body={"jsonrpc": "2.0", "id": 6, "method": "ping"}, sid="0" * 32)
    jcheck("http unknown session -> 404", st == 404)
    st, hd, _ = http("GET", sid=sid)
    jcheck("http GET /mcp -> 405", st == 405 and "POST" in hd.get("Allow", ""))
    st, _, _ = http("POST", body={"jsonrpc": "2.0", "id": 7, "method": "ping"}, sid=sid,
                    extra={"Origin": "https://evil.example"})
    jcheck("http rejects foreign Origin", st == 403)
    st, _, _ = http("POST", body={"jsonrpc": "2.0", "id": 8, "method": "ping"}, sid=sid,
                    extra={"Origin": "https://allowed.example"})
    jcheck("http allows configured Origin", st == 200)
    st, _, _ = http("POST", "/other", body={"jsonrpc": "2.0", "id": 9, "method": "ping"}, sid=sid)
    jcheck("http wrong path -> 404", st == 404)
    res = {}

    def slow():
        res["r"] = http("POST", body={"jsonrpc": "2.0", "id": 10, "method": "tools/call",
                                      "params": {"name": "bash", "arguments": {"command": "sleep 20"}}}, sid=sid, timeout=30)
    th = threading.Thread(target=slow)
    t0 = time.time()
    th.start()
    time.sleep(0.5)
    http("POST", body={"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 10}}, sid=sid)
    th.join(15)
    jcheck("http cancel stops the call, no response", res.get("r", (0,))[0] == 202 and time.time() - t0 < 5,
           detail=str(res.get("r", "")[:1]))
    # 同一条长连接上：先发一个会被拒绝、带请求体的请求，再发正常请求（模拟 Caddy 复用上游连接）
    import http.client as _httpclient
    hc = _httpclient.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    seq = []
    for path, tok in (("/healthz", None), ("/other", "t0k-selftest"), ("/mcp", None), ("/mcp", "t0k-selftest")):
        hh = {"Content-Type": "application/json", "Mcp-Session-Id": sid}
        if tok:
            hh["Authorization"] = "Bearer " + tok
        hc.request("POST", path, body=json.dumps({"jsonrpc": "2.0", "id": 50, "method": "ping"}), headers=hh)
        rr = hc.getresponse()
        rr.read()
        seq.append(rr.status)
    hc.close()
    jcheck("http keep-alive: rejected request body does not leak into the next request", seq == [404, 404, 401, 200],
           detail=str(seq))
    st, _, _ = http("DELETE", sid=sid)
    st2, _, _ = http("POST", body={"jsonrpc": "2.0", "id": 11, "method": "ping"}, sid=sid)
    jcheck("http DELETE ends the session", st == 200 and st2 == 404)
    httpd.shutdown()
    httpd.server_close()
    CFG.token, CFG.allowed_origins = "", []

    print("\nALL PASS" if ok else "\nSOME TESTS FAILED")
    return 0 if ok else 1


def _is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1", "") or host.startswith("127.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Pi-style read/write/edit/bash MCP server (stdio)")
    ap.add_argument("--root", action="append", default=None,
                    help="project root; repeat for multiple roots (the first one is the primary root: "
                         "cwd for bash and base for relative paths)")
    ap.add_argument("--restrict", action="store_true",
                    default=os.environ.get("PI_MCP_RESTRICT", "") in ("1", "true", "yes"),
                    help="deny paths outside the project root")
    ap.add_argument("--bash-timeout", type=float,
                    default=float(os.environ.get("PI_MCP_BASH_TIMEOUT", "300")),
                    help="default bash timeout in seconds, 0 = none")
    ap.add_argument("--shell", default=os.environ.get("PI_MCP_SHELL", "/bin/bash"))
    ap.add_argument("--audit-log",
                    default=os.environ.get("PI_MCP_AUDIT_LOG", os.path.join("~", ".pi-tools-mcp", "audit.log")),
                    help="audit log for write/edit/bash; '0' disables it")
    ap.add_argument("--shutdown-grace", type=float,
                    default=float(os.environ.get("PI_MCP_SHUTDOWN_GRACE", "30")),
                    help="seconds to wait for running calls after the client disconnects")
    ap.add_argument("--no-check", action="store_true",
                    default=os.environ.get("PI_MCP_CHECK", "1").lower() in ("0", "false", "no", "off"),
                    help="do not check files after write/edit")
    ap.add_argument("--no-rules", action="store_true",
                    default=os.environ.get("PI_MCP_RULES", "1").lower() in ("0", "false", "no", "off"),
                    help="do not attach AGENTS.md / CLAUDE.md project instructions")
    ap.add_argument("--rules-ttl", type=float, default=float(os.environ.get("PI_MCP_RULES_TTL", "1800")),
                    help="seconds before the same instruction file is attached again")
    ap.add_argument("--http", default=os.environ.get("PI_MCP_HTTP", ""),
                    help="serve MCP over Streamable HTTP on HOST:PORT instead of stdio")
    ap.add_argument("--http-path", default=os.environ.get("PI_MCP_HTTP_PATH", "/mcp"), help="HTTP endpoint path")
    ap.add_argument("--token-file", default=os.environ.get("PI_MCP_TOKEN_FILE", ""),
                    help="file containing the access token (alternative to PI_MCP_TOKEN)")
    ap.add_argument("--allowed-origin", action="append", default=None,
                    help="allowed browser Origin for HTTP mode (requests without an Origin header are always allowed)")
    ap.add_argument("--selftest", action="store_true", help="run a local self test and exit")
    a = ap.parse_args()

    roots = a.root or [r for r in (os.environ.get("PI_MCP_ROOT") or "").split(os.pathsep) if r.strip()] \
        or [os.getcwd()]
    CFG.roots = []
    for r in roots:
        rp = os.path.realpath(os.path.expanduser(r.strip()))
        if rp not in CFG.roots:
            CFG.roots.append(rp)
    CFG.root = CFG.roots[0]
    audit_v = (a.audit_log or "").strip()
    CFG.audit_log = None if audit_v.lower() in ("", "0", "off", "false", "no") \
        else os.path.abspath(os.path.expanduser(audit_v))
    CFG.shutdown_grace = max(0.0, a.shutdown_grace)
    CFG.restrict = a.restrict
    CFG.bash_timeout = a.bash_timeout if a.bash_timeout and a.bash_timeout > 0 else None
    CFG.shell = a.shell
    CFG.check = not a.no_check
    CFG.rules = not a.no_rules
    CFG.rules_ttl = max(0.0, a.rules_ttl)
    CFG.http = (a.http or "").strip()
    CFG.http_path = "/" + (a.http_path or "/mcp").strip("/")
    CFG.token = os.environ.get("PI_MCP_TOKEN", "").strip()
    if a.token_file:
        with open(os.path.expanduser(a.token_file), encoding="utf-8") as f:
            CFG.token = f.read().strip()
    CFG.allowed_origins = a.allowed_origin or [o for o in os.environ.get("PI_MCP_ALLOWED_ORIGINS", "").split(",") if o]
    _prepare_env()
    _cleanup_logs()

    if a.selftest:
        sys.exit(selftest())
    missing = [r for r in CFG.roots if not os.path.isdir(r)]
    if missing:
        log(f"root does not exist: {', '.join(missing)}")
        sys.exit(2)

    def _on_sigterm(signum, frame):
        raise SystemExit(0)        # 转成正常退出，serve() 的 finally 会等待正在执行的调用
    signal.signal(signal.SIGTERM, _on_sigterm)
    if CFG.http:
        host = CFG.http.rpartition(":")[0].strip("[]")
        if not CFG.token and not _is_loopback(host):
            log("refusing to listen on a non-loopback address without a token (set PI_MCP_TOKEN or --token-file)")
            sys.exit(2)
        if CFG.token and len(CFG.token) < 24:
            log("token is too short; use at least 24 random characters (e.g. openssl rand -hex 32)")
            sys.exit(2)
        serve_http()
    else:
        serve()


if __name__ == "__main__":
    main()
