#!/usr/bin/env python3
"""Tests for engineering-guardrails core logic."""

import ast
import json
import os
import pathlib
import sys
import tempfile
import shutil

# Add src to path so we can import server
sys.path.insert(0, str(pathlib.Path(__file__).parent / "src"))
sys.path.insert(0, str(pathlib.Path(__file__).parent / "scripts"))

import server


class TestContext:
    """Simple test harness."""

    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.errors = []

    def assert_eq(self, actual, expected, msg=""):
        if actual == expected:
            self.passed += 1
        else:
            self.failed += 1
            self.errors.append(f"FAIL: {msg}\n  expected: {expected}\n  actual:   {actual}")

    def assert_true(self, val, msg=""):
        if val:
            self.passed += 1
        else:
            self.failed += 1
            self.errors.append(f"FAIL: {msg} — expected True, got {val}")

    def assert_false(self, val, msg=""):
        if not val:
            self.passed += 1
        else:
            self.failed += 1
            self.errors.append(f"FAIL: {msg} — expected False, got {val}")

    def assert_in(self, item, collection, msg=""):
        if item in collection:
            self.passed += 1
        else:
            self.failed += 1
            self.errors.append(f"FAIL: {msg} — {item!r} not in {collection!r}")

    def report(self):
        total = self.passed + self.failed
        print(f"\n{'='*60}")
        print(f"Results: {self.passed}/{total} passed, {self.failed} failed")
        if self.errors:
            print(f"\nFailures:")
            for e in self.errors:
                print(f"  {e}")
        print(f"{'='*60}")
        return self.failed == 0


def test_find_project_python(t):
    """Test venv detection."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # No venv → fallback to python3
        result = server._find_project_python(tmpdir)
        t.assert_eq(result, "python3", "No venv should return python3")

        # Create .venv/bin/python3
        venv_dir = os.path.join(tmpdir, ".venv", "bin")
        os.makedirs(venv_dir)
        py_path = os.path.join(venv_dir, "python3")
        with open(py_path, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(py_path, 0o755)
        result = server._find_project_python(tmpdir)
        t.assert_eq(result, py_path, "Should find .venv/bin/python3")


def test_norm_path(t):
    """Test path normalization."""
    # Relative path
    result = server._norm_path("src/foo.py", "/project")
    t.assert_true(result.startswith("/"), f"Should be absolute: {result}")
    t.assert_true(result.endswith("src/foo.py"), f"Should end with src/foo.py: {result}")

    # Absolute path
    result = server._norm_path("/project/src/foo.py", "/project")
    t.assert_eq(result, "/project/src/foo.py", "Absolute path should stay as-is")


def test_reverse_deps_precision(t):
    """Test that _reverse_deps uses exact matching, not substring."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create target file
        os.makedirs(os.path.join(tmpdir, "models"))
        with open(os.path.join(tmpdir, "models", "user.py"), "w") as f:
            f.write("class User:\n    pass\n")

        # Create file that imports models.user (should match)
        with open(os.path.join(tmpdir, "service.py"), "w") as f:
            f.write("from models.user import User\n\ndef get_user():\n    pass\n")

        # Create file that imports something with substring "user" but not the module
        with open(os.path.join(tmpdir, "helper.py"), "w") as f:
            f.write("from models.user_profile import Profile\n\ndef get_profile():\n    pass\n")

        # Create file with no import
        with open(os.path.join(tmpdir, "unrelated.py"), "w") as f:
            f.write("x = 1\n")

        deps = server._reverse_deps("models/user.py", tmpdir)
        t.assert_in("service.py", deps, "service.py imports models.user, should be a reverse dep")
        t.assert_true("unrelated.py" not in deps, "unrelated.py has no imports, should NOT be a reverse dep")
        # helper.py imports models.user_profile, not models.user
        t.assert_true("helper.py" not in deps,
                       "helper.py imports models.user_profile NOT models.user, should NOT match")


def test_score_to_layers(t):
    """Test complexity score → layer mapping."""
    # Simple: score 0-3
    plan = server._score_to_layers(0)
    t.assert_eq(plan["level"], "simple", "Score 0 → simple")
    t.assert_true(plan["run_l1"], "Simple should run L1")
    t.assert_false(plan["run_l3"], "Simple should NOT run L3")
    t.assert_eq(plan["max_unique_files"], 3, "Simple allows 3 files")

    plan = server._score_to_layers(3)
    t.assert_eq(plan["level"], "simple", "Score 3 → simple")

    # Medium: score 4-7
    plan = server._score_to_layers(4)
    t.assert_eq(plan["level"], "medium", "Score 4 → medium")
    t.assert_true(plan["run_l3"], "Medium should run L3")
    t.assert_eq(plan["max_unique_files"], 5, "Medium allows 5 files")

    plan = server._score_to_layers(7)
    t.assert_eq(plan["level"], "medium", "Score 7 → medium")

    # Complex: score 8+
    plan = server._score_to_layers(8)
    t.assert_eq(plan["level"], "complex", "Score 8 → complex")
    t.assert_true(plan["run_coverage"], "Complex should run coverage")
    t.assert_eq(plan["max_unique_files"], 8, "Complex allows 8 files")

    plan = server._score_to_layers(12)
    t.assert_eq(plan["level"], "complex", "Score 12 → complex")


def test_compute_base_complexity(t):
    """Test complexity scoring with various inputs."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create a simple entry file with many functions
        entry = os.path.join(tmpdir, "main.py")
        funcs = "\n".join([f"def func_{i}():\n    pass\n" for i in range(25)])
        with open(entry, "w") as f:
            f.write(funcs)

        # Few affected files → low score
        score, reasons = server._compute_base_complexity(
            "main.py", [entry], [], tmpdir
        )
        t.assert_true(score <= 2, f"1 file, no deps → low score, got {score}")

        # Many affected files → higher score
        many_files = [f"/fake/path/file_{i}.py" for i in range(12)]
        score, reasons = server._compute_base_complexity(
            "main.py", many_files, [], tmpdir
        )
        t.assert_true(score >= 3, f"12 affected files → score >= 3, got {score}")
        t.assert_true(any("12" in r for r in reasons), "Should mention file count")

        # High-risk module
        score, reasons = server._compute_base_complexity(
            "main.py", ["/fake/auth/login.py"], [], tmpdir
        )
        t.assert_true(score >= 2, f"Auth file → score >= 2, got {score}")
        t.assert_true(any("高风险" in r for r in reasons), "Should mention high risk")

        # Many functions → higher score
        score, reasons = server._compute_base_complexity(
            "main.py", [entry], [], tmpdir
        )
        t.assert_true(any("25" in r for r in reasons), "Should mention function count")


def test_adjust_complexity_with_diff(t):
    """Test diff-based complexity adjustment doesn't call git in loop."""
    # This should work without any git calls for the changed_files loop
    line_stats = {
        "file1.py": {"added": 150, "deleted": 20},
        "file2.py": {"added": 30, "deleted": 10},
    }
    changed_funcs = {
        "file1.py": ["func_a", "func_b", "func_c", "func_d"],
    }

    # Use a non-git directory so git commands will fail gracefully
    with tempfile.TemporaryDirectory() as tmpdir:
        score, reasons = server._adjust_complexity_with_diff(
            3, ["base reason"], ["file1.py", "file2.py"],
            line_stats, changed_funcs, tmpdir
        )
        # base 3 + 2 (>200 lines) + 1 (4 functions) = 6
        t.assert_true(score >= 5, f"Expected score >= 5, got {score}")
        t.assert_true(any("变更行数" in r for r in reasons), "Should mention line count")
        t.assert_true(any("函数" in r for r in reasons), "Should mention function count")


def test_diff_changed_functions(t):
    """Test function extraction from git diff."""
    diff_text = """--- a/src/models.py
+++ b/src/models.py
@@ -10,3 +10,5 @@ def get_user():
     pass
@@ -20,3 +22,5 @@ class UserService:
     def update(self):
--- a/src/views.py
+++ b/src/views.py
@@ -5,2 +5,3 @@ def render_home():
     return template
"""
    result = server._diff_changed_functions(diff_text)
    t.assert_in("src/models.py", result, "Should find models.py")
    t.assert_in("get_user", result["src/models.py"], "Should find get_user")
    t.assert_in("src/views.py", result, "Should find views.py")
    t.assert_in("render_home", result["src/views.py"], "Should find render_home")

    # Non-Python file with garbage context
    diff_text2 = """--- a/style.css
+++ b/style.css
@@ -1,3 +1,4 @@ /* some random css context */
 .container {
"""
    result2 = server._diff_changed_functions(diff_text2)
    # "/* some random css context */" should not pass ident_re
    if "style.css" in result2:
        t.assert_eq(len(result2["style.css"]), 0,
                     "CSS hunk context should not produce valid function names")


def test_detect_test_runner(t):
    """Test test framework detection."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Empty project → no runner
        runner, framework = server._detect_test_runner(tmpdir)
        t.assert_true(runner is None, "Empty project → no runner")

        # package.json with vitest
        pkg = {"scripts": {"test": "vitest"}, "devDependencies": {"vitest": "^1.0"}}
        with open(os.path.join(tmpdir, "package.json"), "w") as f:
            json.dump(pkg, f)
        runner, framework = server._detect_test_runner(tmpdir)
        t.assert_eq(framework, "vitest", "Should detect vitest")

    with tempfile.TemporaryDirectory() as tmpdir:
        # Go project
        with open(os.path.join(tmpdir, "go.mod"), "w") as f:
            f.write("module example.com/foo\n")
        runner, framework = server._detect_test_runner(tmpdir)
        t.assert_eq(framework, "go", "Should detect Go")
        t.assert_eq(runner[0], "go", "Go runner should use go command")

    with tempfile.TemporaryDirectory() as tmpdir:
        # Rust project
        with open(os.path.join(tmpdir, "Cargo.toml"), "w") as f:
            f.write("[package]\nname = \"test\"\n")
        runner, framework = server._detect_test_runner(tmpdir)
        t.assert_eq(framework, "rust", "Should detect Rust")


def test_whitelist_check_suffix(t):
    """Test check_whitelist.py's _check_whitelist with suffix matching."""
    # Import from scripts
    import check_whitelist as cw

    # Exact match
    wl = {"/project/src/models/user.py"}
    t.assert_true(cw._check_whitelist("/project/src/models/user.py", wl),
                  "Exact path should match")

    # Suffix match (at least 2 parts)
    wl = {"/project/src/models/user.py"}
    t.assert_true(cw._check_whitelist("src/models/user.py", wl),
                  "Suffix match should work with 2+ parts")

    # Single filename should NOT match (security fix)
    wl = {"/project/src/models/user.py"}
    t.assert_false(cw._check_whitelist("/other/project/models/user.py", wl),
                   "Different path should not match even if filename same")


def test_extract_redirect_targets(t):
    """Test redirect target extraction without duplicates."""
    import check_whitelist as cw

    # Simple redirect
    targets = cw._extract_redirect_targets("echo hello > output.txt")
    t.assert_in("output.txt", targets, "Should find output.txt")

    # Append redirect
    targets = cw._extract_redirect_targets("echo hello >> output.txt")
    t.assert_in("output.txt", targets, "Should find append target")
    t.assert_eq(len(targets), 1, "Should not duplicate for >>")

    # stderr redirect should be excluded
    targets = cw._extract_redirect_targets("cmd 2>&1")
    t.assert_eq(len(targets), 0, "stderr redirect should be excluded")

    # hex literal comparison should not be treated as redirect
    t.assert_false(cw._is_file_redirect("if value > 0x024F:"),
                   "Hex comparison > 0x024F should not be file redirect")
    targets = cw._extract_redirect_targets("if code > 0x024F: print(code)")
    t.assert_eq(len(targets), 0, "Hex literal should not be extracted as redirect target")

    # but actual file redirect should still work
    t.assert_true(cw._is_file_redirect("echo hello > output.txt"),
                  "Real file redirect should still be detected")


def test_read_only_command_bypass(t):
    """Test that read-only commands bypass write detection."""
    import check_whitelist as cw

    # redis-cli KEYS should be read-only
    cmd = 'redis-cli -h 192.168.1.1 -p 6379 KEYS "sys_dict:*" 2>/dev/null | xargs -I {} sh -c \'echo {}\''
    t.assert_false(cw._is_write_command(cmd), "redis-cli KEYS should not be a write command")

    # redis-cli GET
    cmd2 = 'redis-cli GET mykey'
    t.assert_false(cw._is_write_command(cmd2), "redis-cli GET should not be a write command")

    # kubectl get
    cmd3 = 'kubectl get pods -n default | grep running'
    t.assert_false(cw._is_write_command(cmd3), "kubectl get should not be a write command")

    # docker ps
    cmd4 = 'docker ps -a | head -5'
    t.assert_false(cw._is_write_command(cmd4), "docker ps should not be a write command")

    # Actual write commands should still be detected
    t.assert_true(cw._is_write_command("echo hello > file.txt"), "File redirect should be write")
    t.assert_true(cw._is_write_command("rm -rf /tmp/foo"), "rm should be write")
    t.assert_true(cw._is_write_command("cp a.txt b.txt"), "cp should be write")
    t.assert_true(cw._is_write_command("sed -i 's/a/b/' file.txt"), "sed -i should be write")


def test_high_risk_includes_frontend(t):
    """Test that HIGH_RISK now includes frontend patterns."""
    t.assert_in("router", server.HIGH_RISK, "Should include router")
    t.assert_in("store", server.HIGH_RISK, "Should include store")
    t.assert_in("middleware", server.HIGH_RISK, "Should include middleware")


def test_session_state_management(t):
    """Test that MCP server manages session state directly (not via hooks)."""
    # Save original SESSION_STATE path and use a temp one
    original_state = server.SESSION_STATE
    with tempfile.TemporaryDirectory() as tmpdir:
        temp_state = pathlib.Path(tmpdir) / "session_state.json"
        server.SESSION_STATE = temp_state

        try:
            # Test _reset_session_state
            server._reset_session_state(5)
            state = json.loads(temp_state.read_text(encoding="utf-8"))
            t.assert_eq(state["modified_files"], [], "Reset should clear modified_files")
            t.assert_eq(state["max_unique_files"], 5, "Reset should set max_unique_files")
            t.assert_false(state["verify_passed"], "Reset should set verify_passed=False")
            t.assert_false(state["verify_required"], "Reset should set verify_required=False")

            # Simulate hook adding files
            state["modified_files"] = ["/file1.py", "/file2.py", "/file3.py"]
            temp_state.write_text(json.dumps(state), encoding="utf-8")

            # Test _update_verify_state with passed=True
            server._update_verify_state(True)
            state = json.loads(temp_state.read_text(encoding="utf-8"))
            t.assert_true(state["verify_passed"], "verify_passed should be True after pass")
            t.assert_false(state["verify_required"], "verify_required should be False after pass")
            t.assert_eq(state["modified_files"], [], "Files should be cleared after verify pass")

            # Simulate hook adding files again
            state["modified_files"] = ["/file4.py"]
            temp_state.write_text(json.dumps(state), encoding="utf-8")

            # Test _update_verify_state with passed=False
            server._update_verify_state(False)
            state = json.loads(temp_state.read_text(encoding="utf-8"))
            t.assert_false(state["verify_passed"], "verify_passed should be False after fail")
            t.assert_true(state["verify_required"], "verify_required should be True after fail")
            t.assert_eq(state["modified_files"], ["/file4.py"], "Files should NOT be cleared after verify fail")

        finally:
            server.SESSION_STATE = original_state


def test_pre_existing_files_not_counted(t):
    """Test that pre-existing modified files don't count against the file limit."""
    import check_whitelist as cw
    original_state_path = cw.STATE
    with tempfile.TemporaryDirectory() as tmpdir:
        temp_state = pathlib.Path(tmpdir) / "session_state.json"
        cw.STATE = temp_state
        try:
            # Simulate analyze_impact setting pre-existing files
            state = {
                "modified_files": [],
                "max_unique_files": 3,
                "verify_passed": False,
                "verify_required": False,
                "pre_existing_files": ["/project/logback.xml", "/project/prescription.vue"],
            }
            temp_state.write_text(json.dumps(state), encoding="utf-8")

            # Hook tracks a pre-existing file being edited
            ok, count, limit = cw._track_file("/project/logback.xml")
            t.assert_eq(count, 0, "Pre-existing file should not count toward limit")
            t.assert_true(ok, "Pre-existing file edit should not block")

            # Hook tracks a new file
            ok, count, limit = cw._track_file("/project/DictUtils.java")
            t.assert_eq(count, 1, "New file should count as 1")
            t.assert_true(ok, "1 file should be within limit of 3")

            # Track more new files
            cw._track_file("/project/DictAspect.java")
            ok, count, limit = cw._track_file("/project/UserService.java")
            t.assert_eq(count, 3, "3 new files should count as 3")
            # 3 < 3 is False → blocked
            t.assert_false(ok, "3 files should hit limit of 3")

        finally:
            cw.STATE = original_state_path


def test_reset_session_state_with_pre_existing(t):
    """Test that _reset_session_state stores pre-existing files."""
    original_state = server.SESSION_STATE
    with tempfile.TemporaryDirectory() as tmpdir:
        temp_state = pathlib.Path(tmpdir) / "session_state.json"
        server.SESSION_STATE = temp_state
        try:
            pre = {"logback.xml", "prescription.vue"}
            server._reset_session_state(5, pre_existing_files=pre)
            state = json.loads(temp_state.read_text(encoding="utf-8"))
            t.assert_eq(len(state["pre_existing_files"]), 2, "Should store 2 pre-existing files")
            t.assert_in("logback.xml", state["pre_existing_files"], "Should contain logback.xml")
            t.assert_in("prescription.vue", state["pre_existing_files"], "Should contain prescription.vue")
        finally:
            server.SESSION_STATE = original_state


def test_detect_lang(t):
    """Test language detection by file extension."""
    t.assert_eq(server._detect_lang("foo.py"), "python", ".py → python")
    t.assert_eq(server._detect_lang("Bar.java"), "java", ".java → java")
    t.assert_eq(server._detect_lang("App.vue"), "vue", ".vue → vue")
    t.assert_eq(server._detect_lang("main.js"), "js", ".js → js")
    t.assert_eq(server._detect_lang("index.tsx"), "ts", ".tsx → ts")
    t.assert_eq(server._detect_lang("style.css"), "other", ".css → other")
    t.assert_eq(server._detect_lang("data.yaml"), "other", ".yaml → other")


def test_extract_vue_script(t):
    """Test Vue SFC script extraction."""
    vue_text = """<template><div>Hello</div></template>
<script setup>
import { ref } from 'vue'
const count = ref(0)
</script>
<style scoped>.hello { color: red; }</style>"""
    script = server._extract_vue_script(vue_text)
    t.assert_true("import { ref } from 'vue'" in script, "Should extract import from script")
    t.assert_true("const count = ref(0)" in script, "Should extract variable from script")
    t.assert_true(".hello" not in script, "Should NOT include style content")

    # No script tag
    t.assert_eq(server._extract_vue_script("<template>Only</template>"), "", "No script → empty")


def test_file_imports_java(t):
    """Test Java import parsing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        java_file = os.path.join(tmpdir, "DictAspect.java")
        with open(java_file, "w") as f:
            f.write("""package com.example.aspect;

import java.util.Map;
import java.util.HashMap;
import org.springframework.stereotype.Component;
import com.example.service.UserService;
import static com.example.util.Constants.MAX_RETRY;

@Component
public class DictAspect {
    public void doSomething() {}
}
""")
        imports = server._file_imports(java_file)
        t.assert_in("util", imports, "Should find java.util package name")
        t.assert_in("Map", imports, "Should find java.util.Map class name")
        t.assert_in("springframework", imports, "Should find springframework package")
        t.assert_in("Component", imports, "Should find Component class")
        t.assert_in("service", imports, "Should find com.example.service package")
        t.assert_in("UserService", imports, "Should find UserService class")
        t.assert_in("Constants", imports, "Should find Constants from static import")


def test_file_imports_js_ts(t):
    """Test JS/TS import parsing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        js_file = os.path.join(tmpdir, "app.ts")
        with open(js_file, "w") as f:
            f.write("""import { ref, computed } from 'vue'
import axios from 'axios'
import { UserService } from './services/userService'
import type { Config } from '../config'
const lazy = await import('./utils/helper')
""")
        imports = server._file_imports(js_file)
        t.assert_in("vue", imports, "Should find npm package vue")
        t.assert_in("axios", imports, "Should find npm package axios")
        t.assert_in("userService", imports, "Should find local module userService")
        t.assert_in("config", imports, "Should find local module config")
        t.assert_in("helper", imports, "Should find dynamic import helper")


def test_file_imports_vue(t):
    """Test Vue SFC import parsing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        vue_file = os.path.join(tmpdir, "App.vue")
        with open(vue_file, "w") as f:
            f.write("""<template><div /></template>
<script setup>
import { onMounted } from 'vue'
import { useStore } from '@/stores/main'
import UserList from './components/UserList.vue'
</script>
""")
        imports = server._file_imports(vue_file)
        t.assert_in("vue", imports, "Should find vue package")
        t.assert_in("@", imports, "Should find @ alias import")
        t.assert_in("UserList", imports, "Should find local component UserList")


def test_file_functions_java(t):
    """Test Java method extraction."""
    with tempfile.TemporaryDirectory() as tmpdir:
        java_file = os.path.join(tmpdir, "UserService.java")
        with open(java_file, "w") as f:
            f.write("""package com.example.service;

public class UserService {
    public User getUser(Long id) {
        return userRepository.findById(id);
    }

    private void validateInput(User user) {
        if (user.getName() == null) throw new IllegalArgumentException();
    }

    protected List<User> searchUsers(String query, int limit) {
        return userRepository.search(query, limit);
    }

    public static UserService create() {
        return new UserService();
    }
}
""")
        funcs = server._file_functions(java_file)
        t.assert_in("getUser", funcs, "Should find public method getUser")
        t.assert_in("validateInput", funcs, "Should find private method validateInput")
        t.assert_in("searchUsers", funcs, "Should find protected method searchUsers")
        t.assert_in("create", funcs, "Should find static method create")


def test_file_functions_js(t):
    """Test JS/TS function extraction."""
    with tempfile.TemporaryDirectory() as tmpdir:
        js_file = os.path.join(tmpdir, "utils.js")
        with open(js_file, "w") as f:
            f.write("""export function formatDate(date) {
    return date.toISOString();
}

async function fetchData(url) {
    return await fetch(url);
}

const calculateTotal = (items) => {
    return items.reduce((sum, item) => sum + item.price, 0);
}

class Helper {
    process(data) {
        return data;
    }
}
""")
        funcs = server._file_functions(js_file)
        t.assert_in("formatDate", funcs, "Should find exported function formatDate")
        t.assert_in("fetchData", funcs, "Should find async function fetchData")
        t.assert_in("calculateTotal", funcs, "Should find arrow function calculateTotal")
        t.assert_in("process", funcs, "Should find class method process")


def test_find_test_files_java(t):
    """Test Java test file discovery."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create Maven project structure
        src_main = os.path.join(tmpdir, "src", "main", "java", "com", "example")
        src_test = os.path.join(tmpdir, "src", "test", "java", "com", "example")
        os.makedirs(src_main)
        os.makedirs(src_test)

        # Source file
        with open(os.path.join(src_main, "UserService.java"), "w") as f:
            f.write("public class UserService {}\n")

        # Test file
        with open(os.path.join(src_test, "UserServiceTest.java"), "w") as f:
            f.write("public class UserServiceTest {}\n")

        tests = server._find_test_files("src/main/java/com/example/UserService.java", tmpdir)
        t.assert_true(len(tests) > 0, "Should find Java test file")
        t.assert_true(any("UserServiceTest.java" in t for t in tests),
                      "Should find UserServiceTest.java")


def test_find_test_files_js(t):
    """Test JS/Vue test file discovery."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create source file
        src_dir = os.path.join(tmpdir, "src", "components")
        os.makedirs(src_dir)
        with open(os.path.join(src_dir, "UserList.vue"), "w") as f:
            f.write("<template><div /></template>\n")

        # Create test file in __tests__ directory
        tests_dir = os.path.join(src_dir, "__tests__")
        os.makedirs(tests_dir)
        with open(os.path.join(tests_dir, "UserList.spec.ts"), "w") as f:
            f.write("describe('UserList', () => {});\n")

        tests = server._find_test_files("src/components/UserList.vue", tmpdir)
        t.assert_true(len(tests) > 0, "Should find JS test file")
        t.assert_true(any("UserList.spec.ts" in t for t in tests),
                      "Should find UserList.spec.ts")


def test_reverse_deps_java(t):
    """Test Java reverse dependency analysis."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create target file
        os.makedirs(os.path.join(tmpdir, "src", "main", "java", "com", "example", "service"))
        target = os.path.join(tmpdir, "src", "main", "java", "com", "example", "service", "UserService.java")
        with open(target, "w") as f:
            f.write("public class UserService {}\n")

        # Create file that imports UserService
        os.makedirs(os.path.join(tmpdir, "src", "main", "java", "com", "example", "controller"))
        dep_file = os.path.join(tmpdir, "src", "main", "java", "com", "example", "controller", "UserController.java")
        with open(dep_file, "w") as f:
            f.write("import com.example.service.UserService;\npublic class UserController {}\n")

        # Create file with no relevant import
        no_dep = os.path.join(tmpdir, "src", "main", "java", "com", "example", "controller", "OtherController.java")
        with open(no_dep, "w") as f:
            f.write("import com.example.service.OrderService;\npublic class OtherController {}\n")

        deps = server._reverse_deps("src/main/java/com/example/service/UserService.java", tmpdir)
        t.assert_true(any("UserController" in d for d in deps),
                      "UserController imports UserService, should be a reverse dep")
        t.assert_true(not any("OtherController" in d for d in deps),
                      "OtherController imports OrderService, NOT UserService")


def test_resolve_local_java(t):
    """Test Java source file resolution by class name."""
    with tempfile.TemporaryDirectory() as tmpdir:
        os.makedirs(os.path.join(tmpdir, "src", "main", "java", "com", "example"))
        java_file = os.path.join(tmpdir, "src", "main", "java", "com", "example", "UserService.java")
        with open(java_file, "w") as f:
            f.write("public class UserService {}\n")

        found = server._resolve_local(["UserService"], tmpdir, "java")
        t.assert_true(len(found) > 0, "Should find UserService.java")
        t.assert_true(any("UserService.java" in f for f in found),
                      "Should resolve UserService class name to file")


def test_detect_test_runner_maven(t):
    """Test Maven/Gradle test runner detection."""
    with tempfile.TemporaryDirectory() as tmpdir:
        with open(os.path.join(tmpdir, "pom.xml"), "w") as f:
            f.write("<project></project>\n")
        runner, framework = server._detect_test_runner(tmpdir)
        t.assert_eq(framework, "maven", "Should detect Maven")
        t.assert_in("mvn", runner, "Maven runner should use mvn command")

    with tempfile.TemporaryDirectory() as tmpdir:
        with open(os.path.join(tmpdir, "build.gradle"), "w") as f:
            f.write("apply plugin: 'java'\n")
        runner, framework = server._detect_test_runner(tmpdir)
        t.assert_eq(framework, "gradle", "Should detect Gradle")


def test_detect_fe_runner(t):
    """Test frontend-only runner detection skips Maven."""
    # Vue project with vitest
    with tempfile.TemporaryDirectory() as tmpdir:
        with open(os.path.join(tmpdir, "pom.xml"), "w") as f:
            f.write("<project></project>\n")  # Maven exists but...
        pkg = {"scripts": {"test": "vitest run"}, "devDependencies": {"vitest": "^1.0"}}
        with open(os.path.join(tmpdir, "package.json"), "w") as f:
            json.dump(pkg, f)
        runner, framework = server._detect_fe_runner(tmpdir)
        t.assert_eq(framework, "vitest", "_detect_fe_runner should find vitest, not Maven")

    # No package.json → no frontend runner
    with tempfile.TemporaryDirectory() as tmpdir:
        with open(os.path.join(tmpdir, "pom.xml"), "w") as f:
            f.write("<project></project>\n")
        runner, framework = server._detect_fe_runner(tmpdir)
        t.assert_true(runner is None, "_detect_fe_runner should return None without package.json")


if __name__ == "__main__":
    t = TestContext()

    print("Running _find_project_python tests...")
    test_find_project_python(t)

    print("Running _norm_path tests...")
    test_norm_path(t)

    print("Running _reverse_deps precision tests...")
    test_reverse_deps_precision(t)

    print("Running _score_to_layers tests...")
    test_score_to_layers(t)

    print("Running _compute_base_complexity tests...")
    test_compute_base_complexity(t)

    print("Running _adjust_complexity_with_diff tests...")
    test_adjust_complexity_with_diff(t)

    print("Running _diff_changed_functions tests...")
    test_diff_changed_functions(t)

    print("Running _detect_test_runner tests...")
    test_detect_test_runner(t)

    print("Running _check_whitelist suffix matching tests...")
    test_whitelist_check_suffix(t)

    print("Running _extract_redirect_targets tests...")
    test_extract_redirect_targets(t)

    print("Running read-only command bypass tests...")
    test_read_only_command_bypass(t)

    print("Running HIGH_RISK frontend pattern tests...")
    test_high_risk_includes_frontend(t)

    print("Running session state management tests...")
    test_session_state_management(t)

    print("Running pre-existing files exclusion tests...")
    test_pre_existing_files_not_counted(t)

    print("Running _reset_session_state with pre-existing files tests...")
    test_reset_session_state_with_pre_existing(t)

    print("Running _detect_lang tests...")
    test_detect_lang(t)

    print("Running _extract_vue_script tests...")
    test_extract_vue_script(t)

    print("Running _file_imports (Java) tests...")
    test_file_imports_java(t)

    print("Running _file_imports (JS/TS) tests...")
    test_file_imports_js_ts(t)

    print("Running _file_imports (Vue) tests...")
    test_file_imports_vue(t)

    print("Running _file_functions (Java) tests...")
    test_file_functions_java(t)

    print("Running _file_functions (JS) tests...")
    test_file_functions_js(t)

    print("Running _find_test_files (Java) tests...")
    test_find_test_files_java(t)

    print("Running _find_test_files (JS) tests...")
    test_find_test_files_js(t)

    print("Running _reverse_deps (Java) tests...")
    test_reverse_deps_java(t)

    print("Running _resolve_local (Java) tests...")
    test_resolve_local_java(t)

    print("Running _detect_test_runner (Maven) tests...")
    test_detect_test_runner_maven(t)

    print("Running _detect_fe_runner tests...")
    test_detect_fe_runner(t)

    success = t.report()
    sys.exit(0 if success else 1)
