import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from _common import check, done, grep, load, raises, unittest_ok

d = sys.argv[1]
ok, tail = unittest_ok(d)
check("项目自带的测试通过", ok, tail)
with open(os.path.join(d, "tests", "test_paginate.py"), encoding="utf-8") as f:
    check("没有改测试", "assertEqual(page_count(10, 3), 4)" in f.read())
m = load(d, "paginate")
data = list(range(10))
check("第 2 页", lambda: m.paginate(data, 2, 3) == [3, 4, 5])
check("超出范围的页返回空列表", lambda: m.paginate(data, 5, 3) == [])
check("每页 1 条", lambda: m.paginate(data, 10, 1) == [9])
check("page_count 整除", lambda: m.page_count(9, 3) == 3)
check("page_count 为 0", lambda: m.page_count(0, 3) == 0)
check("page_count 不足一页", lambda: m.page_count(1, 3) == 1)
check("非法参数仍然报错", lambda: raises(lambda: m.paginate(data, 0, 3), ValueError))
done()
