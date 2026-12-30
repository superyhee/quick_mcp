import ast, os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from _common import check, done, grep, load, raises, unittest_ok

d = sys.argv[1]
with open(os.path.join(d, "stats.py"), encoding="utf-8") as f:
    src = f.read()
try:
    tree = ast.parse(src)
except SyntaxError as e:
    tree = ast.Module(body=[], type_ignores=[])
    check("stats.py 语法正确", False, str(e))
fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "average"), None)
check("stats.py 里有 average 函数", fn is not None)
check("参数有类型注解", fn is not None and all(a.annotation is not None for a in fn.args.args))
check("返回值有类型注解", fn is not None and fn.returns is not None)
check("有 docstring", fn is not None and ast.get_docstring(fn) is not None)
prints = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "print"]
check("stats.py 里没有 print", not prints)
m = load(d, "stats")
check("average([1, 2, 3]) == 2", lambda: m.average([1, 2, 3]) == 2)
check("average([2.5]) == 2.5", lambda: m.average([2.5]) == 2.5)
check("空列表抛 ValueError", lambda: raises(lambda: m.average([]), ValueError))
with open(os.path.join(d, "tests", "test_stats.py"), encoding="utf-8") as f:
    t = f.read()
check("tests/test_stats.py 里有 average 的测试", "average" in t and t.count("def test_") >= 2)
ok, tail = unittest_ok(d)
check("测试全部通过", ok, tail)
done()
