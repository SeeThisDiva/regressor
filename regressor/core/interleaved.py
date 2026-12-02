"""
core/interleaved.py
Interleaved A/B benchmarking of two builds with a paired Wilcoxon signed-rank test.

Sequential benchmarking (all A, then all B) lets slow host drift masquerade as a
code change. Here both builds alternate inside the same time window, and each pair
is compared against itself:

    pair k:  run A_k and B_k back to back (order randomized per pair)
    d_k   =  100 * (median(B_k) - median(A_k)) / median(A_k)

Randomizing which build runs first prevents systematic second-run warmup/thermal
bias. A benchmark is flagged iff the Wilcoxon signed-rank test rejects zero shift
at ``alpha`` AND the Walsh Hodges-Lehmann shift estimate exceeds ``min_effect_pct``.
"""

import math
import time
from typing import Any, Dict, List, Optional, Sequence

import numpy as np
from scipy import stats

from regressor.adapters.base import BaseAdapter


def min_wilcoxon_p(n: int) -> float:
    """Smallest two-sided p-value the exact Wilcoxon test can produce with ``n`` pairs."""
    if n < 1:
        raise ValueError("n must be >= 1")
    return math.ldexp(2.0, -n)


def walsh_hodges_lehmann(d: Sequence[float] | np.ndarray) -> float:
    """One-sample Hodges-Lehmann estimator: median of Walsh averages ``(d_i + d_j) / 2``, ``i <= j``."""
    arr = np.asarray(d, dtype=np.float64)
    if arr.ndim != 1 or len(arr) == 0:
        raise ValueError("walsh_hodges_lehmann requires a non-empty 1-D sequence")
    i, j = np.triu_indices(len(arr))
    return float(np.median((arr[i] + arr[j]) / 2.0))


def bootstrap_ci(
    d: Sequence[float] | np.ndarray,
    n_boot: int = 2000,
    level: float = 0.95,
    seed: int = 0,
) -> List[float]:
    """Compute a percentile bootstrap confidence interval for ``walsh_hodges_lehmann(d)``."""
    arr = np.asarray(d, dtype=np.float64)
    if arr.ndim != 1 or len(arr) == 0:
        raise ValueError("bootstrap_ci requires a non-empty 1-D sequence")
    rng = np.random.default_rng(seed)
    est = [walsh_hodges_lehmann(rng.choice(arr, size=len(arr), replace=True)) for _ in range(n_boot)]
    lo, hi = np.percentile(est, [(1 - level) / 2 * 100, (1 + level) / 2 * 100])
    return [round(float(lo), 3), round(float(hi), 3)]


def analyze_paired(
    a_medians: Sequence[float],
    b_medians: Sequence[float],
    alpha: float = 0.01,
    min_effect_pct: float = 1.0,
    require_ci_bound: bool = False,
) -> Dict[str, Any]:
    """Compute paired Wilcoxon test, Hodges-Lehmann shift, and bootstrap CI from pair medians."""
    a = np.asarray(a_medians, dtype=np.float64)
    b = np.asarray(b_medians, dtype=np.float64)
    if a.ndim != 1 or a.shape != b.shape or len(a) < 2:
        raise ValueError("need two equal-length 1-D lists with at least 2 pairs")
    if not (np.all(np.isfinite(a)) and np.all(np.isfinite(b)) and np.all(a > 0) and np.all(b > 0)):
        raise ValueError("paired medians must be finite and strictly positive (> 0)")
    d = 100.0 * (b - a) / a

    nonzero = d[d != 0]
    n_nonzero = len(nonzero)
    min_p = min_wilcoxon_p(n_nonzero) if n_nonzero else 1.0
    unanimous = bool(n_nonzero > 0 and (np.all(nonzero > 0) or np.all(nonzero < 0)))
    if n_nonzero == 0:
        stat, p = 0.0, 1.0
    elif unanimous:
        # Exact symmetric sign-flip floor holds whenever every non-zero pair moves in the same
        # direction, even when ties or N > 50 would trigger SciPy's asymptotic normal approx.
        stat, p = 0.0, min_p
    else:
        stat, p = stats.wilcoxon(d, alternative="two-sided", zero_method="wilcox")
    hl = walsh_hodges_lehmann(d)
    ci = bootstrap_ci(d)

    significant = bool(p < alpha)
    ci_clears = bool((hl > 0 and ci[0] > min_effect_pct) or (hl < 0 and ci[1] < -min_effect_pct))
    practical = ci_clears if require_ci_bound else bool(abs(hl) > min_effect_pct)

    # Exact Wilcoxon drops zero differences, so its p-value floor depends on non-zero pairs.
    p_at_floor = bool(unanimous or (n_nonzero > 0 and p <= min_p * (1.0 + 1e-6)))
    return {
        "pairs": len(d),
        "paired_diffs_pct": [round(float(x), 3) for x in d],
        "baseline_median_ns": round(float(np.median(a)), 1),
        "candidate_median_ns": round(float(np.median(b)), 1),
        "shift_pct": round(hl, 3),
        "shift_ci95_pct": ci,
        "ci_clears_min_effect": ci_clears,
        "wilcoxon_stat": float(stat),
        "p_value": float(p),
        "alpha": alpha,
        "min_effect_pct": min_effect_pct,
        "require_ci_bound": bool(require_ci_bound),
        "nonzero_pairs": n_nonzero,
        "min_achievable_p": min_p,
        "p_at_floor": p_at_floor,
        "verdict": "flag" if (significant and practical) else "ok",
    }


def _order_effect_pct(paired_diffs_pct: Sequence[float], order: Sequence[str]) -> Optional[float]:
    """Difference in median shift between AB-ordered and BA-ordered pairs."""
    d = np.asarray(paired_diffs_pct, dtype=np.float64)
    ab = d[[o == "AB" for o in order]]
    ba = d[[o == "BA" for o in order]]
    if len(ab) == 0 or len(ba) == 0:
        return None
    return round(float(np.median(ab) - np.median(ba)), 3)


def run_interleaved(
    adapter: BaseAdapter,
    bench_name: str,
    artifact_a: Optional[str],
    artifact_b: Optional[str],
    pairs: int = 20,
    iters: int = 1500,
    warmup: int = 150,
    inject_ns_b: int = 0,
    alpha: float = 0.01,
    min_effect_pct: float = 1.0,
    seed: Optional[int] = None,
    require_ci_bound: bool = False,
) -> Dict[str, Any]:
    """Run ``pairs`` interleaved (A, B) process pairs and analyze the paired differences."""
    if min_wilcoxon_p(pairs) >= alpha:
        raise ValueError(
            f"{pairs} pairs can never reach p < {alpha} with an exact Wilcoxon test "
            f"(minimum p = {min_wilcoxon_p(pairs):.4f}). Use more pairs."
        )
    rng = np.random.default_rng(seed)
    a_meds: List[float] = []
    b_meds: List[float] = []
    order: List[str] = []
    t_start = time.time()

    for _ in range(pairs):
        a_first = bool(rng.random() < 0.5)
        runs: Dict[str, float] = {}
        for which in (("A", "B") if a_first else ("B", "A")):
            art = artifact_a if which == "A" else artifact_b
            inj = 0 if which == "A" else inject_ns_b
            runs[which] = float(np.median(adapter.run(bench_name, iters, warmup, inject_ns=inj, artifact=art)))
        a_meds.append(runs["A"])
        b_meds.append(runs["B"])
        order.append("AB" if a_first else "BA")

    res = analyze_paired(
        a_meds,
        b_meds,
        alpha=alpha,
        min_effect_pct=min_effect_pct,
        require_ci_bound=require_ci_bound,
    )
    res.update({
        "benchmark": bench_name,
        "artifact_a": artifact_a,
        "artifact_b": artifact_b,
        "inject_ns_b": inject_ns_b,
        "order": order,
        "order_effect_pct": _order_effect_pct(res["paired_diffs_pct"], order),
        "wall_seconds": round(time.time() - t_start, 1),
        "a_medians": [round(x, 1) for x in a_meds],
        "b_medians": [round(x, 1) for x in b_meds],
    })
    return res
