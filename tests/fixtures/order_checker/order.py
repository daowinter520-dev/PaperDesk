"""测试夹具：充当运行版本里的 sia/order.py（真的那份由 SIA 自己写成，不在内核仓库里）。

只照它的命令行约定办：`python3 -m sia.order 草稿.json`，可派退出 0，不能派退出 3（逐条列原因），
读不了退出 2。草稿原话里写着 CRASH 时模拟"命令没跑起来"（退出 1）。判据只取真判据的一小部分，
够内核的测试分出"合格 / 不合格 / 读不了 / 没跑起来"四种情形。
"""

import json
import sys


def main(argv):
    if len(argv) != 1:
        return 2
    try:
        with open(argv[0], encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError) as e:
        print(f"读不了 Order 文件 {argv[0]}：{e}", file=sys.stderr)
        return 2
    if isinstance(obj, dict) and "CRASH" in str(obj.get("raw_request")):
        raise RuntimeError("夹具：模拟命令没跑起来")
    reasons = []
    if not isinstance(obj, dict):
        reasons.append(("bad_format", "Order 必须是一个 JSON 对象"))
        obj = {}
    if not str(obj.get("deliverable") or "").strip():
        reasons.append(("no_deliverable", "没写要交什么"))
    if not [x for x in obj.get("acceptance") or [] if str(x).strip()]:
        reasons.append(("no_acceptance", "验收条件缺失：没写怎么算做成"))
    if not isinstance(obj.get("line"), dict) or not obj["line"].get("name"):
        reasons.append(("no_line", "没有合适的 Line：没选 Line"))
    if not reasons:
        print("可以派。")
        return 0
    print("还不能派：")
    for code, text in reasons:
        print(f"- [{code}] {text}")
    return 3


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
