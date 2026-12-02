"""Scheduling core (equivalence-compressed exact search).

Model
-----
* Cues have a fixed scheduled second and a per-cue cap (0..20) on the extra
  seconds that may be inserted *before* that cue.
* At most three cues may carry extra time; each extra is a whole second not
  exceeding that cue's cap. Extra time before cue k shifts cue k and every later
  cue by the same amount (cumulative).
* A costume change starts exactly when the actor leaves at the exit cue and
  must finish at or before the adjusted second of the return cue. There is one
  assistant, so the work intervals of the changes must not overlap. The
  assistant performs changes in some order (a permutation of the registered
  changes); each change is served at the first available moment that is not
  earlier than its exit cue.

Equivalence compression (the dense-cue optimization)
----------------------------------------------------
Only the adjusted seconds of cues that are actually referenced as an exit or
return cue matter to feasibility. Let the sorted set of referenced cue indices
be the *boundaries* ``B = [b0 < b1 < ... < bq]``. Every cue index in the
half-open segment ``(b_{t-1}, b_t]`` (``t >= 1``) shifts exactly the boundary
suffix ``b_t, ..., b_q`` by any extra placed on it: moving a compensation point
between two cues inside that segment leaves every actor exit/return second
unchanged. Cues at indices ``<= b0`` shift *all* boundaries uniformly (a pure
translation of the whole problem, never useful for the minimum total), and
cues after ``bq`` shift no referenced cue at all.

The search therefore enumerates segment-level amounts ``z_t`` instead of
concrete cue subsets. A segment amount ``z`` is realizable with ``k`` points
exactly when ``z`` does not exceed the sum of the ``k`` largest positive caps
in that segment (and ``z >= k``, which follows from positive caps). The global
budget of three points becomes ``sum of minimal per-segment point counts <= 3``.
The number of distinct effect combinations is consequently bounded by the
number of referenced boundaries (<= 2 * MAX_CHANGES) and the 60-second total
cap, and does **not** grow with the number of dense, mutually equivalent cues.

Tie-break (explicit, global)
----------------------------
Among feasible arrangements the canonical winner is the lexicographically
smallest key

    (total_extra, number_of_points, ((cue_id, extra_seconds), ...))

where the point pairs are sorted by ascending cue id. For a fixed segment
amount the concrete cue placement is materialized with the minimum number of
points and the lexicographically smallest pair sequence (earliest feasible cue
gets the smallest feasible whole-second amount).

The search is exact: every legal concrete arrangement maps to one enumerated
segment vector with the same boundary times and a point cost no larger than its
own point count, and every enumerated vector is materialized back into a legal
concrete arrangement before the result is emitted.
"""
from __future__ import annotations

from itertools import permutations

from .models import MAX_EXTRA_POINTS, MAX_EXTRA_SECONDS


# --------------------------------------------------------------------------- #
# Timeline helpers (kept for the API/tests and for result construction)
# --------------------------------------------------------------------------- #
def adjusted_times(scheduled: list[int], extras: dict[int, int]) -> list[int]:
    """Adjusted second of each cue given extras keyed by cue *index*.

    Extra seconds inserted before cue k shift cue k itself and every later cue
    by the same amount (cumulative).
    """
    times: list[int] = []
    for idx, base in enumerate(scheduled):
        cumulative = sum(e for j, e in extras.items() if j <= idx)
        times.append(base + cumulative)
    return times


def simulate(
    order: list[int],
    exit_idx: list[int],
    return_idx: list[int],
    durations: list[int],
    adj: list[int],
    change_ids: list[int],
) -> tuple[list[tuple[int, int]], list[str]]:
    """Run the assistant through changes in ``order``.

    Returns the (start, end) interval per change in registration order and a
    list of human-readable failure reasons (empty on success).
    """
    assistant_free = 0
    intervals: dict[int, tuple[int, int]] = {}
    reasons: list[str] = []
    for cid in order:
        start = max(assistant_free, adj[exit_idx[cid]])
        end = start + durations[cid]
        intervals[cid] = (start, end)
        if end > adj[return_idx[cid]]:
            reasons.append(
                f"换装 #{change_ids[cid]}：还差 {end - adj[return_idx[cid]]} 秒赶不上返场提示"
                f"（须在 {adj[return_idx[cid]]} 秒前完成，实际 {end} 秒完成）"
            )
        assistant_free = end
    return [intervals[i] for i in range(len(durations))], reasons


# --------------------------------------------------------------------------- #
# Compressed segment model
# --------------------------------------------------------------------------- #
def _top_cap_sum(caps: list[int], k: int) -> int | None:
    """Sum of the k largest positive caps; None if fewer than k cues."""
    if k == 0:
        return 0
    positive = sorted((c for c in caps if c > 0), reverse=True)
    if len(positive) < k:
        return None
    return sum(positive[:k])


class SegmentProfile:
    """Precomputed capacity/cost profile of one equivalence segment.

    All cues inside a segment have identical effect on referenced exit/return
    seconds, so enumeration only needs the multiset of per-cue caps: the prefix
    sums of the descending positive caps give, for every segment amount, the
    *minimum* number of concrete points required (the global show budget is 3).
    """

    __slots__ = ("rank", "idxs", "caps", "pref", "cost_of", "max_amount")

    def __init__(self, rank: int, idxs: list[int], global_caps: list[int],
                 max_points: int = MAX_EXTRA_POINTS) -> None:
        self.rank = rank
        self.idxs = idxs
        self.caps = [global_caps[i] for i in idxs]
        positive = sorted((c for c in self.caps if c > 0), reverse=True)
        pref = [0]
        for cap in positive[:max_points]:
            pref.append(pref[-1] + cap)
        self.pref = pref  # pref[k] = sum of the k largest caps (k <= max_points)
        self.max_amount = pref[-1]
        # cost_of[a] = minimal point count needed for amount a (1..max_amount)
        cost_of = [0] * (self.max_amount + 1)
        for amount in range(1, self.max_amount + 1):
            for k in range(1, len(pref)):
                if amount <= pref[k]:
                    cost_of[amount] = k
                    break
        self.cost_of = cost_of

    def point_cost(self, amount: int) -> int | None:
        """Minimum concrete points for ``amount`` in this segment (<=3)."""
        if amount == 0:
            return 0
        if amount > self.max_amount:
            return None
        cost = self.cost_of[amount]
        return cost if cost > 0 else None


def _materialize_segment(
    idxs: list[int],
    global_caps: list[int],
    amount: int,
    k: int,
) -> list[tuple[int, int]] | None:
    """Lexicographically smallest concrete placement for one segment.

    Chooses exactly ``k`` distinct cues from ascending global cue indices
    ``idxs``; ``global_caps[i]`` is the cap of cue index ``i``. Returns the
    list ``(cue_index, seconds)`` sorted by cue index -- the lexicographically
    smallest ``(cue_id, seconds)`` pair sequence for this segment at fixed k.
    """
    chosen: list[tuple[int, int]] = []
    remaining_amount = amount
    remaining_points = k
    start_pos = 0

    while remaining_points > 0:
        k_after = remaining_points - 1
        placed = False
        for p in range(start_pos, len(idxs)):
            cue_idx = idxs[p]
            cap = global_caps[cue_idx]
            if cap <= 0:
                continue
            later_caps = [global_caps[j] for j in idxs[p + 1 :]]
            max_later = _top_cap_sum(later_caps, k_after)
            if k_after > 0 and max_later is None:
                continue  # not enough remaining cap-positive cues
            max_later = max_later or 0
            # Smallest a in [1, cap] such that remaining_amount - a is
            # realizable with exactly k_after points on later cues:
            #   k_after <= rem - a <= max_later
            a_min = max(1, remaining_amount - max_later)
            a_max = min(cap, remaining_amount - k_after)
            if k_after == 0:
                a_min = a_max = remaining_amount
            if a_min <= a_max:
                chosen.append((cue_idx, a_min))
                remaining_amount -= a_min
                remaining_points -= 1
                start_pos = p + 1
                placed = True
                break
        if not placed:
            return None
    if remaining_amount != 0:
        return None
    return chosen


# --------------------------------------------------------------------------- #
# Feasibility on boundary times
# --------------------------------------------------------------------------- #
def _find_order(
    exits: list[int],
    returns: list[int],
    durations: list[int],
    stats: dict | None = None,
) -> list[int] | None:
    """First lexicographic assistant order that satisfies every deadline."""
    m = len(durations)
    for order in permutations(range(m)):
        if stats is not None:
            stats["permutation_trials"] += 1
        free = 0
        for cid in order:
            start = max(free, exits[cid])
            end = start + durations[cid]
            if end > returns[cid]:
                break
            free = end
        else:
            return list(order)
    return None


def _iter_segment_vectors(
    profiles: list[SegmentProfile],
    total: int,
    point_budget: int = MAX_EXTRA_POINTS,
    constraints: tuple[tuple[int, int, int], ...] = (),
):
    """Yield all segment-amount vectors ``z`` with ``sum(z) == total``.

    Only vectors whose minimal per-segment point costs fit the global
    ``point_budget`` are yielded. ``constraints`` are necessary window
    lower bounds ``(lo, hi, need)`` meaning ``sum(z[lo:hi]) >= need`` for a
    change whose exit/return boundaries bracket exactly those segments; they
    prune partial branches early without changing the result set.

    The search tree size depends on the number of boundary segments and the
    60-second total ceiling, never on the number of cues inside a segment.
    """
    k_seg = len(profiles)
    z = [0] * k_seg

    # Loose per-segment amount capacity of each suffix (prunes branches that
    # cannot absorb the remaining total even ignoring the point coupling).
    suffix_max = [0] * (k_seg + 1)
    for pos in range(k_seg - 1, -1, -1):
        suffix_max[pos] = suffix_max[pos + 1] + profiles[pos].max_amount

    def constraints_feasible(pos: int) -> bool:
        """Can the prefix ``z[0:pos]`` still satisfy every window bound?"""
        for lo, hi, need in constraints:
            if need <= 0:
                continue
            # Already fixed contributions inside [lo, hi) from indices < pos.
            end = pos if pos < hi else hi
            fixed = 0
            for i in range(lo, end):
                fixed += z[i]
            if fixed >= need:
                continue
            # Loose upper bound from not-yet-chosen indices in the range.
            first = pos if pos > lo else lo
            loose_max = 0
            for i in range(first, hi):
                loose_max += profiles[i].max_amount
            if fixed + loose_max < need:
                return False
        return True

    def dfs(pos: int, remaining: int, budget: int):
        if not constraints_feasible(pos):
            return
        if pos == k_seg:
            if remaining == 0:
                yield tuple(z)
            return
        prof = profiles[pos]
        upper = prof.max_amount if prof.max_amount < remaining else remaining
        cost_table = prof.cost_of
        for amount in range(upper + 1):
            if remaining - amount > suffix_max[pos + 1]:
                continue
            cost = 0 if amount == 0 else cost_table[amount]
            if cost == 0 and amount != 0:
                continue
            if cost > budget:
                continue
            z[pos] = amount
            yield from dfs(pos + 1, remaining - amount, budget - cost)
        z[pos] = 0

    yield from dfs(0, total, point_budget)


# --------------------------------------------------------------------------- #
# Main entry point
# --------------------------------------------------------------------------- #
def solve(cues: list[dict], changes: list[dict]) -> dict:
    """Find the minimum-total-extra feasible arrangement (exact, compressed)."""
    n_cues = len(cues)
    scheduled = [c["scheduled_second"] for c in cues]
    caps = [c["extra_cap"] for c in cues]
    exit_idx = [ch["exit_cue"] - 1 for ch in changes]
    return_idx = [ch["return_cue"] - 1 for ch in changes]
    durations = [ch["duration_seconds"] for ch in changes]
    change_ids = [ch["id"] for ch in changes]
    n_changes = len(changes)

    def build_result(
        status: str,
        extras_idx: dict[int, int],
        order: list[int] | None,
        all_reasons: list[str],
        search_stats: dict | None = None,
    ) -> dict:
        adj = adjusted_times(scheduled, extras_idx)
        extras_out = [
            {"cue_id": i + 1, "extra_seconds": e}
            for i, e in sorted(extras_idx.items())
            if e > 0
        ]
        timeline = [
            {
                "cue_id": i + 1,
                "scheduled_second": scheduled[i],
                "extra_seconds": extras_idx.get(i, 0),
                "adjusted_second": adj[i],
            }
            for i in range(n_cues)
        ]
        assignments: list[dict] = []
        if order is not None:
            intervals, _ = simulate(
                order, exit_idx, return_idx, durations, adj, change_ids
            )
            for cid, (start, end) in enumerate(intervals):
                ch = changes[cid]
                assignments.append(
                    {
                        "change_id": ch["id"],
                        "actor": ch["actor"],
                        "exit_cue": ch["exit_cue"],
                        "return_cue": ch["return_cue"],
                        "start_second": start,
                        "end_second": end,
                    }
                )
        result = {
            "status": status,
            "total_extra": sum(extras_idx.values()),
            "extras": extras_out,
            "timeline": timeline,
            "assignments": assignments,
            "permutation": [changes[i]["id"] for i in order] if order else [],
            "reasons": all_reasons,
        }
        if search_stats is not None:
            result["search_stats"] = search_stats
        return result

    if n_changes == 0:
        stats = {
            "compressed": True,
            "cue_count": n_cues,
            "change_count": 0,
            "boundary_cue_count": 0,
            "equivalence_segments": 0,
            "effect_vectors_enumerated": 1,
            "window_rejected": 0,
            "order_feasibility_checks": 0,
            "permutation_trials": 0,
            "max_total_extra_bound": sum(
                sorted((c for c in caps if c > 0), reverse=True)[:MAX_EXTRA_POINTS]
            ),
        }
        return build_result("feasible", {}, [], [], stats)

    # ------------------------------------------------------------------ #
    # Boundary set and equivalence segments
    # ------------------------------------------------------------------ #
    boundaries = sorted(set(exit_idx) | set(return_idx))
    rank = {idx: t for t, idx in enumerate(boundaries)}
    q = len(boundaries) - 1

    # Segment t (1..q) covers cue indices (boundaries[t-1], boundaries[t]];
    # cues <= boundaries[0] form the globally-uniform outer group and cues
    # > boundaries[q] the no-effect tail group; neither can occur in an
    # optimal solution (they only add total extra).
    profiles: list[SegmentProfile] = []
    for t in range(1, q + 1):
        lo = boundaries[t - 1] + 1
        hi = boundaries[t]
        idxs = list(range(lo, hi + 1))
        profiles.append(SegmentProfile(t, idxs, caps, MAX_EXTRA_POINTS))

    global_capacity = sum(
        sorted((c for c in caps if c > 0), reverse=True)[:MAX_EXTRA_POINTS]
    )

    stats = {
        "compressed": True,
        "cue_count": n_cues,
        "change_count": n_changes,
        "boundary_cue_count": len(boundaries),
        "equivalence_segments": len(profiles),
        "outer_uniform_cues": boundaries[0] + 1,
        "tail_no_effect_cues": n_cues - 1 - boundaries[-1],
        "effect_vectors_enumerated": 0,
        "window_rejected": 0,
        "order_feasibility_checks": 0,
        "permutation_trials": 0,
        "max_total_extra_bound": global_capacity,
    }

    base_windows = [
        scheduled[return_idx[j]] - scheduled[exit_idx[j]] for j in range(n_changes)
    ]
    # Necessary window bounds as contiguous ranges of segment amounts:
    # change j (boundary ranks a=exit, b=return) needs sum(z[a:b]) >= need.
    window_constraints: tuple[tuple[int, int, int], ...] = tuple(
        (
            rank[exit_idx[j]],
            rank[return_idx[j]],
            durations[j] - base_windows[j],
        )
        for j in range(n_changes)
        if durations[j] > base_windows[j]
    )

    def boundary_times(z: tuple[int, ...]):
        """Adjusted seconds of every boundary cue for segment vector z."""
        cumulative = [0] * len(boundaries)
        running = 0
        for t in range(1, len(boundaries)):
            running += z[t - 1]
            cumulative[t] = running
        exits = [
            scheduled[exit_idx[j]] + cumulative[rank[exit_idx[j]]]
            for j in range(n_changes)
        ]
        returns = [
            scheduled[return_idx[j]] + cumulative[rank[return_idx[j]]]
            for j in range(n_changes)
        ]
        return exits, returns

    # Diagnostics collected for an informative infeasible explanation.
    max_window_seen = list(base_windows)
    collision_reasons: list[str] = []
    collision_seen: set[str] = set()
    representative_extras: dict[int, int] | None = None

    best_key: tuple | None = None
    best_payload: dict | None = None

    # Total extra ascends: the first T for which any effect vector is feasible
    # is the global minimum total. All vectors at that T are still scanned so
    # the explicit tie-break can pick the canonical scheme.
    for total in range(0, global_capacity + 1):
        feasible_at_total = False
        for z in _iter_segment_vectors(
            profiles, total, MAX_EXTRA_POINTS, window_constraints
        ):
            stats["effect_vectors_enumerated"] += 1
            exits, returns = boundary_times(z)

            window_ok = True
            for j in range(n_changes):
                window = returns[j] - exits[j]
                if window > max_window_seen[j]:
                    max_window_seen[j] = window
                if window < durations[j]:
                    window_ok = False
            if not window_ok:
                stats["window_rejected"] += 1
                continue

            stats["order_feasibility_checks"] += 1
            order = _find_order(exits, returns, durations, stats)
            if order is None:
                # Keep one concrete representative for collision diagnostics.
                if representative_extras is None:
                    mat = _materialize_vector(profiles, z, caps)
                    if mat is not None:
                        representative_extras = mat
                        adj_rep = adjusted_times(scheduled, mat)
                        _, rep_reasons = simulate(
                            list(range(n_changes)),
                            exit_idx,
                            return_idx,
                            durations,
                            adj_rep,
                            change_ids,
                        )
                        for r in rep_reasons:
                            if r not in collision_seen:
                                collision_seen.add(r)
                                collision_reasons.append(r)
                continue

            # Feasible effect: materialize its canonical (min-point,
            # lex-smallest) concrete placement and build the global key.
            materialized = _materialize_vector(profiles, z, caps)
            if materialized is None:
                # Should be impossible: the point-cost filter guarantees a
                # realization; keep the solver robust.
                continue
            points = [
                (i + 1, e) for i, e in sorted(materialized.items()) if e > 0
            ]
            point_count = len(points)
            key = (total, point_count, tuple(points))
            feasible_at_total = True
            if best_key is None or key < best_key:
                best_key = key
                best_payload = {
                    "extras_idx": materialized,
                    "order": order,
                    "z": z,
                }

        if feasible_at_total and best_key is not None and best_key[0] == total:
            break

    if best_payload is not None:
        return build_result(
            "feasible",
            best_payload["extras_idx"],
            best_payload["order"],
            [],
            stats,
        )

    # ------------------------------------------------------------------ #
    # Infeasible: build a concrete, human-readable explanation
    # ------------------------------------------------------------------ #
    reasons: list[str] = []

    # 1) Hard window impossibility: even putting the maximum legal extra of
    #    the whole show into the cues inside this change's own window cannot
    #    reach the required duration.
    for j in range(n_changes):
        x = exit_idx[j]
        r = return_idx[j]
        window_caps = caps[x + 1 : r + 1]
        max_widen = _top_cap_sum(window_caps, MAX_EXTRA_POINTS) or 0
        max_window = base_windows[j] + max_widen
        if max_window < durations[j]:
            reasons.append(
                f"换装 #{change_ids[j]}（{changes[j]['actor']}）：提示 "
                f"{changes[j]['exit_cue']}→{changes[j]['return_cue']} "
                f"预定窗口仅 {base_windows[j]} 秒；该区间内即使启用全场最多 "
                f"{MAX_EXTRA_POINTS} 处补时、每处按原提示上限加整秒（合计最多再补 "
                f"{max_widen} 秒），窗口最长也只有 {max_window} 秒，仍少于换装所需 "
                f"{durations[j]} 秒（还差 {durations[j] - max_window} 秒）。"
            )

    # 2) Shared-assistant collisions on a representative maximally-relaxed
    #    effect vector (windows individually large enough but intervals
    #    cannot be serialized).
    for r in collision_reasons:
        if r not in reasons:
            reasons.append(r)

    # 3) Point-budget / window conflict: on the infeasible path the total loop
    #    has exhausted every total. The enumerator only yields <=3-point
    #    segment vectors that already satisfy the necessary window bounds, so
    #    zero yielded vectors with active window constraints means no legal
    #    placement can even make every window long enough (disjoint windows
    #    each needing their own point, or a segment needing a split across
    #    several cues). This is a sound, zero-extra-cost diagnosis.
    if (
        not reasons
        and window_constraints
        and stats["effect_vectors_enumerated"] == 0
    ):
        reasons.append(
            f"各换装的窗口时长下限在『全场最多 {MAX_EXTRA_POINTS} 处补时、每处为不超过"
            f"该提示原上限（最大 {MAX_EXTRA_SECONDS} 秒）的整秒』下没有任何段级组合能同时"
            f"满足：压缩穷举未找到一个不超过 {MAX_EXTRA_POINTS} 个补时点且使全部换装窗口"
            f"达标的效果（典型原因：多个互不重叠的换装窗口各自需要补时，或同一等效段所需"
            f"秒数超过单提示上限、必须拆分到多个提示而总点数超限），因此无论助理顺序如何"
            f"都无解。"
        )

    # 4) Final summary / method note. The compressed search is exhaustive over
    #    segment effects; the counter counts vectors actually handed to the
    #    ordering check (window-bound pruning happens inside the enumerator).
    k_segments = stats["equivalence_segments"]
    if not reasons:
        reasons.append(
            f"在全场最多 {MAX_EXTRA_POINTS} 个补时点、每处加不超过原提示上限"
            f"（最大 {MAX_EXTRA_SECONDS} 秒）的整秒补时下，已按相邻离台/返场提示"
            f"之间的等效位置合并，在 {k_segments} 个等效段上做段级穷举"
            f"（{stats['order_feasibility_checks']} 个通过窗口下限的效果逐一试排助理"
            f"顺序），与提示表疏密无关；仍没有任何安排能让助理在各自窗口内连续完成"
            f"全部 {n_changes} 次换装且工作区间互不重叠。"
        )
    else:
        reasons.append(
            f">>> 排查方式：上述结论由压缩排程给出——搜索只在 {k_segments} 个相邻"
            f"离台/返场边界等效段的段级秒数组合上进行，段内提示即使再多，只要可达到的"
            f"离台/返场秒数组合不变就不重复试排；全部合法段级效果均已覆盖。"
        )

    return build_result("infeasible", {}, None, reasons, stats)


def _materialize_vector(
    profiles: list[SegmentProfile],
    z: tuple[int, ...],
    global_caps: list[int],
) -> dict[int, int] | None:
    """Materialize a segment vector into a concrete cue-index -> seconds map.

    Uses the minimum point count per segment and the lexicographically smallest
    placement; returns None if any segment cannot be realized (defensive).
    """
    extras_idx: dict[int, int] = {}
    for prof, amount in zip(profiles, z):
        if amount == 0:
            continue
        k = prof.point_cost(amount)
        if k is None:
            return None
        placement = _materialize_segment(prof.idxs, global_caps, amount, k)
        if placement is None:
            return None
        for cue_idx, seconds in placement:
            extras_idx[cue_idx] = seconds
    return extras_idx
