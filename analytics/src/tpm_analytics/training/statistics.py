"""Statistical estimators for the backtest and block-scoring paths.

Provides the cluster-aware design-effect Wilson threshold bound, Student-t and cluster-bootstrap
intervals, paired decision-value lift intervals, per-chain decision aggregation and within-date
permutation utilities. Kept separate from ``model.py`` and ``backtest.py`` so every estimator is
small, self-contained and directly unit-testable.
"""

from collections.abc import Sequence
from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.stats import t as student_t

Array = NDArray[Any]

DEFAULT_THRESHOLD_ALPHA = 0.05
DEFAULT_MIN_ALERT_CLUSTERS = 2


def _cluster_keys(values: Array) -> Array:
    """Normalise cluster/chain labels for NumPy sorting/grouping without ASCII-decoding UTF-8 bytes."""
    arr = np.asarray(values)
    if arr.dtype.kind in {"S", "U", "M", "i", "u"}:
        return arr
    return np.asarray(arr, dtype=str)


def _decode_key(value: Any) -> str:
    if isinstance(value, (bytes, np.bytes_)):
        return bytes(value).decode("utf-8")
    return str(value)


def anova_binary_icc(y: Array, clusters: Array) -> float:
    """Estimate the one-way ANOVA intraclass correlation for binary outcomes, clipped to ``[0, 1]``."""
    labels = np.asarray(y, dtype=np.float64)
    n = len(labels)
    if n < 2:
        return 0.0
    _, inverse = np.unique(_cluster_keys(clusters), return_inverse=True)
    g = int(inverse.max()) + 1
    if g < 2 or n <= g:
        return 0.0
    counts = np.bincount(inverse, minlength=g).astype(np.float64)
    positives = np.bincount(inverse, weights=labels, minlength=g)
    tp = float(positives.sum())
    if tp <= 0.0 or tp >= float(n):
        return 0.0
    sum_s2_over_m = float(np.sum((positives * positives) / counts))
    ss_between = max(0.0, sum_s2_over_m - (tp * tp) / float(n))
    ss_within = max(0.0, tp - sum_s2_over_m)
    msb = ss_between / float(g - 1)
    msw = ss_within / float(n - g)
    m_star = float(np.sum(counts * counts)) / float(n)
    m_eff = (float(n) - m_star) / float(g - 1)
    denom = msb + (m_eff - 1.0) * msw
    if denom <= 1e-12:
        return 0.0
    return float(np.clip((msb - msw) / denom, 0.0, 1.0))


def wilson_lower_effective(proportion: float, n_eff: float, z: float) -> float:
    """One-sided Wilson lower bound at an effective sample size ``n_eff`` and critical value ``z``."""
    if n_eff <= 0.0 or not np.isfinite(n_eff) or not np.isfinite(z):
        return 0.0
    p = float(np.clip(proportion, 0.0, 1.0))
    z2 = z * z
    denominator = 1.0 + z2 / n_eff
    centre = p + z2 / (2.0 * n_eff)
    margin = z * float(np.sqrt(max(0.0, p * (1.0 - p) / n_eff + z2 / (4.0 * n_eff * n_eff))))
    return float(max(0.0, (centre - margin) / denominator))


def cluster_cell_thresholds_for_floors(
    y: Array,
    probabilities: Array,
    clusters: Array,
    floor: float,
    min_alerts_list: Sequence[int],
    *,
    min_alert_clusters: int = DEFAULT_MIN_ALERT_CLUSTERS,
    alpha: float = DEFAULT_THRESHOLD_ALPHA,
) -> dict[int, dict[str, Any]]:
    """Evaluate the design-effect Wilson ``t(G - 1)`` bound across multiple ``min_alerts`` floors in one pass."""
    if min_alert_clusters < 2:
        raise ValueError("min_alert_clusters must be at least 2 so Student-t df = G - 1 >= 1")
    if not 0.0 < alpha < 0.5:
        raise ValueError("alpha must be in (0, 0.5)")
    floors = tuple(sorted({int(value) for value in min_alerts_list}))
    if not floors or any(value < 1 for value in floors):
        raise ValueError("min_alerts_list must contain positive integers")

    labels = np.asarray(y, dtype=np.int8)
    scores = np.asarray(probabilities, dtype=np.float64)
    cluster_keys = _cluster_keys(clusters)
    finite = np.isfinite(scores)
    if not np.all(finite):
        labels = labels[finite]
        scores = scores[finite]
        cluster_keys = cluster_keys[finite]

    unique_clusters, cluster_codes = np.unique(cluster_keys, return_inverse=True)
    positives = int(np.sum(labels))
    cell_icc = anova_binary_icc(labels, cluster_codes) if len(labels) > 0 else 0.0
    date_values = [_decode_key(value) for value in unique_clusters.tolist()]

    def _empty(min_alerts: int) -> dict[str, Any]:
        return {
            "threshold": None,
            "alerts": 0,
            "precision": None,
            "recall": None,
            "wilson_lower": None,
            "qualified": False,
            "rows": len(labels),
            "positives": positives,
            "floor": float(floor),
            "min_alerts": int(min_alerts),
            "min_alert_clusters": int(min_alert_clusters),
            "alpha": float(alpha),
            "calibration_dates": len(unique_clusters),
            "calibration_date_values": date_values,
            "alert_clusters": 0,
            "cell_icc": float(cell_icc),
            "alert_icc": None,
            "icc": None,
            "deff": None,
            "n_eff": None,
            "t_crit": None,
        }

    results = {min_a: _empty(min_a) for min_a in floors}
    if len(labels) == 0 or positives == 0 or len(unique_clusters) < min_alert_clusters:
        return results

    order = np.argsort(-scores, kind="stable")
    sorted_scores = scores[order]
    sorted_labels = labels[order]
    sorted_clusters = cluster_codes[order]
    boundaries = np.flatnonzero(np.r_[sorted_scores[1:] != sorted_scores[:-1], True])

    num_clusters = len(unique_clusters)
    cluster_m = np.zeros(num_clusters, dtype=np.int64)
    cluster_s = np.zeros(num_clusters, dtype=np.int64)
    t_cache: dict[int, float] = {}
    min_floor = floors[0]

    active_clusters = 0
    sum_m2 = 0.0
    sum_s2_over_m = 0.0
    total_tp = 0
    cursor = 0
    best_by_floor: dict[int, tuple[float, float, int, float, float, int, float, float, float, float, float] | None] = {
        min_a: None for min_a in floors
    }

    for boundary in boundaries:
        end = int(boundary) + 1
        while cursor < end:
            c = int(sorted_clusters[cursor])
            yi = int(sorted_labels[cursor])
            old_m = int(cluster_m[c])
            old_s = int(cluster_s[c])
            if old_m == 0:
                active_clusters += 1
            else:
                sum_m2 -= float(old_m * old_m)
                sum_s2_over_m -= float(old_s * old_s) / float(old_m)
            new_m = old_m + 1
            new_s = old_s + yi
            cluster_m[c] = new_m
            cluster_s[c] = new_s
            sum_m2 += float(new_m * new_m)
            sum_s2_over_m += float(new_s * new_s) / float(new_m)
            total_tp += yi
            cursor += 1

        alerts = end
        if alerts < min_floor or active_clusters < min_alert_clusters:
            continue

        n_float = float(alerts)
        tp_float = float(total_tp)
        m_star = sum_m2 / n_float
        if alerts > active_clusters and 0 < total_tp < alerts:
            ss_between = max(0.0, sum_s2_over_m - (tp_float * tp_float) / n_float)
            ss_within = max(0.0, tp_float - sum_s2_over_m)
            msb = ss_between / float(active_clusters - 1)
            msw = ss_within / float(alerts - active_clusters)
            m_eff = (n_float - m_star) / float(active_clusters - 1)
            denom = msb + (m_eff - 1.0) * msw
            alert_icc = float(np.clip((msb - msw) / denom, 0.0, 1.0)) if denom > 1e-12 else 0.0
        else:
            alert_icc = 0.0

        icc = max(alert_icc, cell_icc)
        deff = max(1.0, 1.0 + (m_star - 1.0) * icc)
        n_eff = n_float / deff
        t_crit = t_cache.get(active_clusters)
        if t_crit is None:
            t_crit = float(student_t.ppf(1.0 - alpha, df=active_clusters - 1))
            t_cache[active_clusters] = t_crit
        precision = tp_float / n_float
        lower = wilson_lower_effective(precision, n_eff, t_crit)
        if lower < floor:
            continue
        recall = tp_float / float(positives)
        threshold = float(sorted_scores[boundary])
        candidate = (
            recall,
            threshold,
            alerts,
            precision,
            lower,
            active_clusters,
            alert_icc,
            icc,
            deff,
            n_eff,
            t_crit,
        )
        for min_a in floors:
            if alerts < min_a:
                break
            current = best_by_floor[min_a]
            if current is None or candidate[:2] > current[:2]:
                best_by_floor[min_a] = candidate

    for min_a in floors:
        best = best_by_floor[min_a]
        if best is None:
            continue
        recall, threshold, alerts, precision, lower, g_alert, alert_icc, icc, deff, n_eff, t_crit = best
        results[min_a].update(
            {
                "threshold": float(threshold),
                "alerts": int(alerts),
                "precision": float(precision),
                "recall": float(recall),
                "wilson_lower": float(lower),
                "qualified": True,
                "alert_clusters": int(g_alert),
                "alert_icc": float(alert_icc),
                "icc": float(icc),
                "deff": float(deff),
                "n_eff": float(n_eff),
                "t_crit": float(t_crit),
            }
        )
    return results


def cluster_cell_threshold(
    y: Array,
    probabilities: Array,
    clusters: Array,
    floor: float,
    min_alerts: int,
    *,
    min_alert_clusters: int = DEFAULT_MIN_ALERT_CLUSTERS,
    alpha: float = DEFAULT_THRESHOLD_ALPHA,
) -> dict[str, Any]:
    """Choose the highest-recall threshold meeting ``floor`` under a cluster-adjusted Wilson bound."""
    return cluster_cell_thresholds_for_floors(
        y,
        probabilities,
        clusters,
        floor,
        (min_alerts,),
        min_alert_clusters=min_alert_clusters,
        alpha=alpha,
    )[int(min_alerts)]


def student_t_ci(cluster_means: Array, *, alpha: float = 0.05) -> list[float] | None:
    """Two-sided Student-t confidence interval over ``G >= 2`` cluster means."""
    values = np.asarray(cluster_means, dtype=np.float64)
    values = values[np.isfinite(values)]
    g = len(values)
    if g < 2:
        return None
    mean = float(np.mean(values))
    se = float(np.std(values, ddof=1)) / float(np.sqrt(g))
    crit = float(student_t.ppf(1.0 - alpha / 2.0, df=g - 1))
    return [mean - crit * se, mean + crit * se]


def cluster_mean_bootstrap_ci(
    values: Array,
    clusters: Array,
    *,
    replicates: int,
    seed: int,
    alpha: float = 0.05,
) -> list[float]:
    """Date-clustered bootstrap interval for a weighted row mean; empty when ``G < 2``."""
    arr = np.asarray(values, dtype=np.float64)
    if len(arr) == 0:
        return []
    unique, inverse = np.unique(_cluster_keys(clusters), return_inverse=True)
    if len(unique) < 2:
        return []
    sums = np.bincount(inverse, weights=arr, minlength=len(unique))
    counts = np.bincount(inverse, minlength=len(unique))
    rng = np.random.default_rng(seed)
    sampled = rng.integers(0, len(unique), size=(replicates, len(unique)))
    draws = sums[sampled].sum(axis=1) / counts[sampled].sum(axis=1)
    return [
        float(np.percentile(draws, 100.0 * alpha / 2.0)),
        float(np.percentile(draws, 100.0 * (1.0 - alpha / 2.0))),
    ]


def paired_lift_ci(
    saving: Array,
    alert: Array,
    clusters: Array,
    *,
    replicates: int,
    seed: int,
    alpha: float = 0.05,
    policy_saving: Array | None = None,
) -> list[float]:
    """Paired date-clustered bootstrap interval for ``mean(policy) - mean(alert) * mean(saving)``.

    ``policy_saving`` defaults to ``saving * alert`` (per-row policy). For per-chain evaluation,
    pass the first-alert policy saving alongside the alert-independent chain baseline ``saving``
    so random alerts have zero lift by construction. Returns ``[]`` when ``G < 2``.
    """
    sav = np.asarray(saving, dtype=np.float64)
    al = np.asarray(alert, dtype=np.float64)
    if len(sav) == 0:
        return []
    policy = sav * al if policy_saving is None else np.asarray(policy_saving, dtype=np.float64)
    unique, inverse = np.unique(_cluster_keys(clusters), return_inverse=True)
    if len(unique) < 2:
        return []
    sum_policy = np.bincount(inverse, weights=policy, minlength=len(unique))
    sum_alert = np.bincount(inverse, weights=al, minlength=len(unique))
    sum_saving = np.bincount(inverse, weights=sav, minlength=len(unique))
    counts = np.bincount(inverse, minlength=len(unique))
    rng = np.random.default_rng(seed)
    sampled = rng.integers(0, len(unique), size=(replicates, len(unique)))
    totals = counts[sampled].sum(axis=1)
    draws = (sum_policy[sampled].sum(axis=1) / totals) - (
        (sum_alert[sampled].sum(axis=1) / totals) * (sum_saving[sampled].sum(axis=1) / totals)
    )
    return [
        float(np.percentile(draws, 100.0 * alpha / 2.0)),
        float(np.percentile(draws, 100.0 * (1.0 - alpha / 2.0))),
    ]


def per_chain_decision_metrics(
    *,
    chain_id: Array,
    snapshot_at: Array,
    price: Array,
    saving: Array,
    alert: Array,
    groups: Array,
    replicates: int,
    seed: int,
) -> dict[str, Any]:
    """Aggregate decision value to one row per journey chain inside a band.

    For alerted chains, the policy acts on the **first chronological alerting snapshot** ``t_a``
    (saving ``saving[t_a]`` versus waiting). Each chain's baseline waiting cost ``c_base_saving``
    and price ``c_base_price`` are the chain's mean across all its snapshots in the band, strictly
    independent of the alert mask, so zero-skill random alerts have zero expected lift and
    ``chain_saving_vs_wait_eur - chain_saving_vs_book_eur == chain_cost_of_waiting_eur``.
    """
    n_rows = len(price)
    if n_rows == 0:
        return {
            "chain_count": 0,
            "chain_alert_count": 0,
            "chain_alert_share": 0.0,
            "rows_per_chain": None,
            "chain_saving_vs_wait_eur": 0.0,
            "chain_saving_vs_wait_pct": 0.0,
            "chain_random_alert_saving_vs_wait_eur": 0.0,
            "chain_lift_vs_random_eur": 0.0,
            "chain_saving_vs_book_eur": 0.0,
            "chain_saving_vs_book_pct": 0.0,
            "chain_conditional_saving_when_alert_eur": None,
            "chain_cost_of_waiting_eur": 0.0,
            "ci_chain_saving_vs_wait_eur": [],
            "ci_chain_saving_vs_book_eur": [],
            "ci_chain_lift_vs_random_eur": [],
        }

    chains = _cluster_keys(chain_id)
    times = np.asarray(snapshot_at)
    time_key = times.astype("datetime64[ms]").astype(np.int64) if np.issubdtype(times.dtype, np.datetime64) else times
    alert_bool = np.asarray(alert, dtype=bool)
    price_arr = np.asarray(price, dtype=np.float64)
    saving_arr = np.asarray(saving, dtype=np.float64)

    # Sort by (chain, not alert, time, original index): the first entry in each chain run is the
    # earliest alerting snapshot if any exists, otherwise the earliest snapshot in the band.
    order = np.lexsort((np.arange(n_rows), time_key, ~alert_bool, chains))
    sorted_chains = chains[order]
    starts = np.r_[0, np.flatnonzero(sorted_chains[1:] != sorted_chains[:-1]) + 1]
    counts = np.diff(np.r_[starts, n_rows]).astype(np.float64)
    chosen = order[starts]

    c_alert = alert_bool[chosen]
    c_alert_saving = saving_arr[chosen]
    c_groups = _cluster_keys(groups)[chosen]
    c_base_saving = np.add.reduceat(saving_arr[order], starts) / counts
    c_base_price = np.add.reduceat(price_arr[order], starts) / counts

    c_vs_wait = np.where(c_alert, c_alert_saving, 0.0)
    c_vs_book = c_vs_wait - c_base_saving
    alert_share = float(c_alert.mean())
    mean_base_saving = float(np.mean(c_base_saving))
    mean_vs_wait = float(np.mean(c_vs_wait))
    total_base_price = float(np.sum(c_base_price))
    return {
        "chain_count": len(chosen),
        "chain_alert_count": int(c_alert.sum()),
        "chain_alert_share": alert_share,
        "rows_per_chain": float(n_rows / len(chosen)),
        "chain_saving_vs_wait_eur": mean_vs_wait,
        "chain_saving_vs_wait_pct": float(np.sum(c_vs_wait) / total_base_price) if total_base_price > 0 else 0.0,
        "chain_random_alert_saving_vs_wait_eur": alert_share * mean_base_saving,
        "chain_lift_vs_random_eur": mean_vs_wait - alert_share * mean_base_saving,
        "chain_saving_vs_book_eur": float(np.mean(c_vs_book)),
        "chain_saving_vs_book_pct": float(np.sum(c_vs_book) / total_base_price) if total_base_price > 0 else 0.0,
        "chain_conditional_saving_when_alert_eur": float(np.mean(c_alert_saving[c_alert])) if c_alert.any() else None,
        "chain_cost_of_waiting_eur": mean_base_saving,
        "ci_chain_saving_vs_wait_eur": cluster_mean_bootstrap_ci(
            c_vs_wait, c_groups, replicates=replicates, seed=seed + 10
        ),
        "ci_chain_saving_vs_book_eur": cluster_mean_bootstrap_ci(
            c_vs_book, c_groups, replicates=replicates, seed=seed + 11
        ),
        "ci_chain_lift_vs_random_eur": paired_lift_ci(
            c_base_saving,
            c_alert,
            c_groups,
            replicates=replicates,
            seed=seed + 12,
            policy_saving=c_vs_wait,
        ),
    }


def _is_missing_scalar(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, (float, np.floating)):
        return bool(np.isnan(value))
    return False


def feature_varies_within_cluster(values: Array, clusters: Array) -> bool:
    """Return True if ``values`` takes more than one distinct value inside at least one cluster."""
    arr = np.asarray(values)
    if len(arr) < 2:
        return False
    _, inverse = np.unique(_cluster_keys(clusters), return_inverse=True)
    numeric = np.issubdtype(arr.dtype, np.floating)
    is_object = arr.dtype == object
    for code in range(int(inverse.max()) + 1):
        slice_vals = arr[inverse == code]
        if len(slice_vals) < 2:
            continue
        if numeric:
            nans = np.isnan(slice_vals)
            if nans.all():
                continue
            if nans.any():
                return True
            if float(np.nanmin(slice_vals)) != float(np.nanmax(slice_vals)):
                return True
        elif is_object:
            missing_flags = [_is_missing_scalar(item) for item in slice_vals]
            if all(missing_flags):
                continue
            if any(missing_flags):
                return True
            first = slice_vals[0]
            if any(item != first for item in slice_vals[1:]):
                return True
        else:
            first = slice_vals[0]
            if np.any(slice_vals != first):
                return True
    return False


def within_cluster_permutation(clusters: Array, rng: np.random.Generator) -> Array:
    """Return an index permutation that shuffles rows strictly within each cluster."""
    n = len(clusters)
    order = np.arange(n, dtype=np.int64)
    if n < 2:
        return order
    _, inverse = np.unique(_cluster_keys(clusters), return_inverse=True)
    for code in range(int(inverse.max()) + 1):
        indices = np.flatnonzero(inverse == code)
        if len(indices) > 1:
            order[indices] = rng.permutation(indices)
    return order
