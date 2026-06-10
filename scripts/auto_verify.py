#!/usr/bin/env python3
"""PostToolUse hook: 文件写入后自动提示验证。
不阻断，只在 stderr 提醒 Claude 调用 verify_chain。
"""
import json, sys, re


def _is_write_command(command):
    """检测 Bash 命令是否写入文件（与 check_whitelist.py 保持一致）。"""
    # 文件重定向
    if re.search(r'(?<!\d)>{1,2}\s*\S+', command):
        return True
    for pat in [r'\btee\s+', r'\bsed\b.*\s-i\b', r'\b(cp|mv)\s+', r'\brm\s+', r'\bcat\s+>']:
        if re.search(pat, command):
            return True
    return False


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.stdout.write(raw)
        return

    tool_name = data.get("tool_name", "")

    # Edit / Write / MultiEdit 文件操作
    if tool_name in ("Edit", "Write", "MultiEdit"):
        print("[Hook] 文件已修改，请记得调用 verify_chain 校验改动范围", file=sys.stderr)

    # Bash 写命令
    elif tool_name == "Bash":
        cmd = data.get("tool_input", {}).get("command", "")
        if _is_write_command(cmd):
            print("[Hook] 检测到文件写入操作，请记得调用 verify_chain 校验改动范围", file=sys.stderr)

    sys.stdout.write(raw)

if __name__ == "__main__":
    main()
