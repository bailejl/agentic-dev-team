"""Print how a local `ci-local.sh` run may use the CPU (issue #2737).

A full local run used to size its pool and its pytest workers from the raw
core count, which held a developer machine at 100% CPU until the gate ended.
The budget is a share of the online cores less the cores the machine is
already keeping busy, so the gate leaves the rest of the machine usable:

    budget = max(FLOOR, floor(cores * SHARE - busy))

`busy` is measured over one second: `iostat` on macOS, `/proc/stat` on
Linux. The load average is only the fallback, because it lags a minute behind
and on macOS it also counts threads that use no CPU: right after a gate run it
read 19 while the CPU was 31% busy.

The budget is then split. `chk_hook_units` gets `PYTEST_SHARE` of it as
pytest workers; each worker keeps about `WORKER_COST` cores busy, because the
suite's tests start git and Python child processes. The other checks share
the cores left over, at least one at a time. Measured on a 12-core Mac: 5
workers alone kept 58% of the CPU busy; 5 workers beside a pool of 7 checks
kept a median of 82%.

`CI_LOCAL_CPU_BUDGET=<n>` replaces the computed budget. A value that is not a
positive integer is reported on stderr and ignored.

Usage: python3 scripts/ci_cpu_budget.py
Prints three integers: the budget, the pool size (pytest's check plus the
checks beside it), and the pytest worker count. The gate falls back to its own
sizing when this script fails.
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
import time
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

#: The share of the online cores the gate may keep busy.
SHARE = 0.75

#: The smallest budget: below it the pool and pytest stop running in parallel.
FLOOR = 2

#: The share of the budget that goes to pytest workers.
PYTEST_SHARE = Fraction(3, 5)

#: The cores one pytest worker keeps busy, its child processes included.
WORKER_COST = Fraction(7, 5)

OVERRIDE_VAR = "CI_LOCAL_CPU_BUDGET"

#: How long the CPU is watched before the budget is set.
SAMPLE_S = 1.0

PROC_STAT = Path("/proc/stat")

#: The `/proc/stat` cpu fields that count as not busy: idle and iowait.
_IDLE_FIELDS = (3, 4)

#: The `/proc/stat` cpu fields that make up the total, user through steal.
#: guest and guest_nice follow them, already counted inside user and nice.
_TOTAL_FIELDS = 8


def budget(cores: int, busy: float) -> int:
    """The cores the gate may use on a machine of `cores` cores with `busy`
    cores already in use."""
    return max(FLOOR, math.floor(cores * SHARE - busy))


class Plan(NamedTuple):
    budget: int
    pool: int
    workers: int


def plan(budget_cores: int) -> Plan:
    """Split `budget_cores` between pytest's workers and the checks beside it."""
    workers = max(FLOOR, math.floor(budget_cores * PYTEST_SHARE))
    beside = max(1, budget_cores - math.ceil(workers * WORKER_COST))
    return Plan(budget_cores, beside + 1, workers)


def override(env: Mapping[str, str]) -> int | None:
    """The budget `CI_LOCAL_CPU_BUDGET` sets, or None when it is unset or
    not a positive integer."""
    raw = env.get(OVERRIDE_VAR, "").strip()
    if not raw:
        return None
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    print(
        f"ci_cpu_budget: ignoring {OVERRIDE_VAR}={raw!r}; it must be a positive integer",
        file=sys.stderr,
    )
    return None


def idle_share_from_iostat(output: str) -> float | None:
    """The idle share of the last sample in `iostat -n 0 -c 2` output, or
    None when the output has no `id` column."""
    lines = [line.split() for line in output.splitlines() if line.strip()]
    header = next((row for row in lines if "id" in row), None)
    if header is None or len(lines[-1]) != len(header):
        return None
    try:
        return float(lines[-1][header.index("id")]) / 100
    except ValueError:
        return None


def idle_share_from_proc_stat(before: str, after: str) -> float | None:
    """The idle share between two reads of `/proc/stat`, or None when either
    read has no aggregate cpu line or no time passed between them."""
    first, second = _cpu_ticks(before), _cpu_ticks(after)
    if first is None or second is None:
        return None
    total = sum(second[:_TOTAL_FIELDS]) - sum(first[:_TOTAL_FIELDS])
    if total <= 0:
        return None
    idle = sum(second[i] - first[i] for i in _IDLE_FIELDS if i < len(first))
    return idle / total


def _cpu_ticks(stat: str) -> list[int] | None:
    for line in stat.splitlines():
        fields = line.split()
        if fields and fields[0] == "cpu":
            try:
                return [int(value) for value in fields[1:]]
            except ValueError:
                return None
    return None


def _measured_idle_share() -> float | None:
    if PROC_STAT.exists():
        try:
            before = PROC_STAT.read_text()
            time.sleep(SAMPLE_S)
            return idle_share_from_proc_stat(before, PROC_STAT.read_text())
        except OSError:
            return None
    try:
        sample = subprocess.run(
            ["iostat", "-n", "0", "-c", "2", "-w", str(int(SAMPLE_S))],
            capture_output=True,
            text=True,
            timeout=SAMPLE_S + 5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return idle_share_from_iostat(sample.stdout)


def busy_cores(cores: int) -> float:
    """The cores in use now: measured when the platform allows, else the
    1-minute load average, else 0."""
    idle = _measured_idle_share()
    if idle is not None:
        return cores * (1 - idle)
    try:
        return os.getloadavg()[0]
    except OSError:
        return 0.0


def main() -> int:
    chosen = override(os.environ)
    if chosen is None:
        cores = os.cpu_count() or FLOOR
        chosen = budget(cores, busy_cores(cores))
    print(*plan(chosen))
    return 0


if __name__ == "__main__":
    sys.exit(main())
