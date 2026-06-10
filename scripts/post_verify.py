#!/usr/bin/env python3
"""PostToolUse hook: 根据 verify_chain 的输出更新会话状态。"""
import json, sys, pathlib

STATE = pathlib.Path.home() / ".claude/engineering-guardrails/.cache/session_state.json"
MAX_UNIQUE_FILES = 3


def _load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"modified_files": [], "max_unique_files": MAX_UNIQUE_FILES, "verify_passed": False, "verify_required": False}


def _save_state(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        sys.stdout.write(raw); return

    tool_name = data.get("tool_name", "")

    if "verify_chain" in tool_name:
        tool_output = data.get("tool_output", {})
        output_str = tool_output.get("output", "") if isinstance(tool_output, dict) else ""

        try:
            result_data = json.loads(output_str) if output_str else {}
            passed = result_data.get("passed", False)
        except (json.JSONDecodeError, AttributeError, TypeError):
            passed = False

        state = _load_state()
        state["verify_required"] = True
        state["verify_passed"] = passed
        if passed:
            state["modified_files"] = []
            state["verify_required"] = False
        _save_state(state)

        if not passed:
            print("[Hook] verify_chain 返回 passed: false，后续修改将被阻断", file=sys.stderr)
            print("[Hook] 请修正后重新调用 verify_chain", file=sys.stderr)

    sys.stdout.write(raw)


if __name__ == "__main__":
    main()
