"""Tests for the pure-stdlib reproducibility and scientific-rigor auditor."""

from __future__ import annotations

import time

import pytest

from openscidesk import repro_audit as ra

RESULT_KEYS = {
    "ok",
    "language",
    "filename",
    "score",
    "summary_zh",
    "summary_en",
    "findings",
}

FINDING_KEYS = {
    "code",
    "severity",
    "line",
    "excerpt",
    "message_zh",
    "message_en",
    "fix_zh",
    "fix_en",
}

CLEAN_PYTHON = (
    "import random\n"
    "import numpy as np\n"
    "import matplotlib.pyplot as plt\n"
    "random.seed(42)\n"
    "np.random.seed(42)\n"
    "plt.rcParams['pdf.fonttype'] = 42\n"
    "plt.rcParams['svg.fonttype'] = 'none'\n"
    "x = random.random()\n"
    "df = df.dropna()\n"
    "print('rows', len(df))\n"
    "plt.savefig('figure.pdf')\n"
    "plt.savefig('figure.svg')\n"
    "print('p < 0.05, OR = 1.8, 95% CI [1.2, 2.7]')\n"
    "# cross-sectional design notes only\n"
)

CLEAN_R = (
    "set.seed(42)\n"
    "x <- rnorm(10)\n"
    "df <- data.frame(x = x)\n"
    "df <- na.omit(df)\n"
    'cat(nrow(df), "\\n")\n'
    'pdf("figure.pdf", useDingbats = FALSE)\n'
    'cat("p < 0.05, OR = 1.8, 95% CI [1.2, 2.7]\\n")\n'
    "# cross-sectional design notes only\n"
)


def assert_result_schema(result: dict, language: str, filename: str) -> None:
    assert set(result) == RESULT_KEYS
    assert result["language"] == language
    assert result["filename"] == filename
    assert isinstance(result["ok"], bool)
    assert isinstance(result["score"], int)
    assert 0 <= result["score"] <= 100
    assert isinstance(result["summary_zh"], str) and result["summary_zh"]
    assert isinstance(result["summary_en"], str) and result["summary_en"]
    assert isinstance(result["findings"], list)
    for finding in result["findings"]:
        assert set(finding) == FINDING_KEYS
        assert isinstance(finding["code"], str) and finding["code"]
        assert finding["severity"] in {"high", "medium", "low"}
        assert isinstance(finding["line"], int) and finding["line"] >= 1
        assert isinstance(finding["excerpt"], str)
        for key in ("message_zh", "message_en", "fix_zh", "fix_en"):
            assert isinstance(finding[key], str)
            assert finding[key].strip()


def findings_by_code(result: dict, code: str) -> list[dict]:
    return [f for f in result["findings"] if f["code"] == code]


def test_clean_python_script_scores_100() -> None:
    result = ra.audit_python_script(CLEAN_PYTHON)
    assert_result_schema(result, "python", "analysis.py")
    assert result["ok"] is True
    assert result["score"] == 100
    assert result["findings"] == []


def test_clean_r_script_scores_100() -> None:
    result = ra.audit_r_script(CLEAN_R)
    assert_result_schema(result, "r", "analysis.R")
    assert result["ok"] is True
    assert result["score"] == 100
    assert result["findings"] == []


@pytest.mark.parametrize(
    "source",
    [
        "import random\nx = random.random()\n",
        "import random\nx = random.choice([1, 2, 3])\n",
        "import numpy as np\nx = np.random.rand(3)\n",
        "import numpy as np\nrng = np.random.default_rng()\n",
        "from sklearn.model_selection import train_test_split\n"
        "Xa, Xb = train_test_split(X, y)\n",
        "from sklearn.model_selection import KFold\nkf = KFold(n_splits=5, shuffle=True)\n",
        "from sklearn.model_selection import StratifiedKFold\n"
        "kf = StratifiedKFold(n_splits=5, shuffle=True)\n",
        "from umap import UMAP\nreducer = UMAP()\n",
        "from sklearn.manifold import TSNE\nembedding = TSNE()\n",
        "import torch\nnoise = torch.randn(3)\n",
        "import torch\nnoise = torch.rand(3)\n",
        "import scanpy as sc\nsc.tl.umap(adata, random_state=None)\n",
        "import scanpy as sc\nsc.tl.leiden(adata, random_state=None)\n",
    ],
)
def test_python_missing_random_seed(source: str) -> None:
    result = ra.audit_python_script(source)
    findings = findings_by_code(result, "missing_random_seed")
    assert len(findings) == 1
    finding = findings[0]
    assert finding["severity"] == "high"
    assert finding["line"] == 2
    assert "随机" in finding["message_zh"]
    assert "seed" in finding["message_en"].lower()
    assert finding["fix_zh"] and finding["fix_en"]
    assert result["ok"] is False
    assert result["score"] == 75
    assert_result_schema(result, "python", "analysis.py")


@pytest.mark.parametrize(
    "source",
    [
        "import random\nrandom.seed(7)\nx = random.random()\n",
        "import numpy as np\nnp.random.seed(7)\nx = np.random.rand(3)\n",
        "import numpy as np\nrng = np.random.default_rng(7)\n"
        "x = rng.random(3)\n",
        "import numpy as np\n"
        "rng = np.random.default_rng(seed=7)\nx = rng.random(3)\n",
        "from sklearn.model_selection import train_test_split\n"
        "Xa, Xb = train_test_split(X, y, random_state=42)\n",
        "from umap import UMAP\nreducer = UMAP(random_state=0)\n",
        "import torch\ntorch.manual_seed(0)\nx = torch.randn(2)\n",
        "from seed_utils import seed_everything\nseed_everything(42)\n"
        "x = random.random()\n",
    ],
)
def test_python_seeded_calls_are_clean(source: str) -> None:
    result = ra.audit_python_script(source)
    assert result["findings"] == []
    assert result["score"] == 100
    assert result["ok"] is True


@pytest.mark.parametrize(
    ("source", "expected_line"),
    [
        ('p = "/home/researcher/data.csv"\n', 1),
        ('p = "/Users/researcher/data.csv"\n', 1),
        ('p = "/root/research/data.csv"\n', 1),
        ('p = "C:/Users/researcher/data.csv"\n', 1),
        ('raw = r"C:\\Users\\researcher\\data.csv"\n', 1),
        (
            "import pandas as pd\n"
            'raw = pd.read_csv("/home/researcher/data.csv")\n',
            2,
        ),
    ],
)
def test_python_hardcoded_absolute_path(
    source: str, expected_line: int
) -> None:
    result = ra.audit_python_script(source)
    findings = findings_by_code(result, "hardcoded_absolute_path")
    assert len(findings) == 1
    assert findings[0]["severity"] == "medium"
    assert findings[0]["line"] == expected_line
    assert "路径" in findings[0]["message_zh"]
    assert "path" in findings[0]["message_en"].lower()
    assert result["ok"] is True
    assert result["score"] == 85


@pytest.mark.parametrize(
    "source",
    [
        'url = "https://example.com/home/researcher/data.csv"\n',
        'url = "http://example.com/Users/researcher/data.csv"\n',
        "# /home/researcher/data.csv in a comment\np = 1\n",
        '"""Example docs referencing /home/researcher/data.csv"""\np = 1\n',
    ],
)
def test_python_path_negatives_ignore_urls_and_docs(source: str) -> None:
    result = ra.audit_python_script(source)
    assert findings_by_code(result, "hardcoded_absolute_path") == []
    assert result["score"] == 100


def test_python_pdf_svg_font_embedding() -> None:
    pdf_source = (
        "import matplotlib.pyplot as plt\n"
        'plt.savefig("figure.pdf")\n'
    )
    result = ra.audit_python_script(pdf_source)
    findings = findings_by_code(result, "pdf_svg_font_embedding")
    assert len(findings) == 1
    assert findings[0]["severity"] == "medium"
    assert findings[0]["line"] == 2
    assert "字体" in findings[0]["message_zh"]
    assert "font" in findings[0]["message_en"].lower()
    assert result["score"] == 85

    svg_source = (
        "import matplotlib.pyplot as plt\n"
        'plt.savefig("figure.svg")\n'
    )
    svg_result = ra.audit_python_script(svg_source)
    svg_findings = findings_by_code(svg_result, "pdf_svg_font_embedding")
    assert len(svg_findings) == 1
    assert svg_findings[0]["line"] == 2

    format_source = 'plt.savefig("figure", format="pdf")\n'
    format_result = ra.audit_python_script(format_source)
    assert len(findings_by_code(format_result, "pdf_svg_font_embedding")) == 1


def test_python_pdf_font_negatives() -> None:
    sources = [
        'plt.rcParams["pdf.fonttype"] = 42\nplt.savefig("figure.pdf")\n',
        'plt.rcParams["svg.fonttype"] = "none"\nplt.savefig("figure.svg")\n',
        'import matplotlib as mpl\n'
        'mpl.rcParams.update({"pdf.fonttype": 42, '
        '"svg.fonttype": "none"})\n'
        'plt.savefig("figure.pdf")\nplt.savefig("figure.svg")\n',
        'plt.rc("pdf", fonttype=42)\nplt.rc("svg", fonttype="none")\n'
        'plt.savefig("figure.pdf")\nplt.savefig("figure.svg")\n',
        'plt.savefig("figure.png")\n',
    ]
    for source in sources:
        result = ra.audit_python_script(source)
        assert findings_by_code(result, "pdf_svg_font_embedding") == []
        assert result["score"] == 100

    partial = (
        'plt.rcParams["svg.fonttype"] = "none"\n'
        'plt.savefig("figure.pdf")\n'
    )
    assert (
        len(
            findings_by_code(
                ra.audit_python_script(partial), "pdf_svg_font_embedding"
            )
        )
        == 1
    )


def test_python_silent_row_drop() -> None:
    source = "import pandas as pd\ndf = df.dropna()\n"
    result = ra.audit_python_script(source)
    findings = findings_by_code(result, "silent_row_drop")
    assert len(findings) == 1
    assert findings[0]["severity"] == "medium"
    assert findings[0]["line"] == 2
    assert "删行" in findings[0]["message_zh"]
    assert "row" in findings[0]["message_en"].lower()
    assert result["ok"] is True
    assert result["score"] == 85


def test_python_dropna_negatives() -> None:
    sources = [
        "df = df.dropna()\nprint(len(df))\n",
        "df = df.dropna()\nprint(df.shape)\n",
        "import logging\n"
        "logging.info('kept rows %d', len(df))\ndf = df.dropna()\n",
        "# audit: dropped 3 rows\ndf = df.dropna()\n",
        "# dropped 2 rows\ndf = df.dropna()\n",
        "import warnings\nwarnings.warn('rows dropped')\ndf = df.dropna()\n",
    ]
    for source in sources:
        result = ra.audit_python_script(source)
        assert findings_by_code(result, "silent_row_drop") == []
        assert result["score"] == 100


def test_python_dropna_window_is_three_lines() -> None:
    near = "df = df.dropna()\na = 1\nb = 2\nprint(len(df))\n"
    assert findings_by_code(ra.audit_python_script(near), "silent_row_drop") == []
    far = "df = df.dropna()\na = 1\nb = 2\nc = 3\nprint(len(df))\n"
    assert (
        len(findings_by_code(ra.audit_python_script(far), "silent_row_drop"))
        == 1
    )


@pytest.mark.parametrize(
    "source",
    [
        'print("p < 0.05")\n',
        'print("p<0.05")\n',
        'print("p = 0.0")\n',
        'import logging\nlogging.info("p = 0.0")\n',
        'label = "p < 0.05 显著"\n',
        'print("p < .05")\n',
    ],
)
def test_python_bare_pvalue_threshold(source: str) -> None:
    result = ra.audit_python_script(source)
    findings = findings_by_code(result, "bare_pvalue_threshold")
    assert len(findings) == 1
    assert findings[0]["severity"] == "low"
    assert "p" in findings[0]["message_en"].lower()
    assert "效应量" in findings[0]["message_zh"]
    assert result["ok"] is True
    assert result["score"] == 95


@pytest.mark.parametrize(
    "source",
    [
        'print("p < 0.05, 95% CI [1.1, 2.2]")\n',
        'print("p < 0.05, OR = 2.1")\n',
        'print("p < 0.05, HR = 0.7")\n',
        'print("p = 0.0, effect size = 0.8")\n',
        'effect = 0.5\nprint("p < 0.05")\n',
        'print("p < 0.05", "beta = 0.3")\n',
        'print("p < 0.05, 效应量 0.8")\n',
        "# p < 0.05 in a comment\nx = 1\n",
        "if p < 0.05:\n    x = 1\n",
    ],
)
def test_python_pvalue_negatives(source: str) -> None:
    result = ra.audit_python_script(source)
    assert findings_by_code(result, "bare_pvalue_threshold") == []
    assert result["score"] == 100


@pytest.mark.parametrize(
    ("source", "expected_line"),
    [
        (
            "# cross-sectional survey\n"
            'print("This result proves causality")\n',
            2,
        ),
        ('# cross-sectional\n# causal driver identified\n', 2),
        ('# cross-sectional\nprint("result.proved causality")\n', 2),
        ('# 横截面设计\nprint("结果证明因果")\n', 2),
        ('# 横截面\nprint("结果证明了因果")\n', 2),
        ('# 横截面\nprint("这是因果驱动因素")\n', 2),
    ],
)
def test_python_cross_sectional_causal_claim(
    source: str, expected_line: int
) -> None:
    result = ra.audit_python_script(source)
    findings = findings_by_code(result, "cross_sectional_causal_claim")
    assert len(findings) == 1
    assert findings[0]["severity"] == "high"
    assert findings[0]["line"] == expected_line
    assert "横截面" in findings[0]["message_zh"]
    assert "cross-sectional" in findings[0]["message_en"].lower()
    assert result["ok"] is False
    assert result["score"] == 75


@pytest.mark.parametrize(
    "source",
    [
        '# cross-sectional survey\nprint("associated with outcome")\n',
        '# This proves causality without a design mention\nx = 1\n',
        '# 横截面研究\nprint("与结局相关")\n',
        'print("证明因果")\nx = 1\n',
    ],
)
def test_python_causal_negatives(source: str) -> None:
    result = ra.audit_python_script(source)
    assert findings_by_code(result, "cross_sectional_causal_claim") == []
    assert result["score"] == 100


def test_python_syntax_error_returns_structured_result() -> None:
    source = "x = 1\ny = 2\ndef broken(:\n    pass\n"
    result = ra.audit_python_script(source, filename="broken.py")
    assert_result_schema(result, "python", "broken.py")
    assert result["ok"] is False
    assert result["score"] == 0
    findings = findings_by_code(result, "syntax_error")
    assert len(findings) == 1
    assert findings[0]["severity"] == "high"
    assert findings[0]["line"] == 3
    assert "语法" in findings[0]["message_zh"]
    assert "syntax" in findings[0]["message_en"].lower()
    assert findings[0]["excerpt"] == "def broken(:"


@pytest.mark.parametrize(
    "call",
    ["sample(1:10)", "rnorm(10)", "runif(5)", "rbinom(1, 10, 0.5)"],
)
def test_r_missing_random_seed_primitive(call: str) -> None:
    result = ra.audit_r_script(f"x <- {call}\n")
    findings = findings_by_code(result, "missing_random_seed")
    assert len(findings) == 1
    assert findings[0]["severity"] == "high"
    assert findings[0]["line"] == 1
    assert "随机" in findings[0]["message_zh"]
    assert "seed" in findings[0]["message_en"].lower()
    assert result["ok"] is False
    assert result["score"] == 75
    assert_result_schema(result, "r", "analysis.R")


@pytest.mark.parametrize(
    "call",
    [
        "kmeans(x, 3)",
    ],
)
def test_r_missing_random_seed_bioconductor(call: str) -> None:
    result = ra.audit_r_script(f"out <- {call}\n")
    findings = findings_by_code(result, "missing_random_seed")
    assert len(findings) == 1
    assert findings[0]["severity"] == "high"
    assert findings[0]["line"] == 1
    assert result["score"] == 75


@pytest.mark.parametrize(
    "source",
    [
        "set.seed(42)\nx <- rnorm(10)\n",
        "set.seed(1)\nx <- sample(1:10)\n",
        "# x <- rnorm(10)\nx <- 1\n",
        'x <- "sample(1:10)"\n',
    ],
)
def test_r_seeded_calls_and_mentions_are_clean(source: str) -> None:
    result = ra.audit_r_script(source)
    assert result["findings"] == []
    assert result["score"] == 100
    assert result["ok"] is True


@pytest.mark.parametrize(
    "source",
    [
        'setwd("data")\n',
        'x <- read.csv("C:/Users/researcher/data.csv")\n',
        r'x <- read.csv("C:\\Users\\researcher\\data.csv")' + "\n",
        'x <- "/Users/researcher/data.csv"\n',
        'x <- "/home/researcher/data.csv"\n',
        'x <- "/root/research/data.csv"\n',
    ],
)
def test_r_hardcoded_absolute_path(source: str) -> None:
    result = ra.audit_r_script(source)
    findings = findings_by_code(result, "hardcoded_absolute_path")
    assert len(findings) == 1
    assert findings[0]["severity"] == "medium"
    assert findings[0]["line"] == 1
    assert "路径" in findings[0]["message_zh"]
    assert "path" in findings[0]["message_en"].lower()
    assert result["ok"] is True
    assert result["score"] == 85


@pytest.mark.parametrize(
    "source",
    [
        'x <- "https://example.com/home/researcher/data.csv"\n',
        '# setwd("C:/Users/researcher")\n',
        'x <- "setwd(data)"\n',
        "# /root/research/data.csv\nx <- 1\n",
    ],
)
def test_r_path_negatives(source: str) -> None:
    result = ra.audit_r_script(source)
    assert findings_by_code(result, "hardcoded_absolute_path") == []
    assert result["score"] == 100


@pytest.mark.parametrize(
    "source",
    [
        "df <- na.omit(df)\n",
        "df <- tidyr::drop_na(df)\n",
    ],
)
def test_r_silent_row_drop(source: str) -> None:
    result = ra.audit_r_script(source)
    findings = findings_by_code(result, "silent_row_drop")
    assert len(findings) == 1
    assert findings[0]["severity"] == "medium"
    assert findings[0]["line"] == 1
    assert "删行" in findings[0]["message_zh"]
    assert "row" in findings[0]["message_en"].lower()
    assert result["ok"] is True
    assert result["score"] == 85


@pytest.mark.parametrize(
    "source",
    [
        'df <- na.omit(df)\ncat(nrow(df), "\\n")\n',
        "df <- drop_na(df)\nprint(dim(df))\n",
        'df <- na.omit(df)\nmessage("kept rows")\n',
        "df <- na.omit(df)\nprint(df)\n",
        'df <- na.omit(df)\nsprintf("rows %d", 3)\n',
    ],
)
def test_r_drop_negatives(source: str) -> None:
    result = ra.audit_r_script(source)
    assert findings_by_code(result, "silent_row_drop") == []
    assert result["score"] == 100


def test_r_pdf_font_dingbats() -> None:
    source = 'pdf("figure.pdf")\nplot(1:10)\ndev.off()\n'
    result = ra.audit_r_script(source)
    findings = findings_by_code(result, "pdf_font_dingbats")
    assert len(findings) == 1
    assert findings[0]["severity"] == "low"
    assert findings[0]["line"] == 1
    assert "Dingbats" in findings[0]["message_zh"]
    assert "Dingbats" in findings[0]["message_en"]
    assert result["ok"] is True
    assert result["score"] == 95

    true_source = 'pdf("figure.pdf", useDingbats = TRUE)\n'
    assert (
        len(
            findings_by_code(
                ra.audit_r_script(true_source), "pdf_font_dingbats"
            )
        )
        == 1
    )

    multiline = 'pdf("figure.pdf",\n    width = 7)\n'
    multiline_findings = findings_by_code(
        ra.audit_r_script(multiline), "pdf_font_dingbats"
    )
    assert len(multiline_findings) == 1
    assert multiline_findings[0]["line"] == 1


@pytest.mark.parametrize(
    "source",
    [
        'pdf("figure.pdf", useDingbats = FALSE)\n',
        'pdf("figure.pdf", useDingbats=FALSE)\n',
        'pdf("figure.pdf", useDingbats=F)\n',
        'pdf("figure.pdf",\n    width = 7,\n    useDingbats = FALSE)\n',
        'png("figure.png")\n',
        '# pdf("figure.pdf")\n',
        'x <- "pdf(\\"figure.pdf\\")"\n',
    ],
)
def test_r_pdf_font_negatives(source: str) -> None:
    result = ra.audit_r_script(source)
    assert findings_by_code(result, "pdf_font_dingbats") == []
    assert result["score"] == 100


@pytest.mark.parametrize(
    "source",
    [
        'print("p < 0.05")\n',
        'cat("p<0.05\\n")\n',
        'message("p = 0.0")\n',
        'cat(sprintf("p = 0.0"))\n',
        'label <- "p < .05"\n',
    ],
)
def test_r_bare_pvalue_threshold(source: str) -> None:
    result = ra.audit_r_script(source)
    findings = findings_by_code(result, "bare_pvalue_threshold")
    assert len(findings) == 1
    assert findings[0]["severity"] == "low"
    assert findings[0]["line"] == 1
    assert "效应量" in findings[0]["message_zh"]
    assert "effect" in findings[0]["message_en"].lower()
    assert result["ok"] is True
    assert result["score"] == 95


@pytest.mark.parametrize(
    "source",
    [
        'print("p < 0.05, 95% CI [0.1, 0.3]")\n',
        'print("p < 0.05, OR = 2.0")\n',
        'print("p < 0.05, HR = 0.6")\n',
        'print("p = 0.0, beta = 0.4")\n',
        'effect_size <- 0.6\nprint("p < 0.05")\n',
        'print("p < 0.05，效应量 0.6")\n',
        '# print("p < 0.05")\n',
        "if (p < 0.05) {\n  x <- 1\n}\n",
    ],
)
def test_r_pvalue_negatives(source: str) -> None:
    result = ra.audit_r_script(source)
    assert findings_by_code(result, "bare_pvalue_threshold") == []
    assert result["score"] == 100


@pytest.mark.parametrize(
    ("source", "expected_line"),
    [
        (
            '# cross-sectional survey\nmessage("This proved causality")\n',
            2,
        ),
        ("# cross-sectional\n# causal driver\n", 2),
        ('# cross-sectional\ncat("result proves causality\\n")\n', 2),
        ('# 横截面研究\ncat("证明因果\\n")\n', 2),
        ('# 横截面\nprint("结果证明了因果")\n', 2),
        ('# 横截面\nprint("因果驱动因素")\n', 2),
    ],
)
def test_r_cross_sectional_causal_claim(
    source: str, expected_line: int
) -> None:
    result = ra.audit_r_script(source)
    findings = findings_by_code(result, "cross_sectional_causal_claim")
    assert len(findings) == 1
    assert findings[0]["severity"] == "high"
    assert findings[0]["line"] == expected_line
    assert "横截面" in findings[0]["message_zh"]
    assert "cross-sectional" in findings[0]["message_en"].lower()
    assert result["ok"] is False
    assert result["score"] == 75


@pytest.mark.parametrize(
    "source",
    [
        '# cross-sectional survey\nprint("associated with outcome")\n',
        '# This proves causality\nx <- 1\n',
        '# 横截面研究\nprint("与结局相关")\n',
        'print("证明因果")\nx <- 1\n',
    ],
)
def test_r_causal_negatives(source: str) -> None:
    result = ra.audit_r_script(source)
    assert findings_by_code(result, "cross_sectional_causal_claim") == []
    assert result["score"] == 100


def test_audit_script_language_detection_and_override() -> None:
    py_result = ra.audit_script(CLEAN_PYTHON)
    assert_result_schema(py_result, "python", "analysis.py")
    assert py_result["score"] == 100

    r_result = ra.audit_script(CLEAN_R, filename="analysis.R")
    assert_result_schema(r_result, "r", "analysis.R")
    assert r_result["score"] == 100

    lower_r = ra.audit_script("x <- rnorm(3)\n", filename="analysis.r")
    assert lower_r["language"] == "r"
    assert len(findings_by_code(lower_r, "missing_random_seed")) == 1

    override = ra.audit_script(
        "x <- rnorm(3)\n", filename="analysis.py", language="R"
    )
    assert override["language"] == "r"
    assert len(findings_by_code(override, "missing_random_seed")) == 1

    override_py = ra.audit_script(
        'p = "/home/researcher/x"\n',
        filename="analysis.R",
        language="PYTHON",
    )
    assert override_py["language"] == "python"
    assert len(findings_by_code(override_py, "hardcoded_absolute_path")) == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"language": "julia"},
        {"language": ""},
        {"language": "rscript"},
        {"language": 1},
        {"filename": "analysis.txt"},
        {"filename": "analysis.tar.gz"},
    ],
)
def test_audit_script_invalid_language_raises_value_error(
    kwargs: dict,
) -> None:
    with pytest.raises(ValueError):
        ra.audit_script("x = 1\n", **kwargs)


@pytest.mark.parametrize("bad_source", [None, 123, b"x = 1\n", ["x"]])
def test_non_string_source_raises_value_error(bad_source: object) -> None:
    with pytest.raises(ValueError):
        ra.audit_script(bad_source)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ra.audit_python_script(bad_source)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ra.audit_r_script(bad_source)  # type: ignore[arg-type]


def test_scoring_deductions_and_clamping() -> None:
    medium_only = ra.audit_python_script('p = "/home/researcher/x"\n')
    assert medium_only["score"] == 85
    assert medium_only["ok"] is True

    low_only = ra.audit_python_script('print("p < 0.05")\n')
    assert low_only["score"] == 95
    assert low_only["ok"] is True

    medium_plus_low = ra.audit_python_script(
        'p = "/home/researcher/x"\nprint("p < 0.05")\n'
    )
    assert medium_plus_low["score"] == 80
    assert medium_plus_low["ok"] is True

    many_high = "import random\n" + "".join(
        "x = random.random()\n" for _ in range(5)
    )
    clamped = ra.audit_python_script(many_high)
    assert len(findings_by_code(clamped, "missing_random_seed")) == 5
    assert clamped["score"] == 0
    assert clamped["ok"] is False


def test_exports_and_filenames() -> None:
    assert set(ra.__all__) == {
        "audit_python_script",
        "audit_r_script",
        "audit_script",
    }
    custom = ra.audit_python_script("x = 1\n", filename="custom_name.py")
    assert custom["filename"] == "custom_name.py"
    custom_r = ra.audit_r_script("x <- 1\n", filename="custom.R")
    assert custom_r["filename"] == "custom.R"


def test_large_python_script_linear_time() -> None:
    lines = ["import random", "random.seed(0)"]
    lines.extend(
        f"x_{index} = random.random()  # benign line {index}"
        for index in range(2000)
    )
    source = "\n".join(lines) + "\n"
    started = time.perf_counter()
    result = ra.audit_python_script(source)
    elapsed = time.perf_counter() - started
    assert result["ok"] is True
    assert result["findings"] == []
    assert result["score"] == 100
    assert elapsed < 5.0


def test_large_r_script_linear_time() -> None:
    lines = ["set.seed(42)"]
    lines.extend(f"x_{index} <- rnorm(10)" for index in range(2000))
    source = "\n".join(lines) + "\n"
    started = time.perf_counter()
    result = ra.audit_r_script(source)
    elapsed = time.perf_counter() - started
    assert result["ok"] is True
    assert result["findings"] == []
    assert result["score"] == 100
    assert elapsed < 5.0


# ---------------------------------------------------------------------------
# Regressions
# ---------------------------------------------------------------------------


def _unseeded_lines(source: str) -> list[int]:
    result = ra.audit_python_script(source)
    return [item["line"] for item in findings_by_code(result, "missing_random_seed")]


@pytest.mark.parametrize(
    "source",
    [
        # A seed only fixes its own generator.
        "random.seed(1)\nx = np.random.rand(3)\n",
        "np.random.seed(1)\nx = random.random()\n",
        "np.random.seed(1)\nx = torch.randn(3)\n",
        "torch.manual_seed(1)\nkm = TSNE()\n",
        "rng = np.random.default_rng(1)\nx = np.random.rand(3)\n",
        # No global seed reaches a private generator.
        "np.random.seed(1)\nrng = np.random.default_rng()\n",
        # These draw a fresh seed from the operating system.
        "random.seed()\nx = random.random()\n",
        "np.random.seed(None)\nx = np.random.rand(3)\n",
        "seed = None\nx = train_test_split(X, random_state=None)\n",
    ],
)
def test_a_seed_for_something_else_does_not_hide_the_finding(source: str) -> None:
    assert _unseeded_lines(source) == [2]


@pytest.mark.parametrize(
    "source",
    [
        "rng = np.random.RandomState(42)\nx = rng.rand(3)\n",
        "rng = np.random.Generator(np.random.PCG64(42))\n",
        "rng = random.Random(42)\n",
        "np.random.seed(1)\nX = train_test_split(X)\ny = TSNE()\n",
        "seed_everything()\nx = torch.rand(3)\ny = random.random()\n",
        "g = torch.Generator().manual_seed(1)\nx = torch.rand(3, generator=g)\n",
        # Deterministic without any seed.
        "kf = KFold(n_splits=5)\nks = StratifiedKFold(5, shuffle=False)\n",
        "a, b = train_test_split(X, shuffle=False)\n",
        "sc.tl.umap(adata)\nsc.tl.leiden(adata)\n",
    ],
)
def test_reproducible_code_is_not_flagged(source: str) -> None:
    assert _unseeded_lines(source) == []


@pytest.mark.parametrize("call", ["RunUMAP(seu)", "FindClusters(seu)"])
def test_seurat_calls_with_default_seeds_are_clean(call: str) -> None:
    assert ra.audit_r_script(f"seu <- {call}\n")["findings"] == []


@pytest.mark.parametrize("seed", ["set.seed(NULL)", "set.seed( NULL )"])
def test_r_null_seed_is_not_a_seed(seed: str) -> None:
    result = ra.audit_r_script(f"{seed}\nx <- rnorm(10)\n")
    assert len(findings_by_code(result, "missing_random_seed")) == 1


def test_words_containing_count_or_warn_are_not_sample_logging() -> None:
    for line in ("df = df[df.country == 'x']", "x = discount", "# beware, unwarned"):
        result = ra.audit_python_script(f"{line}\ndf = df.dropna()\n")
        assert len(findings_by_code(result, "silent_row_drop")) == 1, line
    for line in ("n_count = df.y.count()", "warnings.warn('dropped')"):
        result = ra.audit_python_script(f"df = df.dropna()\n{line}\n")
        assert findings_by_code(result, "silent_row_drop") == [], line


def test_the_word_or_is_not_an_odds_ratio() -> None:
    bare = ra.audit_python_script('print("p < 0.05 or lower")\n')
    assert len(findings_by_code(bare, "bare_pvalue_threshold")) == 1
    full = ra.audit_python_script('print("OR 1.8, p < 0.05")\n')
    assert findings_by_code(full, "bare_pvalue_threshold") == []


@pytest.mark.parametrize("p", ["p < 0.05", "p<0.01", "p < 0.001", "p < .0001"])
def test_usual_p_value_thresholds_are_recognised(p: str) -> None:
    result = ra.audit_r_script(f'cat("{p}")\n')
    assert len(findings_by_code(result, "bare_pvalue_threshold")) == 1


@pytest.mark.parametrize(
    ("path", "flagged"),
    [
        ("/home/u/x.csv", True),
        ("open /Users/u/x.csv", True),
        ("https://example.org/home/x", False),
        ("results/home/x.csv", False),
        ("../root/x.csv", False),
    ],
)
def test_only_absolute_user_paths_are_flagged(path: str, flagged: bool) -> None:
    result = ra.audit_python_script(f"p = {path!r}\n")
    assert bool(findings_by_code(result, "hardcoded_absolute_path")) is flagged


@pytest.mark.parametrize(
    "source",
    ["x = 1\0", "x = " + "-" * 200_000 + "1", "x = a" + ".b" * 50_000],
    ids=["null-byte", "deep-unary", "deep-attribute"],
)
def test_unparseable_source_is_a_finding_not_a_crash(source: str) -> None:
    result = ra.audit_python_script(source)
    assert all(item["code"] == "syntax_error" for item in result["findings"])


def test_line_numbers_ignore_form_feeds() -> None:
    result = ra.audit_python_script("x = 1\n\x0c\ny = random.random()\n")
    finding = findings_by_code(result, "missing_random_seed")[0]
    assert (finding["line"], finding["excerpt"]) == (3, "y = random.random()")


def test_long_strings_are_scanned_in_linear_time() -> None:
    url = "https://example.org" + "/home/x" * 20_000
    causal = "# cross-sectional\nx = " + repr("causal driver " * 20_000) + "\n"
    started = time.perf_counter()
    ra.audit_python_script(f"p = {url!r}\n")
    ra.audit_python_script(causal)
    assert time.perf_counter() - started < 5
