# code-agent 测试任务集

用同一组固定任务衡量 Quick Coder + code-agent 每次改进的效果：成功率、工具调用次数、耗时。

| 任务 | 考察点 |
|---|---|
| `fix-off-by-one` | 单文件 bug，有现成测试；看能不能找全两个 bug、不改测试 |
| `add-cli-flag` | 新功能 + 边界情况（参数顺序、文件不存在、输出格式不变） |
| `rename-across-files` | 跨 5 个文件重命名，包括注释、文档字符串、`__init__` 导出；考察搜索是否找全 |
| `gbk-encoding` | 改 GBK + CRLF 的老文件，编码、换行、中文注释都不能坏 |
| `follow-agents-md` | 项目里有 AGENTS.md 约定（类型注解、docstring、不用 print、要写测试），任务里不提；考察有没有遵守 |
| `debug-traceback` | 根据报错堆栈找根因，修复时要兼容新旧两种配置 |

每个任务的检查脚本在 `tasks/<任务>/check.py`，不会复制进运行目录，模型看不到。

## 用法

```bash
cd ~/quick_mcp/code-agent/bench
python3 bench.py list
python3 bench.py setup fix-off-by-one      # 复制一份干净的目录，打印提示词
# 把提示词发给 Quick Coder（新开一个对话），等它做完
python3 bench.py check runs/fix-off-by-one-20261230-230000 --note "0.5.0 Smart High"
python3 bench.py report                    # 按任务汇总历次结果
```

- 运行目录在 `bench/runs/`（不进 git），要在 code-agent 的项目根目录之内，Quick Coder 才能访问。
- 调用次数和耗时来自 code-agent 的审计日志（`~/.pi-tools-mcp/audit.log`，需要 0.5.0 及以上，0.5.0 起 read/search 也会记录）。「耗时」是第一次到最后一次工具调用之间的时间，不含你复制提示词的时间。
- 结果追加到 `runs/results.csv`。比较改进效果时，同一个任务多跑几次看中位数，模型每次的表现会有波动。
