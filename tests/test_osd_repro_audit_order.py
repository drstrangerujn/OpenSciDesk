"""Import aliases, seed order and multi-line R strings in the script auditor."""

from __future__ import annotations

import time

import pytest

from openscidesk import repro_audit as ra


def _lines(source: str, language: str = "python", code: str = "missing_random_seed") -> list[int]:
    result = ra.audit_script(source, language=language)
    return [item["line"] for item in result["findings"] if item["code"] == code]


@pytest.mark.parametrize(
    "source",
    [
        "import numpy as np_alt\nx = np_alt.random.rand(3)\n",
        "import numpy.random as npr\nx = npr.normal(size=3)\n",
        "from numpy import random\nx = random.normal(size=3)\n",
        "from numpy.random import normal as draw\nx = draw(size=3)\n",
        "from random import shuffle\nshuffle(items)\n",
        "import random as rnd\nx = rnd.random()\n",
        "from torch import randn\nx = randn(3)\n",
        "from sklearn.model_selection import train_test_split as split\na, b = split(X)\n",
        "import scanpy\nscanpy.tl.umap(adata, random_state=None)\n",
    ],
)
def test_draws_through_an_import_alias_are_found(source):
    assert _lines(source) == [2]


@pytest.mark.parametrize(
    "source",
    [
        "import numpy as xp\nxp.random.seed(1)\nx = xp.random.rand(3)\n",
        "import numpy as np\nfrom numpy.random import seed\nseed(1)\nx = np.random.rand(3)\n",
        "from numpy import random\nrandom.seed(1)\nx = random.normal()\n",
        # Not NumPy's global generator, whatever it is called.
        "import jax.numpy as np\nx = np.random.normal(key)\n",
        "from mylab import random\nx = random.normal()\n",
        "import os.path\nx = os.path.join('a', 'b')\n",
    ],
)
def test_aliased_seeds_count_and_lookalikes_do_not(source):
    assert _lines(source) == []


def test_a_seed_for_another_generator_behind_an_alias_does_not_help():
    # ``random`` is NumPy's here, so the standard library stays unseeded.
    source = "from numpy import random\nimport random as std\nrandom.seed(1)\nx = std.random()\n"
    assert _lines(source) == [4]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("import numpy as np\nx = np.random.rand(3)\nnp.random.seed(1)\n", [2]),
        ("import random\na = random.random()\nrandom.seed(1)\nb = random.random()\n", [2]),
        ("import random\nx = random.random(); random.seed(1)\n", [2]),
        ("import random\ndef f():\n    x = random.random()\n    random.seed(1)\n", [3]),
        # A function body runs when it is called, which source order does not tell.
        ("import random\ndef f():\n    return random.random()\nrandom.seed(1)\nf()\n", []),
        ("import random\ndef fix():\n    random.seed(1)\nfix()\nx = random.random()\n", []),
        ("import random\nf = lambda: random.random()\nrandom.seed(1)\nf()\n", []),
        ("import random\nif True:\n    random.seed(1)\nx = random.random()\n", []),
    ],
)
def test_python_seed_must_come_before_the_draw(source, expected):
    assert _lines(source) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("x <- rnorm(10)\nset.seed(1)\n", [1]),
        ("x <- rnorm(10)\nset.seed(1)\ny <- runif(3)\n", [1]),
        ("f <- function(n) {\n  rnorm(n)\n}\nset.seed(1)\nf(3)\n", []),
        ("f <- function(n) rnorm(n)\nset.seed(1)\nf(3)\n", []),
        ("f <- \\(n) rnorm(n)\nset.seed(1)\nf(3)\n", []),
        ("go <- function() { set.seed(1) }\ngo()\nx <- rnorm(3)\n", []),
        ("f <- function(n) {\n  n\n}\nx <- rnorm(3)\nset.seed(1)\n", [4]),
    ],
)
def test_r_seed_must_come_before_the_draw(source, expected):
    assert _lines(source, "r") == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('note <- "first line\nx <- rnorm(10)\nlast"\n', []),
        ('note <- "first line\nset.seed(1)"\nx <- rnorm(10)\n', [3]),
        ('note <- r"(it\'s "quoted" # here\nrnorm(1))"\n', []),
        ('note <- R"--[a ]" b\nrnorm(1)]--"\nx <- rnorm(1)\n', [3]),
        ("d$`patient's age` <- 1\nx <- rnorm(10)\n", [2]),
        ('a <- "x\\\\"\nx <- rnorm(10)\n', [2]),
        ('a <- "x\\\nrnorm(1)"\n', []),
        ('bar"(1)\n', []),
        # An unterminated quote must not hide the rest of the script.
        ('a <- "oops\nx <- rnorm(10)\n', [2]),
    ],
)
def test_r_strings_may_span_lines(source, expected):
    assert _lines(source, "r") == expected


def test_paths_and_claims_inside_a_multiline_string_keep_their_line():
    source = 'cfg <- "\n/home/researcher/data.csv\n"\n'
    assert _lines(source, "r", "hardcoded_absolute_path") == [2]
    claim = '# cross-sectional\ntxt <- "a\nproves causality"\n'
    assert _lines(claim, "r", "cross_sectional_causal_claim") == [3]


def test_long_scripts_stay_fast():
    r_source = "f <- function(n) {\n  rnorm(n)\n}\n" * 3000 + "set.seed(1)\n"
    py_source = "import random\n" + "def f():\n    random.random()\n" * 3000 + "random.seed(1)\n"
    started = time.perf_counter()
    assert _lines(r_source, "r") == [] and _lines(py_source) == []
    assert time.perf_counter() - started < 5
