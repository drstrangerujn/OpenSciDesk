"""Sample sizes for the t-test that is actually run, next to the normal formula."""

from __future__ import annotations

import json
import time

import pytest

from openscidesk import sample_size as ss

# Reference sizes from G*Power / statsmodels (TTestIndPower, TTestPower),
# rounded up: (effect, alpha, power, two-sided) -> n per arm or pairs.
TWO_SAMPLE = [
    (0.2, 0.05, 0.80, True, 394),
    (0.5, 0.05, 0.80, True, 64),
    (0.5, 0.05, 0.90, True, 86),
    (0.8, 0.05, 0.80, True, 26),
    (1.0, 0.05, 0.80, True, 17),
    (1.5, 0.05, 0.80, True, 9),
    (0.5, 0.05, 0.80, False, 51),
    (1.0, 0.01, 0.90, True, 32),
]
PAIRED = [
    (0.3, 0.05, 0.80, True, 90),
    (0.5, 0.05, 0.80, True, 34),
    (0.8, 0.05, 0.80, True, 15),
    (1.0, 0.05, 0.90, True, 13),
    (0.5, 0.05, 0.80, False, 27),
]


@pytest.mark.parametrize(("effect", "alpha", "power", "two_sided", "expected"), TWO_SAMPLE)
def test_two_sample_t_test_size(effect, alpha, power, two_sided, expected):
    result = ss.sample_size_two_means(
        -effect * 3, 3.0, alpha=alpha, power=power, two_sided=two_sided
    )
    assert (result["t_test"]["n_group1"], result["t_test"]["n_group2"]) == (expected, expected)
    assert result["n_group1"] <= expected  # the published formula stays as it was


@pytest.mark.parametrize(("effect", "alpha", "power", "two_sided", "expected"), PAIRED)
def test_paired_t_test_size(effect, alpha, power, two_sided, expected):
    result = ss.sample_size_paired_means(
        effect, 1.0, alpha=alpha, power=power, two_sided=two_sided
    )
    assert (result["t_test"]["n_group1"], result["t_test"]["n_group2"]) == (expected, 0)


@pytest.mark.parametrize(
    ("alpha", "df", "two_sided", "expected"),
    [
        (0.05, 1, True, 12.7062047),
        (0.05, 10, True, 2.22813885),
        (0.05, 10, False, 1.81246112),
        (0.001, 30, True, 3.64595864),
        (0.05, 1e6, True, 1.95996636),
        (0.5, 7, False, 0.0),
    ],
)
def test_critical_values_match_the_t_table(alpha, df, two_sided, expected):
    assert ss._t_critical(alpha, float(df), two_sided) == pytest.approx(expected, abs=1e-6)


def test_without_an_effect_the_power_is_the_error_rate():
    for df in (1.0, 4.0, 60.0):
        assert ss._t_test_power(0.0, df, 0.05, True) == pytest.approx(0.05, abs=1e-4)


def test_a_small_study_is_told_how_much_power_it_loses():
    result = ss.sample_size_two_means(20.0, 10.0, dropout_rate=0.2)
    assert result["n_group1"] == 4 and result["t_test"]["n_group1"] == 6
    assert result["t_test"]["power_at_normal_n"] == pytest.approx(0.6570, abs=2e-4)
    assert result["t_test"]["n_total_with_dropout"] == 16
    json.dumps(result, allow_nan=False)


def test_unequal_arms_keep_the_ratio():
    refined = ss.sample_size_two_means(1.0, 1.0, ratio=2.0)["t_test"]
    assert refined["n_group2"] == 2 * refined["n_group1"]


def test_grant_text_states_both_numbers_only_when_they_differ():
    small = ss.sample_size_two_means(5.0, 10.0)
    english = ss.format_grant_justification(small, lang="en")
    assert "63 participants per group" in english
    assert "n1 = 64, n2 = 64 (total N = 128" in english
    assert "n1 = 64, n2 = 64, N = 128" in ss.format_grant_justification(small, lang="zh")
    pairs = ss.sample_size_paired_means(5.0, 10.0)
    assert "is n = 34 (total N = 34" in ss.format_grant_justification(pairs, lang="en")
    same = {**small, "t_test": {**small["t_test"], "n_total": small["n_total"]}}
    assert "noncentral" not in ss.format_grant_justification(same, lang="en")
    older = {key: value for key, value in small.items() if key != "t_test"}
    assert "noncentral" not in ss.format_grant_justification(older, lang="en")


def test_extreme_inputs_answer_quickly():
    started = time.perf_counter()
    assert "t_test" not in ss.sample_size_two_means(0.001, 1.0)
    for effect, alpha in ((1e6, 0.05), (50.0, 1e-9), (0.01, 0.05), (5.0, 1e-9)):
        ss.sample_size_two_means(effect, 1.0, alpha=alpha, power=0.99)
        ss.sample_size_paired_means(effect, 1.0, alpha=alpha, power=0.99)
    assert time.perf_counter() - started < 5


def test_continuity_corrected_second_arm_ignores_rounding_noise():
    """50 * 1.1 is 55.00000000000001 in floating point."""
    for p2 in (0.30, 0.35, 0.40, 0.45):
        for ratio in (1.1, 1.2, 1.4, 2.2):
            result = ss.sample_size_two_proportions(
                0.10, p2, ratio=ratio, continuity_correction=True
            )
            exact = -(-result["n_group1"] * round(ratio * 10) // 10)
            assert result["n_group2"] == exact
