"""
Claude Code PostToolUse hook: formats a Python file with black after Claude
writes or edits it. Reads the hook's JSON payload from stdin.
"""

import json
import subprocess
import sys

payload = json.load(sys.stdin)
path = (payload.get("tool_input") or {}).get("file_path") or ""
if path.endswith(".py"):
    subprocess.run([sys.executable, "-m", "black", "--quiet", path], check=False)
