#!/usr/bin/env python3
"""
code-agent 测试任务集：用同一组任务衡量 Quick Coder + code-agent 每次改进的效果。

    python3 bench.py list                    列出任务
    python3 bench.py setup <任务>            复制一份干净的任务目录，打印要发给 Quick Coder 的提示词
    python3 bench.py check <运行目录>        用隐藏检查判断是否完成，并从审计日志统计调用次数和耗时
    python3 bench.py report                  按任务汇总历次结果

只用 Python 标准库。检查脚本放在 tasks/<任务>/check.py，不会复制进运行目录，模型看不到。
"""
from __future__ import annotations

import argparse
import csv
import datetime
import json
import os
import shutil
import statistics
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TASKS = os.path.join(HERE, "tasks")
RUNS = os.environ.get("PI_BENCH_RUNS") or os.path.join(HERE, "runs")
RESULTS = os.path.join(RUNS, "results.csv")
AUDIT = os.path.expanduser(os.environ.get("PI_MCP_AUDIT_LOG") or "~/.pi-tools-mcp/audit.log")
FIELDS = ["finished", "task", "run", "passed", "calls", "read", "search", "edit", "write", "bash",
          "failed_calls", "check_failures", "work_seconds", "wall_seconds", "note"]


def tasks() -> list:
    return sorted(d for d in os.listdir(TASKS) if os.path.isfile(os.path.join(TASKS, d, "task.md")))


def title(task: str) -> str:
    with open(os.path.join(TASKS, task, "task.md"), encoding="utf-8") as f:
        return f.readline().lstrip("# ").strip()


def cmd_list(_):
    for t in tasks():
        print(f"{t:22s} {title(t)}")


def cmd_setup(a):
    if a.task not in tasks():
        sys.exit(f"没有任务「{a.task}」，可用: {', '.join(tasks())}")
    now = datetime.datetime.now()
    run = f"{a.task}-{now:%Y%m%d-%H%M%S}"
    dest = os.path.join(RUNS, run)
    shutil.copytree(os.path.join(TASKS, a.task, "repo"), dest)
    os.makedirs(RUNS, exist_ok=True)
    with open(os.path.join(RUNS, run + ".meta.json"), "w", encoding="utf-8") as f:
        json.dump({"task": a.task, "run": run, "dir": dest, "started": now.strftime("%Y-%m-%dT%H:%M:%S")}, f,
                  ensure_ascii=False)
    with open(os.path.join(TASKS, a.task, "task.md"), encoding="utf-8") as f:
        prompt = f.read().split("\n", 1)[1].strip().replace("{RUN_DIR}", dest)
    print(f"已创建运行目录: {dest}\n")
    print("把下面这段发给 Quick Coder（新开一个对话），它做完后运行:")
    print(f"  python3 {os.path.relpath(__file__)} check {dest}\n")
    print("-" * 60)
    print(prompt)
    print("-" * 60)


def audit_records(run: str, started: str) -> list:
    if not os.path.isfile(AUDIT):
        return []
    out = []
    with open(AUDIT, encoding="utf-8") as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("t", "") >= started and run in json.dumps(r, ensure_ascii=False):
                out.append(r)
    return out


def cmd_check(a):
    run_dir = os.path.abspath(a.run_dir)
    run = os.path.basename(run_dir.rstrip(os.sep))
    meta_path = os.path.join(RUNS, run + ".meta.json")
    if not os.path.isfile(meta_path):
        sys.exit(f"找不到 {meta_path}，请用 bench.py setup 创建的运行目录")
    with open(meta_path, encoding="utf-8") as f:
        meta = json.load(f)
    chk = os.path.join(TASKS, meta["task"], "check.py")
    p = subprocess.run([sys.executable, chk, run_dir], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, timeout=300)
    passed = p.returncode == 0
    recs = audit_records(run, meta["started"])
    by = {k: sum(1 for r in recs if r.get("tool") == k) for k in ("read", "search", "edit", "write", "bash")}
    fmt = "%Y-%m-%dT%H:%M:%S"
    work = 0
    if recs:
        t0 = datetime.datetime.strptime(recs[0]["t"], fmt)
        t1 = datetime.datetime.strptime(recs[-1]["t"], fmt)
        work = int((t1 - t0).total_seconds())
    wall = int((datetime.datetime.now() - datetime.datetime.strptime(meta["started"], fmt)).total_seconds())
    row = {"finished": datetime.datetime.now().strftime(fmt), "task": meta["task"], "run": run,
           "passed": int(passed), "calls": len(recs), **by,
           "failed_calls": sum(1 for r in recs if r.get("ok") is False),
           "check_failures": sum(1 for r in recs if r.get("check") == "fail"),
           "work_seconds": work, "wall_seconds": wall, "note": a.note or ""}
    new = not os.path.isfile(RESULTS)
    with open(RESULTS, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow(row)
    print(p.stdout.rstrip())
    print()
    print(f"结果: {'通过' if passed else '未通过'}")
    print(f"工具调用: {len(recs)} 次（" + "，".join(f"{k} {v}" for k, v in by.items() if v) + "）"
          + (f"，失败 {row['failed_calls']} 次" if row["failed_calls"] else "")
          + (f"，改完检查报错 {row['check_failures']} 次" if row["check_failures"] else ""))
    print(f"耗时: 第一次到最后一次调用 {work} 秒；从 setup 算起 {wall} 秒")
    if not recs:
        print("注意：审计日志里没有这个运行目录的记录（审计日志关了，或 code-agent 版本低于 0.5.0）")
    print(f"已记录到 {RESULTS}")
    sys.exit(0 if passed else 1)


def cmd_report(_):
    if not os.path.isfile(RESULTS):
        sys.exit("还没有结果，先 setup + check 跑几个任务")
    with open(RESULTS, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    print(f"{'任务':22s} {'次数':>4s} {'通过率':>6s} {'调用(中位)':>10s} {'耗时秒(中位)':>12s}")
    for t in sorted({r["task"] for r in rows}):
        rs = [r for r in rows if r["task"] == t]
        ok = sum(int(r["passed"]) for r in rs)
        calls = statistics.median(int(r["calls"]) for r in rs)
        secs = statistics.median(int(r["work_seconds"]) for r in rs)
        print(f"{t:22s} {len(rs):4d} {ok / len(rs):6.0%} {calls:10.0f} {secs:12.0f}")
    ok = sum(int(r["passed"]) for r in rows)
    print(f"\n合计 {len(rows)} 次，通过 {ok} 次（{ok / len(rows):.0%}）")


def main():
    ap = argparse.ArgumentParser(description="code-agent 测试任务集")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    s = sub.add_parser("setup")
    s.add_argument("task")
    c = sub.add_parser("check")
    c.add_argument("run_dir")
    c.add_argument("--note", help="备注，比如这次用的版本、模式")
    sub.add_parser("report")
    a = ap.parse_args()
    {"list": cmd_list, "setup": cmd_setup, "check": cmd_check, "report": cmd_report}[a.cmd](a)


if __name__ == "__main__":
    main()
