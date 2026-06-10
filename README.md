# Claude Code Guardrails

**Prevent Claude Code from going off-track. Enforce impact analysis before changes, automatic verification after changes.**

[中文说明](#中文说明)

---

## Why?

Claude Code is powerful, but it has a few recurring problems:

- **Scope creep** — You ask it to fix one function, it rewrites half the project.
- **Forgotten verification** — It edits code and declares "done" without running any tests.
- **Hallucinated fixes** — The fix looks right but introduces subtle regressions.
- **No memory between turns** — It loses track of what it already changed.

This MCP server + hooks system solves these by enforcing a simple workflow:

```
analyze_impact → edit code → verify_chain → done
```

Claude Code **cannot** skip steps. Hooks intercept unauthorized edits before they happen.

## How It Works

```
┌─────────────────────────────────────────────────────┐
│                    Claude Code                       │
│                                                      │
│  1. analyze_impact("fix bug", "src/Foo.java")       │
│     → returns whitelist + complexity score           │
│                                                      │
│  2. Edit files...                                    │
│     → PreToolUse hook checks whitelist               │
│     → Blocked if file not in whitelist               │
│                                                      │
│  3. verify_chain()                                   │
│     → Checks diff against whitelist                  │
│     → Runs unit tests (L1)                           │
│     → Runs property tests (L3, if complex)           │
│     → Checks coverage (if complex)                   │
│     → returns passed: true / false                   │
│                                                      │
│  4. PostToolUse hook reminds to call verify_chain    │
└─────────────────────────────────────────────────────┘
```

## Features

**Impact Analysis** — Before any code change, `analyze_impact` traces forward dependencies (imports), reverse dependencies (who imports this), and git co-change history. Returns a whitelist of files that are safe to modify.

**Adaptive Complexity Scoring** — Automatically scores change complexity (0-10) based on affected files count, reverse dependencies, high-risk modules, and function count. Higher complexity triggers deeper verification.

| Score | Level   | Verification                        | Max Files |
|-------|---------|-------------------------------------|-----------|
| 0-3   | Simple  | Unit tests only                     | 3         |
| 4-7   | Medium  | Unit tests + property tests         | 5         |
| 8+    | Complex | Unit tests + property tests + coverage | 8      |

**PreToolUse Hook** — Intercepts `Edit`, `Write`, `MultiEdit`, and `Bash` file writes. Blocks changes to files not in the whitelist. Prevents scope creep at the source.

**PostToolUse Hook** — After any file modification, reminds Claude Code to call `verify_chain`. No more "I'm done!" without verification.

**Multi-Language Support** — Works with Python, Java (Maven/Gradle), Vue, JavaScript, and TypeScript projects.

**Smart Test Selection** — For Maven/Gradle, runs only relevant test classes (not the entire suite). For pytest, runs only matching test files.

## Quick Start

```bash
# 1. Clone and install
git clone https://github.com/YOUR_USERNAME/claude-code-guardrails.git
cd claude-code-guardrails
python3 -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
pip install -e .

# 2. Configure Claude Code hooks (see INSTALL.md for details)
# 3. Start using — Claude Code will follow the protocol automatically
```

See [INSTALL.md](INSTALL.md) for detailed setup instructions.

## Project Structure

```
claude-code-guardrails/
├── src/
│   └── server.py              # MCP server (5 tools)
├── scripts/
│   ├── check_whitelist.py     # PreToolUse hook — whitelist enforcement
│   └── auto_verify.py         # PostToolUse hook — verification reminder
├── test_guardrails.py         # Unit tests (118 assertions)
├── pyproject.toml
├── INSTALL.md                 # Detailed installation guide
├── CLAUDE.md                  # Protocol instructions for Claude Code
└── README.md
```

## MCP Tools

| Tool | Purpose | When to Use |
|------|---------|-------------|
| `analyze_impact` | Analyze impact scope, generate whitelist | Before any code change |
| `verify_chain` | Verify changes, run tests | After all code changes |
| `get_cochanges` | Query git co-change history | Rarely needed (included in analyze_impact) |
| `run_property_tests` | Run property-based tests manually | Deep testing on demand |
| `check_test_coverage` | Check code coverage manually | Coverage check on demand |

In practice, you only need the first two. The rest are available for edge cases.

## Configuration

### Hook Configuration

Add to your `~/.claude/settings.json` (paths adjusted to your install location):

```json
{
  "permissions": {
    "allow": ["mcp__engineering-guardrails__*"]
  },
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|Edit|Write|MultiEdit",
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/.venv/bin/python /path/to/scripts/check_whitelist.py"
          }
        ],
        "description": "Block file modifications outside whitelist"
      }
    ],
    "PostToolUse": [
      {
        "matcher": "Edit|Write|MultiEdit",
        "hooks": [
          {
            "type": "command",
            "command": "/path/to/.venv/bin/python /path/to/scripts/auto_verify.py"
          }
        ],
        "description": "Remind to call verify_chain after edits"
      }
    ]
  }
}
```

### CLAUDE.md Protocol

Copy the `CLAUDE.md` to your project root or `~/.claude/CLAUDE.md`. This file tells Claude Code to follow the analyze → edit → verify workflow.

## Supported Languages

| Language | Import Analysis | Test Discovery | Test Runner |
|----------|----------------|----------------|-------------|
| Python   | AST parsing    | `test_*.py`    | pytest      |
| Java     | Regex + index  | `*Test.java`   | Maven / Gradle |
| JavaScript/TypeScript | Regex | `*.spec.*`, `*.test.*` | vitest / jest |
| Vue SFC  | Script extraction | Same as JS/TS | vitest / jest |

## Requirements

- Python >= 3.10
- Claude Code (with hooks support)
- Git (for co-change analysis and diff)

## License

MIT

---

<a id="中文说明"></a>

## 中文说明

### 这是什么？

Claude Code 的工程护栏系统。通过 MCP 服务 + Hooks 强制 Claude Code 遵守以下工作流：

1. **改代码之前** — 必须先调用 `analyze_impact` 分析影响范围，生成可修改文件的白名单
2. **改代码时** — Hook 自动拦截白名单外的文件修改，防止越界
3. **改完代码后** — 必须调用 `verify_chain` 验证改动：检查 diff 是否在白名单内、自动跑测试
4. **通过后才能结束** — `passed: true` 才算完成

### 核心机制

- **白名单门禁**：没调用 `analyze_impact` 就不能改代码，改了白名单外的文件会被阻断
- **自适应复杂度**：根据变更影响范围自动打分（0-10），分数越高验证越严格
- **多语言支持**：Python、Java（Maven/Gradle）、Vue、JavaScript、TypeScript
- **智能测试选择**：Maven 只跑相关测试类而非全量，pytest 只跑匹配的测试文件

### 安装

详见 [INSTALL.md](INSTALL.md)（含中文说明）。

### 使用方式

安装配置完成后，正常跟 Claude Code 对话即可。它会自动：
1. 在修改代码前调用 `analyze_impact`
2. 被 Hook 约束只能修改白名单内的文件
3. 修改完成后调用 `verify_chain` 验证

如果它忘了某一步，Hook 会替它记住。
