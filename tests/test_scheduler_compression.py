"""Tests for the equivalence-compressed scheduler.

Covers the dense-cue optimization from the task:

* moving a compensation point between cues that lie between the same adjacent
  exit/return boundary cues must not change the answer or multiply the search;
* dense feasible / infeasible sheets (up to the API max of 100 cues) solve in
  milliseconds with a bounded number of effect-vector evaluations;
* randomized small tables match an independent full concrete brute force under
  the explicit tie-break key ``(total, points, ((cue_id, seconds), ...))``;
* the optimized solver agrees with the pre-optimization baseline
  (``scripts/legacy_scheduler.py``) on curated and random small tables.
"""
from __future__ import annotations

import importlib.util
import random
import time
from itertools import combinations, permutations
from pathlib import Path

import pytest

from app.models import MAX_EXTRA_POINTS
from app.scheduler import adjusted_times, simulate, solve

ROOT = Path(__file__).resolve().parents[1]


def make_cues(scheduled, caps):
    return [
        {"id": i + 1, "scheduled_second": s, "extra_cap": c}
        for i, (s, c) in enumerate(zip(scheduled, caps))
    ]


def make_change(cid, actor, ex, ret, dur):
    return {
        "id": cid,
        "actor": actor,
        "exit_cue": ex,
        "return_cue": ret,
        "duration_seconds": dur,
        "created_seq": cid,
    }


def result_key(res):
    return (
        res["total_extra"],
        len(res["extras"]),
        tuple((e["cue_id"], e["extra_seconds"]) for e in res["extras"]),
    )


# --------------------------------------------------------------------------- #
# Independent brute force over EVERY concrete cue assignment + spec tie key
# --------------------------------------------------------------------------- #
def spec_brute(cues, changes):
    n = len(cues)
    scheduled = [c["scheduled_second"] for c in cues]
    caps = [c["extra_cap"] for c in cues]
    exit_idx = [ch["exit_cue"] - 1 for ch in changes]
    return_idx = [ch["return_cue"] - 1 for ch in changes]
    durations = [ch["duration_seconds"] for ch in changes]
    change_ids = [ch["id"] for ch in changes]
    orders = list(permutations(range(len(changes))))
    usable = [i for i, c in enumerate(caps) if c > 0]

    best = None  # (key, extras_dict)
    subsets: list[tuple[int, ...]] = [()]
    for size in range(1, min(MAX_EXTRA_POINTS, len(usable)) + 1):
        subsets.extend(combinations(usable, size))

    for subset in subsets:
        def rec(pos, extras):
            nonlocal best
            if best is not None:
                # Any further leaf has total >= current accumulated total; the
                # outer totals are not ordered here, so only prune when the
                # accumulated sum already exceeds the best total.
                acc = sum(extras.values())
                if acc > best[0][0]:
                    return
            if pos == len(subset):
                adj = adjusted_times(scheduled, extras)
                if any(
                    adj[return_idx[k]] - adj[exit_idx[k]] < durations[k]
                    for k in range(len(changes))
                ):
                    return
                for order in orders:
                    _, reasons = simulate(
                        list(order), exit_idx, return_idx, durations, adj, change_ids
                    )
                    if not reasons:
                        points = tuple(
                            sorted(
                                (i + 1, e)
                                for i, e in extras.items()
                                if e > 0
                            )
                        )
                        key = (sum(extras.values()), len(points), points)
                        if best is None or key < best[0]:
                            best = (key, dict(extras))
                        return
                return
            idx = subset[pos]
            for amount in range(caps[idx] + 1):
                extras[idx] = amount
                rec(pos + 1, extras)
            extras.pop(idx, None)

        rec(0, {})
    return best


def load_legacy_solver():
    path = ROOT / "scripts" / "legacy_scheduler.py"
    spec = importlib.util.spec_from_file_location("legacy_scheduler_ab", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# Headline dense-equivalence scenarios
# --------------------------------------------------------------------------- #
def dense_single(n: int, feasible: bool):
    cues = make_cues([i * 10 for i in range(n)], [20] * n)
    window = (n - 1) * 10
    deficit = 10 if feasible else 61
    changes = [make_change(1, "甲", 1, n, window + deficit)]
    return cues, changes


def test_dense_equivalent_positions_give_same_canonical_answer():
    dense_cues, dense_changes = dense_single(100, True)
    dense = solve(dense_cues, dense_changes)

    # Collapsed 3-cue sheet: cue 1 exit at 0, one packed cue at 1, cue 3
    # return at the same 990s as the dense sheet's cue 100.
    small_cues = make_cues([0, 1, 990], [20, 20, 20])
    small_changes = [make_change(1, "甲", 1, 3, 1000)]
    small = solve(small_cues, small_changes)

    assert dense["status"] == small["status"] == "feasible"
    assert dense["total_extra"] == small["total_extra"] == 10
    assert dense["extras"] == [{"cue_id": 2, "extra_seconds": 10}]
    assert small["extras"] == [{"cue_id": 2, "extra_seconds": 10}]
    # Complete timeline is emitted for every dense cue. The +10 point sits on
    # cue 2 (scheduled 10) so cue 2 adjusts to 20; cue 100 goes 990 -> 1000.
    assert len(dense["timeline"]) == 100
    assert dense["timeline"][1]["scheduled_second"] == 10
    assert dense["timeline"][1]["extra_seconds"] == 10
    assert dense["timeline"][1]["adjusted_second"] == 20
    assert dense["timeline"][-1]["adjusted_second"] == 1000  # cue100: 990 + 10
    a = dense["assignments"][0]
    assert (a["start_second"], a["end_second"]) == (0, 1000)

    # Collapsed table packs the equivalent intermediate cue at second 1; the
    # same canonical point (cue 2, +10) shifts it to 11 and cue 3 to 1000.
    assert small["timeline"][1]["adjusted_second"] == 11
    assert small["timeline"][-1]["adjusted_second"] == 1000


@pytest.mark.parametrize("n", [20, 50, 100])
def test_dense_search_count_does_not_grow_with_cue_count(n):
    cues, changes = dense_single(n, True)
    t0 = time.perf_counter()
    res = solve(cues, changes)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    stats = res["search_stats"]
    assert res["status"] == "feasible"
    assert stats["equivalence_segments"] == 1
    assert stats["effect_vectors_enumerated"] == 1
    assert stats["cue_count"] == n
    # Millisecond-scale even at the API max of 100 cues.
    assert elapsed_ms < 500, f"n={n} took {elapsed_ms:.1f}ms"


def test_dense_infeasible_is_fast_and_explains():
    cues, changes = dense_single(100, False)
    t0 = time.perf_counter()
    res = solve(cues, changes)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 500
    assert res["status"] == "infeasible"
    assert res["extras"] == []
    assert res["assignments"] == []
    assert res["reasons"]
    assert any("窗口" in r for r in res["reasons"])
    # The reason states the optimistic 60s ceiling and the 1s residual gap.
    joined = "\n".join(res["reasons"])
    assert "60" in joined and "1051" in joined


def test_dense_three_block_group_feasible_and_budget_conflict_infeasible():
    def build(d, duration):
        cues, changes, cue_id = [], [], 0
        for block in range(3):
            base = block * 60
            cue_id += 1
            cues.append({"id": cue_id, "scheduled_second": base, "extra_cap": 20})
            exit_id = cue_id
            for _ in range(d):
                cue_id += 1
                cues.append(
                    {"id": cue_id, "scheduled_second": base + 1, "extra_cap": 20}
                )
            cue_id += 1
            cues.append(
                {"id": cue_id, "scheduled_second": base + 20, "extra_cap": 20}
            )
            changes.append(
                make_change(block + 1, f"演员{block + 1}", exit_id, cue_id, duration)
            )
        return cues, changes

    cues, changes = build(30, 30)  # each block needs +10 -> 3 points total
    res = solve(cues, changes)
    assert res["status"] == "feasible", res["reasons"]
    assert res["total_extra"] == 30
    assert res["extras"] == [
        {"cue_id": 2, "extra_seconds": 10},
        {"cue_id": 34, "extra_seconds": 10},
        {"cue_id": 66, "extra_seconds": 10},
    ]
    # Intervals are non-overlapping and inside every return deadline.
    adj = [t["adjusted_second"] for t in res["timeline"]]
    intervals = sorted((a["start_second"], a["end_second"]) for a in res["assignments"])
    for (s1, e1), (s2, e2) in zip(intervals, intervals[1:]):
        assert e1 <= s2
    for a in res["assignments"]:
        assert a["end_second"] <= adj[a["return_cue"] - 1]

    cues2, changes2 = build(30, 41)  # each needs +21 -> >=2 points/block > 3
    t0 = time.perf_counter()
    res2 = solve(cues2, changes2)
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert elapsed_ms < 1000
    assert res2["status"] == "infeasible"
    assert res2["reasons"]


# --------------------------------------------------------------------------- #
# Explicit tie-break semantics
# --------------------------------------------------------------------------- #
def test_tie_break_spec_key_multi_point():
    # Two points totaling 10 in one segment with three cap-20 cues. Under the
    # spec key the lex-smallest (cue_id, seconds) pair sequence puts the smallest
    # feasible seconds on the earliest cue: [(2,1),(3,9)] beats
    # [(2,5),(3,5)] and [(2,9),(3,1)]. The minimum point count at T=10 is 1
    # though (a single cap-20 cue can carry 10), so construct a case where the
    # winner itself needs two points: segment caps [5, 5] and amount 10.
    cues = make_cues([0, 0, 0, 100], [0, 5, 5, 0])
    # exit cue 1 (idx0) -> return cue 4 (idx3): the relaxing segment is
    # indices 1..3 = cues 2(cap5), 3(cap5), 4(cap0). Need window +10.
    changes = [make_change(1, "A", 1, 4, 110)]  # base window 100 -> need 10
    res = solve(cues, changes)
    assert res["status"] == "feasible"
    assert res["total_extra"] == 10
    assert len(res["extras"]) == 2
    # Lex-smallest pair sequence with two points summing 10 under caps 5,5 is
    # (cue2=5, cue3=5): the greedy smallest amount at cue2 compatible with a
    # second point on cue3 is 5 (cue3 max 5).
    assert res["extras"] == [
        {"cue_id": 2, "extra_seconds": 5},
        {"cue_id": 3, "extra_seconds": 5},
    ]
    bf = spec_brute(cues, changes)
    assert bf is not None
    assert result_key(res) == bf[0]


# --------------------------------------------------------------------------- #
# Randomized differential vs full brute force (spec key)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("trial", range(120))
def test_matches_spec_brute_force_random_small(trial):
    rng = random.Random(1000 + trial)
    n = rng.randint(2, 7)
    scheduled = [rng.randint(0, 30) for _ in range(n)]
    caps = [rng.choice([0, 0, 1, 2, 5]) for _ in range(n)]
    cues = make_cues(scheduled, caps)
    m = rng.randint(1, 3)
    changes = []
    for cid in range(1, m + 1):
        a = rng.randrange(n - 1)  # exit must leave a later return cue
        b = rng.randrange(a + 1, n)
        changes.append(
            make_change(
                cid,
                f"A{cid}",
                a + 1,
                b + 1,
                rng.choice([1, 2, 5, 8, 12, 20, 40]),
            )
        )
    res = solve(cues, changes)
    bf = spec_brute(cues, changes)
    if bf is None:
        assert res["status"] == "infeasible", (cues, changes, res)
    else:
        assert res["status"] == "feasible", (cues, changes, res["reasons"])
        assert result_key(res) == bf[0], (cues, changes, result_key(res), bf[0])
        # Returned arrangement must itself be valid.
        adj = [t["adjusted_second"] for t in res["timeline"]]
        for a in res["assignments"]:
            assert a["start_second"] >= adj[a["exit_cue"] - 1]
            assert a["end_second"] <= adj[a["return_cue"] - 1]


def test_matches_legacy_baseline_on_random_small_tables():
    legacy = load_legacy_solver()
    rng = random.Random(777)
    for trial in range(25):
        n = rng.randint(2, 7)
        scheduled = [rng.randint(0, 40) for _ in range(n)]
        caps = [rng.choice([0, 1, 3, 5, 10]) for _ in range(n)]
        cues = make_cues(scheduled, caps)
        m = rng.randint(1, 4)
        changes = []
        for cid in range(1, m + 1):
            a = rng.randrange(n - 1)
            b = rng.randrange(a + 1, n)
            changes.append(
                make_change(
                    cid, f"A{cid}", a + 1, b + 1,
                    rng.choice([1, 3, 7, 15, 30, 50]),
                )
            )
        new = solve(cues, changes)
        old = legacy.solve(cues, changes)
        assert new["status"] == old["status"], (trial, cues, changes, new["reasons"], old["reasons"])
        if new["status"] == "feasible":
            assert new["total_extra"] == old["total_extra"], (
                trial, cues, changes, new["total_extra"], old["total_extra"]
            )
