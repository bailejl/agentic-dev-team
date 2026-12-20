"""Tests for scripts/ci_cpu_budget.py: the CPU budget a local ci-local.sh run
sizes its pool and pytest workers from."""

from __future__ import annotations

import math
import os
import subprocess
import sys

import pytest

from _repo_root import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_cpu_budget

SCRIPT = REPO_ROOT / "scripts" / "ci_cpu_budget.py"


class TestComputeBudget:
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
        assert ci_cpu_budget.compute_budget(cores, busy) == expected

    @pytest.mark.parametrize(("cores", "busy"), [(12, 30.0), (2, 0.0), (1, 0.0)])
    def test_never_drops_below_the_minimum(self, cores, busy):
        assert ci_cpu_budget.compute_budget(cores, busy) == ci_cpu_budget.MIN_BUDGET


class TestBusyCores:
    def test_comes_from_the_measured_idle_share(self):
        assert ci_cpu_budget.busy_cores(12, 0.75, None) == pytest.approx(3.0)

    def test_prefers_the_measured_share_over_the_load_average(self):
        assert ci_cpu_budget.busy_cores(12, 0.75, 9.0) == pytest.approx(3.0)

    def test_a_fully_idle_machine_has_no_busy_cores(self):
        assert ci_cpu_budget.busy_cores(12, 1.0, 9.0) == 0.0

    def test_a_fully_busy_machine_has_every_core_busy(self):
        assert ci_cpu_budget.busy_cores(8, 0.0, 3.0) == 8.0

    def test_falls_back_to_the_load_average_without_a_measured_share(self):
        assert ci_cpu_budget.busy_cores(12, None, 4.5) == 4.5

    def test_falls_back_to_zero_with_neither(self):
        assert ci_cpu_budget.busy_cores(12, None, None) == 0.0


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

    def test_a_kernel_without_iowait_counts_the_idle_field_alone(self):
        # four fields: user nice system idle, no iowait
        assert ci_cpu_budget.idle_share_from_proc_stat(
            "cpu  1 1 1 1\n", "cpu  2 2 2 2\n"
        ) == pytest.approx(1 / 4)

    def test_a_shorter_second_read_does_not_raise(self):
        assert ci_cpu_budget.idle_share_from_proc_stat(
            "cpu  1 1 1 1 1\n", "cpu  2 2 2 2\n"
        ) == pytest.approx(1 / 3)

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


class TestSplitBudget:
    @pytest.mark.parametrize(
        ("budget", "jobs", "workers"),
        [
            (1, 2, 2),
            (2, 2, 2),
            (5, 2, 3),
            (7, 2, 4),
            (9, 3, 5),
            (12, 3, 7),
            (20, 4, 12),
        ],
    )
    def test_gives_pytest_three_fifths_and_the_rest_the_cores_left(
        self, budget, jobs, workers
    ):
        assert ci_cpu_budget.split_budget(budget) == (budget, jobs, workers)


class TestReadOverride:
    def test_a_positive_integer_sets_the_budget(self):
        assert ci_cpu_budget.read_override({"CI_LOCAL_CPU_BUDGET": " 3 "}) == 3

    @pytest.mark.parametrize(
        "env",
        [{}, {"CI_LOCAL_CPU_BUDGET": ""}, {"CI_LOCAL_CPU_BUDGET": "  "}],
        ids=["unset", "empty", "blank"],
    )
    def test_unset_or_blank_leaves_the_budget_computed_without_a_warning(
        self, env, capsys
    ):
        assert ci_cpu_budget.read_override(env) is None
        assert capsys.readouterr().err == ""

    @pytest.mark.parametrize("raw", ["0", "-2", "--5", "1.5", "lots", "²"])
    def test_a_value_that_is_not_a_positive_integer_is_ignored_aloud(self, raw, capsys):
        assert ci_cpu_budget.read_override({"CI_LOCAL_CPU_BUDGET": raw}) is None
        assert "must be a positive integer" in capsys.readouterr().err


class TestCommand:
    def _run(self, **env):
        clean = {k: v for k, v in os.environ.items() if k != "CI_LOCAL_CPU_BUDGET"}
        return subprocess.run(
            [sys.executable, str(SCRIPT)],
            env={**clean, **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def _printed_plan(self, result):
        return tuple(int(field) for field in result.stdout.split())

    def test_prints_the_plan_for_the_override(self):
        result = self._run(CI_LOCAL_CPU_BUDGET="9")

        assert result.returncode == 0
        assert self._printed_plan(result) == tuple(ci_cpu_budget.split_budget(9))

    def test_an_override_below_the_minimum_is_raised_to_it(self):
        result = self._run(CI_LOCAL_CPU_BUDGET="1")

        assert result.returncode == 0
        assert self._printed_plan(result) == tuple(
            ci_cpu_budget.split_budget(ci_cpu_budget.MIN_BUDGET)
        )

    def test_prints_a_computed_budget_split_the_same_way(self):
        result = self._run()
        plan = self._printed_plan(result)
        cores = os.cpu_count() or ci_cpu_budget.FALLBACK_CORES
        ceiling = max(
            ci_cpu_budget.MIN_BUDGET, math.floor(cores * ci_cpu_budget.CORE_SHARE)
        )

        assert result.returncode == 0
        assert ci_cpu_budget.MIN_BUDGET <= plan[0] <= ceiling
        assert plan == tuple(ci_cpu_budget.split_budget(plan[0]))

    def test_an_invalid_override_warns_on_stderr_and_still_prints_a_plan(self):
        result = self._run(CI_LOCAL_CPU_BUDGET="lots")
        plan = self._printed_plan(result)

        assert result.returncode == 0
        assert "must be a positive integer" in result.stderr
        assert plan == tuple(ci_cpu_budget.split_budget(plan[0]))
