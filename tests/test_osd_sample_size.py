"""Tests for the pure-stdlib clinical sample size module."""

from __future__ import annotations

import math

import pytest

from openscidesk import sample_size as ss


CANONICAL_QUANTILES = (
    (0.975, 1.959964),
    (0.80, 0.841621),
    (0.90, 1.281552),
    (0.995, 2.575829),
)

REQUIRED_RESULT_KEYS = {
    "method",
    "formula_name",
    "params",
    "n_group1",
    "n_group2",
    "n_total",
    "n_group1_with_dropout",
    "n_group2_with_dropout",
    "n_total_with_dropout",
}


@pytest.mark.parametrize(("p", "expected"), CANONICAL_QUANTILES)
def test_norm_ppf_canonical_quantiles(p: float, expected: float) -> None:
    assert ss.norm_ppf(p) == pytest.approx(expected, abs=1e-5)


@pytest.mark.parametrize("p", [0.001, 0.05, 0.25, 0.5, 0.75, 0.95, 0.999])
def test_norm_cdf_ppf_round_trip(p: float) -> None:
    z = ss.norm_ppf(p)
    assert ss.norm_cdf(z) == pytest.approx(p, abs=1e-9)


def test_norm_ppf_tail_accuracy_and_symmetry() -> None:
    for p in (1e-10, 1e-12, 1.0 - 1e-10, 1.0 - 1e-12):
        z = ss.norm_ppf(p)
        assert math.isfinite(z)
        assert ss.norm_cdf(z) == pytest.approx(p, rel=1e-6)

    lower = ss.norm_ppf(1e-10)
    upper = ss.norm_ppf(1.0 - 1e-10)
    assert lower < -6.0
    assert upper == pytest.approx(-lower, abs=1e-5)


def test_norm_cdf_basic_values() -> None:
    assert ss.norm_cdf(0.0) == pytest.approx(0.5, abs=1e-15)
    assert ss.norm_cdf(1.0) == pytest.approx(0.8413447460685429, abs=1e-12)
    assert ss.norm_cdf(-1.959964) == pytest.approx(0.025, abs=1e-5)


@pytest.mark.parametrize("bad", [True, False, "0.5", None, float("nan"), float("inf"), float("-inf")])
def test_norm_cdf_rejects_invalid_inputs(bad: object) -> None:
    with pytest.raises(ValueError):
        ss.norm_cdf(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad",
    [
        True,
        False,
        "0.5",
        None,
        0.0,
        1.0,
        -0.1,
        1.1,
        float("nan"),
        float("inf"),
        float("-inf"),
    ],
)
def test_norm_ppf_rejects_invalid_inputs(bad: object) -> None:
    with pytest.raises(ValueError):
        ss.norm_ppf(bad)  # type: ignore[arg-type]


def test_two_means_benchmark_standardized_effect_half() -> None:
    result = ss.sample_size_two_means(5.0, 10.0)
    assert REQUIRED_RESULT_KEYS <= result.keys()
    assert result["method"] == "two_means"
    assert result["n_group1"] == 63
    assert result["n_group2"] == 63
    assert result["n_total"] == 126
    assert result["n_group1_with_dropout"] == 63
    assert result["n_group2_with_dropout"] == 63
    assert result["n_total_with_dropout"] == 126
    assert result["params"]["mean_diff"] == 5.0
    assert result["params"]["sd"] == 10.0
    assert result["params"]["alpha"] == 0.05
    assert result["params"]["power"] == 0.80

    # Sign of the mean difference does not change the required sample size.
    mirrored = ss.sample_size_two_means(-5.0, 10.0)
    assert mirrored["n_group1"] == 63
    assert mirrored["n_group2"] == 63


def test_two_means_unequal_ratio_and_dropout() -> None:
    result = ss.sample_size_two_means(5.0, 10.0, ratio=2.0, dropout_rate=0.10)
    assert result["n_group1"] == 48
    assert result["n_group2"] == 96
    assert result["n_total"] == 144
    assert result["n_group2"] >= 2 * result["n_group1"]
    assert result["n_group1_with_dropout"] == math.ceil(48 / 0.9)
    assert result["n_group2_with_dropout"] == math.ceil(96 / 0.9)
    assert result["n_total_with_dropout"] == (
        result["n_group1_with_dropout"] + result["n_group2_with_dropout"]
    )
    assert result["n_total_with_dropout"] == 161
    assert result["params"]["ratio"] == 2.0
    assert result["params"]["dropout_rate"] == 0.10


def test_two_means_one_sided_and_higher_power() -> None:
    two_sided = ss.sample_size_two_means(5.0, 10.0, two_sided=True)
    one_sided = ss.sample_size_two_means(5.0, 10.0, two_sided=False)
    assert one_sided["n_group1"] < two_sided["n_group1"]
    assert one_sided["n_group1"] == 50

    higher_power = ss.sample_size_two_means(5.0, 10.0, power=0.90)
    assert higher_power["n_group1"] > two_sided["n_group1"]


def test_two_proportions_benchmark_and_continuity_correction() -> None:
    result = ss.sample_size_two_proportions(0.30, 0.50)
    assert REQUIRED_RESULT_KEYS <= result.keys()
    assert result["method"] == "two_proportions"
    assert result["n_group1"] == 93
    assert result["n_group2"] == 93
    assert result["n_total"] == 186
    assert result["params"]["p1"] == 0.30
    assert result["params"]["p2"] == 0.50
    assert result["params"]["continuity_correction"] is False

    corrected = ss.sample_size_two_proportions(0.30, 0.50, continuity_correction=True)
    # Hand-derived from Fleiss (1981) eq. 3.19 with n' = 93.00 per group:
    # 93.00/4 * (1 + sqrt(1 + 4/(93.00 * 0.20)))**2 = 102.76.
    assert corrected["n_group1"] == 103
    assert corrected["n_group2"] == 103
    assert corrected["n_total"] == 206
    assert corrected["n_group1"] > result["n_group1"]
    assert corrected["n_total"] > result["n_total"]
    assert corrected["params"]["continuity_correction"] is True
    assert "continuity correction" in corrected["formula_name"]


def _exact_yates_power(p1: float, p2: float, n1: int, n2: int) -> float:
    """Exact power of the two-sided 5% Yates chi-square by enumeration.

    Deliberately shares no code or formula with the module under test.
    """
    critical = 1.959963984540054**2

    def pmf(n: int, p: float) -> list[float]:
        return [
            math.exp(
                math.lgamma(n + 1)
                - math.lgamma(k + 1)
                - math.lgamma(n - k + 1)
                + k * math.log(p)
                + (n - k) * math.log(1.0 - p)
            )
            for k in range(n + 1)
        ]

    pmf1, pmf2 = pmf(n1, p1), pmf(n2, p2)
    total = n1 + n2
    power = 0.0
    for a, weight1 in enumerate(pmf1):
        for c, weight2 in enumerate(pmf2):
            events = a + c
            if events in (0, total):
                continue
            distance = max(0.0, abs(a * (n2 - c) - (n1 - a) * c) - total / 2.0)
            statistic = total * distance**2 / (n1 * n2 * events * (total - events))
            if statistic > critical:
                power += weight1 * weight2
    return power


@pytest.mark.parametrize(
    ("p1", "p2", "ratio", "expected"),
    [
        # Values computed by hand from Fleiss (1981) eq. 3.19.
        (0.60, 0.70, 1.0, (376, 376)),
        (0.10, 0.30, 1.0, (72, 72)),
        (0.30, 0.50, 2.0, (78, 156)),
        (0.05, 0.20, 3.0, (63, 189)),
        (0.40, 0.80, 0.5, (41, 21)),
    ],
)
def test_fleiss_correction_matches_equation_and_reaches_exact_power(
    p1: float, p2: float, ratio: float, expected: tuple[int, int]
) -> None:
    result = ss.sample_size_two_proportions(
        p1, p2, ratio=ratio, continuity_correction=True
    )
    assert (result["n_group1"], result["n_group2"]) == expected
    # The point of the correction: the *corrected* test must have >= 80% power.
    assert _exact_yates_power(p1, p2, *expected) >= 0.80


def test_fleiss_correction_is_invariant_to_swapping_groups() -> None:
    forward = ss.sample_size_two_proportions(
        0.30, 0.50, ratio=2.0, continuity_correction=True
    )
    swapped = ss.sample_size_two_proportions(
        0.50, 0.30, ratio=0.5, continuity_correction=True
    )
    assert abs(forward["n_total"] - swapped["n_total"]) <= 2


def test_two_proportions_unequal_ratio_dropout_and_one_sided() -> None:
    result = ss.sample_size_two_proportions(
        0.30, 0.50, ratio=2.0, dropout_rate=0.15
    )
    assert result["n_group2"] >= 2 * result["n_group1"]
    assert result["n_total"] == result["n_group1"] + result["n_group2"]
    assert result["n_group1_with_dropout"] == math.ceil(result["n_group1"] / 0.85)
    assert result["n_group2_with_dropout"] == math.ceil(result["n_group2"] / 0.85)
    assert result["n_total_with_dropout"] == (
        result["n_group1_with_dropout"] + result["n_group2_with_dropout"]
    )

    uncorrected = ss.sample_size_two_proportions(0.30, 0.50, ratio=2.0)
    corrected = ss.sample_size_two_proportions(
        0.30, 0.50, ratio=2.0, continuity_correction=True
    )
    assert corrected["n_group1"] > uncorrected["n_group1"]
    assert corrected["n_group2"] > uncorrected["n_group2"]
    assert corrected["n_total"] > uncorrected["n_total"]

    one_sided = ss.sample_size_two_proportions(0.30, 0.50, two_sided=False)
    assert one_sided["n_group1"] < ss.sample_size_two_proportions(0.30, 0.50)["n_group1"]


def test_paired_means_benchmark_and_dropout() -> None:
    result = ss.sample_size_paired_means(5.0, 10.0)
    assert REQUIRED_RESULT_KEYS <= result.keys()
    assert result["method"] == "paired_means"
    assert result["n_group1"] == 32
    assert result["n_group2"] == 0
    assert result["n_total"] == 32
    assert result["n_group2_with_dropout"] == 0
    assert result["n_total_with_dropout"] == 32
    assert result["params"]["sd_diff"] == 10.0

    with_dropout = ss.sample_size_paired_means(5.0, 10.0, dropout_rate=0.20)
    assert with_dropout["n_group1_with_dropout"] == 40
    assert with_dropout["n_group2_with_dropout"] == 0
    assert with_dropout["n_total_with_dropout"] == 40

    one_sided = ss.sample_size_paired_means(5.0, 10.0, two_sided=False)
    assert one_sided["n_group1"] < result["n_group1"]


def test_survival_schoenfeld_benchmark() -> None:
    result = ss.sample_size_survival_logrank(0.70, 0.50)
    assert REQUIRED_RESULT_KEYS <= result.keys()
    assert result["method"] == "survival_logrank"
    assert result["required_events"] == 247
    assert result["n_group1"] == 247
    assert result["n_group2"] == 247
    assert result["n_total"] == 494
    assert result["n_total_with_dropout"] == 494
    assert result["params"]["hr"] == 0.70
    assert result["params"]["event_prob"] == 0.50

    fewer_events = ss.sample_size_survival_logrank(0.70, 0.25)
    assert fewer_events["required_events"] == 247
    assert fewer_events["n_total"] == 988


def test_survival_unequal_ratio_and_dropout() -> None:
    result = ss.sample_size_survival_logrank(0.70, 0.50, ratio=2.0, dropout_rate=0.10)
    assert result["required_events"] == 278
    assert result["n_group1"] == 186
    assert result["n_group2"] == 372
    assert result["n_total"] == 558
    assert result["n_group2"] >= 2 * result["n_group1"]
    assert result["n_group1_with_dropout"] == math.ceil(186 / 0.90)
    assert result["n_group2_with_dropout"] == math.ceil(372 / 0.90)
    assert result["n_total_with_dropout"] == (
        result["n_group1_with_dropout"] + result["n_group2_with_dropout"]
    )


def test_single_proportion_ci_benchmark_and_dropout() -> None:
    result = ss.sample_size_single_proportion_ci(0.50, 0.05)
    assert REQUIRED_RESULT_KEYS <= result.keys()
    assert result["method"] == "single_proportion_ci"
    assert result["n_group1"] == 385
    assert result["n_group2"] == 0
    assert result["n_total"] == 385
    assert result["n_group2_with_dropout"] == 0
    assert result["n_total_with_dropout"] == 385
    assert result["params"]["expected_prop"] == 0.50
    assert result["params"]["half_width"] == 0.05
    assert result["params"]["confidence"] == 0.95

    with_dropout = ss.sample_size_single_proportion_ci(0.50, 0.05, dropout_rate=0.10)
    assert with_dropout["n_group1_with_dropout"] == 428
    assert with_dropout["n_total_with_dropout"] == 428

    wider = ss.sample_size_single_proportion_ci(0.50, 0.10)
    assert wider["n_total"] < result["n_total"]
    lower_conf = ss.sample_size_single_proportion_ci(0.50, 0.05, confidence=0.90)
    assert lower_conf["n_total"] < result["n_total"]


@pytest.mark.parametrize(
    ("kwargs", "call"),
    [
        ({"alpha": True}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"alpha": 0.0}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"alpha": 1.0}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"alpha": float("nan")}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"alpha": float("inf")}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"power": False}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"power": 0.0}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"power": 1.0}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"power": "0.8"}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"dropout_rate": True}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"dropout_rate": -0.1}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"dropout_rate": 1.0}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"dropout_rate": float("nan")}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"ratio": 0.0}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"ratio": -1.0}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"ratio": True}, lambda k: ss.sample_size_two_means(5, 10, **k)),
        ({"two_sided": 1}, lambda k: ss.sample_size_two_means(5, 10, **k)),
    ],
)
def test_two_means_invalid_inputs_raise(kwargs: dict, call) -> None:
    with pytest.raises(ValueError):
        call(kwargs)


@pytest.mark.parametrize(
    ("mean_diff", "sd"),
    [
        (0.0, 10.0),
        (5.0, 0.0),
        (5.0, -1.0),
        (True, 10.0),
        (float("nan"), 10.0),
        (float("inf"), 10.0),
        ("5", 10.0),
        (5.0, float("inf")),
        (5.0, None),
    ],
)
def test_two_means_positional_validation(mean_diff: object, sd: object) -> None:
    with pytest.raises(ValueError):
        ss.sample_size_two_means(mean_diff, sd)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        ((0.0, 0.5), {}),
        ((1.0, 0.5), {}),
        ((0.3, 0.3), {}),
        ((True, 0.5), {}),
        ((0.3, float("nan")), {}),
        ((0.3, 0.5), {"alpha": 1.0}),
        ((0.3, 0.5), {"power": 0.0}),
        ((0.3, 0.5), {"ratio": 0.0}),
        ((0.3, 0.5), {"dropout_rate": 1.0}),
        ((0.3, 0.5), {"two_sided": "yes"}),
        ((0.3, 0.5), {"continuity_correction": 1}),
    ],
)
def test_two_proportions_invalid_inputs_raise(args: tuple, kwargs: dict) -> None:
    with pytest.raises(ValueError):
        ss.sample_size_two_proportions(*args, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("args", "kwargs"),
    [
        ((0.0, 10.0), {}),
        ((5.0, 0.0), {}),
        ((5.0, -2.0), {}),
        ((True, 10.0), {}),
        ((5.0, float("nan")), {}),
        ((5.0, float("inf")), {}),
        ((5.0, 10.0), {"alpha": 0.0}),
        ((5.0, 10.0), {"power": 1.0}),
        ((5.0, 10.0), {"dropout_rate": 1.0}),
        ((5.0, 10.0), {"two_sided": "no"}),
    ],
)
def test_paired_means_validation(args: tuple, kwargs: dict) -> None:
    with pytest.raises(ValueError):
        ss.sample_size_paired_means(*args, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("hr", "event_prob", "extra"),
    [
        (0.0, 0.5, {}),
        (-0.7, 0.5, {}),
        (1.0, 0.5, {}),
        (0.7, 0.0, {}),
        (0.7, -0.1, {}),
        (0.7, 0.5, {"event_prob": 1.5}),
        (0.7, 0.5, {"event_prob": True}),
        (0.7, 0.5, {"ratio": 0.0}),
        (0.7, 0.5, {"alpha": float("nan")}),
        (0.7, 0.5, {"power": float("inf")}),
        (0.7, 0.5, {"dropout_rate": -0.01}),
        (0.7, 0.5, {"two_sided": 0}),
    ],
)
def test_survival_validation(hr: object, event_prob: object, extra: dict) -> None:
    if "event_prob" in extra:
        with pytest.raises(ValueError):
            ss.sample_size_survival_logrank(
                hr,
                extra["event_prob"],
                **{k: v for k, v in extra.items() if k != "event_prob"},
            )
    else:
        with pytest.raises(ValueError):
            ss.sample_size_survival_logrank(hr, event_prob, **extra)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("prop", "half_width", "extra"),
    [
        (0.0, 0.05, {}),
        (1.0, 0.05, {}),
        (0.5, 0.0, {}),
        (0.5, -0.05, {}),
        (True, 0.05, {}),
        (0.5, float("nan"), {}),
        (0.5, float("inf"), {}),
        (0.5, 0.05, {"confidence": 0.0}),
        (0.5, 0.05, {"confidence": 1.0}),
        (0.5, 0.05, {"confidence": True}),
        (0.5, 0.05, {"confidence": float("nan")}),
        (0.5, 0.05, {"dropout_rate": 1.0}),
        (0.5, 0.05, {"dropout_rate": float("inf")}),
    ],
)
def test_single_proportion_validation(prop: object, half_width: object, extra: dict) -> None:
    with pytest.raises(ValueError):
        ss.sample_size_single_proportion_ci(prop, half_width, **extra)  # type: ignore[arg-type]


def test_format_grant_justification_chinese_and_english() -> None:
    result = ss.sample_size_two_means(5.0, 10.0, dropout_rate=0.10)
    zh = ss.format_grant_justification(result, lang="zh")
    en = ss.format_grant_justification(result, lang="en")
    assert isinstance(zh, str) and isinstance(en, str)
    assert "样本量估算依据" in zh
    assert "双侧" in zh
    assert "Sample size justification" in en
    assert "two-sided" in en

    for text in (zh, en):
        assert "two_means" in text
        assert result["formula_name"] in text
        assert "0.05" in text
        assert "0.8" in text or "80%" in text
        assert "5" in text
        assert "10" in text
        assert "63" in text
        assert "126" in text
        assert "70" in text
        assert "140" in text
        assert "10%" in text or "0.1" in text


def test_format_grant_justification_covers_all_designs() -> None:
    results = [
        ss.sample_size_two_proportions(0.30, 0.50, dropout_rate=0.05),
        ss.sample_size_paired_means(5.0, 10.0, dropout_rate=0.10),
        ss.sample_size_survival_logrank(0.70, 0.50, dropout_rate=0.10),
        ss.sample_size_single_proportion_ci(0.50, 0.05, dropout_rate=0.10),
    ]
    for result in results:
        zh = ss.format_grant_justification(result, lang="zh")
        en = ss.format_grant_justification(result, lang="en")
        for text in (zh, en):
            assert result["method"] in text
            assert str(result["n_total"]) in text
            assert str(result["n_total_with_dropout"]) in text
            assert result["formula_name"] in text
        assert "样本量估算依据" in zh
        assert "Sample size justification" in en

    survival = ss.format_grant_justification(results[2], lang="en")
    assert "247" in survival
    assert "events" in survival
    assert "494" in survival


@pytest.mark.parametrize("bad_lang", ["fr", "ZH", "EN", "", None, 1, True])
def test_format_grant_justification_rejects_invalid_lang(bad_lang: object) -> None:
    result = ss.sample_size_two_means(5.0, 10.0)
    with pytest.raises(ValueError):
        ss.format_grant_justification(result, lang=bad_lang)  # type: ignore[arg-type]


def test_format_grant_justification_rejects_malformed_result() -> None:
    valid = ss.sample_size_two_means(5.0, 10.0)

    with pytest.raises(ValueError):
        ss.format_grant_justification([])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ss.format_grant_justification({})  # type: ignore[arg-type]

    for key in REQUIRED_RESULT_KEYS:
        broken = dict(valid)
        broken.pop(key)
        with pytest.raises(ValueError):
            ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["params"] = "not-a-dict"
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["method"] = ""
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["n_total"] = 125
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["n_group1"] = -1
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["n_group1"] = True
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["n_total_with_dropout"] = 999
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["params"] = dict(valid["params"], dropout_rate=0.20)
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["params"] = dict(valid["params"], alpha=1.0)
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["params"] = {"mean_diff": 5.0, "sd": 10.0}
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)

    broken = dict(valid)
    broken["method"] = "unknown_method"
    broken["params"] = {}
    with pytest.raises(ValueError):
        ss.format_grant_justification(broken)


def test_format_grant_justification_survival_without_optional_events_field() -> None:
    result = ss.sample_size_survival_logrank(0.70, 0.50)
    result.pop("required_events")
    en = ss.format_grant_justification(result, lang="en")
    zh = ss.format_grant_justification(result, lang="zh")
    assert "247" in en
    assert "494" in en
    assert "247" in zh
    assert "494" in zh


def test_dropout_inflation_is_exact_for_whole_percentages() -> None:
    # Integer arithmetic is the reference: ceil(100 n / (100 - d)).
    for percent in range(0, 100):
        for n in range(1, 400):
            assert ss._inflate(n, percent / 100) == -(-100 * n // (100 - percent))


@pytest.mark.parametrize("ratio", [0.1, 0.2, 0.7, 1.1, 1.4, 2.3])
def test_group_two_is_the_exact_ceiling_of_the_ratio(ratio: float) -> None:
    tenths = round(ratio * 10)
    for sd in range(5, 60):
        result = ss.sample_size_two_means(5.0, float(sd), ratio=ratio)
        assert result["n_group2"] == max(2, -(-result["n_group1"] * tenths // 10))


def test_extremely_small_alpha_uses_the_lower_tail() -> None:
    # scipy.stats.norm.isf(5e-18) = 8.573944; 1 - alpha/2 rounds to 1.0 here.
    result = ss.sample_size_two_means(5.0, 10.0, alpha=1e-17)
    assert result["n_group1"] == math.ceil(2 * (8.573944 + 0.841621) ** 2 * 4)


@pytest.mark.parametrize(
    "call",
    [
        lambda: ss.sample_size_two_means(5, 10, power=0.001),
        lambda: ss.sample_size_paired_means(5, 10, power=0.02),
        lambda: ss.sample_size_two_proportions(0.3, 0.5, power=0.02),
        lambda: ss.sample_size_survival_logrank(0.7, 0.5, power=0.02),
    ],
)
def test_power_below_the_false_positive_rate_is_rejected(call) -> None:
    with pytest.raises(ValueError, match="power is too low"):
        call()


def test_smaller_power_never_needs_a_larger_sample() -> None:
    sizes = [
        ss.sample_size_two_means(5, 10, power=p / 100)["n_group1"]
        for p in range(5, 100)
    ]
    assert sizes == sorted(sizes)


def test_mean_comparisons_need_two_observations_per_arm() -> None:
    huge = ss.sample_size_two_means(500, 10, ratio=0.1)
    assert (huge["n_group1"], huge["n_group2"]) == (2, 2)
    assert ss.sample_size_paired_means(500, 10)["n_group1"] == 2


@pytest.mark.parametrize(
    "call",
    [
        lambda: ss.sample_size_two_means(1e-200, 1),
        lambda: ss.sample_size_single_proportion_ci(0.3, 1e-170),
    ],
)
def test_vanishing_effects_raise_a_handled_error(call) -> None:
    # The HTTP route maps these two to 400; ZeroDivisionError became a 500.
    with pytest.raises((ValueError, OverflowError)):
        call()


@pytest.mark.parametrize("ratio", [2.0, 0.5])
def test_unequal_allocation_is_not_described_as_per_group(ratio: float) -> None:
    for result in (
        ss.sample_size_two_means(5, 10, ratio=ratio, dropout_rate=0.1),
        ss.sample_size_two_proportions(0.3, 0.5, ratio=ratio, dropout_rate=0.1),
    ):
        n1, n2 = result["n_group1"], result["n_group2"]
        n1d, n2d = result["n_group1_with_dropout"], result["n_group2_with_dropout"]
        en = ss.format_grant_justification(result, lang="en")
        assert "per group" not in en
        assert f"{n1} participants in group 1 and {n2} in group 2" in en
        assert f"{n1d} participants in group 1 and {n2d} in group 2" in en
        # "，每组需" is the per-group phrase that opens the equal-arm text.
        zh = ss.format_grant_justification(result, lang="zh")
        assert "，每组需" not in zh
        for count in (n1, n2, n1d, n2d, result["n_total"]):
            assert str(count) in zh

    equal = ss.sample_size_two_means(5, 10)
    assert "63 participants per group" in ss.format_grant_justification(equal, lang="en")
