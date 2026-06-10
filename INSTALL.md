# Installation Guide / 安装指南

## Prerequisites / 前置要求

- **Python** >= 3.10
- **Git**
- **Claude Code** (with hooks support)

---

## Step 1: Clone & Install / 克隆并安装

```bash
# Clone the repository
git clone https://github.com/YOUR_USERNAME/claude-code-guardrails.git
cd claude-code-guardrails

# Create virtual environment
python3 -m venv .venv

# Activate virtual environment
source .venv/bin/activate          # macOS / Linux
# .venv\Scripts\activate           # Windows

# Install dependencies
pip install -e .
```

Verify the installation:

```bash
python -c "import server; print('OK')"
```

---

## Step 2: Configure MCP Server / 配置 MCP 服务

Add the MCP server to your Claude Code configuration. Edit `~/.claude/settings.json` (or your project's `.claude/settings.json`):

```json
{
  "mcpServers": {
    "engineering-guardrails": {
      "command": "/ABSOLUTE/PATH/TO/claude-code-guardrails/.venv/bin/python",
      "args": ["/ABSOLUTE/PATH/TO/claude-code-guardrails/src/server.py"],
      "transport": "stdio"
    }
  }
}
```

> **Important**: Replace `/ABSOLUTE/PATH/TO/` with the actual absolute path. Do **not** use `~` or relative paths.

---

## Step 3: Configure Hooks / 配置钩子

In the **same** `settings.json`, add the hooks configuration:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|Edit|Write|MultiEdit",
        "hooks": [
          {
            "type": "command",
            "command": "/ABSOLUTE/PATH/TO/claude-code-guardrails/.venv/bin/python /ABSOLUTE/PATH/TO/claude-code-guardrails/scripts/check_whitelist.py"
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
            "command": "/ABSOLUTE/PATH/TO/claude-code-guardrails/.venv/bin/python /ABSOLUTE/PATH/TO/claude-code-guardrails/scripts/auto_verify.py"
          }
        ],
        "description": "Remind to call verify_chain after edits"
      }
    ]
  }
}
```

> Replace **all four** `/ABSOLUTE/PATH/TO/` occurrences with your actual path.

---

## Step 4: Configure CLAUDE.md / 配置协议指令

Copy the protocol instructions to your project root or global Claude config:

```bash
# Option A: Global (applies to all projects)
cp CLAUDE.md ~/.claude/CLAUDE.md

# Option B: Per-project (recommended)
cp CLAUDE.md /path/to/your/project/CLAUDE.md
```

---

## Step 5: Verify / 验证安装

1. Start Claude Code in your project directory
2. Ask Claude Code to make a code change — it should automatically call `analyze_impact` first
3. Try editing a file outside the whitelist — the hook should block it
4. After editing, Claude Code should automatically call `verify_chain`

Quick test:

```bash
# Run the test suite
cd claude-code-guardrails
source .venv/bin/activate
python test_guardrails.py
```

Expected output: `Results: 118/118 passed, 0 failed`

---

## Full settings.json Example / 完整配置示例

Here's a complete `~/.claude/settings.json` with everything configured:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:15721",
    "ANTHROPIC_AUTH_TOKEN": "PROXY_MANAGED"
  },
  "permissions": {
    "allow": [
      "Bash(*)",
      "Edit(*)",
      "Write(*)",
      "Read(*)",
      "mcp__engineering-guardrails__*"
    ]
  },
  "mcpServers": {
    "engineering-guardrails": {
      "command": "/Users/YOU/claude-code-guardrails/.venv/bin/python",
      "args": ["/Users/YOU/claude-code-guardrails/src/server.py"],
      "transport": "stdio"
    }
  },
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash|Edit|Write|MultiEdit",
        "hooks": [
          {
            "type": "command",
            "command": "/Users/YOU/claude-code-guardrails/.venv/bin/python /Users/YOU/claude-code-guardrails/scripts/check_whitelist.py"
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
            "command": "/Users/YOU/claude-code-guardrails/.venv/bin/python /Users/YOU/claude-code-guardrails/scripts/auto_verify.py"
          }
        ],
        "description": "Remind to call verify_chain after edits"
      }
    ]
  }
}
```

> Remember to replace `/Users/YOU/` with your actual home directory path.

---

## Troubleshooting / 常见问题

**Q: Hook 报错 "command not found"**
A: 检查 `settings.json` 中的路径是否为绝对路径，且 `.venv/bin/python` 存在。

**Q: analyze_impact 运行很慢**
A: 大型项目首次分析较慢（需遍历目录建立索引）。后续调用会使用缓存，速度更快。

**Q: verify_chain 报 "未找到 impact 缓存"**
A: 确保在修改代码前先调用了 `analyze_impact`。

**Q: Hook 误拦了正常的只读命令**
A: `check_whitelist.py` 只拦截写操作（文件重定向、tee、sed -i、cp、mv、rm）。如果误判，请提 issue。

---

## Uninstall / 卸载

1. Remove the `mcpServers` entry from `settings.json`
2. Remove the `hooks` entries from `settings.json`
3. Remove `CLAUDE.md` from your project or `~/.claude/`
4. Delete the cloned repository
