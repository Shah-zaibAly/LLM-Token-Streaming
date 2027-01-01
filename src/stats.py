"""Pure-Python publication statistics (no scipy/numpy required).

Implements:
- Percentile bootstrap 95% confidence intervals (suitable for zero-inflated stall data)
- Paired Wilcoxon signed-rank test (exact for n_nonzero <= 14, tie- & continuity-corrected normal approx above)
- Holm-Bonferroni step-down multiple-comparison correction
- Exact one-sided 95% upper bound for zero-stall observations (Clopper-Pearson / Rule of 3)
"""
from __future__ import annotations

import math
import random
from typing import Dict, List, Sequence, Tuple


def bootstrap_ci95(
    values: Sequence[float],
    n_boot: int = 10_000,
    seed: int = 42,
    alpha: float = 0.05,
) -> Tuple[float, float, float]:
    """Return (mean, ci_low, ci_high) via deterministic percentile bootstrap."""
    vals = [float(v) for v in values if math.isfinite(float(v))]
    n = len(vals)
    if n == 0:
        return math.nan, math.nan, math.nan
    mu = sum(vals) / n
    if n == 1:
        return mu, mu, mu
    if all(v == vals[0] for v in vals):
        return mu, mu, mu

    rng = random.Random(seed)
    means = [0.0] * n_boot
    inv_n = 1.0 / n
    for b in range(n_boot):
        s = 0.0
        for _ in range(n):
            s += vals[rng.randrange(n)]
        means[b] = s * inv_n
    means.sort()
    lo_idx = max(0, int(math.floor((alpha / 2.0) * n_boot)))
    hi_idx = min(n_boot - 1, int(math.ceil((1.0 - alpha / 2.0) * n_boot)) - 1)
    return mu, means[lo_idx], means[hi_idx]


def zero_event_upper_bound_95(n: int, k: int = 0) -> float:
    """Exact one-sided 95% upper confidence bound for binomial rate (Clopper-Pearson).

    When k == 0 (zero stalled runs out of n): 1 - 0.05**(1/n).
        n=10 -> 0.2589 (~26%)
        n=30 -> 0.0950 (~10%)
    """
    if n <= 0:
        return 1.0
    if k <= 0:
        return 1.0 - (0.05 ** (1.0 / n))
    if k >= n:
        return 1.0
    # Binary search on exact binomial tail P(X <= k | p) = 0.05
    lo, hi = k / n, 1.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        cdf = 0.0
        for i in range(k + 1):
            cdf += math.comb(n, i) * (mid ** i) * ((1.0 - mid) ** (n - i))
        if cdf > 0.05:
            lo = mid
        else:
            hi = mid
    return hi


def wilcoxon_signed_rank(
    x: Sequence[float],
    y: Sequence[float],
    tol: float = 1e-12,
) -> Dict[str, float]:
    """Two-sided paired Wilcoxon signed-rank test on differences d_i = x_i - y_i.

    Returns dict with keys:
        n_pairs, n_nonzero, w_pos, w_neg, stat, p_value, median_diff, mean_diff
    """
    if len(x) != len(y):
        raise ValueError("x and y must have equal length")
    diffs_all = [float(a) - float(b) for a, b in zip(x, y)]
    nonzero = [d for d in diffs_all if abs(d) > tol]
    m = len(nonzero)
    mean_diff = sum(diffs_all) / len(diffs_all) if diffs_all else 0.0
    sd = sorted(diffs_all)
    med_diff = sd[len(sd) // 2] if sd else 0.0

    if m == 0:
        return {
            "n_pairs": float(len(diffs_all)),
            "n_nonzero": 0.0,
            "w_pos": 0.0,
            "w_neg": 0.0,
            "stat": 0.0,
            "p_value": 1.0,
            "median_diff": med_diff,
            "mean_diff": mean_diff,
        }

    # Rank |d| with midranks for ties
    indexed = sorted(((abs(d), 1 if d > 0 else -1) for d in nonzero), key=lambda t: t[0])
    ranks: List[Tuple[float, int]] = []
    tie_sizes: List[int] = []
    i = 0
    while i < m:
        j = i + 1
        while j < m and abs(indexed[j][0] - indexed[i][0]) <= tol:
            j += 1
        t_sz = j - i
        if t_sz > 1:
            tie_sizes.append(t_sz)
        avg_rank = 0.5 * ((i + 1) + j)
        for k in range(i, j):
            ranks.append((avg_rank, indexed[k][1]))
        i = j

    w_pos = sum(r for r, sgn in ranks if sgn > 0)
    w_neg = sum(r for r, sgn in ranks if sgn < 0)
    w_stat = min(w_pos, w_neg)

    # Exact permutation p-value when m <= 14 and no ties (or tiny m <= 12 even with ties)
    if m <= 12 or (m <= 14 and not tie_sizes):
        rvals = [r for r, _ in ranks]
        total = 1 << m
        # Count sign assignments yielding W+ <= w_stat or W+ >= total_rank - w_stat
        extreme = 0
        # Dynamic programming over scaled integer half-ranks (exact & instant for m <= 14)
        scaled = [int(round(2.0 * r)) for r in rvals]
        thresh = int(round(2.0 * w_stat))
        dp: Dict[int, int] = {0: 1}
        for rv in scaled:
            ndp: Dict[int, int] = {}
            for s, cnt in dp.items():
                ndp[s] = ndp.get(s, 0) + cnt
                ndp[s + rv] = ndp.get(s + rv, 0) + cnt
            dp = ndp
        tot_r = sum(scaled)
        for s, cnt in dp.items():
            if s <= thresh or s >= tot_r - thresh:
                extreme += cnt
        p_val = min(1.0, extreme / total)
    else:
        mu_w = m * (m + 1) / 4.0
        tie_corr = sum(t * t * t - t for t in tie_sizes) / 48.0
        var_w = m * (m + 1) * (2 * m + 1) / 24.0 - tie_corr
        if var_w <= 0.0:
            p_val = 1.0
        else:
            z = (abs(w_stat - mu_w) - 0.5) / math.sqrt(var_w)
            z = max(0.0, z)
            p_val = math.erfc(z / math.sqrt(2.0))

    return {
        "n_pairs": float(len(diffs_all)),
        "n_nonzero": float(m),
        "w_pos": w_pos,
        "w_neg": w_neg,
        "stat": w_stat,
        "p_value": min(1.0, max(0.0, p_val)),
        "median_diff": med_diff,
        "mean_diff": mean_diff,
    }


def mann_whitney_u(
    x: Sequence[float],
    y: Sequence[float],
    tol: float = 1e-12,
) -> Dict[str, float]:
    """Two-sided unpaired Mann-Whitney U test (tie- and continuity-corrected normal approx).

    Appropriate for independent real-Linux kernel runs where each trial draws independent
    kernel tc netem PRNG drops. Returns u_x, u_y, stat, p_value, mean_diff, median_diff.
    """
    xs = [float(v) for v in x if math.isfinite(float(v))]
    ys = [float(v) for v in y if math.isfinite(float(v))]
    nx, ny = len(xs), len(ys)
    if nx == 0 or ny == 0:
        return {"n_x": float(nx), "n_y": float(ny), "u_x": 0.0, "u_y": 0.0, "stat": 0.0, "p_value": 1.0, "mean_diff": 0.0, "median_diff": 0.0}
    mean_diff = (sum(xs) / nx) - (sum(ys) / ny)
    sxs, sys_ = sorted(xs), sorted(ys)
    med_diff = sxs[nx // 2] - sys_[ny // 2]

    combined = sorted([(v, 0) for v in xs] + [(v, 1) for v in ys], key=lambda t: t[0])
    n_tot = nx + ny
    r_x = 0.0
    tie_sizes: List[int] = []
    i = 0
    while i < n_tot:
        j = i + 1
        while j < n_tot and abs(combined[j][0] - combined[i][0]) <= tol:
            j += 1
        t_sz = j - i
        if t_sz > 1:
            tie_sizes.append(t_sz)
        avg_r = 0.5 * ((i + 1) + j)
        for k in range(i, j):
            if combined[k][1] == 0:
                r_x += avg_r
        i = j

    u_x = r_x - nx * (nx + 1) / 2.0
    u_y = nx * ny - u_x
    u_stat = min(u_x, u_y)
    mu_u = nx * ny / 2.0
    tie_term = sum(t * t * t - t for t in tie_sizes) / (n_tot * (n_tot - 1)) if n_tot > 1 else 0.0
    var_u = (nx * ny / 12.0) * ((n_tot + 1) - tie_term)
    if var_u <= 1e-15:
        p_val = 1.0
    else:
        z = max(0.0, (abs(u_stat - mu_u) - 0.5) / math.sqrt(var_u))
        p_val = math.erfc(z / math.sqrt(2.0))
    return {
        "n_x": float(nx),
        "n_y": float(ny),
        "u_x": u_x,
        "u_y": u_y,
        "stat": u_stat,
        "p_value": min(1.0, max(0.0, p_val)),
        "mean_diff": mean_diff,
        "median_diff": med_diff,
    }


def holm_bonferroni(p_values: Sequence[float]) -> List[float]:
    """Holm-Bonferroni step-down adjusted p-values (preserving input order)."""
    k = len(p_values)
    if k == 0:
        return []
    order = sorted(range(k), key=lambda idx: p_values[idx])
    adj = [0.0] * k
    running_max = 0.0
    for rank, orig_idx in enumerate(order):
        val = min(1.0, float(p_values[orig_idx]) * (k - rank))
        running_max = max(running_max, val)
        adj[orig_idx] = running_max
    return adj
