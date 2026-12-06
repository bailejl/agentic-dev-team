#!/usr/bin/env python3
"""Safety helpers for /web-prototype handoff files.

Subcommands:
  scan FILE...   Exit 1 and print ``file:line: reason`` for each absolute path,
                 key shape, or image without alt text.
  rewrite-links --owner O --repo R --sha S --base-dir D IN OUT
                 Rewrite relative PNG image links to commit URLs.

Findings never echo the matched text, so a secret does not reach the terminal.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

# A path root counts only when it starts a path: not mid-path ("src/Users/") and
# not a dotted or home-relative one.
_ROOT = r"(?<![A-Za-z0-9_.~-])"

# (compiled pattern, reason). Fenced code blocks are scanned too: a handoff
# publishes code samples verbatim, so a fence is no safe harbor.
SENSITIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(_ROOT + r"/Users/"), "absolute path (/Users/)"),
    (re.compile(_ROOT + r"/home/"), "absolute path (/home/)"),
    (re.compile(_ROOT + r"/private/tmp"), "absolute path (/private/tmp)"),
    (re.compile(_ROOT + r"/var/folders"), "absolute path (/var/folders)"),
    (re.compile(r"(^|[^A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}"), "API key shape (sk-)"),
    (re.compile(r"AKIA[0-9A-Z]{16}"), "AWS access key id"),
    (re.compile(r"ghp_[A-Za-z0-9]{36}"), "GitHub personal access token"),
    (re.compile(r"gho_[A-Za-z0-9]{36}"), "GitHub OAuth token"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "GitHub fine-grained token"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"), "private key header"),
)

# Markdown image: group 1 = prefix through "(", 2 = alt text, 3 = target.
_IMAGE = re.compile(r"(!\[([^\]]*)\]\()([^)\s]+)")


def scan_text(name: str, text: str) -> list[str]:
    """Return ``name:line: reason`` findings for ``text``."""
    findings: list[str] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for pattern, reason in SENSITIVE_PATTERNS:
            if pattern.search(line):
                findings.append(f"{name}:{lineno}: {reason}")
        for match in _IMAGE.finditer(line):
            if not match.group(2).strip():
                findings.append(
                    f"{name}:{lineno}: image has empty alt text ({match.group(3)})"
                )
    return findings


def rewrite_links(text: str, owner: str, repo: str, sha: str, base_dir: str) -> str:
    """Point relative PNG image links at the handoff commit; alt text is unchanged."""
    prefix = f"https://github.com/{owner}/{repo}/blob/{sha}/{base_dir.strip('/')}/"

    def _sub(match: re.Match[str]) -> str:
        target = match.group(3)
        if "://" in target or target.startswith(("/", "#")):
            return match.group(0)
        if not target.lower().endswith(".png"):
            return match.group(0)
        relative = target.removeprefix("./")
        return f"{match.group(1)}{prefix}{relative}?raw=true"

    return _IMAGE.sub(_sub, text)


def _cmd_rewrite(args: argparse.Namespace) -> int:
    text = Path(args.input).read_text(encoding="utf-8")
    out = rewrite_links(text, args.owner, args.repo, args.sha, args.base_dir)
    Path(args.output).write_text(out, encoding="utf-8")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    findings: list[str] = []
    for name in args.files:
        findings.extend(scan_text(name, Path(name).read_text(encoding="utf-8")))
    for finding in findings:
        print(finding)
    return 1 if findings else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan", help="scan handoff files for sensitive content")
    scan.add_argument("files", nargs="+")
    scan.set_defaults(func=_cmd_scan)
    rew = sub.add_parser(
        "rewrite-links", help="rewrite relative PNG links to commit URLs"
    )
    for flag in ("--owner", "--repo", "--sha", "--base-dir"):
        rew.add_argument(flag, required=True)
    rew.add_argument("input")
    rew.add_argument("output")
    rew.set_defaults(func=_cmd_rewrite)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
