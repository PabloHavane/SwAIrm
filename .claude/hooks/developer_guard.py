"""PreToolUse guard of the developer sub-agent (.claude/agents/developer.md).

Best effort, not a sandbox: it blocks the obvious ways for that agent to push,
call GitHub, bypass Git checks, or plant code that would later run with the
supervising session's rights (Git hooks and config, Claude Code settings, CI
workflows, CLAUDE.md). The supervising session still checks the branch before
every push (CLAUDE.md, Token economy).

Exit codes: 0 allows the call, 2 blocks it (stderr is shown to the agent).
"""

import json
import os
import re
import sys
from pathlib import Path

PROTECTED_DIRS = (".git", ".claude", ".github")
PROTECTED_FILES = ("CLAUDE.md", "CLAUDE.local.md")
PROTECTED_MARKERS = (".git/", "/.git", ".claude/", ".github/", "CLAUDE.md", "CLAUDE.local.md")
WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
NESTED_REPO_COMMANDS = ("init", "clone", "submodule", "worktree")
GIT_COMMAND_OPTIONS = ("--upload-pack", "--receive-pack", "--exec")
FORBIDDEN_FLAGS = ("--no-verify", "--force", "--force-with-lease", "--force-if-includes")


def block(reason: str) -> int:
    print(
        f"Blocked for the developer sub-agent: {reason}. "
        "Report it to the supervising session instead.",
        file=sys.stderr,
    )
    return 2


def check_path(raw_path: str) -> int:
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR", Path.cwd())).resolve()
    path = Path(raw_path)
    resolved = (path if path.is_absolute() else project / path).resolve()
    try:
        relative = resolved.relative_to(project)
    except ValueError:
        return block(f"writing outside the project ({raw_path})")
    if relative.parts and relative.parts[0] in PROTECTED_DIRS:
        return block(f"writing to {relative.parts[0]}/")
    if ".git" in relative.parts:
        return block("writing to a nested .git/")
    if relative.name in PROTECTED_FILES:
        return block(f"writing to {relative}")
    return 0


def check_command(command: str) -> int:
    # Undo the simplest obfuscations: line continuations, quotes and escapes.
    flat = command.replace("\\\n", " ").replace('"', "").replace("'", "").replace("\\", "")
    tokens = [Path(token).name for token in re.split(r"[\s;&|()<>`$={}]+", flat) if token]
    words = set(tokens)

    if "gh" in words:
        return block("GitHub CLI (gh)")
    if "git" in words and words.intersection(("push", "fetch", "pull")):
        return block("git push, fetch or pull (the supervising session does it)")
    if "git" in words and "config" in words:
        return block("git config")
    if any("alias." in token or "hookspath" in token.lower() for token in tokens):
        return block("Git aliases or hooks path")
    if words.intersection(FORBIDDEN_FLAGS):
        return block("--no-verify or --force")
    # Options and variables that make Git run an arbitrary command, possibly outside the sandbox.
    if any(token.startswith(GIT_COMMAND_OPTIONS) for token in tokens):
        return block("Git options that run a command (--upload-pack, --receive-pack, --exec)")
    if any(token.startswith("GIT_") for token in tokens):
        return block("GIT_* environment variables")
    if "git" in words and words.intersection(NESTED_REPO_COMMANDS):
        return block("creating a nested repository (git init, clone, submodule, worktree)")
    if "git" in words and "-c" in words:
        return block("git -c (inline configuration)")
    if any(token.startswith("--no-v") for token in tokens):
        return block("--no-verify (or an abbreviation)")
    # Catches -n and combined flags (-an, -nm). Deliberately broad: it also refuses
    # harmless calls such as `git log -n 5 && git commit -m x`, which fails closed.
    if (
        "git" in words
        and "commit" in words
        and any(
            token.startswith("-") and not token.startswith("--") and "n" in token
            for token in tokens
        )
    ):
        return block("git commit -n (skips hooks)")
    if any(marker in flat for marker in PROTECTED_MARKERS):
        return block("touching .git/, .claude/, .github/ or CLAUDE.md from Bash")
    return 0


def main() -> int:
    event = json.load(sys.stdin)
    tool = event["tool_name"]
    tool_input = event.get("tool_input", {})
    if tool == "Bash":
        return check_command(str(tool_input["command"]))
    if tool in WRITE_TOOLS:
        return check_path(str(tool_input.get("file_path") or tool_input["notebook_path"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
