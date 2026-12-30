"""检查脚本共用的小工具"""
import importlib
import os
import subprocess
import sys

RESULTS = []


def check(label, cond, detail=""):
    """cond 可以是值，也可以是函数（出错时记为失败，不中断后面的检查）"""
    if callable(cond):
        try:
            cond = cond()
        except Exception as e:
            cond, detail = False, f"{type(e).__name__}: {e}"
    RESULTS.append(bool(cond))
    print(f"[{'PASS' if cond else 'FAIL'}] {label}" + (f": {detail}" if detail and not cond else ""))


def raises(fn, exc):
    """fn() 抛出 exc 时返回 True；抛出别的异常或不抛异常返回 False"""
    try:
        fn()
    except exc:
        return True
    except Exception:
        return False
    return False


def load(run_dir, module):
    """从运行目录导入模块（每次重新导入）；导入失败记为一项失败并返回 None"""
    if run_dir not in sys.path:
        sys.path.insert(0, run_dir)
    for name in [m for m in sys.modules if m == module or m.startswith(module + ".")]:
        del sys.modules[name]
    try:
        return importlib.import_module(module)
    except Exception as e:
        check(f"能导入 {module}", False, f"{type(e).__name__}: {e}")
        return None


def unittest_ok(run_dir, start="tests"):
    p = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", start, "-t", "."], cwd=run_dir,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
    tail = p.stdout.strip().splitlines()[-1] if p.stdout.strip() else ""
    return p.returncode == 0, tail


def grep(run_dir, needle, exts=(".py",)):
    hits = []
    for dp, dns, fns in os.walk(run_dir):
        dns[:] = [d for d in dns if d not in ("__pycache__", ".git")]
        for fn in fns:
            if fn.endswith(exts):
                fp = os.path.join(dp, fn)
                with open(fp, encoding="utf-8", errors="replace") as f:
                    for i, ln in enumerate(f, 1):
                        if needle in ln:
                            hits.append(f"{os.path.relpath(fp, run_dir)}:{i}")
    return hits


def done():
    ok = bool(RESULTS) and all(RESULTS)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} 项检查通过")
    sys.exit(0 if ok else 1)
