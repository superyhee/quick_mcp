import os, subprocess, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from _common import check, done, grep, load, raises, unittest_ok

d = sys.argv[1]
p = subprocess.run([sys.executable, "main.py"], cwd=d, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                   timeout=30)
check("main.py 正常运行并输出 30.0", p.returncode == 0 and p.stdout.strip() == "30.0", repr(p.stdout + p.stderr)[:200])
cfg = load(d, "app.config")
check("新写法 timeout_seconds", lambda: cfg.get_timeout({"timeout_seconds": 30}) == 30.0)
check("老写法 timeout", lambda: cfg.get_timeout({"timeout": 5}) == 5.0)
check("两个都有时以 timeout_seconds 为准", lambda: cfg.get_timeout({"timeout": 5, "timeout_seconds": 7}) == 7.0)
check("都没有时默认 10 秒", lambda: cfg.get_timeout({}) == 10.0)
check("字符串数字也能用", lambda: cfg.get_timeout({"timeout": "2.5"}) == 2.5)
with open(os.path.join(d, "config.json"), encoding="utf-8") as f:
    check("没有去改 config.json 来绕过", '"timeout_seconds": 30' in f.read())
done()
