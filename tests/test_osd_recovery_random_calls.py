"""A cell that draws unseeded random numbers cannot be replayed exactly."""

from __future__ import annotations

import pytest

from openai4s.server.recovery_recipe import _determinism_error


@pytest.mark.parametrize(
    "code",
    [
        "sub = df.sample(100)",
        "sub = df.groupby('arm').sample(n=5, random_state=None)",
        "a, b = train_test_split(X, test_size=0.2)",
        "km = sklearn.cluster.KMeans(3).fit(X)",
        "noise = torch.randn(5)",
    ],
)
def test_unseeded_python_calls_are_reported(code):
    assert _determinism_error(code, "python")


@pytest.mark.parametrize(
    "code",
    [
        "sub = df.sample(100, random_state=1)",
        "sub = frame.sample(5, seed=3)",
        "a, b = train_test_split(X, random_state=SEED)",
        "km = KMeans(3, **options)",
        "noise = torch.randn(5, generator=g)",
        "zeros = torch.zeros(5)",
        "sample(ids)",
        "x = df.mean()",
    ],
)
def test_seeded_and_ordinary_python_calls_are_not(code):
    assert _determinism_error(code, "python") is None


@pytest.mark.parametrize(
    "code, random",
    [
        ("x <- rbinom(10, 1, 0.5)", True),
        ("s <- dplyr::slice_sample(df, n = 5)", True),
        ("k <- kmeans(m, 3)\nset.seed(1)", True),
        ("set.seed(1)\nk <- kmeans(m, 3)", False),
        ("m <- mean(x)", False),
        ("p <- print(t(x))", False),
    ],
)
def test_r_calls(code, random):
    assert bool(_determinism_error(code, "r")) is random
