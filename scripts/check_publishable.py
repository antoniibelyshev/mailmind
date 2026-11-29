"""Scan the full git history for secrets; run before every publish.

    uv run python scripts/check_publishable.py

Exits 1 on any finding, 0 when clean. Scans every added line of every commit on every ref
(`git log --all -p`), not just the working tree. Uses gitleaks too when it is installed
(`gitleaks git .`). Findings print as commit, file and pattern name only, never the secret.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from collections.abc import Iterable

PATTERNS: dict[str, re.Pattern[str]] = {
    "telegram bot token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "anthropic key": re.compile(r"sk-ant-(?!\[REDACTED\])[A-Za-z0-9_-]{20,}"),
    "openai-style key": re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"),
    "github token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b"),
    "google oauth secret": re.compile(r"\bGOCSPX-[A-Za-z0-9_-]{20,}"),
    "google refresh token": re.compile(r"\b1//[A-Za-z0-9_-]{40,}"),
    "google api key": re.compile(r"\bAIza[A-Za-z0-9_-]{35}\b"),
    "aws access key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "private key": re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
    "json refresh_token": re.compile(r"\"refresh_token\"\s*:\s*\"[^\"]{20,}\""),
}


def scan_lines(lines: Iterable[str]) -> list[tuple[str, str, str]]:
    """Return (commit, file, pattern name) for each added line that matches a pattern."""
    findings: list[tuple[str, str, str]] = []
    commit = file = ""
    for line in lines:
        if line.startswith("commit "):
            commit, file = line[7:].split()[0], ""
        elif line.startswith("+++ "):
            file = line[4:].removeprefix("b/")
        elif line.startswith("+"):
            for name, pattern in PATTERNS.items():
                if pattern.search(line):
                    findings.append((commit[:12], file, name))
    return findings


def main() -> int:
    log = subprocess.run(
        ["git", "log", "--all", "-p", "--no-color", "--format=commit %H"],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    findings = scan_lines(log.stdout.splitlines())
    for commit, file, name in findings:
        print(f"FINDING {name}: commit {commit} file {file}")
    failed = bool(findings)
    if shutil.which("gitleaks"):
        failed |= subprocess.run(["gitleaks", "git", "."]).returncode != 0
    else:
        print("gitleaks not installed: built-in patterns only", file=sys.stderr)
    print("NOT publishable" if failed else "clean: no secrets found in history")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
