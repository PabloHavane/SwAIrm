"""PreToolUse guard for every Claude Code session on this project (.claude/settings.json).

The `gh` commands listed in the sandbox's excludedCommands run outside the sandbox with
the user's credentials, so they can read any file the user can read. This guard only
lets through a `gh` command that is one simple command with no shell syntax (expansion,
operator, redirect), whose file options name existing regular files that are not links,
and that names no file outside the repository or the session's temporary folder.
Best effort, like the developer guard; see docs/development.md.

Exit codes: 0 allows the call, 2 blocks it (stderr is shown to Claude).
"""

import json
import os
import shlex
import sys
from pathlib import Path

UNQUOTED_SPECIALS = set("$`\\{}*?[]~;|&<>()\n")
FILE_OPTIONS = {"-F", "--body-file", "--input", "--template"}
GH_SUBCOMMANDS = {
    *(("pr", sub) for sub in ("view", "diff", "checks", "list", "create", "edit", "merge")),
    ("pr", "comment"),
    *(("issue", sub) for sub in ("view", "list", "create", "edit", "comment")),
    *(("run", sub) for sub in ("view", "list", "watch")),
}
GH_FORBIDDEN_OPTIONS = {"--web", "-w", "--editor", "-e", "--", "-R", "--repo"}
GIT_NETWORK = {"push", "fetch", "pull"}


def block(reason: str) -> int:
    print(f"Blocked by the session guard: {reason}.", file=sys.stderr)
    return 2


def allowed_roots() -> list[Path]:
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR", Path.cwd())).resolve()
    # Claude Code's per-user temporary folder: only compared against, never written to.
    scratch = Path(f"/tmp/claude-{os.getuid()}")  # noqa: S108
    return [project, scratch.resolve()]


def is_within(path: Path, roots: list[Path]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def candidates(word: str) -> list[str]:
    """The parts of a word that may name a file: the word, `--opt=value`, `-Fvalue`, `@file`."""
    parts = [word]
    if word.startswith("-") and not word.startswith("--") and len(word) > 2:
        parts.append(word[2:])
    if "=" in word:
        parts.append(word.split("=", 1)[1])
    parts.extend(part[1:] for part in list(parts) if part.startswith("@"))
    return [part for part in parts if part]


def shell_syntax(command: str) -> str | None:
    """The first character the shell would interpret (expansion, operator, redirect)."""
    quote = ""
    for char in command:
        if quote == "'":
            quote = "" if char == "'" else quote
        elif quote == '"':
            if char in "$`\\":
                return char
            quote = "" if char == '"' else quote
        elif char in "'\"":
            quote = char
        elif char in UNQUOTED_SPECIALS:
            return char
    return None


def file_values(words: list[str]) -> list[str]:
    """Values given to gh's file options: `-F x`, `-Fx`, `--body-file x`, `--body-file=x`, `@x`."""
    values = []
    for previous, word in zip(["", *words], words, strict=False):
        if previous in FILE_OPTIONS:
            values.append(word)
        elif word.startswith("-F") and len(word) > 2:
            values.append(word[2:])
        elif "=" in word and word.split("=", 1)[0] in FILE_OPTIONS:
            values.append(word.split("=", 1)[1])
        if word.startswith("@"):
            values.append(word[1:])
    return [value.removeprefix("@") for value in values]


def check_command(command: str, cwd: Path) -> int:
    try:
        words = shlex.split(command, posix=True)
    except ValueError:
        return block("command that cannot be parsed")
    # Detect gh and git with shell operators split off (`git push;cat x` names `push`).
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    names = {Path(word).name for word in lexer}
    if "gh" not in names and not ("git" in names and names & GIT_NETWORK):
        return 0
    # Excluded gh and git commands run Git outside the sandbox: only in the top-level
    # repository, whose .git the sandbox protects, never in a nested one.
    project = allowed_roots()[0]
    if (
        cwd.resolve() != project
        or not (project / ".git").is_dir()
        or project.joinpath(".git", "commondir").exists()
    ):
        return block("gh, git push, fetch or pull outside the repository root")
    if "gh" not in names:
        # Exactly the excluded form: `git push`, `git fetch` or `git pull`, nothing else.
        if len(words) != 2 or words[0] != "git" or shell_syntax(command) is not None:
            return block("git push, fetch or pull with arguments or shell syntax")
        return 0
    # Allowlist: a gh command is one simple command, with no shell expansion,
    # operator or redirect (any of them could reach a file the guard cannot see).
    special = shell_syntax(command)
    if special is not None:
        return block(f"shell syntax in a gh command ({special!r})")
    # Same subcommands as the sandbox's excludedCommands, gh first (no VAR=, env, wrapper).
    if Path(words[0]).name != "gh" or tuple(words[1:3]) not in GH_SUBCOMMANDS:
        return block("gh subcommand outside the allowlist")
    forbidden_prefixes = ("--web=", "--repo=", "-R")
    if any(word in GH_FORBIDDEN_OPTIONS or word.startswith(forbidden_prefixes) for word in words):
        return block("gh option for a browser, an editor, a passthrough or another repository")
    # A PR or issue URL names its own repository: refer to PRs and issues by number.
    if any("://" in word or "github.com" in word.lower() for word in words):
        return block("URL in a gh command (use the number)")
    roots = allowed_roots()
    for value in file_values(words):
        full = Path(value) if Path(value).is_absolute() else cwd / value
        if not full.is_file() or full.is_symlink():
            return block(f"gh file option on a missing, special or linked file ({value})")
    for word in words:
        for candidate in candidates(word):
            path = Path(candidate)
            looks_like_path = candidate.startswith("/") or ".." in path.parts
            full = path if path.is_absolute() else cwd / path
            if not (looks_like_path or os.path.lexists(full)):
                continue
            if not is_within(full.resolve(), roots):
                return block(f"gh command naming a file outside the repository ({candidate})")
    return 0


def main() -> int:
    event = json.load(sys.stdin)
    if event["tool_name"] != "Bash":
        return 0
    cwd = Path(event.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or Path.cwd())
    return check_command(str(event["tool_input"]["command"]), cwd)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # fail closed on any error
        sys.exit(block(f"guard error ({type(error).__name__})"))
