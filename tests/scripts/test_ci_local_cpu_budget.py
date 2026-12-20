"""Tests for the CPU-budget wiring in scripts/ci-local.sh.

The sizing block and the dispatch loop are cut out of the real script by their
markers and run under bash with stand-in helper and checks, so the text under
test is the shipped text. On macOS `/bin/bash` is bash 3.2, which has no
`wait -n`: the loop's `kill -0` polling is easy to break there.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

from _repo_root import REPO_ROOT

CI_LOCAL = REPO_ROOT / "scripts" / "ci-local.sh"
BASH = "/bin/bash" if Path("/bin/bash").exists() else "bash"


def _between(text: str, start: str, end: str) -> str:
    for marker in (start, end):
        if marker not in text:
            raise AssertionError(
                f"marker {marker!r} is missing from scripts/ci-local.sh; "
                "update this test's marker if the script was restructured"
            )
    first = text.index(start)
    if end not in text[first:]:
        raise AssertionError(
            f"marker {end!r} does not follow {start!r} in scripts/ci-local.sh"
        )
    return text[first : text.index(end, first) + len(end)]


SOURCE = CI_LOCAL.read_text()
BUDGET_BLOCK = _between(SOURCE, 'CPU_BUDGET="" PYTEST_WORKERS=""\n', "\nfi\n")
DISPATCH_LOOP = _between(
    SOURCE, "pids=()\nidx=0\nHOOK_PID=", "wait  # drain the remainder"
)
HOOK_UNITS_WORKERS = _between(SOURCE, "_hook_units_workers() {\n", "\n}\n")


def _env(**extra: str) -> dict[str, str]:
    clean = {k: v for k, v in os.environ.items() if k not in ("CI", "GITHUB_ACTIONS")}
    return {**clean, **extra}


def _first_check_entry() -> str:
    """The first entry of the script's `CHECKS=( ... )` array.

    The one place that knows the array's layout, so a format change breaks here.
    """
    after = SOURCE.split("\nCHECKS=(\n", 1)[1]
    entries = [
        line.strip()
        for line in after.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    return entries[0]


class TestChecksOrder:
    def test_the_pytest_check_is_first(self):
        """ci_cpu_budget.PYTEST_SLOTS and the pool's growth both rely on it."""
        assert _first_check_entry().endswith('::chk_hook_units"')


class TestBudgetBlock:
    def _sizes(self, tmp_path, helper: str, only: str = "", **env):
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "ci_cpu_budget.py").write_text(
            "from pathlib import Path\nPath('called').touch()\n" + helper
        )
        harness = tmp_path / "harness.sh"
        harness.write_text(
            f"JOBS=6\nONLY={shlex.quote(only)}\n{BUDGET_BLOCK}\n"
            'printf "%s|%s|%s\\n" "$JOBS" "$CPU_BUDGET" "$PYTEST_WORKERS"\n'
        )
        result = subprocess.run(
            [BASH, str(harness)],
            cwd=tmp_path,
            env=_env(**env),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip(), (tmp_path / "called").exists()

    def test_a_valid_plan_sets_the_pool_and_the_workers(self, tmp_path):
        assert self._sizes(tmp_path, "print('8 3 4')\n") == ("3|8|4", True)

    @pytest.mark.parametrize(
        "helper",
        [
            "print('oops')\n",
            "print('8 3')\n",
            "print('8 3 x')\n",
            "print('8 0 4')\n",
            "print('0 0 0')\n",
            "print('8 3 0')\n",
            "print('0 3 4')\n",
            "import sys; sys.exit(1)\n",
            "",
        ],
        ids=[
            "garbage",
            "missing-field",
            "non-numeric",
            "zero-pool",
            "all-zero",
            "zero-workers",
            "zero-budget",
            "failure",
            "silent",
        ],
    )
    def test_an_unusable_reply_keeps_the_core_count_sizing(self, tmp_path, helper):
        assert self._sizes(tmp_path, helper) == ("6||", True)

    @pytest.mark.parametrize("var", ["CI", "GITHUB_ACTIONS"])
    def test_ci_never_calls_the_helper(self, tmp_path, var):
        assert self._sizes(tmp_path, "print('8 3 4')\n", **{var: "1"}) == (
            "6||",
            False,
        )

    def test_an_only_run_never_calls_the_helper(self, tmp_path):
        assert self._sizes(tmp_path, "print('8 3 4')\n", only="chk_ruff") == (
            "6||",
            False,
        )


class TestHookUnitsWorkers:
    def _workers(self, tmp_path, pytest_workers: str, cores: str) -> int:
        """Run the shipped selection with `getconf` answering `cores`."""
        stubs = tmp_path / "bin"
        stubs.mkdir()
        getconf = stubs / "getconf"
        getconf.write_text(f"#!/bin/sh\necho {cores}\n")
        getconf.chmod(0o755)
        harness = tmp_path / "harness.sh"
        harness.write_text(
            f"PYTEST_WORKERS={shlex.quote(pytest_workers)}\n"
            f"{HOOK_UNITS_WORKERS}\n_hook_units_workers\n"
        )
        result = subprocess.run(
            [BASH, str(harness)],
            env=_env(PATH=f"{stubs}{os.pathsep}{os.environ['PATH']}"),
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return int(result.stdout)

    @pytest.mark.parametrize(
        ("pytest_workers", "cores", "expected"),
        [
            ("5", "12", 5),
            ("", "12", 8),
            ("", "1", 2),
            ("1", "12", 2),
            ("", "x", 3),
        ],
        ids=[
            "budget-share",
            "two-thirds-of-cores",
            "floor-on-few-cores",
            "floor-on-budget",
            "garbage-cores",
        ],
    )
    def test_picks_the_workers(self, tmp_path, pytest_workers, cores, expected):
        assert self._workers(tmp_path, pytest_workers, cores) == expected


DISPATCH_HARNESS = r"""
set -u
RUNDIR="$(mktemp -d "${TMPDIR:-/tmp}/throttle-XXXXXX")"
CHANGED_ONLY=0
yellow="" reset=""
# Each stand-in check records how many checks are in flight when it starts,
# and whether chk_hook_units is one of them.
_run() {
  hook=0
  [ -d "$RUNDIR/live.hook" ] && hook=1
  mkdir "$RUNDIR/live.$2"
  echo "$(ls -d "$RUNDIR"/live.* | wc -l | tr -d ' ') $hook" >>"$RUNDIR/seen"
  sleep "$1"
  rmdir "$RUNDIR/live.$2"
}
chk_hook_units() { _run "$HOOK_SLEEP" hook; }
CHECKS=()
[ "$WITH_HOOK" = 1 ] && CHECKS+=("hook::chk_hook_units")
for n in 1 2 3 4 5 6 7 8 9 10; do
  eval "chk_$n() { _run 0.3 $n; }"
  CHECKS+=("c$n::chk_$n")
done
"""


POOL_WHILE_PYTEST = 2
BUDGET = 6
# A pool that waits on the oldest check (pytest) starts none beside it, so any
# floor above zero discriminates; two leaves slack for a loaded machine.
MIN_STARTS_BESIDE_PYTEST = 2


class TestDispatchLoop:
    def _in_flight(self, with_hook: bool, cpu_budget: str):
        """(in-flight count, hook running) for every check start."""
        result = subprocess.run(
            [
                BASH,
                "-c",
                DISPATCH_HARNESS + DISPATCH_LOOP + '\ncat "$RUNDIR/seen"\n'
                'rm -rf "$RUNDIR"\n',
            ],
            env=_env(
                JOBS=str(POOL_WHILE_PYTEST),
                CPU_BUDGET=cpu_budget,
                HOOK_SLEEP="2.4",
                WITH_HOOK="1" if with_hook else "0",
            ),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return [
            tuple(int(field) for field in line.split())
            for line in result.stdout.splitlines()
        ]

    def test_the_pool_grows_to_the_budget_once_pytest_ends(self):
        starts = self._in_flight(with_hook=True, cpu_budget=str(BUDGET))

        while_pytest_runs = [n for n, hook in starts if hook]
        # Several checks start beside pytest: a slot frees when any one check
        # ends, not when the oldest (pytest) does.
        assert len(while_pytest_runs) >= MIN_STARTS_BESIDE_PYTEST
        assert max(while_pytest_runs) <= POOL_WHILE_PYTEST
        assert POOL_WHILE_PYTEST < max(n for n, _ in starts) <= BUDGET

    def test_the_pool_grows_to_the_budget_when_pytest_never_ran(self):
        starts = self._in_flight(with_hook=False, cpu_budget=str(BUDGET))

        assert POOL_WHILE_PYTEST < max(n for n, _ in starts) <= BUDGET

    def test_without_a_budget_the_pool_keeps_its_size(self):
        starts = self._in_flight(with_hook=True, cpu_budget="")

        assert max(n for n, _ in starts) <= POOL_WHILE_PYTEST
