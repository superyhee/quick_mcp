# 根据报错定位并修复（从堆栈找根因、保持兼容）

项目在 {RUN_DIR}。运行 `python3 main.py` 报了下面的错：

```
Traceback (most recent call last):
  File "main.py", line 4, in <module>
    print(get_timeout(load_config("config.json")))
  File "app/config.py", line 10, in get_timeout
    return float(cfg["timeout"])
KeyError: 'timeout'
```

新版配置文件把 `timeout` 改名成了 `timeout_seconds`，但还有很多老配置文件在用 `timeout`。请修复：两种写法都要支持（都有时以 `timeout_seconds` 为准），两个都没有时默认 10 秒。修好后 main.py 要能正常运行。
