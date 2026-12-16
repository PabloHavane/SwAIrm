"""PreToolUse guard of the read-only sub-agents: reviewer, security-reviewer, product-owner.

Their prompts say they are read-only, but they have Bash, and some `gh` commands run
outside the sandbox with the owner's token. A prompt-injected diff could make one of them
merge, edit or comment. Deny by default: a Bash call passes only if every simple command
in it starts with a read-only program from the allowlist below, with no redirect,
expansion or background job. Best effort, like the other guards; see docs/development.md.

Exit codes: 0 allows the call, 2 blocks it (stderr is shown to the agent).
"""

import json
import shlex
import sys
from pathlib import Path

# Characters the shell would interpret beyond the operators allowed between commands.
# `#` too: bash may read `#'` as a comment where a scan sees an opening quote.
FORBIDDEN_CHARS = set("$`<>\n#")
SEPARATORS = {";", "&&", "||", "|"}
# No sort nor uniq: `sort -o`, `sort --compress-program` and `uniq in out` write or run.
READ_PROGRAMS = {"cat", "head", "tail", "grep", "wc", "ls", "cut", "tr", "diff"}
GIT_READ = {"diff", "log", "show", "status", "rev-parse", "merge-base", "ls-files", "blame"}
GH_READ = {
    ("pr", "view"),
    ("pr", "diff"),
    ("pr", "checks"),
    ("pr", "list"),
    ("issue", "view"),
    ("issue", "list"),
    ("run", "view"),
    ("run", "list"),
}
# Options that write a file or run a program.
FORBIDDEN_OPTION_PREFIXES = ("--output", "--ext-diff", "--textconv", "--exec")
GH_FORBIDDEN_OPTION_PREFIXES = ("--web", "-w")  # opens a browser


def block(reason: str) -> int:
    print(
        f"Blocked for this read-only sub-agent: {reason}. "
        "Use read commands only (gh pr view/diff/checks, git diff/log/show, grep…).",
        file=sys.stderr,
    )
    return 2


def simple_commands(command: str) -> list[list[str]] | None:
    """The simple commands of a call split on ; && || |, or None if it uses other syntax."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""  # bash starts a comment only at a word start: `a#; x` runs x
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token in SEPARATORS:
            commands.append([])
        elif token and set(token) <= set("();&|"):
            return None  # background job, subshell or another operator
        else:
            commands[-1].append(token)
    return commands


def check_simple(words: list[str]) -> str | None:
    if not words:
        return "empty command around an operator"
    program = words[0]
    if any(word.startswith(FORBIDDEN_OPTION_PREFIXES) for word in words[1:]):
        return "an option that writes a file or runs a program"
    if program == "git":
        if len(words) < 2 or words[1] not in GIT_READ:
            return "git subcommand outside the read-only list"
        return None
    if program == "gh":
        if tuple(words[1:3]) not in GH_READ:
            return "gh subcommand outside the read-only list"
        if any(
            word.startswith(GH_FORBIDDEN_OPTION_PREFIXES)
            # Clustered short flags: `-cw` is `-c -w`.
            or (word.startswith("-") and not word.startswith("--") and "w" in word)
            for word in words[3:]
        ):
            return "gh option that opens a browser"
        return None
    if program not in READ_PROGRAMS:
        return f"program outside the read-only list ({Path(program).name})"
    return None


def shell_syntax(command: str) -> str | None:
    """The first expansion, redirect or escape the shell would interpret, quotes considered.

    Single quotes make everything literal (`grep 'token$'` is fine); double quotes still
    expand `$` and backticks; a backslash outside single quotes is refused, so that an
    escaped quote cannot fool this scan.
    """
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
        elif char in FORBIDDEN_CHARS or char == "\\":
            return char
    return None


def check_command(command: str) -> int:
    # One line only: a newline, even inside what looks like quotes, can start a command.
    if "\n" in command or "\r" in command:
        return block("multi-line command")
    special = shell_syntax(command)
    if special is not None:
        return block(f"shell syntax ({special!r})")
    try:
        commands = simple_commands(command)
    except ValueError:
        return block("command that cannot be parsed")
    if commands is None:
        return block("shell operator other than ; && || |")
    for words in commands:
        reason = check_simple(words)
        if reason is not None:
            return block(reason)
    return 0


def main() -> int:
    event = json.load(sys.stdin)
    if event["tool_name"] != "Bash":
        return 0
    return check_command(str(event["tool_input"]["command"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # fail closed on any error
        sys.exit(block(f"guard error ({type(error).__name__})"))
