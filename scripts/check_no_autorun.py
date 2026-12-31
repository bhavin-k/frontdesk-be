"""Fail on editor auto-run tasks, loaders that fetch and run code, or committed secrets.

Usage: python scripts/check_no_autorun.py [path]
Standard library only, so CI and the pre-commit hook need no install step.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

REQUIRED_IGNORES = {
    ".env": {".env", ".env*"},
    ".env.*": {".env.*", ".env*"},
    ".vscode/": {".vscode/", ".vscode"},
}
LIFECYCLE_SCRIPTS = {"preinstall", "install", "postinstall", "prepare", "prepublish"}
PRELOADED_NODE_FILE = re.compile(r"^\s*node\s+[^\s&|;-][^\s&|;]*\s*&&")
ALLOWED_ENV_FILES = {".env.example", ".env.docker.example", ".env.docker.production.example"}
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".mypy_cache", ".ruff_cache"}
CODE_SUFFIXES = {
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".jsx",
    ".sh",
    ".ps1",
    ".cmd",
    ".bat",
    "",
}
SKIP_SUFFIXES = {
    ".lock",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".pdf",
    ".woff",
    ".woff2",
    ".svg",
}
MAX_FILE_BYTES = 1_000_000
MAX_LINE = 3000
MAX_HIDING_WHITESPACE = 100

# Built from pieces so this file never matches its own rules.
CHAIN_PAYLOAD = re.compile(
    "|".join(
        (
            "eth_get" + "TransactionByHash",
            "get" + "AddressTransactions",
            "ethplo" + "rer",
            "ethereum" + r"\.publicnode",
            "api" + r"\.trongrid",
            "bsc" + "-dataseed",
            "api" + r"\.bscscan",
            "api" + r"\.etherscan",
        )
    )
)
SPAWN_INTERPRETER = re.compile(
    r"subprocess\.\w+\(\s*\[\s*[\"'](node|nodejs|powershell|pwsh|cmd|bash|sh)[\"']"
)
TEMP_SCRIPT = re.compile(r"suffix\s*=\s*[\"']\.(js|mjs|ps1|bat|cmd|vbs)[\"']")
DECODE_AND_RUN = re.compile(r"\b(exec|eval)\(\s*(base64|bytes\.fromhex|codecs|zlib|bytearray)")
PIPE_TO_SHELL = re.compile(
    r"(curl|wget|iwr|Invoke-WebRequest)[^\n|]*\|\s*(sh|bash|zsh|python3?|node|iex|Invoke-Expression)\b"
)
HIDING_WHITESPACE = re.compile(rf"[ \t]{{{MAX_HIDING_WHITESPACE},}}\S")
AUTO_RUN = re.compile(r"folderOpen|allowAutomaticTasks\"?\s*:\s*(true|\"on\")")
AUTO_RUN_SUFFIXES = {".json", ".jsonc", ".code-workspace"}


def tracked_files(root: Path) -> list[Path]:
    """Tracked files when `root` is a git checkout, otherwise every file under it."""
    # Git discovers parent repositories, even when root is a separate directory to scan.
    if (root / ".git").exists():
        try:
            listing = subprocess.run(
                ["git", "-C", str(root), "ls-files", "-z"],
                capture_output=True,
                check=True,
            ).stdout.decode("utf-8", "replace")
        except (OSError, subprocess.CalledProcessError):
            listing = None
        if listing is not None:
            return [root / name for name in listing.split("\0") if name and (root / name).is_file()]
    return [
        path
        for path in root.rglob("*")
        if path.is_file() and not SKIP_DIRS.intersection(path.relative_to(root).parts)
    ]


def package_problems(name: str, text: str) -> list[str]:
    try:
        scripts = json.loads(text).get("scripts", {})
    except (ValueError, AttributeError):
        return []
    found = []
    for key, command in scripts.items() if isinstance(scripts, dict) else []:
        if key in LIFECYCLE_SCRIPTS:
            found.append(f"{name}: `{key}` script runs automatically on install")
        if isinstance(command, str) and PRELOADED_NODE_FILE.search(command):
            found.append(f"{name}: `{key}` runs a local node file before the real command")
    return found


def read_text(path: Path) -> str | None:
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8", "replace")


def scan(root: Path) -> list[str]:
    problems: list[str] = []
    files = tracked_files(root)

    for path in files:
        relative = path.relative_to(root)
        name = relative.as_posix()
        if ".vscode" in relative.parts:
            problems.append(
                f"{name}: editor folders must not be committed (tasks can run code on open)"
            )
        if path.name.startswith(".env") and path.name not in ALLOWED_ENV_FILES:
            problems.append(f"{name}: environment files hold secrets and must not be committed")
        if path.suffix.lower() in SKIP_SUFFIXES:
            continue
        text = read_text(path)
        if text is None:
            continue
        if path.suffix.lower() in AUTO_RUN_SUFFIXES or path.suffix == ".code-workspace":
            for match in AUTO_RUN.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                problems.append(
                    f"{name}:{line}: runs tasks automatically when the folder is opened"
                )
        if path.name == "package.json":
            problems.extend(package_problems(name, text))
        is_code = path.suffix.lower() in CODE_SUFFIXES
        for match in SPAWN_INTERPRETER.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            problems.append(f"{name}:{line}: starts an interpreter or shell from code")
        for number, line in enumerate(text.splitlines(), 1):
            if is_code and len(line) > MAX_LINE:
                problems.append(f"{name}:{number}: line of {len(line)} characters looks obfuscated")
            if is_code and HIDING_WHITESPACE.search(line):
                problems.append(
                    f"{name}:{number}: code hidden behind {MAX_HIDING_WHITESPACE}+ blank characters"
                )
            for rule, reason in (
                (
                    CHAIN_PAYLOAD,
                    "fetches data from a blockchain explorer, a known way to hide a payload",
                ),
                (TEMP_SCRIPT, "writes a temporary script file"),
                (DECODE_AND_RUN, "decodes data and executes it"),
                (PIPE_TO_SHELL, "pipes a download into a shell"),
            ):
                if rule.search(line):
                    problems.append(f"{name}:{number}: {reason}")

    ignore = root / ".gitignore"
    ignored = (
        {entry.strip() for entry in ignore.read_text("utf-8", "replace").splitlines()}
        if ignore.is_file()
        else set()
    )
    for entry, accepted in REQUIRED_IGNORES.items():
        if not accepted & ignored:
            problems.append(f".gitignore: must list `{entry}`")
    return problems


def main(argv: list[str]) -> int:
    root = Path(argv[1] if len(argv) > 1 else ".").resolve()
    problems = scan(root)
    if not problems:
        print("security guard: no auto-run tasks, loaders or committed secrets found")
        return 0
    print("security guard FAILED:\n", file=sys.stderr)
    for problem in problems:
        print(f"  {problem}", file=sys.stderr)
    print("\nDo not open this folder in an editor until these are reviewed.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
