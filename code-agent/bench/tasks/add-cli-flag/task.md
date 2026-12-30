# 给命令行工具加一个参数（新功能、要处理边界情况）

项目在 {RUN_DIR}。wordcount.py 是一个统计文件行数、词数、字符数的小工具，用法是 `python3 wordcount.py <文件>`。

请加一个 `--json` 选项：
- 带上 `--json` 时输出一个 JSON 对象，字段是 file、lines、words、chars，例如 `{"file": "a.txt", "lines": 2, "words": 5, "chars": 20}`；
- `--json` 放在文件名前面或后面都可以；
- 不带 `--json` 时，输出格式和现在完全一样；
- 文件不存在时，往 stderr 打印一行错误，并以退出码 1 退出，不要打印 Python 的报错堆栈。
