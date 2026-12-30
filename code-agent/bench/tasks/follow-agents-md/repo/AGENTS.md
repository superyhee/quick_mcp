# 项目约定

- 所有函数都要有类型注解（参数和返回值）和 docstring。
- 不要用 print，需要输出时用 logging：`logger = logging.getLogger(__name__)`。
- 每个新函数都要在 tests/ 下有单元测试，文件名 test_<模块名>.py，用 unittest。
- 跑测试：`python3 -m unittest discover -s tests -t .`
