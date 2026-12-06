"""Unit tests for scripts/web_prototype_handoff.py (epic #2555, slice 7).

Fake secrets are built at runtime by concatenation so the repo's own secret
scanners do not flag this file.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from _repo_root import REPO_ROOT as _REPO_ROOT

SCRIPT = _REPO_ROOT / "plugins" / "dev-team" / "scripts" / "web_prototype_handoff.py"


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


SENSITIVE = {
    "macos path": "see /" + "Users/alex/project/src/app.tsx",
    "linux path": "run in /" + "home/alex/project",
    "private tmp": "wrote /" + "private/tmp/shot.png",
    "var folders": "wrote /" + "var/folders/ab/shot.png",
    "aws key id": "key AK" + "IA" + "ABCDEFGHIJKLMNOP",
    "github pat": "token gh" + "p_" + "a" * 36,
    "github oauth": "token gh" + "o_" + "b" * 36,
    "fine-grained pat": "token github" + "_pat_" + "c" * 25,
    "openai-style key": "key s" + "k-" + "d" * 24,
    "private key header": "-----BEGIN RSA " + "PRIVATE KEY-----",
}


@pytest.mark.parametrize("content", SENSITIVE.values(), ids=SENSITIVE.keys())
def test_sensitive_content_is_reported_with_file_and_line(tmp_path, content):
    f = tmp_path / "handoff.md"
    f.write_text(f"# Title\n\n{content}\n")
    result = _run("scan", str(f))
    assert result.returncode == 1
    assert result.stdout.startswith(f"{f}:3: ")


def test_matches_inside_fenced_code_blocks_are_flagged(tmp_path):
    f = tmp_path / "handoff.md"
    f.write_text("```\n" + SENSITIVE["github pat"] + "\n```\n")
    result = _run("scan", str(f))
    assert result.returncode == 1
    assert f"{f}:2: " in result.stdout


def test_finding_does_not_echo_the_secret(tmp_path):
    f = tmp_path / "handoff.md"
    f.write_text(SENSITIVE["github pat"] + "\n")
    result = _run("scan", str(f))
    assert "a" * 36 not in result.stdout


def test_clean_handoff_passes_silently(tmp_path):
    f = tmp_path / "handoff.md"
    f.write_text(
        "# Cart\n\nEdit src/Users/list.tsx and Users/alex/notes.md, "
        "see https://github.com/o/r/blob/x/home/a.md and ![Empty cart](cart/empty.png).\n"
    )
    result = _run("scan", str(f))
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.parametrize("alt", ["", "   "])
def test_image_with_empty_alt_text_is_named(tmp_path, alt):
    f = tmp_path / "handoff.md"
    f.write_text(f"Intro\n![{alt}](cart/empty.png)\n")
    result = _run("scan", str(f))
    assert result.returncode == 1
    assert f"{f}:2: " in result.stdout
    assert "cart/empty.png" in result.stdout


def test_scan_reports_every_file_in_one_run(tmp_path):
    bad_a, bad_b = tmp_path / "a.md", tmp_path / "b.md"
    bad_a.write_text(SENSITIVE["aws key id"] + "\n")
    bad_b.write_text(SENSITIVE["linux path"] + "\n")
    out = _run("scan", str(bad_a), str(bad_b)).stdout
    assert f"{bad_a}:1: " in out and f"{bad_b}:1: " in out


def _rewrite(tmp_path, text, base_dir="docs/prototypes/shop"):
    src, dst = tmp_path / "in.md", tmp_path / "out.md"
    src.write_text(text)
    result = _run(
        "rewrite-links", "--owner", "owner", "--repo", "repo", "--sha", "abc123",
        "--base-dir", base_dir, str(src), str(dst),
    )  # fmt: skip
    assert result.returncode == 0
    return dst.read_text()


def test_image_links_point_at_the_handoff_commit(tmp_path):
    out = _rewrite(tmp_path, "![Empty cart](cart/empty.png)\n")
    assert out == (
        "![Empty cart](https://github.com/owner/repo/blob/abc123/"
        "docs/prototypes/shop/cart/empty.png?raw=true)\n"
    )


def test_rewrite_handles_dot_slash_and_trailing_slash_base(tmp_path):
    out = _rewrite(tmp_path, "![A](./a.png)\n", base_dir="docs/p/")
    assert (
        out == "![A](https://github.com/owner/repo/blob/abc123/docs/p/a.png?raw=true)\n"
    )


def test_rewrite_leaves_absolute_and_non_png_links_alone(tmp_path):
    text = (
        "![a](https://x.io/a.png) ![b](/abs/b.png) ![c](cart/c.jpg) [d](cart/d.png)\n"
    )
    assert _rewrite(tmp_path, text) == text
