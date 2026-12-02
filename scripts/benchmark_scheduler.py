#!/usr/bin/env python3
"""Benchmark / differential harness for the equivalence-compressed scheduler.

Run from the repository root with the project venv::

    .venv/bin/python scripts/benchmark_scheduler.py             # new solver
    .venv/bin/python scripts/benchmark_scheduler.py --with-legacy  # A/B vs baseline

The script never imports the service app from an untrusted directory; it only
uses the code in this repository.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from itertools import combinations
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.scheduler import solve  # noqa: E402

LEGACY = ROOT / "scripts" / "legacy_scheduler.py"


# --------------------------------------------------------------------------- #
# Scenario builders
# --------------------------------------------------------------------------- #
def dense_single(n: int, feasible: bool) -> tuple[list[dict], list[dict], str]:
    """One change cue 1 -> cue n across n densely packed cap-20 cues.

    Scheduled window is (n-1)*10 seconds. The change needs +10 (feasible) or
    +61 (infeasible: 3 points * 20 cap = 60 max widening).
    """
    cues = [
        {"id": i + 1, "scheduled_second": i * 10, "extra_cap": 20}
        for i in range(n)
    ]
    window = (n - 1) * 10
    deficit = 10 if feasible else 61
    changes = [
        {
            "id": 1,
            "actor": "甲",
            "exit_cue": 1,
            "return_cue": n,
            "duration_seconds": window + deficit,
        }
    ]
    tag = f"dense-single-{'feas' if feasible else 'infeas'}-n{n}"
    return cues, changes, tag


def dense_three_blocks(d: int, duration: int) -> tuple[list[dict], list[dict], str]:
    """Three disjoint change blocks; each E_j -> R_j gap holds d equivalent
    filler cues (all cap 20, packed at the same scheduled second).

    Base E->R window is 20s. duration=30 -> each block needs 10 (3 points
    total, feasible). duration=41 -> each block needs 21, requiring >=2 points
    per block (>=6 points) -> infeasible under the 3-point rule.
    """
    cues: list[dict] = []
    changes: list[dict] = []
    cue_id = 0
    for block in range(3):
        base = block * 60
        cue_id += 1
        cues.append({"id": cue_id, "scheduled_second": base, "extra_cap": 20})
        exit_id = cue_id
        for _ in range(d):
            cue_id += 1
            cues.append({"id": cue_id, "scheduled_second": base + 1, "extra_cap": 20})
        cue_id += 1
        cues.append({"id": cue_id, "scheduled_second": base + 20, "extra_cap": 20})
        return_id = cue_id
        changes.append(
            {
                "id": block + 1,
                "actor": f"演员{block + 1}",
                "exit_cue": exit_id,
                "return_cue": return_id,
                "duration_seconds": duration,
            }
        )
    tag = f"dense-3blocks-d{d}-dur{duration}"
    return cues, changes, tag


def collapsed_equivalent(d: int) -> tuple[list[dict], list[dict]]:
    """Small table with NO filler cues: same boundary seconds as dense_single
    n=d+2 with the +10 deficit, so the answer must be identical."""
    n = d + 2
    cues = [
        {"id": 1, "scheduled_second": 0, "extra_cap": 20},
        {"id": 2, "scheduled_second": 1, "extra_cap": 20},
        {"id": 3, "scheduled_second": (n - 1) * 10, "extra_cap": 20},
    ]
    changes = [
        {
            "id": 1,
            "actor": "甲",
            "exit_cue": 1,
            "return_cue": 3,
            "duration_seconds": (n - 1) * 10 + 10,
        }
    ]
    return cues, changes


# --------------------------------------------------------------------------- #
# Naive baseline candidate-count estimator (the old enumeration's worst case)
# --------------------------------------------------------------------------- #
def naive_allocation_count(cues: list[dict]) -> int:
    """Count concrete (cue subset, bounded amount vector with total>=1)
    candidates the pre-compression enumeration traverses when no best exists
    yet (infeasible / full-space path). Equivalent positions are NOT merged."""
    caps = [c["extra_cap"] for c in cues]
    usable = [i for i, c in enumerate(caps) if c > 0]
    total = 0
    for size in (1, 2, 3):
        for subset in combinations(usable, size):
            ways = 1
            for i in subset:
                ways *= caps[i] + 1
            total += ways - 1  # exclude the all-zero vector
    return total


# --------------------------------------------------------------------------- #
# Timing
# --------------------------------------------------------------------------- #
def time_new(cues, changes, repeats: int = 3) -> dict:
    times = []
    result = None
    for _ in range(repeats):
        t0 = time.perf_counter()
        result = solve(cues, changes)
        times.append((time.perf_counter() - t0) * 1000.0)
    stats = result.get("search_stats", {})
    return {
        "status": result["status"],
        "total_extra": result["total_extra"],
        "extras": result["extras"],
        "ms_min": min(times),
        "ms_median": statistics.median(times),
        "vectors": stats.get("effect_vectors_enumerated"),
        "segments": stats.get("equivalence_segments"),
        "perm_trials": stats.get("permutation_trials"),
        "window_rejected": stats.get("window_rejected"),
        "naive_allocations": naive_allocation_count(cues),
    }


def run_legacy_case(n: int, mode: str, timeout: float = 120.0) -> dict:
    """Run the vendored baseline solver in a subprocess (safe to kill)."""
    proc = subprocess.run(
        [sys.executable, str(Path(__file__)), "legacy", str(n), mode],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    for line in proc.stdout.splitlines():
        if line.startswith("LEGACY_JSON "):
            return json.loads(line[len("LEGACY_JSON "):])
    return {"error": proc.stderr[-500:], "stdout": proc.stdout[-500:]}


def legacy_subcommand(n: int, mode: str) -> None:
    """Entry point for `benchmark_scheduler.py legacy <n> <feas|inf>`."""
    if mode == "feas":
        cues, changes, _ = dense_single(n, True)
    else:
        cues, changes, _ = dense_single(n, False)
    t0 = time.perf_counter()
    from importlib.util import module_from_spec, spec_from_file_location

    spec = spec_from_file_location("legacy_scheduler", LEGACY)
    mod = module_from_spec(spec)
    spec.loader.exec_module(mod)
    res = mod.solve(cues, changes)
    dt = (time.perf_counter() - t0) * 1000.0
    print(
        "LEGACY_JSON "
        + json.dumps(
            {
                "n": n,
                "mode": mode,
                "ms": round(dt, 1),
                "status": res["status"],
                "total_extra": res["total_extra"],
                "extras": res["extras"][:3],
            },
            ensure_ascii=False,
        )
    )


def main() -> int:
    # Legacy A/B subprocess entry point: `benchmark_scheduler.py legacy <n> <mode>`
    # must be dispatched before argparse (which only knows the benchmark flags).
    if len(sys.argv) >= 2 and sys.argv[1] == "legacy":
        legacy_subcommand(int(sys.argv[2]), sys.argv[3])
        return 0

    parser = argparse.ArgumentParser()
    parser.add_argument("--with-legacy", action="store_true",
                        help="also time the pre-optimization solver via subprocess")
    parser.add_argument("--legacy-timeout", type=float, default=150.0)
    args = parser.parse_args()

    rows = []

    print("# 压缩排程器基准（新 solver，进程内 3 次取中位数）\n")
    print("| 场景 | 提示数 | 等效段 | 枚举效果向量 | 试排顺序数 | 朴素枚举候选数 | 中位耗时 ms | 状态 | 总补时 |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: |")

    scenarios = []
    for n in (8, 20, 50, 100):
        scenarios.append(dense_single(n, True))
    for n in (8, 20, 50, 100):
        scenarios.append(dense_single(n, False))
    scenarios.append(dense_three_blocks(30, 30))   # n=96, feasible, 3 points
    scenarios.append(dense_three_blocks(30, 41))   # n=96, infeasible, budget conflict

    for cues, changes, tag in scenarios:
        r = time_new(cues, changes)
        rows.append((tag, r))
        print(
            f"| {tag} | {len(cues)} | {r['segments']} | {r['vectors']} | "
            f"{r['perm_trials']} | {r['naive_allocations']:,} | "
            f"{r['ms_median']:.3f} | {r['status']} | {r['total_extra']} |"
        )

    # Equivalence identity: dense n=100 feasible vs collapsed 3-cue table.
    dense_cues, dense_changes, _ = dense_single(100, True)
    small_cues, small_changes = collapsed_equivalent(98)
    rd = solve(dense_cues, dense_changes)
    rs = solve(small_cues, small_changes)
    identity_ok = (
        rd["status"] == rs["status"] == "feasible"
        and rd["total_extra"] == rs["total_extra"] == 10
        and rd["extras"][0]["extra_seconds"] == rs["extras"][0]["extra_seconds"] == 10
        and rd["extras"][0]["cue_id"] == 2
        and rs["extras"][0]["cue_id"] == 2
    )
    print(f"\n等效一致性（n=100 密表 vs 3 提示小表）: {'PASS' if identity_ok else 'FAIL'}")
    print(f"  dense extras={rd['extras']}")
    print(f"  small extras={rs['extras']}")
    assert identity_ok, "equivalence identity check failed"

    # Feasible/infeasible headline detail with stats.
    for tag, cues, changes in (
        ("有解-密补时点", *dense_single(100, True)[:2]),
        ("无解-密补时点", *dense_single(100, False)[:2]),
    ):
        res = solve(cues, changes)
        print(f"\n[{tag}] status={res['status']} total={res['total_extra']}")
        print("  stats=", json.dumps(res["search_stats"], ensure_ascii=False))
        if res["reasons"]:
            print("  reason=", res["reasons"][0][:220])

    if args.with_legacy:
        print("\n# 旧求解器 A/B（子进程，单跑；超时即记录）\n")
        print("| 场景 | 旧耗时 ms | 旧状态 | 新耗时 ms(中位) | 加速比 |")
        print("| --- | ---: | --- | ---: | ---: |")
        legacy_cases = [(12, "feas"), (20, "feas"), (10, "inf"), (12, "inf")]
        for n, mode in legacy_cases:
            try:
                lr = run_legacy_case(n, mode, timeout=args.legacy_timeout)
                lms = lr.get("ms")
                # Measure the new solver on the exact same case (3 repeats).
                lcues, lchanges, _ = dense_single(n, mode == "feas")
                nr = time_new(lcues, lchanges, repeats=3)
                nms = nr["ms_median"]
                speed = f"{lms / nms:,.0f}x" if lms and nms else "n/a"
                print(
                    f"| n={n} {mode} | {lms if lms is not None else 'TIMEOUT/ERR'} | "
                    f"{lr.get('status', lr.get('error', '')[:60])} | "
                    f"{nms:.3f} | {speed} |"
                )
            except subprocess.TimeoutExpired:
                lcues, lchanges, _ = dense_single(n, mode == "feas")
                nr = time_new(lcues, lchanges, repeats=3)
                print(
                    f"| n={n} {mode} | >{args.legacy_timeout:.0f}s (killed) | "
                    f"timeout | {nr['ms_median']:.3f} | inf |"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
