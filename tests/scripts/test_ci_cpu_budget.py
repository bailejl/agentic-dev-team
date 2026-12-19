"""Tests for scripts/ci_cpu_budget.py: the CPU budget a local ci-local.sh run
sizes its pool and pytest workers from (issue #2737)."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from _repo_root import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_cpu_budget

SCRIPT = REPO_ROOT / "scripts" / "ci_cpu_budget.py"


class TestBudget:
    @pytest.mark.parametrize(
        ("cores", "busy", "expected"),
        [
            (12, 0.0, 9),
            (12, 4.0, 5),
            (12, 3.5, 5),
            (8, 0.9, 5),
        ],
    )
    def test_is_three_quarters_of_the_cores_less_the_busy_ones(
        self, cores, busy, expected
    ):
        assert ci_cpu_budget.budget(cores, busy) == expected

    @pytest.mark.parametrize(("cores", "busy"), [(12, 30.0), (2, 0.0), (1, 0.0)])
    def test_never_drops_below_two(self, cores, busy):
        assert ci_cpu_budget.budget(cores, busy) == 2


IOSTAT = """\
      cpu    load average
 us sy id   1m   5m   15m
  6  3 92  19.05 26.79 47.28
 14 17 69  19.05 26.79 47.28
"""


class TestIdleShareFromIostat:
    def test_reads_the_last_sample_not_the_since_boot_line(self):
        assert ci_cpu_budget.idle_share_from_iostat(IOSTAT) == pytest.approx(0.69)

    @pytest.mark.parametrize(
        "output",
        ["", "no columns here\n", " us sy id\n 14 17\n", " us sy id\n 1 2 x\n"],
    )
    def test_output_it_cannot_read_gives_no_share(self, output):
        assert ci_cpu_budget.idle_share_from_iostat(output) is None


class TestIdleShareFromProcStat:
    def test_counts_idle_and_iowait_ticks_as_not_busy(self):
        before = "cpu  100 0 100 700 100 0 0 0 0 0\ncpu0 1 1 1 1 1\n"
        after = "cpu  130 0 130 760 120 0 0 0 0 0\ncpu0 9 9 9 9 9\n"

        # 140 ticks passed: 60 busy, 80 idle or iowait
        assert ci_cpu_budget.idle_share_from_proc_stat(before, after) == pytest.approx(
            80 / 140
        )

    def test_leaves_guest_time_out_of_the_total(self):
        # guest and guest_nice (the last two) are already inside user and nice
        before = "cpu  100 0 100 700 100 0 0 0 50 0\n"
        after = "cpu  130 0 130 760 120 0 0 0 80 0\n"

        assert ci_cpu_budget.idle_share_from_proc_stat(before, after) == pytest.approx(
            80 / 140
        )

    @pytest.mark.parametrize(
        ("before", "after"),
        [
            ("cpu  1 2 3 4\n", "cpu  1 2 3 4\n"),
            ("intr 5\n", "cpu  1 2 3 4\n"),
            ("cpu0 1 2 3 4\n", "cpu0 5 6 7 8\n"),
            ("cpu  1 2 x 4\n", "cpu  1 2 3 4\n"),
        ],
    )
    def test_reads_it_cannot_compare_give_no_share(self, before, after):
        assert ci_cpu_budget.idle_share_from_proc_stat(before, after) is None


class TestPlan:
    @pytest.mark.parametrize(
        ("budget", "pool", "workers"),
        [(2, 2, 2), (5, 2, 3), (7, 2, 4), (9, 3, 5), (12, 3, 7), (20, 4, 12)],
    )
    def test_gives_pytest_three_fifths_and_the_rest_the_cores_left(
        self, budget, pool, workers
    ):
        assert ci_cpu_budget.plan(budget) == (budget, pool, workers)


class TestOverride:
    def test_a_positive_integer_sets_the_budget(self):
        assert ci_cpu_budget.override({"CI_LOCAL_CPU_BUDGET": " 3 "}) == 3

    def test_unset_or_blank_leaves_the_budget_computed(self):
        assert ci_cpu_budget.override({}) is None
        assert ci_cpu_budget.override({"CI_LOCAL_CPU_BUDGET": ""}) is None

    @pytest.mark.parametrize("raw", ["0", "-2", "1.5", "lots"])
    def test_a_value_that_is_not_a_positive_integer_is_ignored_aloud(self, raw, capsys):
        assert ci_cpu_budget.override({"CI_LOCAL_CPU_BUDGET": raw}) is None
        assert "must be a positive integer" in capsys.readouterr().err


class TestCommand:
    def _run(self, **env):
        clean = {k: v for k, v in os.environ.items() if k != "CI_LOCAL_CPU_BUDGET"}
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            env={**clean, **env},
            capture_output=True,
            text=True,
            check=True,
        )

    def test_prints_the_plan_for_the_override(self):
        assert self._run(CI_LOCAL_CPU_BUDGET="9").stdout == "9 3 5\n"

    def test_prints_a_computed_budget_within_the_cores(self):
        budget = int(self._run().stdout.split()[0])

        assert ci_cpu_budget.FLOOR <= budget <= max(os.cpu_count() or 2, 2)
