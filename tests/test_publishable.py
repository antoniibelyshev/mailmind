"""Publishability guards: no real-looking email addresses in tracked docs and fixtures."""

import importlib.util
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
OK_DOMAINS = ("example", "example.com", "example.org")  # .example TLD or these domains
# Well-known no-reply senders (domain or subdomain) that may stay in fixtures.
ALLOWED_DOMAINS = ("greenhouse.io", "lever.co", "linkedin.com")
# Documented placeholder addresses (exact match).
ALLOWED_ADDRESSES = {"news@shop.io", "jane@gmail.com"}


def _allowed(address: str, domain: str) -> bool:
    d = domain.lower()
    if address.lower() in ALLOWED_ADDRESSES:
        return True
    if d.split(".")[-1] == "example" or d in OK_DOMAINS[1:]:
        return True
    return any(d == a or d.endswith("." + a) for a in ALLOWED_DOMAINS)


def offending(text: str) -> list[str]:
    return [m.group(0) for m in EMAIL.finditer(text) if not _allowed(m.group(0), m.group(1))]


def _tracked_docs_and_fixtures() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    paths = [ROOT / p for p in out.split("\0") if p]
    return [
        p
        for p in paths
        if p.suffix == ".md" or "tests/fixtures/" in p.as_posix() or "docs/" in p.as_posix()
    ]


def test_detector_flags_real_looking_and_accepts_placeholders():
    assert offending("a@b.example c@example.com d@example.org") == []
    assert offending("x@mail.eu.greenhouse.io no-reply@linkedin.com j@hire.lever.co") == []
    assert offending("someone@corp.com") == ["someone@corp.com"]
    assert offending("a@notexample.com") == ["a@notexample.com"]


def test_tracked_docs_and_fixtures_have_only_placeholder_emails():
    files = _tracked_docs_and_fixtures()
    assert files
    bad = {
        f"{p.relative_to(ROOT)}: {a}"
        for p in files
        for a in offending(p.read_text(encoding="utf-8", errors="replace"))
    }
    assert not bad, f"non-example email addresses: {sorted(bad)}"


def test_secret_scanner_flags_secret_shaped_added_lines():
    spec = importlib.util.spec_from_file_location(
        "check_publishable", ROOT / "scripts" / "check_publishable.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    token = "123456789:" + "A" * 35
    diff = [
        "commit " + "a" * 40,
        "+++ b/x.txt",
        f"+TOKEN={token}",
        "+key = sk-ant-[REDACTED]",
        f"-old {token}",
    ]
    assert mod.scan_lines(diff) == [("a" * 12, "x.txt", "telegram bot token")]
