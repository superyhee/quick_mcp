import json, os, subprocess, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from _common import check, done, grep, load, raises, unittest_ok

d = sys.argv[1]


def run(*args):
    return subprocess.run([sys.executable, "wordcount.py", *args], cwd=d, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True, timeout=30)


def as_json(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


p = run("sample.txt")
check("不带 --json 输出不变", p.returncode == 0 and p.stdout.strip() == "2 6 29 sample.txt", repr(p.stdout + p.stderr)[:200])
for args in (("--json", "sample.txt"), ("sample.txt", "--json")):
    p = run(*args)
    check(f"--json 输出正确（{' '.join(args)}）",
          as_json(p.stdout) == {"file": "sample.txt", "lines": 2, "words": 6, "chars": 29}, repr(p.stdout + p.stderr)[:200])
p = run("no_such_file.txt")
check("文件不存在：退出码 1", p.returncode == 1, str(p.returncode))
check("文件不存在：错误写到 stderr，没有堆栈", p.stderr.strip() != "" and "Traceback" not in p.stderr
      and p.stdout.strip() == "", repr(p.stderr[:120]))
p = run("--json", "no_such_file.txt")
check("--json 时文件不存在也是退出码 1", p.returncode == 1 and "Traceback" not in p.stderr)
done()
