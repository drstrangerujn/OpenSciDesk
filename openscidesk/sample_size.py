"""Pure-stdlib clinical sample size and power calculations.

This module intentionally depends only on the Python standard library so that
it can be imported in minimal, offline, or isolated environments.  Every
calculator validates its inputs strictly and returns a structured result
dictionary whose sample sizes are already inflated for dropout using ceiling
rounding per group.  :func:`format_grant_justification` renders those results
as ready-to-paste Chinese or English sample-size justification paragraphs.
"""

from __future__ import annotations

import math
from typing import Any

__all__ = [
    "norm_cdf",
    "norm_ppf",
    "sample_size_two_means",
    "sample_size_two_proportions",
    "sample_size_paired_means",
    "sample_size_survival_logrank",
    "sample_size_single_proportion_ci",
    "format_grant_justification",
]

_SQRT_2 = math.sqrt(2.0)

# Peter Acklam's rational approximation coefficients for the standard normal
# quantile function.
_ACKLAM_A = (
    -3.969683028665376e01,
    2.209460984245205e02,
    -2.759285104469687e02,
    1.383577518672690e02,
    -3.066479806614716e01,
    2.506628277459239e00,
)
_ACKLAM_B = (
    -5.447609879822406e01,
    1.615858368580409e02,
    -1.556989798598866e02,
    6.680131188771972e01,
    -1.328068155288572e01,
)
_ACKLAM_C = (
    -7.784894002430293e-03,
    -3.223964580411365e-01,
    -2.400758277161838e00,
    -2.549732539343734e00,
    4.374664141464968e00,
    2.938163982698783e00,
)
_ACKLAM_D = (
    7.784695709041462e-03,
    3.224671290700398e-01,
    2.445134137142996e00,
    3.754408661907416e00,
)
_ACKLAM_P_LOW = 0.02425
_ACKLAM_P_HIGH = 1.0 - _ACKLAM_P_LOW


def _require_finite(value: Any, name: str) -> float:
    """Return *value* as a finite float, rejecting bools and non-numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


def _require_positive(value: Any, name: str) -> float:
    number = _require_finite(value, name)
    if number <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return number


def _require_nonnegative(value: Any, name: str) -> float:
    number = _require_finite(value, name)
    if number < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return number


def _require_probability(
    value: Any,
    name: str,
    *,
    include_zero: bool = False,
    include_one: bool = False,
) -> float:
    number = _require_finite(value, name)
    lower_ok = number >= 0.0 if include_zero else number > 0.0
    upper_ok = number <= 1.0 if include_one else number < 1.0
    if not (lower_ok and upper_ok):
        left = "[" if include_zero else "("
        right = "]" if include_one else ")"
        raise ValueError(f"{name} must be in {left}0, 1{right}, got {value!r}")
    return number


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool, got {value!r}")
    return value


def _require_nonzero(value: Any, name: str) -> float:
    number = _require_finite(value, name)
    if number == 0.0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return number


def _ceil(value: float) -> int:
    """Ceiling that ignores binary rounding noise.

    ``10 / (1 - 0.9)`` is ``100.00000000000001`` in floating point; a plain
    ceiling would recruit participant 101 for no statistical reason.
    """
    nearest = round(value)
    if abs(value - nearest) <= 1e-12 * max(1.0, abs(value)):
        return int(nearest)
    return int(math.ceil(value))


def _ceil_count(value: float, name: str, *, minimum: int = 1) -> int:
    if not math.isfinite(value):
        raise ValueError(f"{name} produced a non-finite sample size")
    if value <= 0.0:
        raise ValueError(f"{name} produced a non-positive sample size")
    return max(minimum, _ceil(value))


def _inflate(n: int, dropout_rate: float) -> int:
    return _ceil(n / (1.0 - dropout_rate))


def _build_result(
    *,
    method: str,
    formula_name: str,
    params: dict[str, Any],
    n_group1: int,
    n_group2: int,
    dropout_rate: float,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    n_total = n_group1 + n_group2
    n_group1_with_dropout = _inflate(n_group1, dropout_rate)
    n_group2_with_dropout = _inflate(n_group2, dropout_rate) if n_group2 else 0
    result: dict[str, Any] = {
        "method": method,
        "formula_name": formula_name,
        "params": params,
        "n_group1": n_group1,
        "n_group2": n_group2,
        "n_total": n_total,
        "n_group1_with_dropout": n_group1_with_dropout,
        "n_group2_with_dropout": n_group2_with_dropout,
        "n_total_with_dropout": n_group1_with_dropout + n_group2_with_dropout,
    }
    if extra:
        result.update(extra)
    return result


def norm_cdf(z: float) -> float:
    """Standard normal cumulative distribution function."""
    value = _require_finite(z, "z")
    return 0.5 * math.erfc(-value / _SQRT_2)


def norm_ppf(p: float) -> float:
    """Standard normal inverse CDF via Peter Acklam's rational approximation.

    The relative error is below ``1.2e-9`` for every representable ``p``.  For
    upper-tail work call ``-norm_ppf(q)`` with the tail area ``q``: forming
    ``1 - q`` first discards the digits of a small ``q``.
    """
    probability = _require_probability(p, "p")

    if probability < _ACKLAM_P_LOW:
        q = math.sqrt(-2.0 * math.log(probability))
        numerator = (
            ((((_ACKLAM_C[0] * q + _ACKLAM_C[1]) * q + _ACKLAM_C[2]) * q + _ACKLAM_C[3]) * q + _ACKLAM_C[4]) * q
            + _ACKLAM_C[5]
        )
        denominator = (((_ACKLAM_D[0] * q + _ACKLAM_D[1]) * q + _ACKLAM_D[2]) * q + _ACKLAM_D[3]) * q + 1.0
        return numerator / denominator
    if probability > _ACKLAM_P_HIGH:
        q = math.sqrt(-2.0 * math.log(1.0 - probability))
        numerator = (
            ((((_ACKLAM_C[0] * q + _ACKLAM_C[1]) * q + _ACKLAM_C[2]) * q + _ACKLAM_C[3]) * q + _ACKLAM_C[4]) * q
            + _ACKLAM_C[5]
        )
        denominator = (((_ACKLAM_D[0] * q + _ACKLAM_D[1]) * q + _ACKLAM_D[2]) * q + _ACKLAM_D[3]) * q + 1.0
        return -numerator / denominator

    q = probability - 0.5
    r = q * q
    numerator = (
        ((((_ACKLAM_A[0] * r + _ACKLAM_A[1]) * r + _ACKLAM_A[2]) * r + _ACKLAM_A[3]) * r + _ACKLAM_A[4]) * r
        + _ACKLAM_A[5]
    ) * q
    denominator = (
        ((((_ACKLAM_B[0] * r + _ACKLAM_B[1]) * r + _ACKLAM_B[2]) * r + _ACKLAM_B[3]) * r + _ACKLAM_B[4]) * r
        + 1.0
    )
    return numerator / denominator


def _z_critical(alpha: float, two_sided: bool) -> float:
    return -norm_ppf(alpha / 2.0 if two_sided else alpha)


def _z_sum(z_alpha: float, z_beta: float) -> float:
    """Return ``z_alpha + z_beta``, rejecting a power the test has by default.

    When the sum is not positive the formulas square it, so asking for *less*
    power would return a *larger* sample size.
    """
    total = z_alpha + z_beta
    if total <= 0.0:
        raise ValueError(
            "power is too low for this alpha: it must exceed the false-positive rate"
        )
    return total


def _t_two_sided_tail(t: float, df: float) -> float:
    """``P(|T| > t)`` for Student's t, as a regularized incomplete beta."""
    x = df / (df + t * t)
    a, b = df / 2.0, 0.5
    if x > (a + 1.0) / (a + b + 2.0):  # the fraction converges faster mirrored
        a, b, x = b, a, t * t / (df + t * t)
        mirrored = True
    else:
        mirrored = False
    if x <= 0.0:
        return 1.0 if mirrored else 0.0
    front = math.exp(
        math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
        + a * math.log(x) + b * math.log1p(-x)
    ) / a
    c, d = 1.0, 1.0 / (1.0 - (a + b) * x / (a + 1.0))
    fraction = d
    for m in range(1, 1000):
        for term in (
            m * (b - m) * x / ((a + 2 * m - 1) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 2 * m + 1)),
        ):
            d = 1.0 / (1.0 + term * d)
            c = 1.0 + term / c
            fraction *= c * d
        if abs(c * d - 1.0) < 1e-13:
            break
    tail = front * fraction
    return 1.0 - tail if mirrored else tail


def _t_critical(alpha: float, df: float, two_sided: bool) -> float:
    tail = alpha if two_sided else 2.0 * alpha
    if tail >= 1.0:
        return -_t_critical(1.0 - alpha, df, False) if alpha > 0.5 else 0.0
    low, high = 0.0, 1.0
    while _t_two_sided_tail(high, df) > tail:
        low, high = high, high * 2.0
    for _ in range(80):
        middle = (low + high) / 2.0
        if _t_two_sided_tail(middle, df) > tail:
            low = middle
        else:
            high = middle
    return high


def _t_test_power(shift: float, df: float, alpha: float, two_sided: bool) -> float:
    """Power of a t-test whose statistic is noncentral t with mean shift ``shift``.

    Integrates the normal tail over the sampling distribution of the standard
    deviation (Simpson's rule on ``s = sqrt(chi2 / df)``).
    """
    critical = _t_critical(alpha, df, two_sided)
    spread = 10.0 / math.sqrt(2.0 * df)
    low, high = max(0.0, 1.0 - spread), 1.0 + spread
    if critical > 0.0:
        high = max(low, min(high, (shift + 9.0) / critical))  # no power beyond this
    steps = 400
    width = (high - low) / steps
    log_scale = math.log(2.0) + df / 2.0 * math.log(df / 2.0) - math.lgamma(df / 2.0)
    total = 0.0
    for index in range(steps + 1):
        s = low + index * width
        if s <= 0.0:
            density = math.exp(log_scale) if df == 1.0 else 0.0
        else:
            density = math.exp(log_scale + (df - 1.0) * math.log(s) - df * s * s / 2.0)
        reject = norm_cdf(shift - critical * s)
        if two_sided:
            reject += norm_cdf(-shift - critical * s)
        weight = 1 if index in (0, steps) else 4 if index % 2 else 2
        total += weight * density * reject
    return total * width / 3.0


def _t_test_refinement(
    n_normal: int,
    *,
    effect: float,
    ratio: float | None,
    alpha: float,
    power: float,
    two_sided: bool,
    dropout_rate: float,
) -> dict[str, Any]:
    """Sample size for the t-test that will actually be run.

    The normal approximation treats the standard deviation as known, so its
    ``n`` falls short of the requested power, most of all in small studies.
    ``ratio`` is ``None`` for a paired design.
    """

    def arms(n: int) -> tuple[int, int]:
        return n, 0 if ratio is None else max(2, _ceil(n * ratio))

    def achieved(n: int) -> float:
        n1, n2 = arms(n)
        size, df = (n1 * n2 / (n1 + n2), n1 + n2 - 2) if n2 else (float(n1), n1 - 1)
        return _t_test_power(effect * math.sqrt(size), float(df), alpha, two_sided)

    if n_normal > 100_000:  # the two methods differ by a participant or two
        return {}
    at_normal = achieved(n_normal)
    low, high, step = n_normal - 1, n_normal, 1
    while (at_normal if high == n_normal else achieved(high)) < power:
        low, high, step = high, high + step, step * 2
    while high - low > 1:
        middle = (low + high) // 2
        if achieved(middle) < power:
            low = middle
        else:
            high = middle
    n1, n2 = arms(high)
    n1_dropout = _inflate(n1, dropout_rate)
    n2_dropout = _inflate(n2, dropout_rate) if n2 else 0
    return {
        "t_test": {
            "n_group1": n1,
            "n_group2": n2,
            "n_total": n1 + n2,
            "n_group1_with_dropout": n1_dropout,
            "n_group2_with_dropout": n2_dropout,
            "n_total_with_dropout": n1_dropout + n2_dropout,
            "power_at_normal_n": round(at_normal, 4),
        }
    }


def sample_size_two_means(
    mean_diff: float,
    sd: float,
    *,
    alpha: float = 0.05,
    power: float = 0.80,
    ratio: float = 1.0,
    two_sided: bool = True,
    dropout_rate: float = 0.0,
) -> dict[str, Any]:
    """Two-sample comparison of means using the normal approximation.

    ``ratio`` is the allocation ratio ``n2 / n1``.  Effect size ``mean_diff``
    may be negative; its magnitude determines the sample size.  ``t_test`` in
    the result holds the sizes for a two-sample t-test (up to 100,000 per arm).
    """
    diff = _require_nonzero(mean_diff, "mean_diff")
    sd_value = _require_positive(sd, "sd")
    alpha_value = _require_probability(alpha, "alpha")
    power_value = _require_probability(power, "power")
    ratio_value = _require_positive(ratio, "ratio")
    two_sided_value = _require_bool(two_sided, "two_sided")
    dropout_value = _require_probability(dropout_rate, "dropout_rate", include_zero=True)

    z_alpha = _z_critical(alpha_value, two_sided_value)
    z_beta = norm_ppf(power_value)
    n1_raw = (_z_sum(z_alpha, z_beta) * (sd_value / diff)) ** 2 * (1.0 + 1.0 / ratio_value)
    # A variance needs two observations, however large the effect.
    n1 = _ceil_count(n1_raw, "n_group1", minimum=2)
    n2 = max(2, _ceil(n1 * ratio_value))
    return _build_result(
        method="two_means",
        formula_name="Normal-approximation two-sample means test",
        params={
            "mean_diff": diff,
            "sd": sd_value,
            "alpha": alpha_value,
            "power": power_value,
            "ratio": ratio_value,
            "two_sided": two_sided_value,
            "dropout_rate": dropout_value,
        },
        n_group1=n1,
        n_group2=n2,
        dropout_rate=dropout_value,
        extra=_t_test_refinement(
            n1,
            effect=abs(diff / sd_value),
            ratio=ratio_value,
            alpha=alpha_value,
            power=power_value,
            two_sided=two_sided_value,
            dropout_rate=dropout_value,
        ),
    )


def _binom_pmf(n: int, p: float) -> list[float]:
    if p <= 0.0:
        return [1.0] + [0.0] * n
    if p >= 1.0:
        return [0.0] * n + [1.0]
    lgamma_n1 = math.lgamma(n + 1)
    log_p = math.log(p)
    log_q = math.log1p(-p)
    return [
        math.exp(
            lgamma_n1
            - math.lgamma(k + 1)
            - math.lgamma(n - k + 1)
            + k * log_p
            + (n - k) * log_q
        )
        for k in range(n + 1)
    ]


def _fisher_exact_pvalue(
    a: int, n1: int, c: int, n2: int, *, two_sided: bool, direction: int
) -> float:
    total = n1 + n2
    events = a + c
    non_events = total - events
    lo = max(0, events - n2)
    hi = min(n1, events)
    if lo == hi:
        return 1.0
    denom = math.lgamma(total + 1) - math.lgamma(events + 1) - math.lgamma(non_events + 1)
    lg_n1 = math.lgamma(n1 + 1)
    lg_n2 = math.lgamma(n2 + 1)

    def hyper(x: int) -> float:
        y = events - x
        return math.exp(
            lg_n1
            - math.lgamma(x + 1)
            - math.lgamma(n1 - x + 1)
            + lg_n2
            - math.lgamma(y + 1)
            - math.lgamma(n2 - y + 1)
            - denom
        )

    if not two_sided:
        if direction >= 0:
            return min(1.0, sum(hyper(x) for x in range(a, hi + 1)))
        return min(1.0, sum(hyper(x) for x in range(lo, a + 1)))
    p_obs = hyper(a) * (1.0 + 1e-12)
    return min(1.0, sum(p for x in range(lo, hi + 1) if (p := hyper(x)) <= p_obs))


def _fisher_exact_power(
    p1: float,
    p2: float,
    n1: int,
    n2: int,
    *,
    alpha: float,
    two_sided: bool,
) -> float:
    pmf1 = _binom_pmf(n1, p1)
    pmf2 = _binom_pmf(n2, p2)
    direction = 1 if p1 > p2 else -1
    cache: dict[tuple[int, int], float] = {}
    power = 0.0
    for a, w1 in enumerate(pmf1):
        if w1 < 1e-12:
            continue
        for c, w2 in enumerate(pmf2):
            w = w1 * w2
            if w < 1e-12:
                continue
            key = (a, c)
            pval = cache.get(key)
            if pval is None:
                pval = _fisher_exact_pvalue(
                    a, n1, c, n2, two_sided=two_sided, direction=direction
                )
                cache[key] = pval
            if pval <= alpha:
                power += w
    return power


def _two_proportions_sparse_info(
    p1: float,
    p2: float,
    n1: int,
    n2: int,
    *,
    ratio: float,
    alpha: float,
    power: float,
    two_sided: bool,
    dropout_rate: float,
) -> dict[str, Any]:
    p_bar = (p1 + ratio * p2) / (1.0 + ratio)
    min_expected = min(
        n1 * p_bar,
        n1 * (1.0 - p_bar),
        n2 * p_bar,
        n2 * (1.0 - p_bar),
    )
    info: dict[str, Any] = {
        "min_expected_count": round(min_expected, 4),
        "sparse_design": min_expected < 5.0,
    }
    if min_expected >= 5.0:
        return info
    warnings = [
        f"Sparse 2x2 table (minimum expected cell count = {min_expected:.2f} < 5); "
        "normal-approximation z-test power may be inaccurate — consider Fisher's exact test."
    ]
    info["warnings"] = warnings
    if n1 + n2 <= 80:
        at_normal = _fisher_exact_power(
            p1, p2, n1, n2, alpha=alpha, two_sided=two_sided
        )
        exact_n1 = n1
        exact_n2 = n2
        exact_power = at_normal
        while exact_power < power and exact_n1 + exact_n2 < 80:
            exact_n1 += 1
            exact_n2 = max(1, _ceil(exact_n1 * ratio))
            exact_power = _fisher_exact_power(
                p1, p2, exact_n1, exact_n2, alpha=alpha, two_sided=two_sided
            )
        n1d = _inflate(exact_n1, dropout_rate)
        n2d = _inflate(exact_n2, dropout_rate)
        exact_info: dict[str, Any] = {
            "n_group1": exact_n1,
            "n_group2": exact_n2,
            "n_total": exact_n1 + exact_n2,
            "n_group1_with_dropout": n1d,
            "n_group2_with_dropout": n2d,
            "n_total_with_dropout": n1d + n2d,
            "power_at_normal_n": round(at_normal, 4),
            "achieved_power": round(exact_power, 4),
        }
        info["exact_fisher"] = exact_info
    return info


def sample_size_two_proportions(
    p1: float,
    p2: float,
    *,
    alpha: float = 0.05,
    power: float = 0.80,
    ratio: float = 1.0,
    two_sided: bool = True,
    continuity_correction: bool = False,
    dropout_rate: float = 0.0,
) -> dict[str, Any]:
    """Two-sample comparison of proportions (pooled H0, unpooled H1).

    ``ratio`` is the allocation ratio ``r = n2 / n1``.  When
    ``continuity_correction`` is true, the unrounded *group 1* size ``n'`` is
    corrected as in Fleiss (1981, eq. 3.19; Fleiss, Tytun & Ury 1980)::

        n1 = n'/4 * (1 + sqrt(1 + 2 * (r + 1) / (n' * r * |p1 - p2|))) ** 2

    and ``n2 = r * n1``.  ``n'`` is a per-group size, never the total N.
    """
    p1_value = _require_probability(p1, "p1")
    p2_value = _require_probability(p2, "p2")
    if p1_value == p2_value:
        raise ValueError("p1 and p2 must differ for a non-zero effect size")
    alpha_value = _require_probability(alpha, "alpha")
    power_value = _require_probability(power, "power")
    ratio_value = _require_positive(ratio, "ratio")
    two_sided_value = _require_bool(two_sided, "two_sided")
    cc_value = _require_bool(continuity_correction, "continuity_correction")
    dropout_value = _require_probability(dropout_rate, "dropout_rate", include_zero=True)

    p_bar = (p1_value + ratio_value * p2_value) / (1.0 + ratio_value)
    h0_term = math.sqrt(
        p_bar * (1.0 - p_bar) * (1.0 + 1.0 / ratio_value)
    )
    h1_term = math.sqrt(
        p1_value * (1.0 - p1_value) + p2_value * (1.0 - p2_value) / ratio_value
    )
    z_alpha = _z_critical(alpha_value, two_sided_value)
    z_beta = norm_ppf(power_value)
    delta = abs(p1_value - p2_value)
    n1_raw = (_z_sum(z_alpha * h0_term, z_beta * h1_term) / delta) ** 2
    n1 = _ceil_count(n1_raw, "n_group1")
    n2 = _ceil(n1 * ratio_value)

    if cc_value:
        correction = 2.0 * (ratio_value + 1.0) / (n1_raw * ratio_value * delta)
        n1 = _ceil_count(
            n1_raw / 4.0 * (1.0 + math.sqrt(1.0 + correction)) ** 2, "n_group1"
        )
        n2 = _ceil(n1 * ratio_value)

    formula = "Fleiss pooled two-proportion z-test with continuity correction" if cc_value else (
        "Pooled two-proportion z-test (pooled variance under H0, unpooled under H1)"
    )
    sparse_extra = _two_proportions_sparse_info(
        p1_value,
        p2_value,
        n1,
        n2,
        ratio=ratio_value,
        alpha=alpha_value,
        power=power_value,
        two_sided=two_sided_value,
        dropout_rate=dropout_value,
    )
    return _build_result(
        method="two_proportions",
        formula_name=formula,
        params={
            "p1": p1_value,
            "p2": p2_value,
            "alpha": alpha_value,
            "power": power_value,
            "ratio": ratio_value,
            "two_sided": two_sided_value,
            "continuity_correction": cc_value,
            "dropout_rate": dropout_value,
        },
        n_group1=n1,
        n_group2=n2,
        dropout_rate=dropout_value,
        extra=sparse_extra,
    )


def sample_size_paired_means(
    mean_diff: float,
    sd_diff: float,
    *,
    alpha: float = 0.05,
    power: float = 0.80,
    two_sided: bool = True,
    dropout_rate: float = 0.0,
) -> dict[str, Any]:
    """Paired-means sample size (number of matched pairs).

    ``t_test`` in the result holds the number of pairs for a paired t-test.
    """
    diff = _require_nonzero(mean_diff, "mean_diff")
    sd_value = _require_positive(sd_diff, "sd_diff")
    alpha_value = _require_probability(alpha, "alpha")
    power_value = _require_probability(power, "power")
    two_sided_value = _require_bool(two_sided, "two_sided")
    dropout_value = _require_probability(dropout_rate, "dropout_rate", include_zero=True)

    z_alpha = _z_critical(alpha_value, two_sided_value)
    z_beta = norm_ppf(power_value)
    n_pairs = _ceil_count(
        (_z_sum(z_alpha, z_beta) * (sd_value / diff)) ** 2, "n_pairs", minimum=2
    )
    return _build_result(
        method="paired_means",
        formula_name="Paired-means normal-approximation test",
        params={
            "mean_diff": diff,
            "sd_diff": sd_value,
            "alpha": alpha_value,
            "power": power_value,
            "two_sided": two_sided_value,
            "dropout_rate": dropout_value,
        },
        n_group1=n_pairs,
        n_group2=0,
        dropout_rate=dropout_value,
        extra=_t_test_refinement(
            n_pairs,
            effect=abs(diff / sd_value),
            ratio=None,
            alpha=alpha_value,
            power=power_value,
            two_sided=two_sided_value,
            dropout_rate=dropout_value,
        ),
    )


def sample_size_survival_logrank(
    hr: float,
    event_prob: float,
    *,
    alpha: float = 0.05,
    power: float = 0.80,
    ratio: float = 1.0,
    two_sided: bool = True,
    dropout_rate: float = 0.0,
) -> dict[str, Any]:
    """Time-to-event sample size via the Schoenfeld log-rank formula.

    ``ratio`` is the allocation ratio ``n2 / n1`` and ``event_prob`` is the
    expected overall probability that a participant experiences the event.
    """
    hr_value = _require_positive(hr, "hr")
    if hr_value == 1.0:
        raise ValueError("hr must not be 1.0 (zero effect size)")
    event_value = _require_probability(event_prob, "event_prob", include_one=True)
    alpha_value = _require_probability(alpha, "alpha")
    power_value = _require_probability(power, "power")
    ratio_value = _require_positive(ratio, "ratio")
    two_sided_value = _require_bool(two_sided, "two_sided")
    dropout_value = _require_probability(dropout_rate, "dropout_rate", include_zero=True)

    z_alpha = _z_critical(alpha_value, two_sided_value)
    z_beta = norm_ppf(power_value)
    required_events = _ceil_count(
        (_z_sum(z_alpha, z_beta) ** 2 * (1.0 + ratio_value) ** 2)
        / (ratio_value * (math.log(hr_value)) ** 2),
        "required_events",
    )
    total_needed = _ceil(required_events / event_value)
    n1 = _ceil(total_needed / (1.0 + ratio_value))
    n2 = _ceil(n1 * ratio_value)
    return _build_result(
        method="survival_logrank",
        formula_name="Schoenfeld log-rank events formula",
        params={
            "hr": hr_value,
            "event_prob": event_value,
            "alpha": alpha_value,
            "power": power_value,
            "ratio": ratio_value,
            "two_sided": two_sided_value,
            "dropout_rate": dropout_value,
        },
        n_group1=n1,
        n_group2=n2,
        dropout_rate=dropout_value,
        extra={"required_events": required_events},
    )


def sample_size_single_proportion_ci(
    expected_prop: float,
    half_width: float,
    *,
    confidence: float = 0.95,
    dropout_rate: float = 0.0,
) -> dict[str, Any]:
    """Single-proportion precision based on the Wald CI half-width."""
    prop_value = _require_probability(expected_prop, "expected_prop")
    half_width_value = _require_positive(half_width, "half_width")
    confidence_value = _require_probability(confidence, "confidence")
    dropout_value = _require_probability(dropout_rate, "dropout_rate", include_zero=True)

    z_value = -norm_ppf((1.0 - confidence_value) / 2.0)
    n = _ceil_count(
        (z_value / half_width_value) ** 2 * prop_value * (1.0 - prop_value),
        "n",
    )
    return _build_result(
        method="single_proportion_ci",
        formula_name="Wald confidence-interval half-width",
        params={
            "expected_prop": prop_value,
            "half_width": half_width_value,
            "confidence": confidence_value,
            "dropout_rate": dropout_value,
        },
        n_group1=n,
        n_group2=0,
        dropout_rate=dropout_value,
    )


def _fmt_num(value: float) -> str:
    number = float(value)
    if number.is_integer():
        return str(int(number))
    return f"{number:.10g}"


def _fmt_pct(value: float) -> str:
    return f"{float(value) * 100.0:.10g}%"


def _format_count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"malformed result: {name} must be a non-negative integer")
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(
            f"malformed result: {name} must be a non-negative integer"
        ) from exc
    if not math.isfinite(number) or number < 0 or number != int(number):
        raise ValueError(f"malformed result: {name} must be a non-negative integer")
    return int(number)


def _validated_params(result: dict[str, Any]) -> dict[str, Any]:
    params = result.get("params")
    if not isinstance(params, dict):
        raise ValueError("malformed result: params must be a dict")
    return params


def _arms_en(n1: int, n2: int) -> str:
    """Describe arm sizes; "per group" is only true when the arms are equal."""
    if n1 == n2:
        return f"{n1} participants per group"
    return f"{n1} participants in group 1 and {n2} in group 2"


def _format_parameters_en(method: str, params: dict[str, Any]) -> tuple[str, str]:
    """Return ``(design, parameter_clause)`` for English formatting."""
    if method == "two_means" or ("mean_diff" in params and "sd" in params and "sd_diff" not in params):
        diff = _require_nonzero(params.get("mean_diff"), "params.mean_diff")
        sd = _require_positive(params.get("sd"), "params.sd")
        ratio = _require_positive(params.get("ratio"), "params.ratio")
        clause = (
            f"a mean difference of {_fmt_num(diff)}, a standard deviation of {_fmt_num(sd)}, "
            f"and an allocation ratio of n2/n1 = {_fmt_num(ratio)}"
        )
        return "two_means", clause
    if method == "paired_means" or "sd_diff" in params:
        diff = _require_nonzero(params.get("mean_diff"), "params.mean_diff")
        sd_diff = _require_positive(params.get("sd_diff"), "params.sd_diff")
        clause = (
            f"a mean difference of {_fmt_num(diff)} and a standard deviation of paired "
            f"differences of {_fmt_num(sd_diff)}"
        )
        return "paired_means", clause
    if method == "two_proportions" or ("p1" in params and "p2" in params):
        p1 = _require_probability(params.get("p1"), "params.p1")
        p2 = _require_probability(params.get("p2"), "params.p2")
        if p1 == p2:
            raise ValueError("malformed result: p1 and p2 must differ")
        ratio = _require_positive(params.get("ratio"), "params.ratio")
        cc = params.get("continuity_correction", False)
        cc = _require_bool(cc, "params.continuity_correction")
        correction = " with continuity correction" if cc else " without continuity correction"
        clause = (
            f"proportion p1 = {_fmt_num(p1)}, proportion p2 = {_fmt_num(p2)}, "
            f"and an allocation ratio of n2/n1 = {_fmt_num(ratio)}{correction}"
        )
        return "two_proportions", clause
    if method == "survival_logrank" or "hr" in params:
        hr = _require_positive(params.get("hr"), "params.hr")
        if hr == 1.0:
            raise ValueError("malformed result: hr must not be 1.0")
        event_prob = _require_probability(
            params.get("event_prob"), "params.event_prob", include_one=True
        )
        ratio = _require_positive(params.get("ratio"), "params.ratio")
        clause = (
            f"hazard ratio HR = {_fmt_num(hr)}, overall event probability = "
            f"{_fmt_num(event_prob)}, and an allocation ratio of n2/n1 = {_fmt_num(ratio)}"
        )
        return "survival", clause
    if method == "single_proportion_ci" or "expected_prop" in params:
        prop = _require_probability(params.get("expected_prop"), "params.expected_prop")
        half_width = _require_positive(params.get("half_width"), "params.half_width")
        confidence = _require_probability(params.get("confidence"), "params.confidence")
        clause = (
            f"an expected proportion of {_fmt_num(prop)}, a confidence level of "
            f"{_fmt_pct(confidence)} ({_fmt_num(confidence)}), and a target half-width of "
            f"{_fmt_num(half_width)}"
        )
        return "single_proportion_ci", clause
    raise ValueError(f"malformed result: unsupported method {method!r}")


def _format_parameters_zh(method: str, params: dict[str, Any]) -> tuple[str, str]:
    """Return ``(design, parameter_clause)`` for Chinese formatting."""
    if method == "two_means" or ("mean_diff" in params and "sd" in params and "sd_diff" not in params):
        diff = _require_nonzero(params.get("mean_diff"), "params.mean_diff")
        sd = _require_positive(params.get("sd"), "params.sd")
        ratio = _require_positive(params.get("ratio"), "params.ratio")
        clause = (
            f"均值差 {_fmt_num(diff)}、标准差 {_fmt_num(sd)}、分配比 n2/n1 = {_fmt_num(ratio)}"
        )
        return "two_means", clause
    if method == "paired_means" or "sd_diff" in params:
        diff = _require_nonzero(params.get("mean_diff"), "params.mean_diff")
        sd_diff = _require_positive(params.get("sd_diff"), "params.sd_diff")
        clause = (
            f"配对差值均值 {_fmt_num(diff)}、配对差值标准差 {_fmt_num(sd_diff)}"
        )
        return "paired_means", clause
    if method == "two_proportions" or ("p1" in params and "p2" in params):
        p1 = _require_probability(params.get("p1"), "params.p1")
        p2 = _require_probability(params.get("p2"), "params.p2")
        if p1 == p2:
            raise ValueError("malformed result: p1 and p2 must differ")
        ratio = _require_positive(params.get("ratio"), "params.ratio")
        cc = params.get("continuity_correction", False)
        cc = _require_bool(cc, "params.continuity_correction")
        correction = "（连续性校正）" if cc else ""
        clause = (
            f"对照组比例 p1 = {_fmt_num(p1)}、试验组比例 p2 = {_fmt_num(p2)}、"
            f"分配比 n2/n1 = {_fmt_num(ratio)}{correction}"
        )
        return "two_proportions", clause
    if method == "survival_logrank" or "hr" in params:
        hr = _require_positive(params.get("hr"), "params.hr")
        if hr == 1.0:
            raise ValueError("malformed result: hr must not be 1.0")
        event_prob = _require_probability(
            params.get("event_prob"), "params.event_prob", include_one=True
        )
        ratio = _require_positive(params.get("ratio"), "params.ratio")
        clause = (
            f"风险比 HR = {_fmt_num(hr)}、总体事件发生概率 {_fmt_num(event_prob)}、"
            f"分配比 n2/n1 = {_fmt_num(ratio)}"
        )
        return "survival", clause
    if method == "single_proportion_ci" or "expected_prop" in params:
        prop = _require_probability(params.get("expected_prop"), "params.expected_prop")
        half_width = _require_positive(params.get("half_width"), "params.half_width")
        confidence = _require_probability(params.get("confidence"), "params.confidence")
        clause = (
            f"预期比例 {_fmt_num(prop)}、置信水平 {_fmt_pct(confidence)}"
            f"（{_fmt_num(confidence)}）、目标置信区间半宽 {_fmt_num(half_width)}"
        )
        return "single_proportion_ci", clause
    raise ValueError(f"malformed result: unsupported method {method!r}")


def _t_test_note(result: dict[str, Any], lang: str) -> str:
    """The t-test sizes, when they differ from the ones just stated."""
    refined = result.get("t_test")
    if not isinstance(refined, dict):
        return ""
    n1, n2, total, enrolled = (
        _format_count(refined.get(key), f"t_test.{key}")
        for key in ("n_group1", "n_group2", "n_total", "n_total_with_dropout")
    )
    if total == result["n_total"]:
        return ""
    arms = f"n1 = {n1}, n2 = {n2}" if n2 else f"n = {n1}"
    if lang != "en":
        return f" (noncentral t: {arms}, N = {total}; dropout: N = {enrolled})"
    return (
        " These numbers assume a known standard deviation; for the t-test itself the "
        f"exact (noncentral t) requirement is {arms} (total N = {total}; "
        f"{enrolled} after dropout)."
    )


def _sparse_note(result: dict[str, Any], lang: str) -> str:
    """Note sparse expected cell counts and Fisher's exact requirement."""
    if not result.get("sparse_design"):
        return ""
    min_exp = result.get("min_expected_count")
    fisher = result.get("exact_fisher")
    if lang != "en":
        base = f" 注意：最小期望频数为 {min_exp}（< 5），建议改用 Fisher 精确检验复核。"
        if isinstance(fisher, dict):
            return (
                base
                + f"（Fisher 精确检验：n1 = {fisher['n_group1']}, n2 = {fisher['n_group2']}, "
                f"N = {fisher['n_total']}；当前正态近似效能 = {fisher['power_at_normal_n']}）。"
            )
        return base
    base = (
        f" Note: the minimum expected cell count is {min_exp} (< 5), so the normal "
        "approximation may be inaccurate; verify with Fisher's exact test."
    )
    if isinstance(fisher, dict):
        return (
            base
            + f" Exact Fisher requirement: n1 = {fisher['n_group1']}, "
            f"n2 = {fisher['n_group2']} (total N = {fisher['n_total']}; "
            f"exact power at normal n = {fisher['power_at_normal_n']})."
        )
    return base


def format_grant_justification(result: dict[str, Any], *, lang: str = "zh") -> str:
    """Render a grant/IRB/manuscript sample-size justification paragraph.

    Parameters
    ----------
    result:
        A structured result dictionary returned by one of this module's
        sample-size calculators.
    lang:
        ``"zh"`` for Chinese or ``"en"`` for English.
    """
    if lang not in ("zh", "en") or not isinstance(lang, str):
        raise ValueError(f"lang must be 'zh' or 'en', got {lang!r}")
    if not isinstance(result, dict):
        raise ValueError("malformed result: expected a dict")

    required_keys = (
        "method",
        "formula_name",
        "params",
        "n_group1",
        "n_group2",
        "n_total",
        "n_group1_with_dropout",
        "n_group2_with_dropout",
        "n_total_with_dropout",
    )
    missing = [key for key in required_keys if key not in result]
    if missing:
        raise ValueError(f"malformed result: missing keys {', '.join(missing)}")

    method = result["method"]
    formula_name = result["formula_name"]
    if not isinstance(method, str) or not method.strip():
        raise ValueError("malformed result: method must be a non-empty string")
    if not isinstance(formula_name, str) or not formula_name.strip():
        raise ValueError("malformed result: formula_name must be a non-empty string")

    params = _validated_params(result)
    n1 = _format_count(result["n_group1"], "n_group1")
    n2 = _format_count(result["n_group2"], "n_group2")
    n_total = _format_count(result["n_total"], "n_total")
    n1d = _format_count(result["n_group1_with_dropout"], "n_group1_with_dropout")
    n2d = _format_count(result["n_group2_with_dropout"], "n_group2_with_dropout")
    n_total_d = _format_count(result["n_total_with_dropout"], "n_total_with_dropout")

    if n1 + n2 != n_total:
        raise ValueError("malformed result: n_total must equal n_group1 + n_group2")
    if n1d + n2d != n_total_d:
        raise ValueError(
            "malformed result: n_total_with_dropout must equal the sum of dropout group sizes"
        )
    if n1d < n1 or n2d < n2:
        raise ValueError("malformed result: dropout counts cannot be smaller than planned counts")

    dropout = _require_probability(
        params.get("dropout_rate"), "params.dropout_rate", include_zero=True
    )
    if (
        n1d != _inflate(n1, dropout)
        or n2d != (_inflate(n2, dropout) if n2 else 0)
    ):
        raise ValueError(
            "malformed result: dropout counts do not match ceiling inflation of the planned counts"
        )

    design, clause = (
        _format_parameters_en(method, params)
        if lang == "en"
        else _format_parameters_zh(method, params)
    )

    if design in ("two_means", "paired_means", "two_proportions", "survival"):
        alpha = _require_probability(params.get("alpha"), "params.alpha")
        power = _require_probability(params.get("power"), "params.power")
        two_sided = _require_bool(params.get("two_sided", True), "params.two_sided")
    elif design == "single_proportion_ci":
        alpha = None
        power = None
        two_sided = True
    else:  # pragma: no cover - defensive, helpers raise first
        raise ValueError(f"malformed result: unsupported method {method!r}")

    if lang == "en":
        sided = "two-sided" if two_sided else "one-sided"
        head = f"Sample size justification: Using the {formula_name} method ({method})"
        if alpha is not None and power is not None:
            head += (
                f" with a {sided} significance level of "
                f"α = {_fmt_num(alpha)} and power 1 − β = {_fmt_num(power)} "
                f"({_fmt_pct(power)})"
            )
        if design == "two_means":
            body = (
                f", {clause}, the required sample size is {_arms_en(n1, n2)} "
                f"(n1 = {n1}, n2 = {n2}; total N = {n_total}). With an anticipated dropout "
                f"rate of {_fmt_pct(dropout)} ({_fmt_num(dropout)}), ceiling-adjusted enrolment "
                f"is {_arms_en(n1d, n2d)} (n1 = {n1d}, n2 = {n2d}; "
                f"total N = {n_total_d})."
            )
        elif design == "paired_means":
            body = (
                f", {clause}, the required sample size is {n1} matched pairs "
                f"(n1 = {n1}; total N = {n_total}). With an anticipated dropout rate of "
                f"{_fmt_pct(dropout)} ({_fmt_num(dropout)}), ceiling-adjusted enrolment is "
                f"{n1d} matched pairs (n1 = {n1d}; total N = {n_total_d})."
            )
        elif design == "two_proportions":
            body = (
                f", {clause}, the required sample size is {_arms_en(n1, n2)} "
                f"(n1 = {n1}, n2 = {n2}; total N = {n_total}). With an anticipated dropout "
                f"rate of {_fmt_pct(dropout)} ({_fmt_num(dropout)}), ceiling-adjusted enrolment "
                f"is {_arms_en(n1d, n2d)} (n1 = {n1d}, n2 = {n2d}; "
                f"total N = {n_total_d})."
            )
        elif design == "survival":
            if "required_events" in result:
                events = _format_count(result["required_events"], "required_events")
            else:
                events = None
            events_phrase = (
                f"requires {events} events, corresponding to {n1} participants in group 1 "
                f"and {n2} in group 2 (n1 = {n1}, n2 = {n2}; total N = {n_total})"
                if events is not None
                else f"requires {n1} participants in group 1 and {n2} in group 2 "
                f"(n1 = {n1}, n2 = {n2}; total N = {n_total})"
            )
            body = (
                f", {clause}, the Schoenfeld calculation {events_phrase}. With an anticipated "
                f"dropout rate of {_fmt_pct(dropout)} ({_fmt_num(dropout)}), ceiling-adjusted "
                f"enrolment is {n1d} participants in group 1 and {n2d} in group 2 "
                f"(n1 = {n1d}, n2 = {n2d}; total N = {n_total_d})."
            )
        else:  # single_proportion_ci
            body = (
                f" with {clause}, the required sample size is {n1} participants "
                f"(n1 = {n1}; total N = {n_total}). With an anticipated dropout rate of "
                f"{_fmt_pct(dropout)} ({_fmt_num(dropout)}), ceiling-adjusted enrolment is "
                f"{n1d} participants (n1 = {n1d}; total N = {n_total_d})."
            )
        return head + body + _t_test_note(result, lang) + _sparse_note(result, lang)

    # Chinese justification.
    if alpha is None or power is None:  # single_proportion_ci
        head = f"样本量估算依据：采用{formula_name}（方法：{method}）"
    else:
        sided = "双侧" if two_sided else "单侧"
        head = (
            f"样本量估算依据：采用{formula_name}（方法：{method}），{sided}检验，"
            f"显著性水平 α = {_fmt_num(alpha)}，检验效能 1 − β = {_fmt_num(power)}"
            f"（{_fmt_pct(power)}）"
        )
    if design in ("two_means", "two_proportions") and n1 != n2:
        # Same tokens as the survival paragraph, which already names both arms.
        body = (
            f"；设定{clause}，需第1组 {n1} 例、第2组 {n2} 例"
            f"（第1组 n1 = {n1}，第2组 n2 = {n2}；合计 N = {n_total}）。考虑 "
            f"{_fmt_pct(dropout)}（{_fmt_num(dropout)}）的失访率，按向上取整校正后第1组需纳入 "
            f"{n1d} 例、第2组 {n2d} 例（第1组 n1 = {n1d}，第2组 n2 = {n2d}；"
            f"合计 N = {n_total_d}）。"
        )
    elif design == "two_means":
        body = (
            f"；设定{clause}，每组需 {n1} 例（第1组 n1 = {n1}，第2组 n2 = {n2}；"
            f"合计 N = {n_total}）。考虑 {_fmt_pct(dropout)}（{_fmt_num(dropout)}）的失访率，"
            f"按向上取整校正后每组需纳入 {n1d} 例（第1组 n1 = {n1d}，第2组 n2 = {n2d}；"
            f"合计 N = {n_total_d}）。"
        )
    elif design == "paired_means":
        body = (
            f"；设定{clause}，需 {n1} 对配对样本（n1 = {n1}；合计 N = {n_total}）。"
            f"考虑 {_fmt_pct(dropout)}（{_fmt_num(dropout)}）的失访率，按向上取整校正后"
            f"需纳入 {n1d} 对（n1 = {n1d}；合计 N = {n_total_d}）。"
        )
    elif design == "two_proportions":
        body = (
            f"；设定{clause}，每组需 {n1} 例（第1组 n1 = {n1}，第2组 n2 = {n2}；"
            f"合计 N = {n_total}）。考虑 {_fmt_pct(dropout)}（{_fmt_num(dropout)}）的失访率，"
            f"按向上取整校正后每组需纳入 {n1d} 例（第1组 n1 = {n1d}，第2组 n2 = {n2d}；"
            f"合计 N = {n_total_d}）。"
        )
    elif design == "survival":
        if "required_events" in result:
            events = _format_count(result["required_events"], "required_events")
            events_phrase = (
                f"需观察到 {events} 个终点事件，对应第1组 {n1} 例、第2组 {n2} 例"
                f"（第1组 n1 = {n1}，第2组 n2 = {n2}；合计 N = {n_total}）"
            )
        else:
            events_phrase = (
                f"需第1组 {n1} 例、第2组 {n2} 例"
                f"（第1组 n1 = {n1}，第2组 n2 = {n2}；合计 N = {n_total}）"
            )
        body = (
            f"；设定{clause}，Schoenfeld 公式计算{events_phrase}。考虑 "
            f"{_fmt_pct(dropout)}（{_fmt_num(dropout)}）的失访率，按向上取整校正后第1组需纳入 "
            f"{n1d} 例、第2组 {n2d} 例（第1组 n1 = {n1d}，第2组 n2 = {n2d}；"
            f"合计 N = {n_total_d}）。"
        )
    else:  # single_proportion_ci
        body = (
            f"；设定{clause}，需 {n1} 例（n1 = {n1}；合计 N = {n_total}）。考虑 "
            f"{_fmt_pct(dropout)}（{_fmt_num(dropout)}）的失访率，按向上取整校正后需纳入 "
            f"{n1d} 例（n1 = {n1d}；合计 N = {n_total_d}）。"
        )
    return head + body + _t_test_note(result, lang) + _sparse_note(result, lang)
