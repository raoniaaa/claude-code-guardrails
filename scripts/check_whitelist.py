#!/usr/bin/env python3
"""PreToolUse hook: 白名单校验 + 唯一文件计数 + verify_chain 通过才能继续。"""
import json, sys, pathlib, re

CACHE = pathlib.Path.home() / ".claude/engineering-guardrails/.cache/impact_cache.json"
STATE = pathlib.Path.home() / ".claude/engineering-guardrails/.cache/session_state.json"

# 跳过不需要白名单校验的安全文件
SKIP_PATTERNS = [
    r"\.claude/CLAUDE\.md", r"README", r"CHANGELOG", r"LICENSE",
    r"\.env\.example", r"docs/", r"\.md$",
    r"\.yaml$", r"\.yml$", r"\.toml$",
    r"package-lock\.json$", r"yarn\.lock$", r"pnpm-lock\.yaml$",
    r"poetry\.lock$", r"Pipfile\.lock$",
    r"\.gitignore$", r"\.editorconfig$", r"\.prettierrc", r"\.eslintrc",
]
# 禁止生成的报告文件
BLOCK_PATTERNS = [
    r"REPORT\.md$", r"CHECKLIST\.md$", r"SUMMARY\.md$",
    r"TEST_REPORT", r"MANUAL_TEST",
]
DEFAULT_MAX_UNIQUE_FILES = 3


def _is_file_redirect(command):
    i = 0
    while i < len(command):
        if command[i] == '>':
            if i > 0 and command[i - 1].isdigit():
                i += 1; continue
            rest = command[i + 1:].lstrip()
            if rest.startswith('&'):
                i += 1; continue
            # 排除十六进制比较：如 > 0x024F
            target = rest.split()[0] if rest.split() else ""
            if target.lower().startswith("0x"):
                i += 1; continue
            return True
        i += 1
    return False


def _extract_redirect_targets(command):
    """提取重定向目标文件，不重复匹配。"""
    targets = []
    seen = set()
    # 单一正则匹配所有重定向（> 和 >>）
    for m in re.finditer(r'(?<!\d)>{1,2}\s*(\S+)', command):
        p = m.group(1)
        # 排除 stderr 重定向（2>&1）、纯 fd 操作、十六进制字面量
        if p and not p.startswith('&') and not p.lower().startswith("0x") and p not in seen:
            seen.add(p)
            targets.append(p)
    return targets


# 只读命令模式：匹配到这些时直接放行，不做写操作检测
_READ_ONLY_PATTERNS = [
    r'^\s*redis-cli\b',           # redis-cli 查询（KEYS/GET/HGET 等）
    r'^\s*(?:kubectl|oc)\s+get\b',  # kubectl get
    r'^\s*docker\s+(?:ps|images|logs|inspect)\b',
    r'^\s*curl\s+',
    r'^\s*wget\s+.*-\s*O\s*-\b',  # wget 输出到 stdout
    r'^\s*mysql\s+.*-e\s+',       # mysql -e 查询
    r'^\s*mongo(?:sh)?\s+.*--eval\b',
]


def _is_read_only_command(command):
    """检测常见的只读查询命令，避免被 pipe/xargs 误判为写操作。"""
    return any(re.search(p, command) for p in _READ_ONLY_PATTERNS)


def _is_write_command(command):
    if _is_read_only_command(command):
        return False
    if _is_file_redirect(command):
        return True
    for pat in [r'\btee\s+', r'\bsed\b.*\s-i\b', r'\b(cp|mv)\s+', r'\brm\s+', r'\bapply_patch\b', r'\bcat\s+>']:
        if re.search(pat, command):
            return True
    return False


def _should_skip(fp):
    return any(re.search(p, fp) for p in SKIP_PATTERNS)


def _should_block(fp):
    return any(re.search(p, fp, re.IGNORECASE) for p in BLOCK_PATTERNS)


def _check_whitelist(fp, wl):
    """白名单校验：精确路径匹配 + 后缀匹配（避免纯文件名误匹配）。"""
    abs_p = str(pathlib.Path(fp).resolve())
    norm_wl = set()
    for w in wl:
        try:
            norm_wl.add(str(pathlib.Path(w).resolve()))
        except (OSError, ValueError):
            norm_wl.add(w)

    # 精确匹配：绝对路径或原始路径
    if abs_p in norm_wl or fp in wl:
        return True

    # 后缀匹配：路径后缀相同（如 "src/views/foo.vue" 匹配 "/abs/path/src/views/foo.vue"）
    fp_parts = pathlib.Path(fp).parts
    for w in norm_wl:
        w_parts = pathlib.Path(w).parts
        # 要求白名单路径至少 2 段，避免单文件名匹配
        if len(w_parts) >= 2 and len(fp_parts) >= 2:
            min_len = min(len(w_parts), len(fp_parts))
            if w_parts[-min_len:] == fp_parts[-min_len:]:
                return True

    return False


def _load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return _default_state()


def _default_state():
    return {
        "modified_files": [],
        "max_unique_files": DEFAULT_MAX_UNIQUE_FILES,
        "verify_passed": False,
        "verify_required": False,
        "pre_existing_files": [],
    }


def _save_state(state):
    STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _get_max_unique_files():
    """从 impact 缓存中动态读取 max_unique_files。"""
    try:
        if CACHE.exists():
            cache = json.loads(CACHE.read_text(encoding="utf-8"))
            val = cache.get("max_unique_files")
            if val is not None:
                return val
            # 兼容旧格式：从 layer_plan 读取
            plan = cache.get("complexity", {}).get("layer_plan", {})
            return plan.get("max_unique_files", DEFAULT_MAX_UNIQUE_FILES)
    except Exception:
        pass
    return DEFAULT_MAX_UNIQUE_FILES


def _track_file(fp):
    """记录修改的文件路径（去重），排除 analyze_impact 之前已有的改动。
    返回 (ok, unique_count, limit)。"""
    state = _load_state()
    files = state.get("modified_files", [])
    abs_fp = str(pathlib.Path(fp).resolve())
    if abs_fp not in files:
        files.append(abs_fp)
    state["modified_files"] = files
    limit = _get_max_unique_files()
    state["max_unique_files"] = limit
    _save_state(state)

    # 排除 analyze_impact 快照时已有的改动，只计本轮新改的文件
    pre_existing = set()
    for pf in state.get("pre_existing_files", []):
        try:
            pre_existing.add(str(pathlib.Path(pf).resolve()))
        except (OSError, ValueError):
            pre_existing.add(pf)
    new_files = [f for f in files if f not in pre_existing]

    return len(new_files) < limit, len(new_files), limit


def _block(msg):
    print(msg, file=sys.stderr); sys.exit(2)


def _pass(raw):
    sys.stdout.write(raw)


def _validate(fp, raw):
    """Edit/Write/MultiEdit/Bash-write 的统一校验。"""
    if _should_skip(fp):
        _pass(raw); return
    if _should_block(fp):
        _block("[Hook] BLOCKED: 禁止生成报告文件 " + fp)
    if not CACHE.exists():
        _block("[Hook] BLOCKED: 未调用 analyze_impact，禁止修改 " + fp)
    try:
        cache = json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        _block("[Hook] BLOCKED: impact 缓存损坏")
    if not _check_whitelist(fp, set(cache.get("affected_files", []))):
        _block("[Hook] BLOCKED: " + fp + " 不在白名单内")
    # 检查 verify_chain 状态
    state = _load_state()
    if state.get("verify_required") and not state.get("verify_passed"):
        _block("[Hook] BLOCKED: verify_chain 未通过，禁止继续修改\n"
               "[Hook] 请根据 verify_chain 的反馈修正后重新调用")
    # 记录文件并检查计数
    ok, count, limit = _track_file(fp)
    if not ok:
        _block("[Hook] BLOCKED: 已修改 " + str(count) + "/" + str(limit) + " 个不同文件，请先调用 verify_chain")


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        _pass(raw); return

    tool_name = data.get("tool_name", "")

    # 注意：hook 只对 Bash/Edit/Write/MultiEdit 触发（matcher 限制），
    # MCP 工具（analyze_impact / verify_chain）的状态由 MCP server 自己管理，
    # 这里只需要从 session_state.json 文件读取状态即可。

    # ── Bash ──
    if tool_name == "Bash":
        cmd = data.get("tool_input", {}).get("command", "")
        if not _is_write_command(cmd):
            _pass(raw); return
        targets = _extract_redirect_targets(cmd)
        if not targets:
            _pass(raw); return
        for t in targets:
            _validate(t, raw)
        _pass(raw); return

    # ── Edit / Write / MultiEdit ──
    if tool_name in ("Edit", "Write", "MultiEdit"):
        ti = data.get("tool_input", {})
        fp = ti.get("file_path", "") or ti.get("path", "")
        if not fp:
            _pass(raw); return
        _validate(fp, raw)
        _pass(raw); return

    _pass(raw)


if __name__ == "__main__":
    main()
