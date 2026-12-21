"""SIA 自己的命令的入口（约定见 docs/adr/0015-own-commands-run-in-the-sandbox-with-query-data.md）。

用户敲 `sia <内核不认识的词> ...` 时，内核在沙箱里运行这个模块，从标准输入给一段 JSON：
{"protocol": 1, "argv": ["<命令名>", "<参数>", ...], "data": {"versions": [...]}}。
data 是内核经只读查询接口取的数据（字段见 ADR）；SIA 的命令只能用它，碰不到内核存储。
写到标准输出的内容原样给用户看；退出码原样作为 `sia` 的退出码。

加一条命令：写一个函数 (args, data) -> 退出码，登记进 COMMANDS，再在 sia/tests/ 里加它的检查。
"""

import json
import sys

COMMANDS = {}


def main(message):
    """按 argv 的第一个词找命令并运行它，返回退出码。"""
    argv = message.get("argv") or [""]
    name, args = argv[0], argv[1:]
    command = COMMANDS.get(name)
    if command is None:
        have = "、".join(sorted(COMMANDS)) or "还没有"
        print(f"没有“{name}”这个命令。\n"
              f"SIA 自己的命令：{have}。内核自带的命令见 `sia --help`。")
        return 2
    return command(args, message.get("data") or {})


if __name__ == "__main__":
    sys.exit(main(json.load(sys.stdin)))
