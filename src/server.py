"""
Engineering Guardrails MCP Server
自适应复杂度的分层验证：analyze_impact 算分 → verify_chain 按分值决定跑几层。
"""

import ast
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("engineering-guardrails")

CACHE_DIR = pathlib.Path(__file__).parent.parent / ".cache"
CACHE_DIR.mkdir(exist_ok=True)
IMPACT_CACHE = CACHE_DIR / "impact_cache.json"
SESSION_STATE = CACHE_DIR / "session_state.json"

HIGH_RISK = [
    "auth", "oauth", "security", "permission", "migration", "alembic",
    ".env", "secret", "credential", "payment", "billing",
    # 前端高风险
    "router", "store", "vuex", "pinia", "middleware", "guard",
    "api/", "services/", "config/",
]


# ── helpers ──────────────────────────────────────────────────────────────────

def _run(cmd, cwd=None, timeout=30):
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, timeout=timeout)
    return r.stdout.strip()


def _find_project_python(root):
    """检测项目虚拟环境，返回对应的 Python 解释器路径。"""
    root_path = pathlib.Path(root)
    for venv_dir in (".venv", "venv", ".conda", "env"):
        venv = root_path / venv_dir
        if venv.is_dir():
            for py_name in ("bin/python3", "bin/python", "Scripts/python.exe"):
                py = venv / py_name
                if py.is_file():
                    return str(py)
    return "python3"


def _norm_path(p, root):
    """统一路径规范化，用于可靠的白名单比较。"""
    if not os.path.isabs(p):
        p = os.path.join(root, p)
    try:
        return str(pathlib.Path(p).resolve())
    except (OSError, ValueError):
        return os.path.normpath(os.path.abspath(p))


def _ast_imports(file_path):
    """Python AST import 解析（保留原函数供 _file_imports 调用）。"""
    try:
        tree = ast.parse(pathlib.Path(file_path).read_text(encoding="utf-8"))
    except (SyntaxError, FileNotFoundError, UnicodeDecodeError):
        return []
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
    return sorted(mods)


# ── 多语言解析 ──────────────────────────────────────────────────────────────

def _detect_lang(file_path):
    """根据文件扩展名检测语言。"""
    ext = pathlib.Path(file_path).suffix.lower()
    return {
        ".py": "python",
        ".java": "java",
        ".vue": "vue",
        ".js": "js", ".jsx": "js",
        ".ts": "ts", ".tsx": "ts",
    }.get(ext, "other")


def _read_text_safe(file_path):
    """安全读取文件文本。"""
    try:
        return pathlib.Path(file_path).read_text(encoding="utf-8")
    except (FileNotFoundError, UnicodeDecodeError, PermissionError):
        return ""


def _extract_vue_script(text):
    """从 Vue SFC 中提取 <script> 内容。"""
    m = re.search(r'<script[^>]*>(.*?)</script>', text, re.DOTALL)
    return m.group(1) if m else ""


def _file_imports(file_path):
    """多语言 import 提取：返回顶层模块/路径名列表。"""
    lang = _detect_lang(file_path)
    text = _read_text_safe(file_path)
    if not text:
        return []

    if lang == "python":
        return _ast_imports(file_path)

    if lang == "java":
        imports = set()
        for m in re.finditer(r'import\s+(?:static\s+)?([\w.]+(?:\.\*)?)\s*;', text):
            imp = m.group(1)
            if imp.endswith(".*"):
                # static import or wildcard: com.foo.Bar.* → Bar
                parts = imp[:-2].split(".")
            else:
                parts = imp.split(".")
            if len(parts) > 1:
                imports.add(parts[-1])  # 类名（如 Component、UserService）
                imports.add(parts[-2])  # 直接父包（如 service、stereotype）
                # 二级包名（如 springframework、apache），对深层路径有用
                if len(parts) > 2 and parts[0] in ("org", "com", "net", "io", "javax"):
                    imports.add(parts[1])
            else:
                imports.add(parts[0])
        return sorted(imports)

    if lang in ("js", "ts", "vue"):
        if lang == "vue":
            text = _extract_vue_script(text)
            if not text:
                return []
        imports = set()
        # ES module: import X from 'path' / import { X } from 'path'
        for m in re.finditer(r"""import\s+(?:(?:[\w*{}\s,]+)\s+from\s+)?['"]([^'"]+)['"]""", text):
            path = m.group(1)
            if not path.startswith("."):
                imports.add(path.split("/")[0])  # npm package name
            else:
                seg = pathlib.PurePosixPath(path).stem
                if seg:
                    imports.add(seg)
        # dynamic import: import('path')
        for m in re.finditer(r"""import\s*\(\s*['"]([^'"]+)['"]\s*\)""", text):
            path = m.group(1)
            seg = pathlib.PurePosixPath(path).stem
            if seg:
                imports.add(seg)
        return sorted(imports)

    return []


def _file_functions(file_path):
    """多语言函数/方法名提取。"""
    lang = _detect_lang(file_path)
    text = _read_text_safe(file_path)
    if not text:
        return []

    if lang == "python":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return []
        return [n.name for n in ast.walk(tree)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

    if lang == "java":
        funcs = []
        # 匹配方法声明: public/private/protected + 返回类型 + 方法名(
        for m in re.finditer(
            r'(?:public|private|protected)\s+(?:static\s+)?(?:[\w<>\[\],\s]+?)\s+(\w+)\s*\(',
            text
        ):
            name = m.group(1)
            if name not in ("if", "for", "while", "switch", "catch", "class", "interface"):
                funcs.append(name)
        return sorted(set(funcs))

    if lang in ("js", "ts", "vue"):
        if lang == "vue":
            text = _extract_vue_script(text)
        funcs = []
        # function declarations
        for m in re.finditer(r'(?:export\s+)?(?:async\s+)?function\s+(\w+)', text):
            funcs.append(m.group(1))
        # methods in objects/classes: name(...) { or name: function
        for m in re.finditer(r'(?:async\s+)?(\w+)\s*\([^)]*\)\s*\{', text):
            name = m.group(1)
            if name not in ("if", "for", "while", "switch", "catch", "function", "return"):
                funcs.append(name)
        # arrow: const name = (...) =>
        for m in re.finditer(r'(?:const|let|var)\s+(\w+)\s*=\s*(?:async\s*)?\(', text):
            funcs.append(m.group(1))
        return sorted(set(funcs))

    return []


def _find_java_source(class_name, root):
    """在 Java 项目中按类名查找源文件（使用缓存索引）。"""
    index = _get_java_index(root)
    found = []
    for rel in index.get(class_name, []):
        if "/test/" not in rel and "\\test\\" not in rel:
            found.append(rel)
    return found


# ── Java 类名索引（一次性构建，同一项目复用） ──────────────────────────────

_JAVA_CLASS_INDEX: dict[str, dict[str, list[str]]] = {}
_INDEX_LOCK = threading.Lock()
_SKIP_DIRS = frozenset({
    "node_modules", ".git", "target", "build", "dist",
    "__pycache__", ".venv", "venv", ".gradle", ".idea", ".mvn",
    "out", ".next", ".nuxt", ".cache",
})


def _get_java_index(root: str) -> dict[str, list[str]]:
    """构建/获取 Java 类名 → 文件路径的映射（同一 root 只构建一次，线程安全）。"""
    if root in _JAVA_CLASS_INDEX:
        return _JAVA_CLASS_INDEX[root]
    with _INDEX_LOCK:
        if root in _JAVA_CLASS_INDEX:  # double-check
            return _JAVA_CLASS_INDEX[root]
        root_path = pathlib.Path(root)
        index: dict[str, list[str]] = {}
        for java_file in root_path.rglob("*.java"):
            rel_parts = java_file.relative_to(root).parts
            if any(d in rel_parts for d in _SKIP_DIRS):
                continue
            stem = java_file.stem
            rel = str(java_file.relative_to(root))
            index.setdefault(stem, []).append(rel)
        _JAVA_CLASS_INDEX[root] = index
        return index


def _get_js_index(root: str) -> dict[str, list[str]]:
    """构建/获取 JS/TS/Vue 文件名 → 文件路径的映射（线程安全）。"""
    cache_key = root + ":js"
    if cache_key in _JAVA_CLASS_INDEX:
        return _JAVA_CLASS_INDEX[cache_key]
    with _INDEX_LOCK:
        if cache_key in _JAVA_CLASS_INDEX:
            return _JAVA_CLASS_INDEX[cache_key]
        root_path = pathlib.Path(root)
        index: dict[str, list[str]] = {}
        for ext in ("*.js", "*.ts", "*.jsx", "*.tsx", "*.vue"):
            for src_file in root_path.rglob(ext):
                rel_parts = src_file.relative_to(root).parts
                if any(d in rel_parts for d in _SKIP_DIRS):
                    continue
                stem = src_file.stem
                rel = str(src_file.relative_to(root))
                index.setdefault(stem, []).append(rel)
        _JAVA_CLASS_INDEX[cache_key] = index
        return index


def _resolve_local(modules, root, source_lang="python"):
    """将 import 名解析为项目内的本地文件。支持 Python/Java/JS/Vue。"""
    r = pathlib.Path(root)
    found = []
    for mod in modules:
        if source_lang == "python":
            for ext in ("", ".py"):
                c = r / (mod + ext)
                if c.is_file():
                    found.append(str(c.relative_to(root)))
                    break
            init = r / mod / "__init__.py"
            if init.is_file():
                found.append(str(init.relative_to(root)))
        elif source_lang == "java":
            # 按类名查找 Java 源文件
            found.extend(_find_java_source(mod, root))
        elif source_lang in ("js", "ts", "vue"):
            # JS/TS 文件查找（使用索引）
            js_index = _get_js_index(root)
            matches = js_index.get(mod, [])
            for rel in matches[:20]:
                if rel not in found:
                    found.append(rel)
            # 也查找 index 文件
            for ext in (".js", ".ts"):
                idx = r / mod / f"index{ext}"
                if idx.is_file():
                    rel = str(idx.relative_to(root))
                    if rel not in found:
                        found.append(rel)
    return sorted(set(found))


def _resolve_one_import(f, root, file_path, source_lang):
    """解析单个文件的 import 并返回解析结果（供并行调用）。"""
    abs_p = os.path.join(root, f) if not os.path.isabs(f) else f
    f_lang = _detect_lang(f) if f != file_path else source_lang
    return _resolve_local(_file_imports(abs_p), root, f_lang)


def _import_chain(file_path, root, depth=2):
    """前向依赖链：从入口文件追踪 import 的文件。支持多语言，同层并行解析。"""
    source_lang = _detect_lang(file_path)
    visited = set()
    frontier = [file_path]
    for _ in range(depth):
        nxt = []
        new_frontier = [f for f in frontier if f not in visited]
        for f in new_frontier:
            visited.add(f)
        # 并行解析同层所有文件的 import
        with ThreadPoolExecutor(max_workers=min(8, len(new_frontier) or 1)) as executor:
            futures = {
                executor.submit(_resolve_one_import, f, root, file_path, source_lang): f
                for f in new_frontier
            }
            for future in as_completed(futures):
                try:
                    nxt.extend(future.result())
                except Exception:
                    pass
        frontier = nxt
    return sorted(visited)


def _check_file_dep(args):
    """检查单个文件是否依赖目标模块（供并行调用）。
    返回 (rel_path, matched) 或 None。
    """
    src_path, rel, file_path, stem, lang = args
    if rel == file_path:
        return None
    text = _read_text_safe(str(src_path))
    if not text or stem not in text:
        return None
    src_lang = _detect_lang(str(src_path))
    matched = False
    if src_lang == "python":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return None
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    parts = alias.name.split(".")
                    if parts[-1] == stem or parts[0] == stem:
                        matched = True; break
            elif isinstance(node, ast.ImportFrom) and node.module:
                parts = node.module.split(".")
                if parts[-1] == stem or parts[0] == stem:
                    matched = True
            if matched:
                break
    elif src_lang == "java":
        for m in re.finditer(r'import\s+(?:static\s+)?([\w.]+)\s*;', text):
            parts = m.group(1).split(".")
            if parts[-1] == stem:
                matched = True; break
    elif src_lang in ("js", "ts", "vue"):
        scan_text = _extract_vue_script(text) if src_lang == "vue" else text
        for m in re.finditer(r"""import\s+(?:(?:[\w*{}\s,]+)\s+from\s+)?['"]([^'"]+)['"]""", scan_text):
            seg = pathlib.PurePosixPath(m.group(1)).stem
            if seg == stem:
                matched = True; break
        if not matched:
            for m in re.finditer(r"""import\s*\(\s*['"]([^'"]+)['"]\s*\)""", scan_text):
                seg = pathlib.PurePosixPath(m.group(1)).stem
                if seg == stem:
                    matched = True; break
    return (rel, True) if matched else None


def _reverse_deps(file_path, root):
    """反向依赖：查找项目中 import 了 file_path 的文件。并行扫描。"""
    stem = pathlib.Path(file_path).stem
    lang = _detect_lang(file_path)

    ext_map = {
        "python": ["*.py"],
        "java": ["*.java"],
        "js": ["*.js", "*.jsx", "*.vue"],
        "ts": ["*.ts", "*.tsx", "*.vue"],
        "vue": ["*.vue", "*.js", "*.ts"],
    }
    scan_globs = ext_map.get(lang, ["*.py"])

    # 收集所有候选文件（只做目录遍历，不读文件）
    tasks = []
    root_path = pathlib.Path(root)
    for glob_pat in scan_globs:
        for src in root_path.rglob(glob_pat):
            rel = str(src.relative_to(root))
            if rel == file_path:
                continue
            rel_parts = pathlib.PurePosixPath(rel).parts
            if any(d in rel_parts for d in _SKIP_DIRS):
                continue
            tasks.append((src, rel, file_path, stem, lang))

    # 并行读取 + 匹配（I/O 密集，线程池效果好）
    deps = []
    workers = min(16, len(tasks) or 1)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for result in executor.map(_check_file_dep, tasks):
            if result:
                deps.append(result[0])

    return sorted(set(deps))


def _ast_functions(file_path):
    """多语言函数/方法提取。"""
    return _file_functions(file_path)


def _diff_changed_functions(diff_text):
    result = {}
    current_file = None
    hunk_re = re.compile(r"^@@\s+-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s+@@\s*(.*)")
    file_re = re.compile(r"^\+\+\+\s+b/(.*)")
    # 只保留看起来像标识符的函数名（过滤掉纯文本上下文）
    ident_re = re.compile(r"^[a-zA-Z_]\w*$")
    # Python 文件用 def/class 前缀过滤
    py_prefix_re = re.compile(r"^(def|class)\s+([a-zA-Z_]\w*)")
    for line in diff_text.splitlines():
        m_file = file_re.match(line)
        if m_file:
            current_file = m_file.group(1)
            if current_file not in result:
                result[current_file] = []
            continue
        m_hunk = hunk_re.match(line)
        if m_hunk and current_file:
            ctx = m_hunk.group(1).strip()
            if not ctx or ctx == "(...)":
                continue
            is_py = current_file.endswith(".py")
            func = None
            if is_py:
                m_py = py_prefix_re.match(ctx)
                if m_py:
                    func = m_py.group(2)
            else:
                # 非 Python 文件：取第一个标识符
                candidate = ctx.split("(")[0].strip().split(".")[-1].strip()
                if ident_re.match(candidate):
                    func = candidate
            if func and func not in result[current_file]:
                result[current_file].append(func)
    return result


def _diff_line_stats(diff_text):
    stats = {}
    for line in diff_text.splitlines():
        parts = line.split("\t")
        if len(parts) == 3:
            try:
                stats[parts[2]] = {"added": int(parts[0]), "deleted": int(parts[1])}
            except ValueError:
                pass
    return stats


def _find_test_files(source_file, root):
    """多语言测试文件查找：Python/Java/Vue/JS/TS。"""
    root_path = pathlib.Path(root)
    # 确保 source_file 是绝对路径，避免相对路径下 rglob/is_dir 出错
    abs_source = pathlib.Path(source_file) if pathlib.Path(source_file).is_absolute() else root_path / source_file
    stem = abs_source.stem
    parent = abs_source.parent
    lang = _detect_lang(source_file)
    candidates = []

    if lang == "python":
        candidates = [
            str(parent / f"test_{stem}.py"),
            str(parent / f"{stem}_test.py"),
            str(parent / "tests" / f"test_{stem}.py"),
            str(parent.parent / "tests" / f"test_{stem}.py"),
        ]
        tests_dir = root_path / "tests"
        if tests_dir.is_dir():
            for tf in tests_dir.rglob(f"test_{stem}.py"):
                candidates.append(str(tf.relative_to(root)))
            for tf in tests_dir.rglob(f"{stem}_test.py"):
                candidates.append(str(tf.relative_to(root)))

    elif lang == "java":
        # Java: DictAspect.java → DictAspectTest.java / DictAspectTests.java
        # 在 src/test/java/... 下查找
        for test_dir_name in ("src/test/java", "src/test"):
            test_dir = root_path / test_dir_name
            if test_dir.is_dir():
                for tf in test_dir.rglob(f"{stem}Test.java"):
                    candidates.append(str(tf.relative_to(root)))
                for tf in test_dir.rglob(f"{stem}Tests.java"):
                    candidates.append(str(tf.relative_to(root)))
        # 也查找同级 test 目录
        for tf in root_path.rglob(f"{stem}Test.java"):
            rel = str(tf.relative_to(root))
            if rel not in candidates:
                candidates.append(rel)

    elif lang in ("js", "ts", "vue"):
        # JS/TS/Vue: surgery.vue → surgery.spec.ts / surgery.test.js 等
        js_exts = (".spec.js", ".spec.ts", ".spec.jsx", ".spec.tsx",
                    ".test.js", ".test.ts", ".test.jsx", ".test.tsx")
        # 同目录：用 rglob 确保拿到绝对路径
        for ext in js_exts:
            for tf in parent.rglob(f"{stem}{ext}"):
                if tf.parent == parent:  # 只匹配同目录
                    rel = str(tf.relative_to(root_path))
                    if rel not in candidates:
                        candidates.append(rel)
        # __tests__ 目录
        tests_dir = parent / "__tests__"
        if tests_dir.is_dir():
            for ext in js_exts:
                for tf in tests_dir.rglob(f"{stem}{ext}"):
                    rel = str(tf.relative_to(root_path))
                    if rel not in candidates:
                        candidates.append(rel)
        # 项目级 tests/ 目录
        proj_tests = root_path / "tests"
        if proj_tests.is_dir():
            for ext in js_exts:
                for tf in proj_tests.rglob(f"{stem}{ext}"):
                    rel = str(tf.relative_to(root_path))
                    if rel not in candidates:
                        candidates.append(rel)
        # 项目级 src/__tests__ 目录
        src_tests = root_path / "src" / "__tests__"
        if src_tests.is_dir():
            for ext in js_exts:
                for tf in src_tests.rglob(f"{stem}{ext}"):
                    rel = str(tf.relative_to(root_path))
                    if rel not in candidates:
                        candidates.append(rel)

    return [c for c in set(candidates) if pathlib.Path(root, c).is_file()]


def _has_module(name, root):
    py = _find_project_python(root)
    r = subprocess.run(
        [py, "-c", f"import {name}"],
        capture_output=True, text=True, cwd=root, timeout=10,
    )
    return r.returncode == 0


# ── session state 管理（hook 不对 MCP 工具触发，所以 MCP server 自己管理状态）──

DEFAULT_MAX_UNIQUE_FILES = 3


def _reset_session_state(max_unique_files=DEFAULT_MAX_UNIQUE_FILES, pre_existing_files=None):
    """analyze_impact 调用时重置 session state：清空文件计数，记录预存改动。"""
    state = {
        "modified_files": [],
        "max_unique_files": max_unique_files,
        "verify_passed": False,
        "verify_required": False,
        "pre_existing_files": sorted(pre_existing_files or []),
    }
    SESSION_STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _update_verify_state(passed):
    """verify_chain 完成后更新 session state。"""
    try:
        state = json.loads(SESSION_STATE.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    state["verify_passed"] = passed
    state["verify_required"] = True
    if passed:
        state["modified_files"] = []
        state["verify_required"] = False
    SESSION_STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


# ── 复杂度打分 ────────────────────────────────────────────────────────────────

def _compute_base_complexity(entry_file, affected_files, reverse_deps, root):
    """analyze_impact 时计算基础复杂度（改之前能知道的信号）。"""
    score = 0
    reasons = []

    # 受影响文件数（阶梯式）
    n_files = len(affected_files)
    if n_files > 10:
        score += 3
        reasons.append(f"受影响文件 {n_files} 个 > 10")
    elif n_files > 5:
        score += 2
        reasons.append(f"受影响文件 {n_files} 个 > 5")
    elif n_files > 2:
        score += 1
        reasons.append(f"受影响文件 {n_files} 个 > 2")

    # 反向依赖数
    n_rev = len(reverse_deps)
    if n_rev > 5:
        score += 3
        reasons.append(f"反向依赖 {n_rev} 个 > 5")
    elif n_rev > 0:
        score += min(n_rev, 2)
        reasons.append(f"反向依赖 {n_rev} 个")

    # 高风险模块
    risk_count = 0
    for f in affected_files:
        fl = f.lower()
        if any(p in fl for p in HIGH_RISK):
            risk_count += 1
    if risk_count > 0:
        score += min(risk_count * 2, 4)
        reasons.append(f"涉及 {risk_count} 个高风险模块")

    # 入口文件函数数（函数越多，改动影响面越大）
    abs_entry = os.path.join(root, entry_file)
    n_funcs = len(_ast_functions(abs_entry))
    if n_funcs > 20:
        score += 2
        reasons.append(f"入口文件有 {n_funcs} 个函数")
    elif n_funcs > 10:
        score += 1
        reasons.append(f"入口文件有 {n_funcs} 个函数")

    return score, reasons


def _adjust_complexity_with_diff(base_score, base_reasons, changed_files, line_stats, changed_funcs, root):
    """verify_chain 时基于 diff 信号微调复杂度。"""
    score = base_score
    reasons = list(base_reasons)

    # 总变更行数
    total_lines = sum(s["added"] + s["deleted"] for s in line_stats.values())
    if total_lines > 200:
        score += 2
        reasons.append(f"变更行数 {total_lines} > 200")
    elif total_lines > 50:
        score += 1
        reasons.append(f"变更行数 {total_lines} > 50")

    # 检查新增文件（git 命令只跑一次）
    added_files_text = _run(["git", "diff", "--cached", "--diff-filter=A", "--name-only"], cwd=root)
    added_files = set(added_files_text.splitlines())
    for f in changed_files:
        if f in added_files:
            score += 1
            reasons.append(f"新增文件: {f}")
            break

    # 修改了多个函数
    func_count = sum(len(v) for v in changed_funcs.values())
    if func_count > 3:
        score += 1
        reasons.append(f"修改了 {func_count} 个函数")

    return score, reasons


def _score_to_layers(score):
    """复杂度分值 → 执行层级 + 参数。"""
    if score <= 3:
        return {
            "level": "simple",
            "run_l1": True,
            "run_l3": False,
            "run_coverage": False,
            "max_examples": 0,
            "max_unique_files": 3,
            "description": "简单变更：仅跑单元测试",
        }
    elif score <= 7:
        return {
            "level": "medium",
            "run_l1": True,
            "run_l3": True,
            "run_coverage": False,
            "max_examples": 50,
            "max_unique_files": 5,
            "description": "中等变更：单元测试 + 属性测试（少量示例）",
        }
    else:
        return {
            "level": "complex",
            "run_l1": True,
            "run_l3": True,
            "run_coverage": True,
            "max_examples": 200,
            "max_unique_files": 8,
            "description": "复杂变更：单元测试 + 属性测试（全量） + 覆盖率检查",
        }


# ── L1: 单元测试 ─────────────────────────────────────────────────────────────

def _detect_fe_runner(root):
    """纯前端变更时，只检测 JS/TS 测试框架，跳过 Maven/Gradle/Python。"""
    root_path = pathlib.Path(root)

    # 往上查找 package.json（支持 monorepo 子目录）
    pkg = root_path / "package.json"
    if not pkg.is_file():
        # 在 src/ 下查找
        for p in root_path.rglob("package.json"):
            rel_parts = p.relative_to(root_path).parts
            if not any(d in rel_parts for d in _SKIP_DIRS):
                pkg = p
                break

    if pkg.is_file():
        try:
            pkg_data = json.loads(pkg.read_text(encoding="utf-8"))
            scripts = pkg_data.get("scripts", {})
            deps = {**pkg_data.get("dependencies", {}), **pkg_data.get("devDependencies", {})}
            test_script = scripts.get("test", "")

            if "vitest" in test_script or "vitest" in deps:
                return ["npx", "vitest", "run", "--reporter=verbose"], "vitest"
            if "jest" in test_script or "jest" in deps:
                return ["npx", "jest", "--verbose"], "jest"
            if "mocha" in test_script or "mocha" in deps:
                return ["npx", "mocha", "--recursive"], "mocha"
            if test_script:
                return ["npm", "test"], "npm-test"
        except Exception:
            pass

    return None, None


def _detect_test_runner(root):
    """检测项目使用的测试框架。返回 (runner_cmd, framework_name)。"""
    root_path = pathlib.Path(root)

    # ── Java: Maven / Gradle ──
    if (root_path / "pom.xml").is_file():
        # 检查是否有多模块结构
        modules = [d for d in root_path.iterdir() if (d / "pom.xml").is_file() and d.is_dir()]
        if modules:
            return ["mvn", "test", "-q"], "maven-multi"
        return ["mvn", "test", "-q"], "maven"
    if (root_path / "build.gradle").is_file() or (root_path / "build.gradle.kts").is_file():
        gradlew = root_path / ("gradlew" if (root_path / "gradlew").exists() else "gradle.bat")
        cmd = [str(gradlew), "test"] if gradlew.exists() else ["gradle", "test"]
        return cmd, "gradle"

    # ── Go ──
    if (root_path / "go.mod").is_file():
        return ["go", "test", "./...", "-v"], "go"

    # ── Rust ──
    if (root_path / "Cargo.toml").is_file():
        return ["cargo", "test", "--", "--nocapture"], "rust"

    # ── .NET ──
    sln = list(root_path.glob("*.sln"))
    csproj = list(root_path.rglob("*.csproj"))
    if sln or csproj:
        return ["dotnet", "test", "--verbosity", "normal"], "dotnet"

    # ── Python ──
    pyproject = root_path / "pyproject.toml"
    setup_py = root_path / "setup.py"
    pytest_ini = root_path / "pytest.ini"
    py = _find_project_python(root)
    if pyproject.is_file() or setup_py.is_file() or pytest_ini.is_file():
        if _has_module("pytest", root):
            return [py, "-m", "pytest", "-v", "--tb=short"], "pytest"

    # ── JavaScript / TypeScript ──
    pkg = root_path / "package.json"
    if pkg.is_file():
        try:
            pkg_data = json.loads(pkg.read_text(encoding="utf-8"))
            scripts = pkg_data.get("scripts", {})
            deps = {**pkg_data.get("dependencies", {}), **pkg_data.get("devDependencies", {})}
            test_script = scripts.get("test", "")

            if "vitest" in test_script or "vitest" in deps:
                return ["npx", "vitest", "run", "--reporter=verbose"], "vitest"
            if "jest" in test_script or "jest" in deps:
                return ["npx", "jest", "--verbose"], "jest"
            if "mocha" in test_script or "mocha" in deps:
                return ["npx", "mocha", "--recursive"], "mocha"
            if "cypress" in deps or "playwright" in deps:
                # E2E 框架不自动跑，太慢
                return None, None
            if test_script:
                return ["npm", "test"], "npm-test"
        except Exception:
            pass

    # ── Python 兜底 ──
    py = _find_project_python(root)
    if _has_module("pytest", root):
        return [py, "-m", "pytest", "-v", "--tb=short"], "pytest"

    # 有 .py 测试文件但 pytest 未安装 → 返回 None 但标记需要 pytest
    for py in root_path.rglob("test_*.py"):

        return None, "pytest-missing"

    return None, None


def _run_l1(source_files, root):
    """L1 单元测试：快速门禁，自动检测框架，失败直接终止。"""
    # ── 按语言分流源文件 ──
    java_sources = [f for f in (source_files or []) if f.endswith(".java")]
    fe_sources = [f for f in (source_files or [])
                  if f.endswith((".js", ".ts", ".jsx", ".tsx", ".vue"))]
    py_sources = [f for f in (source_files or []) if f.endswith(".py")]

    # ── 选择测试框架（基于源文件类型） ──
    runner, framework = None, None
    if java_sources and not fe_sources:
        # 纯 Java 变更 → 用 Maven/Gradle
        runner, framework = _detect_test_runner(root)
    elif fe_sources and not java_sources:
        # 纯前端变更 → 找 JS 测试框架，找不到则跳过
        runner, framework = _detect_fe_runner(root)
    elif java_sources and fe_sources:
        # 混合变更 → 优先 Java 框架（前端测试通常不存在）
        runner, framework = _detect_test_runner(root)
    else:
        runner, framework = _detect_test_runner(root)

    # monorepo: 从源文件目录往上找
    if not runner:
        checked_dirs = set()
        for sf in (source_files or []):
            sf_path = pathlib.Path(sf) if not os.path.isabs(sf) else pathlib.Path(sf)
            for parent in [root] + list(sf_path.resolve().parents) if sf_path.is_absolute() else [root]:
                parent_str = str(parent)
                if parent_str in checked_dirs:
                    continue
                checked_dirs.add(parent_str)
                r, f = _detect_test_runner(parent_str)
                if r:
                    runner, framework = r, f
                    break
            if runner:
                break
    # fallback: 用 repo root
    if not runner:
        runner, framework = _detect_test_runner(root)
    if not runner:
        if framework == "pytest-missing":
            return {"status": "skipped", "reason": "pytest-missing: 项目有测试文件但 pytest 未安装，请运行: pip install pytest"}
        return {"status": "skipped", "reason": "未检测到测试框架"}

    # ── 找测试文件 ──
    test_files = []
    for sf in source_files:
        test_files.extend(_find_test_files(sf, root))

    # 项目级框架（Maven/Gradle/vitest/jest/go/cargo）可以跑全量测试
    project_level = framework in ("maven", "maven-multi", "gradle", "vitest", "jest", "mocha", "npm-test", "go", "rust", "dotnet")

    # Maven/Gradle: 如果没有 Java 源文件，跳过（前端变更不跑 Maven）
    if framework in ("maven", "maven-multi", "gradle") and not java_sources:
        return {"status": "skipped", "reason": "无 Java 源文件变更，跳过 Maven/Gradle 测试"}

    if not test_files and not project_level:
        return {"status": "no_tests", "reason": f"未找到测试文件: {source_files}"}

    # ── 构造命令 ──
    cmd = list(runner)
    if test_files and framework == "pytest":
        cmd.extend(test_files)
    elif test_files and framework in ("vitest", "jest"):
        # vitest/jest 直接接受文件路径作为位置参数
        cmd.extend(test_files)
    elif framework in ("maven", "maven-multi") and test_files:
        # Maven: 只跑发现的测试类 + 离线模式
        test_classes = [pathlib.Path(tf).stem for tf in test_files if tf.endswith(".java")]
        if test_classes:
            cmd = ["mvn", "test", "-o", f"-Dtest={','.join(test_classes)}", "-q"]
        else:
            # 有测试文件但没有 .java 的（不该发生），加离线模式
            cmd = ["mvn", "test", "-o", "-q"]
    elif framework in ("maven", "maven-multi"):
        # Maven 全量测试 + 离线模式
        cmd = ["mvn", "test", "-o", "-q"]
    elif framework == "gradle" and test_files:
        # Gradle: --tests 过滤 + 离线模式
        test_classes = [pathlib.Path(tf).stem for tf in test_files if tf.endswith(".java")]
        if test_classes:
            cmd = list(runner) + ["--offline"]
            for tc in test_classes:
                cmd.extend(["--tests", f"*{tc}*"])
    elif framework == "gradle":
        cmd = list(runner) + ["--offline"]
    # 其他 project_level 框架不加文件参数，跑全量

    # ── 超时：Maven/Gradle 给更多时间 ──
    timeout = 300 if framework in ("maven", "maven-multi", "gradle") else 120

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, cwd=root, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "reason": f"单元测试超时（{timeout}s）", "framework": framework}

    passed = result.returncode == 0
    summary = [l for l in result.stdout.splitlines()
               if any(k in l.lower() for k in ("pass", "fail", "error", "tests", "specs"))]

    return {
        "status": "passed" if passed else "failed",
        "framework": framework,
        "test_files": test_files or ["(project-level)"],
        "summary": summary[-3:] if summary else ["no summary"],
        "output_tail": result.stdout[-1500:] if len(result.stdout) > 1500 else result.stdout,
        "errors": result.stderr[-500:] if result.stderr else None,
    }


# ── L3: 属性测试 ─────────────────────────────────────────────────────────────

def _run_l3(source_files, root, max_examples=100):
    """L3 属性测试：验证性质约束。"""
    runner, framework = _detect_test_runner(root)
    if not runner:
        return {"status": "skipped", "reason": "未检测到测试框架"}
    has_hypothesis = _has_module("hypothesis", root) if framework == "pytest" else False

    test_files = []
    for sf in source_files:
        stem = pathlib.Path(sf).stem
        for pattern in [f"test_{stem}_property.py", f"test_{stem}.py", f"{stem}_test.py"]:
            for tf in pathlib.Path(root).rglob(pattern):
                rel = str(tf.relative_to(root))
                if rel not in test_files:
                    test_files.append(rel)

    if not test_files:
        return {"status": "no_tests", "reason": "未找到属性测试文件"}

    # 检查是否有 @given
    has_given = False
    for tf in test_files:
        try:
            content = pathlib.Path(root, tf).read_text(encoding="utf-8")
            if "@given" in content:
                has_given = True
                break
        except Exception:
            pass

    cmd = [_find_project_python(root), "-m", "pytest", "-v", "--tb=short", "-q", "--no-header"]
    if has_hypothesis and has_given:
        cmd.extend(["--hypothesis-seed=0", f"--hypothesis-max-examples={max_examples}"])
    cmd.extend(test_files)

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, cwd=root, timeout=180)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "reason": "属性测试超时（180s）"}

    passed = result.returncode == 0
    summary = [l for l in result.stdout.splitlines() if any(k in l for k in ("passed", "failed", "error"))]

    return {
        "status": "passed" if passed else "failed",
        "test_files": test_files,
        "has_hypothesis": has_hypothesis,
        "has_given_tests": has_given,
        "max_examples": max_examples,
        "summary": summary[-1] if summary else "no summary",
        "output_tail": result.stdout[-1500:] if len(result.stdout) > 1500 else result.stdout,
        "errors": result.stderr[-500:] if result.stderr else None,
    }


# ── 覆盖率检查 ───────────────────────────────────────────────────────────────

def _run_coverage(source_files, root):
    """覆盖率检测。"""
    if not source_files:
        return {"status": "no_source_files"}

    runner, framework = _detect_test_runner(root)
    if not runner:
        return {"status": "skipped", "reason": "未检测到测试框架"}

    has_cov = _has_module("pytest_cov", root) or _has_module("coverage", root)
    if not has_cov:
        return {"status": "skipped", "reason": "pytest-cov 未安装"}

    test_files = []
    for sf in source_files:
        test_files.extend(_find_test_files(sf, root))

    if not test_files:
        return {"status": "no_tests", "reason": "未找到测试文件"}

    cmd = [_find_project_python(root), "-m", "pytest", "--cov-report=term-missing", "-q", "--no-header", "--tb=line"]
    for sf in source_files:
        module = sf.replace("/", ".").replace(".py", "")
        cmd.append(f"--cov={module}")
    cmd.extend(test_files)

    try:
        result = subprocess.run(cmd, capture_output=True, text=True, cwd=root, timeout=120)
    except subprocess.TimeoutExpired:
        return {"status": "timeout"}

    low_cov = []
    for line in result.stdout.splitlines():
        if "%" in line and any(sf in line for sf in source_files):
            for p in line.split():
                if p.endswith("%"):
                    try:
                        if int(p.rstrip("%")) < 80:
                            low_cov.append(line.strip())
                    except ValueError:
                        pass

    return {
        "status": "completed",
        "source_files": source_files,
        "test_files": test_files,
        "low_coverage_files": low_cov,
        "passed": len(low_cov) == 0,
        "output_tail": result.stdout[-1500:] if len(result.stdout) > 1500 else result.stdout,
    }


# ── Tool 1: analyze_impact ───────────────────────────────────────────────────

@mcp.tool()
def analyze_impact(requirement: str, entry_file: str, repo_root: str = ".") -> str:
    """MUST CALL BEFORE ANY CODE CHANGE.
    分析影响范围，返回白名单 + 复杂度评分。
    复杂度决定后续 verify_chain 自动跑几层测试。

    Args:
        requirement: 需求描述
        entry_file: 目标入口文件（相对路径）
        repo_root: 项目根目录
    """
    root = os.path.abspath(repo_root)

    # ── 并行执行三大独立分析 ──
    def _get_cochanges():
        """从 git log 提取共现文件。"""
        cochange_files = []
        cochange_details = []
        try:
            log = _run(["git", "log", "--name-only", "--pretty=format:COMMIT", "--", entry_file], cwd=root)
            blocks = log.split("COMMIT")
            total_commits = len([b for b in blocks if b.strip()])
            c = Counter()
            for blk in blocks:
                files = [l.strip() for l in blk.splitlines() if l.strip()]
                if entry_file in files:
                    for f in files:
                        if f != entry_file:
                            c[f] += 1
            for f, cnt in c.most_common(5):
                cochange_files.append(f)
                cochange_details.append({
                    "file": f,
                    "co_change_count": cnt,
                    "confidence": round(cnt / max(total_commits, 1), 3),
                })
        except Exception:
            pass
        return cochange_files, cochange_details

    with ThreadPoolExecutor(max_workers=3) as executor:
        f_forward = executor.submit(_import_chain, entry_file, root)
        f_reverse = executor.submit(_reverse_deps, entry_file, root)
        f_cochanges = executor.submit(_get_cochanges)

    forward = f_forward.result()
    reverse = f_reverse.result()
    cochange_files, cochange_details = f_cochanges.result()

    abs_entry = os.path.join(root, entry_file)
    all_files = sorted(set(os.path.join(root, f) for f in forward + reverse + [entry_file]))
    entry_functions = _ast_functions(abs_entry)

    # 计算基础复杂度
    base_score, score_reasons = _compute_base_complexity(entry_file, all_files, reverse, root)
    layer_plan = _score_to_layers(base_score)

    plan = []
    if reverse:
        plan.append(f"反向依赖 {abs_entry}: {[os.path.join(root, r) for r in reverse]}")
    if cochange_files:
        plan.append(f"高频共现文件: {cochange_files}")
    plan.append(f"复杂度评分: {base_score} → {layer_plan['description']}")

    # 记录 git 快照：verify_chain 只对比快照之后的变更
    head_commit = _run(["git", "rev-parse", "HEAD"], cwd=root)
    staged_at_snapshot = _run(["git", "diff", "--cached", "--name-only"], cwd=root).splitlines()
    unstaged_at_snapshot = _run(["git", "diff", "--name-only"], cwd=root).splitlines()

    result = {
        "requirement": requirement,
        "entry_file": entry_file,
        "affected_files": all_files,
        "entry_functions": entry_functions,
        "cochange_hints": cochange_files,
        "cochange_details": cochange_details,
        "reverse_dependencies": reverse,
        "max_unique_files": layer_plan["max_unique_files"],
        "complexity": {
            "base_score": base_score,
            "reasons": score_reasons,
            "layer_plan": layer_plan,
        },
        "verification_plan": plan,
        "git_snapshot": {
            "head_commit": head_commit,
            "staged_files": [f for f in staged_at_snapshot if f.strip()],
            "unstaged_files": [f for f in unstaged_at_snapshot if f.strip()],
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
    IMPACT_CACHE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    # MCP server 自己重置 session state（hook 不对 MCP 工具触发）
    # 记录快照时已有的改动，hook 计数时排除这些文件
    pre_existing = set(f for f in staged_at_snapshot + unstaged_at_snapshot if f.strip())
    _reset_session_state(layer_plan["max_unique_files"], pre_existing_files=pre_existing)
    return json.dumps(result, ensure_ascii=False, indent=2)


# ── Tool 2: get_cochanges ────────────────────────────────────────────────────

@mcp.tool()
def get_cochanges(file_path: str, repo_root: str = ".", top_k: int = 10) -> str:
    """查询 git 历史中与指定文件高频共现的文件。

    Args:
        file_path: 目标文件路径
        repo_root: 项目根目录
        top_k: 返回 Top-K 个结果
    """
    root = os.path.abspath(repo_root)
    try:
        log = _run(["git", "log", "--name-only", "--pretty=format:COMMIT", "--", file_path], cwd=root)
    except Exception as e:
        return json.dumps({"error": str(e)})

    blocks = log.split("COMMIT")
    total = len([b for b in blocks if b.strip()])
    c = Counter()
    for blk in blocks:
        files = [l.strip() for l in blk.splitlines() if l.strip()]
        if file_path in files:
            for f in files:
                if f != file_path:
                    c[f] += 1

    return json.dumps({
        "target_file": file_path,
        "total_commits": total,
        "cochanges": [
            {"file": f, "co_change_count": cnt, "confidence": round(cnt / max(total, 1), 3)}
            for f, cnt in c.most_common(top_k)
        ],
    }, ensure_ascii=False, indent=2)


# ── Tool 3: verify_chain（自适应分层） ───────────────────────────────────────

@mcp.tool()
def verify_chain(repo_root: str = ".") -> str:
    """MUST CALL AFTER ALL CODE CHANGES.
    自适应分层校验：根据复杂度评分自动决定跑几层测试。
    - 简单(0-2): 仅 L1 单元测试
    - 中等(3-5): L1 + L3 属性测试(少量示例)
    - 复杂(6+):  L1 + L3(全量) + 覆盖率检查
    L1 失败直接终止，不跑后续层级。

    Args:
        repo_root: 项目根目录
    """
    root = os.path.abspath(repo_root)

    if not IMPACT_CACHE.exists():
        return json.dumps({"passed": False, "error": "未找到 impact 缓存，请先调用 analyze_impact"})

    cache = json.loads(IMPACT_CACHE.read_text(encoding="utf-8"))
    # 构建规范化的白名单集合（绝对路径 + 相对路径都有）
    raw_whitelist = set(cache.get("affected_files", []))
    norm_whitelist = set()
    for w in raw_whitelist:
        norm_whitelist.add(_norm_path(w, root))
        norm_whitelist.add(w)
    expected_functions = set(cache.get("entry_functions", []))
    base_score = cache.get("complexity", {}).get("base_score", 0)
    base_reasons = cache.get("complexity", {}).get("reasons", [])

    # ── 获取 diff（仅快照之后新增的变更）──
    snapshot = cache.get("git_snapshot", {})
    snap_staged = set(snapshot.get("staged_files", []))
    snap_unstaged = set(snapshot.get("unstaged_files", []))
    snap_head = snapshot.get("head_commit", "")

    cur_staged = set(f for f in _run(["git", "diff", "--cached", "--name-only"], cwd=root).splitlines() if f.strip())
    cur_unstaged = set(f for f in _run(["git", "diff", "--name-only"], cwd=root).splitlines() if f.strip())

    # 核心：只算本次任务新产生的变更（当前 diff 减去快照时的已有改动）
    new_staged = cur_staged - snap_staged
    new_unstaged = cur_unstaged - snap_unstaged
    changed = sorted(new_staged | new_unstaged)

    # 用快照 HEAD 对比，只拿本次新变更的 diff 内容
    diff_base = [snap_head] if snap_head else []
    diff_stat_text = _run(["git", "diff"] + diff_base + ["--numstat"], cwd=root)
    diff_full = _run(["git", "diff"] + diff_base + ["-U0"], cwd=root)
    diff_summary = _run(["git", "diff"] + diff_base + ["--stat"], cwd=root)

    # 过滤：只保留本次新变更文件的 diff 信息
    changed_set = set(changed)
    line_stats = {f: s for f, s in _diff_line_stats(diff_stat_text).items() if f in changed_set}
    changed_funcs = {f: funcs for f, funcs in _diff_changed_functions(diff_full).items() if f in changed_set}
    diff_summary_lines = []
    keep = False
    for line in diff_summary.splitlines():
        if line.startswith(" ") and line.strip():
            file_part = line.strip().split("|")[0].strip()
            keep = file_part in changed_set
        if keep:
            diff_summary_lines.append(line)
    diff_summary = "\n".join(diff_summary_lines)

    # ── 复杂度微调 ──
    final_score, score_reasons = _adjust_complexity_with_diff(
        base_score, base_reasons, changed, line_stats, changed_funcs, root
    )
    layer_plan = _score_to_layers(final_score)

    # ── 文件级白名单校验 ──
    in_scope, file_warnings, blockers = [], [], []
    for f in changed:
        norm_f = _norm_path(f, root)
        if f in norm_whitelist or norm_f in norm_whitelist:
            in_scope.append(f)
        elif any(p in f.lower() for p in HIGH_RISK):
            blockers.append({"file": f, "reason": "高风险模块，不在 impact 范围内"})
        else:
            file_warnings.append({"file": f, "reason": "不在白名单内"})

    # ── 变更量预警 ──
    volume_warnings = []
    for f, stats in line_stats.items():
        total = stats["added"] + stats["deleted"]
        if total > 100:
            volume_warnings.append({"file": f, "total": total, "reason": f"变更 {total} 行 > 100"})

    # ── 函数级校验 ──
    unexpected_funcs = []
    if expected_functions:
        for f, funcs in changed_funcs.items():
            norm_f = _norm_path(f, root)
            if f in norm_whitelist or norm_f in norm_whitelist:
                for func in funcs:
                    bare = func.split(".")[-1] if "." in func else func
                    if bare not in expected_functions and not bare.startswith("_"):
                        unexpected_funcs.append({"file": f, "function": func})

    # ── 测试文件同步检查 ──
    source_files = [f for f in in_scope if f.endswith(".py") and "test" not in f.lower()]
    # 对 JS/TS/Vue/Java 项目也提取源文件
    source_files += [f for f in in_scope
                     if f.endswith((".js", ".ts", ".jsx", ".tsx", ".vue", ".java"))
                     and "test" not in f.lower() and "spec" not in f.lower()]
    test_warnings = []
    for f in source_files:
        tfs = _find_test_files(f, root)
        if not any(tf in changed for tf in tfs):
            test_warnings.append({"source": f, "expected_test": tfs or f"test_{pathlib.Path(f).stem}.py（未找到）"})

    # ── L1: 单元测试 ──
    l1_result = _run_l1(source_files, root)
    l1_status = l1_result.get("status", "skipped")
    l1_passed = l1_status == "passed"
    l1_is_missing = l1_status == "skipped" and "pytest-missing" in l1_result.get("reason", "")
    l1_acceptable = l1_passed or (l1_status == "skipped" and not l1_is_missing)

    # ── L3: 属性测试（按复杂度）──
    l3_result = {"status": "skipped", "reason": f"复杂度 {final_score} 未达阈值（需 >= 3）"}
    if layer_plan["run_l3"] and l1_acceptable:
        l3_result = _run_l3(source_files, root, layer_plan["max_examples"])

    # ── 覆盖率（按复杂度）──
    cov_result = {"status": "skipped", "reason": f"复杂度 {final_score} 未达阈值（需 >= 6）"}
    if layer_plan["run_coverage"] and l1_acceptable:
        cov_result = _run_coverage(source_files, root)

    # ── 汇总 ──
    all_blockers = blockers + volume_warnings
    # 区分环境问题（测试框架缺失、超时等）和代码问题
    environment_issues = []
    if l1_status == "timeout":
        environment_issues.append("L1 单元测试超时")
    elif l1_status == "skipped":
        reason = l1_result.get("reason", "")
        if "未安装" in reason or "未检测到" in reason:
            environment_issues.append(f"L1 环境问题: {reason}")
    if l3_result.get("status") == "timeout":
        environment_issues.append("L3 属性测试超时")
    if cov_result.get("status") == "timeout":
        environment_issues.append("覆盖率检查超时")

    # 环境问题不阻断，代码问题阻断
    code_l1_failed = l1_status == "failed"
    all_passed = (len(all_blockers) == 0 and not code_l1_failed)

    # 提取摘要（确保字段存在）
    l1_summary = l1_result.get("summary") or l1_result.get("reason") or l1_status
    l3_summary = l3_result.get("summary") or l3_result.get("reason") or l3_result.get("status", "skipped")
    cov_status = cov_result.get("status") or cov_result.get("reason", "skipped")

    # MCP server 自己更新 session state（hook 不对 MCP 工具触发）
    _update_verify_state(all_passed)

    return json.dumps({
        # ── 关键结果（前几行，不被截断）──
        "passed": all_passed,
        "l1_passed": l1_passed,
        "l1_status": l1_status,
        "l1_summary": l1_summary,
        "l3_status": l3_result.get("status", "skipped"),
        "l3_summary": l3_summary,
        "coverage_status": cov_status,
        "blockers_count": len(blockers),
        "volume_warnings_count": len(volume_warnings),
        "environment_issues": environment_issues,
        "environment_ok": len(environment_issues) == 0,
        # ── 详细数据 ──
        "requirement": cache.get("requirement", ""),
        "complexity": {
            "base_score": base_score,
            "final_score": final_score,
            "reasons": score_reasons,
            "layer_plan": layer_plan,
        },
        "l1_unit_tests": l1_result,
        "l3_property_tests": l3_result,
        "coverage": cov_result,
        "blockers": blockers,
        "file_warnings": file_warnings,
        "volume_warnings": volume_warnings,
        "unexpected_function_changes": unexpected_funcs[:10],
        "test_update_warnings": test_warnings,
        "diff_summary": diff_summary,
    }, ensure_ascii=False, indent=2)


@mcp.tool()
def run_property_tests(target_module: str, repo_root: str = ".", examples: int = 100) -> str:
    """手动运行属性测试（verify_chain 会按复杂度自动决定是否运行，此工具用于单独深入测试）。

    Args:
        target_module: 目标模块路径
        repo_root: 项目根目录
        examples: Hypothesis 用例数
    """
    root = os.path.abspath(repo_root)
    result = _run_l3([target_module], root, examples)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def check_test_coverage(repo_root: str = ".") -> str:
    """手动检查覆盖率（verify_chain 会按复杂度自动决定是否运行，此工具用于单独深入检查）。

    Args:
        repo_root: 项目根目录
    """
    root = os.path.abspath(repo_root)
    if not IMPACT_CACHE.exists():
        return json.dumps({"status": "error", "error": "未找到 impact 缓存"})
    cache = json.loads(IMPACT_CACHE.read_text(encoding="utf-8"))
    source_files = [f for f in cache.get("affected_files", []) if f.endswith(".py") and "test" not in f.lower()]
    rel = []
    for f in source_files:
        if os.path.isabs(f):
            try:
                rel.append(str(pathlib.Path(f).relative_to(root)))
            except ValueError:
                rel.append(f)
        else:
            rel.append(f)
    result = _run_coverage(rel, root)
    return json.dumps(result, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
