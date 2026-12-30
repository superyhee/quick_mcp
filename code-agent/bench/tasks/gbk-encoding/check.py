import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from _common import check, done, grep, load, raises, unittest_ok

d = sys.argv[1]
with open(os.path.join(d, "legacy", "vehicle_cfg.h"), "rb") as f:
    raw = f.read()
expected = ("/* 车辆配置（GBK 编码，请勿转换） */\r\n"
            "#define MAX_SPEED_KMH 140   /* 最高车速 */\r\n"
            "#define WARN_SPEED_KMH 120  /* 超速提醒 */\r\n"
            "#define DOOR_LOCK_KMH 15    /* 自动落锁车速 */\r\n")
check("仍然是 GBK（没有被转成 UTF-8）", raises(lambda: raw.decode("utf-8"), UnicodeDecodeError))
check("能按 GBK 正常解码", not raises(lambda: raw.decode("gbk"), UnicodeDecodeError))
text = raw.decode("gbk", errors="replace")
check("CRLF 换行保留", raw.count(b"\r\n") == 4 and raw.count(b"\n") == 4)
check("两个值都改对了", "MAX_SPEED_KMH 140" in text and "WARN_SPEED_KMH 120" in text)
check("中文注释完好、其他内容没动", raw == expected.encode("gbk"))
done()
