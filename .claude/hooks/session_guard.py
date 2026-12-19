"""PreToolUse guard for every Claude Code session on this project (.claude/settings.json).

The `gh` commands listed in the sandbox's excludedCommands run outside the sandbox with
the user's credentials, so they can read any file the user can read. This guard only
lets through a `gh` command that is one simple command with no shell syntax (expansion,
operator, redirect), whose file options name existing regular files that are not links,
and that names no file outside the repository or the session's temporary folder. `gh api`
is allowed read-only, on this repository's endpoints only. A `gh` word is ignored only as
text given to a program that reads or prints it (`grep -rn gh docs`); anywhere else
(`env gh …`, `{ gh …; }`) it is checked.

It also keeps Claude away from `main` without asking anyone (the owner runs it in auto
mode): a pull request may only be created for, moved to, or merged into `develop`, a
merge names its pull request by number and never uses `--admin`, and a bare `git push`
is refused from `main` or `develop`. Merging `develop` into `main` stays with humans.
Best effort, like the developer guard; see docs/development.md.

Exit codes: 0 allows the call, 2 blocks it (stderr is shown to Claude).
"""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

# `#` too: bash may read `#'` as a comment where a scan sees an opening quote.
UNQUOTED_SPECIALS = set("$`\\{}*?[]~;|&<>()\n#")
RAW_WORD = re.compile(r"[\w./-]+")
FILE_OPTIONS = {"-F", "--body-file", "--template"}
# `gh api` is handled apart: read-only, see api_write_problem.
GH_SUBCOMMANDS = {
    *(("pr", sub) for sub in ("view", "diff", "checks", "list", "create", "edit", "merge")),
    ("pr", "comment"),
    *(("issue", sub) for sub in ("view", "list", "create", "edit", "comment")),
    *(("run", sub) for sub in ("view", "list", "watch")),
}
GH_FORBIDDEN_OPTIONS = {"--web", "-w", "--editor", "-e", "--", "--repo"}
GH_FORBIDDEN_SHORT = set("weR")  # --web, --editor, --repo
# Short gh flags that always take a value (body, base, title, file, head, jq, label…).
# Not m, r, s: `gh pr merge -m/-r/-s` are booleans, so a scan must not stop there.
GH_VALUE_SHORT = set("bBtFHqlpTLAS")
# `gh api` options that set a method, send fields, a file or headers, or reach another host:
# any of them could turn a read into a write.
GH_API_WRITE_LONG = ("--method", "--field", "--raw-field", "--input", "--header", "--hostname")
GH_API_WRITE_SHORT = set("XfFH")  # -X method, -f/-F fields, -H header, clustered or not
GIT_NETWORK = {"push", "fetch", "pull"}
# github.com:owner/repo(.git) or github.com/owner/repo(.git), SSH or HTTPS.
GITHUB_REMOTE = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)"
    r"([\w.-]+)/([\w.-]+?)(?:\.git)?/?$"
)
FILTER_OPTIONS = {"--jq", "-q", "--template"}
# Programs that only read or print their arguments, never run them: a `gh` or `git` word
# there is text (`grep -rn gh docs`). Any other program mentioning them is checked.
TEXT_ONLY_HEADS = {
    *("grep", "egrep", "fgrep", "rg", "cat", "head", "tail", "wc"),
    *("ls", "tree", "stat", "file", "diff", "echo", "printf"),
}
SHELL_OPERATORS = "();<>|&\n"
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
INTEGRATION_BRANCH = "develop"
LONG_LIVED_BRANCHES = {"main", "develop"}
BASE_OPTIONS = ("--base", "-B")
PR_VIEW_TIMEOUT = 30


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
    """Values given to gh's file options: `-F x`, `-Fx`, `--body-file x`, `--body-file=x`."""
    values = []
    for previous, word in zip(["", *words], words, strict=False):
        if previous in FILE_OPTIONS:
            values.append(word)
        elif word.startswith("-F") and len(word) > 2:
            values.append(word[2:])
        elif "=" in word and word.split("=", 1)[0] in FILE_OPTIONS:
            values.append(word.split("=", 1)[1])
    return values


def current_branch(project: Path) -> str | None:
    """The checked-out branch of the repository, or None for a detached or unreadable HEAD."""
    try:
        head = project.joinpath(".git", "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    return head.removeprefix(prefix) if head.startswith(prefix) else None


def base_values(words: list[str]) -> list[str]:
    """Values given to `--base`/`-B`: `--base x`, `--base=x`, `-B x`, `-Bx`, `-dB x`, `-dBx`."""
    values = []
    expects_value = False
    for word in words:
        if expects_value:
            values.append(word)
            expects_value = False
        elif word in BASE_OPTIONS:
            expects_value = True
        elif word.startswith("--base="):
            values.append(word.split("=", 1)[1])
        elif word.startswith("-") and not word.startswith("--") and "B" in word[1:]:
            # A cluster of short flags ending in -B: the rest of the word, or the next one.
            rest = word[1:].split("B", 1)[1]
            if rest:
                values.append(rest)
            else:
                expects_value = True
    if expects_value:
        values.append("")  # -B with no value: unknown base
    return values


def pr_base(number: str) -> str | None:
    """The base branch of a pull request, asked to GitHub; None when it cannot be known."""
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv, the number is digits only
            ["gh", "pr", "view", number, "--json", "baseRefName", "--jq", ".baseRefName"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=PR_VIEW_TIMEOUT,
            check=False,
        )
    # Two clauses, not a tuple: the hook runs with the system python3, which may predate 3.14.
    except OSError:
        return None
    except subprocess.SubprocessError:
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def pr_target_problem(words: list[str]) -> str | None:
    """Why a `gh pr create/edit/merge` could reach a branch other than develop, if it could."""
    if words[1] != "pr" or words[2] not in ("create", "edit", "merge"):
        return None
    bases = base_values(words)
    if any(value != INTEGRATION_BRANCH for value in bases):
        return f"pull request base other than {INTEGRATION_BRANCH}"
    # Without --base, gh may take the base from git config (branch.<b>.gh-merge-base).
    if words[2] == "create" and not bases:
        return f"gh pr create without an explicit --base {INTEGRATION_BRANCH}"
    if words[2] != "merge":
        return None
    if "--admin" in words:
        return "gh pr merge --admin (bypasses branch rules)"
    if len(words) < 4 or not words[3].isdigit():
        return "gh pr merge without a pull request number right after `merge`"
    base = pr_base(words[3])
    if base != INTEGRATION_BRANCH:
        return (
            f"merging a pull request whose base is not {INTEGRATION_BRANCH} ({base or 'unknown'})"
        )
    return None


def clustered_forbidden_flag(word: str) -> bool:
    """Whether a cluster of short flags (`-cw` is `-c -w`) holds -w, -e or -R.

    Scanning stops at the first flag that takes a value (`-Bdevelop`, `-tWeb`): the rest
    of the word is that value. An unknown letter keeps the scan going, so a value flag
    missing from the list errs towards refusing.
    """
    if not word.startswith("-") or word.startswith("--") or len(word) < 3:
        return False
    for letter in word[1:]:
        if letter in GH_FORBIDDEN_SHORT:
            return True
        if letter in GH_VALUE_SHORT:
            return False
    return False


def simple_commands(command: str) -> list[list[str]]:
    """The words of each simple command, split at shell operators and newlines."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=SHELL_OPERATORS)
    lexer.whitespace = " \t\r"  # a newline separates commands: keep it as an operator
    lexer.whitespace_split = True
    lexer.commenters = ""  # bash starts a comment only at a word start: `a#; x` runs x
    commands: list[list[str]] = [[]]
    for token in lexer:
        if token and set(token) <= set(SHELL_OPERATORS):
            commands.append([])
        else:
            commands[-1].append(token)
    return [words for words in commands if words]


def runs_gh_or_git_network(words: list[str]) -> bool:
    """Whether a simple command runs gh, or git with push, fetch or pull.

    Deny by default: any mention of `gh` (or of `git` with a network word) counts, except
    in the arguments of a program that only reads or prints them (TEXT_ONLY_HEADS, with
    no command substitution), and `gh` in the arguments of a local git command.
    """
    while words and ASSIGNMENT.match(words[0]):
        words = words[1:]
    if not words:
        return False
    head = Path(words[0]).name
    mentioned = {Path(raw).name for word in words for raw in RAW_WORD.findall(word)}
    network_git = "git" in mentioned and bool(mentioned & GIT_NETWORK)
    if "gh" not in mentioned and not network_git:
        return False
    if head == "gh" or any("$(" in word or "`" in word for word in words):
        return True
    if head == "git":
        # git runs a command only through configuration given on its command line.
        sets_config = any(word.startswith(("-c", "--config-env")) for word in words)
        return network_git or sets_config
    return head not in TEXT_ONLY_HEADS


def repository_slug(project: Path) -> str | None:
    """`owner/repo` of the repository's GitHub `origin`, lowercased; None when unknown."""
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv
            # The repository's own .git/config only (write-protected by the sandbox), no
            # include files, no user or system configuration.
            [
                *("git", "-C", str(project), "config", "--local", "--no-includes"),
                *("--get", "remote.origin.url"),
            ],
            capture_output=True,
            text=True,
            timeout=PR_VIEW_TIMEOUT,
            check=False,
        )
    except OSError:
        return None
    except subprocess.SubprocessError:
        return None
    match = GITHUB_REMOTE.search(result.stdout.strip())
    return f"{match[1]}/{match[2]}".lower() if result.returncode == 0 and match else None


def api_problem(args: list[str], project: Path) -> str | None:
    """Why a `gh api` call could write or read outside this repository, if it could.

    Only `gh api repos/<owner>/<repo>[/…] [options]` for this repository's origin, and
    only reads: the token may reach the owner's other repositories and account data.
    """
    endpoint = args[0] if args else ""
    slug = repository_slug(project)
    if slug is None:
        return "gh api while this repository's GitHub origin cannot be read"
    prefix = f"repos/{slug}"
    lowered = endpoint.lower()
    if lowered != prefix and not lowered.startswith(f"{prefix}/"):
        return f"gh api outside {prefix}/ (name the endpoint right after `api`)"
    if ".." in endpoint or "//" in endpoint or "%" in endpoint:
        return "gh api endpoint with `..`, `//` or `%`"
    return api_write_problem(args[1:])


def filter_reads_environment(words: list[str]) -> bool:
    """Whether a `--jq`, `-q` or `--template` value mentions the environment (`env`, `$ENV`):
    gh runs unsandboxed, so its filters could print variables the sandbox hides."""
    # `gh api -t` is --template; elsewhere -t is a title, not a filter.
    letters = "qt" if words[1:2] == ["api"] else "q"
    expects_value = False
    for word in words:
        if expects_value:
            value, expects_value = word, False
        elif word in FILTER_OPTIONS:
            expects_value = True
            continue
        elif word.startswith(("--jq=", "--template=")):
            value = word.split("=", 1)[1]
        elif word.startswith("-") and not word.startswith("--") and set(word[1:]) & set(letters):
            # A cluster of short flags (`-iq`, `-iqenv`): the filter is the rest of the
            # word after its letter, or the next word.
            position = min(word.index(letter) for letter in letters if letter in word)
            value = word[position + 1 :]
            if not value:
                expects_value = True
                continue
        else:
            continue
        if "env" in value.lower():
            return True
    return expects_value  # a filter option with no value: refuse


def api_write_problem(args: list[str]) -> str | None:
    """Why a `gh api` call could write, if it could: only reads are allowed."""
    for word in args:
        if word.startswith(GH_API_WRITE_LONG) or word == "graphql":
            return "gh api with a method, field, input, header, host or GraphQL (read-only)"
        if word.startswith("-") and not word.startswith("--") and GH_API_WRITE_SHORT & set(word):
            return "gh api with a method, field or header flag (read-only)"
    return None


def check_command(command: str, cwd: Path) -> int:
    # Words anywhere in the text, quotes ignored: only used to decide whether a command the
    # lexer cannot parse (an apostrophe in a heredoc) may concern gh or git at all.
    raw = {Path(word).name for word in RAW_WORD.findall(command)}
    mentions = "gh" in raw or ("git" in raw and bool(raw & GIT_NETWORK))
    try:
        words = shlex.split(command, posix=True)
        # Simple commands with shell operators split off (`git push;cat x` names `push`).
        commands = simple_commands(command)
    except ValueError:
        return block("gh or git command that cannot be parsed") if mentions else 0
    if not any(runs_gh_or_git_network(simple) for simple in commands):
        return 0
    names = {Path(word).name for simple in commands for word in simple}
    # One simple command, with no shell expansion, operator or redirect (any of them
    # could reach a file or a repository the guard cannot see).
    special = shell_syntax(command)
    if special is not None:
        return block(f"shell syntax in a gh or git network command ({special!r})")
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
        if len(words) != 2 or words[0] != "git":
            return block("git push, fetch or pull with arguments")
        if words[1] == "push" and current_branch(project) in (None, *LONG_LIVED_BRANCHES):
            return block("git push from main, develop or a detached HEAD")
        return 0
    # Same subcommands as the sandbox's excludedCommands, gh first (no VAR=, env, wrapper).
    if Path(words[0]).name != "gh":
        return block("gh subcommand outside the allowlist")
    if words[1:2] == ["api"]:
        problem = api_problem(words[2:], project)
        if problem is not None:
            return block(problem)
    elif tuple(words[1:3]) not in GH_SUBCOMMANDS:
        return block("gh subcommand outside the allowlist")
    if filter_reads_environment(words):
        return block("gh --jq or --template filter reading the environment")
    forbidden_prefixes = ("--web=", "--editor=", "--repo=", "-R")
    if any(
        word in GH_FORBIDDEN_OPTIONS
        or word.startswith(forbidden_prefixes)
        or clustered_forbidden_flag(word)
        for word in words
    ):
        return block("gh option for a browser, an editor, a passthrough or another repository")
    reason = pr_target_problem(words)
    if reason is not None:
        return block(reason)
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
