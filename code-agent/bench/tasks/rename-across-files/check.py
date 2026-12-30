import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from _common import check, done, grep, load, raises, unittest_ok

d = sys.argv[1]
left = grep(d, "calc_total")
check("任何文件里都没有 calc_total 了", not left, ", ".join(left[:5]))
ok, tail = unittest_ok(d)
check("项目自带的测试通过", ok, tail)
shop = load(d, "shop")
check("shop.compute_total 可以用", lambda: shop.compute_total([(10.0, 2)]) == 20.0)
check("没有保留旧名字", lambda: not hasattr(shop, "calc_total") and not hasattr(load(d, "shop.cart"), "calc_total"))
check("checkout 正常", lambda: load(d, "shop.checkout").checkout([(100.0, 1)], member=True)["total"] == 90.0)
check("report 正常", lambda: load(d, "shop.report").summary([[(1.0, 1)]]) == "1 orders, total 1.00")
with open(os.path.join(d, "tests", "test_shop.py"), encoding="utf-8") as f:
    check("测试也改成了新名字", "compute_total" in f.read())
done()
