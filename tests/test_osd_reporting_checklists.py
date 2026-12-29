"""Tests for the pure-stdlib EQUATOR biomedical reporting checklist auditor."""

from __future__ import annotations

import time

import pytest

from openscidesk.review.reporting_checklists import (
    REPORTING_CHECKLISTS,
    audit_manuscript_checklist,
    get_reporting_checklist,
    list_reporting_checklists,
    render_checklist_markdown,
)

CHECKLIST_IDS = ("strobe", "consort", "prisma", "arrive", "tripod_ai")

RICH_ZH = {
    "strobe": (
        "标题与摘要：本队列研究（cohort study）在结构化摘要（abstract）中报告研究设计。\n"
        "背景：观察性研究的科学背景与立题依据明确。\n"
        "研究目的与研究假设：主要目的是评估暴露与结局的关联。\n"
        "研究设计：采用前瞻性队列设计（study design）。\n"
        "研究现场与研究对象：在研究现场招募参与者，纳入标准与排除标准明确。\n"
        "变量：定义主要结局、暴露、混杂因素和协变量。\n"
        "数据来源与测量方法：数据来源为电子病历，采用标准化评估方法（assessment）。\n"
        "偏倚：讨论选择偏倚与信息偏倚的控制措施（bias）。\n"
        "样本量：基于检验效能计算确定样本量。\n"
        "统计方法：使用多变量回归处理缺失数据。\n"
        "结果：报告参与者流程与流程图、基线特征及描述性统计。\n"
        "主要结果：报告校正后的风险比和95%置信区间（confidence interval），效应估计精确。\n"
        "局限性：讨论潜在偏倚和研究局限（limitations）。\n"
        "解释：谨慎外推性讨论，并报告资助来源与基金信息。\n"
    ),
    "consort": (
        "标题与摘要：随机对照试验（randomized controlled trial）结构化摘要。\n"
        "背景与目的：阐述研究背景和试验目的。\n"
        "试验设计：平行组设计，分配比例为1:1。\n"
        "参与者：列出纳入标准与排除标准。\n"
        "干预措施：干预组接受新药，对照组接受安慰剂。\n"
        "结局指标：预设主要结局与次要结局。\n"
        "样本量：通过检验效能分析估算样本量。\n"
        "随机序列：采用区组随机生成随机分配序列。\n"
        "分配隐藏与盲法：实施分配隐藏并采用双盲设盲。\n"
        "统计方法：意向性治疗分析及亚组分析。\n"
        "参与者流程：流程图报告随机分配、失访和最终分析人数。\n"
        "结果与不良事件：报告主要结局效应量、置信区间及不良事件。\n"
        "解释与局限性：结合研究局限解释结果并评价外推性。\n"
        "资助与注册：报告试验注册号、研究方案、资助与基金。\n"
    ),
    "prisma": (
        "标题与摘要：系统评价与Meta分析的结构化摘要。\n"
        "背景与目的：基于PICO提出明确研究问题与研究背景。\n"
        "纳入与排除标准：制定严格的纳入标准和排除标准。\n"
        "信息来源：检索PubMed、Embase等数据库。\n"
        "检索策略：提供完整检索策略、检索式与关键词。\n"
        "研究筛选流程：两名评价者独立文献筛选并解决分歧。\n"
        "数据提取：描述数据提取流程与提取条目。\n"
        "偏倚风险评估：采用RoB工具进行质量评价。\n"
        "合成方法：使用随机效应Meta分析评估异质性和发表偏倚。\n"
        "筛选结果：PRISMA流程图报告纳入研究数量。\n"
        "纳入研究特征：总结研究特征和基线特征。\n"
        "合成结果：报告合并效应、汇总效应、置信区间和异质性。\n"
        "证据总结与局限性：采用GRADE评价证据确定性，讨论局限性和结论。\n"
        "注册与资助：PROSPERO注册、利益冲突与资助基金。\n"
    ),
    "arrive": (
        "标题与摘要：小鼠动物实验（animal study）的结构化摘要。\n"
        "背景与目的：说明研究背景、理由和研究目的。\n"
        "伦理声明：经伦理委员会批准，批准号与动物福利符合要求。\n"
        "研究设计：采用随机化实验设计和明确实验单元。\n"
        "实验动物：报告物种、品系、性别、饲养条件与动物来源。\n"
        "样本量：基于检验效能分析确定样本量并遵循3R原则。\n"
        "随机化与分配：随机分组并实施分配隐藏。\n"
        "盲法：采用双盲设盲评估结局。\n"
        "实验流程：描述手术、麻醉、镇痛、给药与处死方法。\n"
        "结局指标：定义主要结局、次要结局和检测指标。\n"
        "统计方法：说明统计方法、统计分析、分析单元与统计软件。\n"
        "结果：报告各组动物数量、基线数据和排除情况。\n"
        "结果：报告死亡率、不良事件、效应量与置信区间。\n"
        "讨论与局限性：解释结果、讨论局限性与外推性，并报告资助和实验动物伦理。\n"
    ),
    "tripod_ai": (
        "标题与摘要：临床预测模型（prediction model）与人工智能、机器学习的结构化摘要。\n"
        "背景与目的：说明临床背景、研究背景和研究目的。\n"
        "数据来源与样本：描述数据来源、研究人群、研究时间与样本量。\n"
        "参与者与结局：依据纳入标准定义研究对象、结局定义与预测因素。\n"
        "模型类型：采用深度学习神经网络架构与预训练模型并微调，算法明确。\n"
        "预测因素与预处理：说明特征工程、特征选择、缺失值插补和标准化。\n"
        "模型开发与内部验证：划分训练集与验证集，进行超参数调优、交叉验证和内部验证。\n"
        "性能评价：报告区分度、校准、AUROC、曲线下面积和敏感度。\n"
        "公平性与偏倚：开展亚组公平性分析，评估偏倚与健康公平。\n"
        "外部验证与模型更新：报告外部验证、外部队列、再校准与模型更新。\n"
        "结果：流程图展示参与者流程，报告模型性能与置信区间。\n"
        "结果：报告亚组分析与异质性，并讨论局限性。\n"
        "可重复性：代码可用、开源、可重复，提供数据共享与代码共享。\n"
        "伦理与注册：报告伦理审批、注册、资助与利益冲突。\n"
    ),
}

RICH_EN = {
    "strobe": (
        "Title and abstract: this cohort study is summarized in a structured abstract. "
        "Background and rationale lead to clear objectives and hypotheses. "
        "The study design and setting are described with eligibility, inclusion criteria, "
        "and exclusion criteria for participants. We defined outcomes, exposures, confounders, "
        "and covariates. Data sources and measurement used standardized assessment; we "
        "addressed bias, selection bias, and information bias. Study size came from a power "
        "calculation; statistical methods used multivariable regression and missing data "
        "handling. Participant flow, a flow diagram, baseline characteristics, and descriptive "
        "statistics are reported. Main results give confidence interval, 95% CI, adjusted odds "
        "ratio, and effect estimates. Limitations and potential bias are discussed; "
        "interpretation covers generalisability and funding from the funder.\n"
    ),
    "consort": (
        "Title and abstract identify a randomized controlled trial. Background, rationale, and "
        "objectives are stated. Trial design is parallel-group with allocation ratio 1:1. "
        "Eligibility criteria, inclusion criteria, exclusion criteria, and participants are "
        "listed. Interventions include control group and placebo. Primary outcome, secondary "
        "outcome, and outcomes are defined. Sample size follows power calculation and power "
        "analysis. Randomization sequence, allocation sequence, randomization method, and block "
        "randomization are described. Allocation concealment, blinded, and masking protect "
        "against bias. Statistical methods include intention-to-treat, per-protocol, and "
        "subgroup analyses. Participant flow and flow diagram report numbers randomly assigned "
        "and were analyzed. Results give adverse events, harms, confidence interval, effect "
        "size, and primary outcome. Limitations, interpretation, and generalisability follow. "
        "Funding, registration, and protocol are reported.\n"
    ),
    "prisma": (
        "This systematic review and meta-analysis has a structured abstract. Rationale, "
        "objectives, PICO, and research question guide the review. Eligibility criteria, "
        "inclusion criteria, and exclusion criteria are explicit. Information sources include "
        "databases PubMed and Embase. Search strategy, search terms, keywords, and Boolean "
        "operators are provided. Study selection used two reviewers and duplicate screening. "
        "Data collection, data extraction, extracted data, and data items are described. Risk "
        "of bias used quality assessment, RoB, and Newcastle-Ottawa. Synthesis methods include "
        "meta-analysis, heterogeneity, random-effects, and publication bias. A flow diagram, "
        "PRISMA flow, studies were included, and records were screened summarize selection. "
        "Characteristics of included studies and study characteristics are listed. Pooled "
        "estimate, summary effect, confidence interval, and heterogeneity are reported. "
        "Limitations, certainty of evidence, GRADE, and interpretation are discussed. "
        "Registration, PROSPERO, funding, and conflicts of interest are declared.\n"
    ),
    "arrive": (
        "Title and abstract summarize an animal study in mice. Background, rationale, and "
        "objectives are given. Ethics approval from IACUC includes approval number and permit. "
        "Study design, experimental design, and experimental unit are explained. Species, "
        "strain, sex, husbandry, and animal source are reported. Sample size used power "
        "analysis and power calculation. Randomization, randomly assigned, and allocation are "
        "described. Blinded and masking are used. Experimental procedures cover anesthesia, "
        "analgesia, euthanasia, and surgical procedure. Outcomes, primary outcome, secondary "
        "outcome, and measured endpoints are defined. Statistical methods cover analysis unit "
        "and software. Numbers of animals, baseline data, and excluded animals are reported. "
        "Adverse events, mortality, confidence interval, and effect size are listed. "
        "Limitations, interpretation, generalisability, funding, and 3Rs are discussed.\n"
    ),
    "tripod_ai": (
        "Title and abstract describe a clinical prediction model using artificial intelligence "
        "and machine learning. Background, rationale, objectives, and clinical context are "
        "stated. Data sources, study population, sample size, and study period are described. "
        "Eligibility criteria, outcome definition, predictors, and participants are defined. "
        "The algorithm, architecture, neural network, deep learning, pretrained weights, and "
        "fine-tuned model are specified. Preprocessing includes missing data, imputation, "
        "standardization, feature selection, and feature engineering. Training set, validation "
        "set, hyperparameters, cross-validation, and internal validation are reported. "
        "Performance metrics include discrimination, calibration, AUROC, AUC, C-statistic, F1 "
        "score, and sensitivity. Fairness, subgroup, bias, equity, and underrepresented groups "
        "are analyzed. External validation, external cohort, model updating, and recalibration "
        "are reported. Participant flow, flow diagram, model performance, and confidence "
        "interval results follow. Limitations, subgroup analyses, and heterogeneity are "
        "discussed. Code is available, open-source, reproducibility, data availability, and "
        "GitHub repository are provided. Ethics approval, registration, funding, and conflicts "
        "of interest are declared.\n"
    ),
}


def test_catalog_lists_five_checklists_with_expected_metadata() -> None:
    summaries = list_reporting_checklists()
    assert len(summaries) == 5
    assert [summary["id"] for summary in summaries] == list(CHECKLIST_IDS)
    assert set(REPORTING_CHECKLISTS) == set(CHECKLIST_IDS)
    for summary in summaries:
        assert set(summary) == {
            "id",
            "name_zh",
            "name_en",
            "scope_zh",
            "scope_en",
            "item_count",
            "required_count",
        }
        assert summary["name_zh"]
        assert summary["name_en"]
        assert summary["scope_zh"]
        assert summary["scope_en"]
        assert 10 <= summary["item_count"] <= 14
        assert 0 < summary["required_count"] <= summary["item_count"]

        checklist = get_reporting_checklist(summary["id"])
        assert checklist["id"] == summary["id"]
        assert len(checklist["items"]) == summary["item_count"]
        assert (
            sum(1 for item in checklist["items"] if item["required"])
            == summary["required_count"]
        )
        for item in checklist["items"]:
            assert item["id"]
            assert item["section"]
            assert isinstance(item["required"], bool)
            for key in (
                "title_zh",
                "title_en",
                "guidance_zh",
                "guidance_en",
            ):
                assert item[key]
            assert item["patterns"]


def test_patterns_avoid_nested_quantifier_prone_syntax() -> None:
    for checklist in REPORTING_CHECKLISTS.values():
        for item in checklist["items"]:
            for pattern in item["patterns"]:
                assert not any(token in pattern for token in ("*", "+", "{")), (
                    f"unexpected quantifier in {item['id']}: {pattern}"
                )


def test_unknown_checklist_raises_key_error() -> None:
    with pytest.raises(KeyError):
        get_reporting_checklist("not_a_checklist")
    with pytest.raises(KeyError):
        audit_manuscript_checklist("some text", "not_a_checklist", lang="en")


def test_non_string_text_rejected() -> None:
    for bad_text in (None, 123, 4.5, b"bytes", ["text"]):
        with pytest.raises((TypeError, ValueError)):
            audit_manuscript_checklist(bad_text, "strobe", lang="en")  # type: ignore[arg-type]


def test_invalid_lang_rejected() -> None:
    with pytest.raises(ValueError):
        audit_manuscript_checklist("text", "strobe", lang="fr")
    with pytest.raises(ValueError):
        audit_manuscript_checklist("text", "strobe", lang="")
    result = audit_manuscript_checklist("text", "strobe", lang="en")
    with pytest.raises(ValueError):
        render_checklist_markdown(result, lang="de")


@pytest.mark.parametrize("checklist_id", CHECKLIST_IDS)
def test_empty_text_yields_zero_coverage(checklist_id: str) -> None:
    result = audit_manuscript_checklist("", checklist_id)
    checklist = get_reporting_checklist(checklist_id)
    required_total = sum(1 for item in checklist["items"] if item["required"])
    assert result["checklist_id"] == checklist_id
    assert result["total_items"] == len(checklist["items"])
    assert result["present_count"] == 0
    assert result["missing_count"] == result["total_items"]
    assert result["required_missing_count"] == required_total
    assert result["coverage_pct"] == 0.0
    assert result["red_flags"] == []
    assert len(result["items"]) == result["total_items"]
    for item in result["items"]:
        assert item["status"] == "missing"
        assert item["matched_line"] is None
        assert item["matched_excerpt"] is None
        assert item["title"]
        assert item["guidance"]


@pytest.mark.parametrize("checklist_id", CHECKLIST_IDS)
def test_rich_bilingual_text_reaches_high_coverage(checklist_id: str) -> None:
    result = audit_manuscript_checklist(RICH_ZH[checklist_id], checklist_id, lang="zh")
    assert result["coverage_pct"] == 100.0
    assert result["present_count"] == result["total_items"]
    assert result["missing_count"] == 0
    assert result["required_missing_count"] == 0
    assert result["red_flags"] == []
    definition = get_reporting_checklist(checklist_id)
    for index, item in enumerate(result["items"]):
        assert item["status"] == "present"
        assert isinstance(item["matched_line"], int)
        assert item["matched_line"] >= 1
        assert item["matched_excerpt"]
        assert item["title"] == definition["items"][index]["title_zh"]


@pytest.mark.parametrize("checklist_id", CHECKLIST_IDS)
def test_rich_english_text_reaches_high_coverage(checklist_id: str) -> None:
    result = audit_manuscript_checklist(RICH_EN[checklist_id], checklist_id, lang="en")
    assert result["coverage_pct"] == 100.0
    assert result["required_missing_count"] == 0
    assert all(item["status"] == "present" for item in result["items"])
    for index, item in enumerate(result["items"]):
        definition = get_reporting_checklist(checklist_id)["items"][index]
        assert item["title"] == definition["title_en"]
        assert item["guidance"] == definition["guidance_en"]


def test_language_controls_localized_title_and_guidance() -> None:
    zh_result = audit_manuscript_checklist(RICH_ZH["strobe"], "strobe", lang="zh")
    en_result = audit_manuscript_checklist(RICH_ZH["strobe"], "strobe", lang="en")
    first_zh = zh_result["items"][0]
    first_en = en_result["items"][0]
    assert first_zh["title"] != first_en["title"]
    assert first_zh["guidance"] != first_en["guidance"]
    assert any(ord(ch) > 127 for ch in first_zh["title"])
    assert first_en["title"].isascii()


@pytest.mark.parametrize(
    "text",
    [
        "This cross-sectional study proves causality between the exposure and outcome.",
        "A cross sectional analysis proved causality in the observed association.",
        "The cross-sectional survey treats the marker as a causal driver of disease.",
        "Our cross-sectional data show that smoking causes mortality in this sample.",
    ],
)
def test_red_flag_cross_sectional_causality_english(text: str) -> None:
    result = audit_manuscript_checklist(text, "strobe", lang="en")
    assert len(result["red_flags"]) == 1
    flag = result["red_flags"][0]
    assert flag["code"] == "cross_sectional_causality"
    assert flag["severity"] == "warning"
    assert flag["line"] == 1
    assert flag["message_zh"]
    assert flag["message_en"]
    assert "cross-sectional" in flag["message_en"].lower() or "横断面" in flag["message_zh"]


@pytest.mark.parametrize(
    "text",
    [
        "本研究为横截面设计，结果证明了因果关联。",
        "这是一项横断面调查，作者认为该指标是疾病的因果驱动。",
        "横断面分析结果用于证明因果效应。",
    ],
)
def test_red_flag_cross_sectional_causality_chinese(text: str) -> None:
    result = audit_manuscript_checklist(text, "strobe", lang="zh")
    assert len(result["red_flags"]) == 1
    flag = result["red_flags"][0]
    assert flag["code"] == "cross_sectional_causality"
    assert flag["severity"] == "warning"
    assert flag["line"] == 1
    assert flag["message_zh"]
    assert flag["message_en"]


def test_red_flag_negative_cases() -> None:
    associative = (
        "This cross-sectional study reports an association and cannot establish causation."
    )
    assert audit_manuscript_checklist(associative, "strobe")["red_flags"] == []

    causal_without_design = (
        "The randomized trial proves causality between the intervention and survival."
    )
    assert audit_manuscript_checklist(causal_without_design, "consort")["red_flags"] == []

    cross_sectional_only = "We conducted a cross-sectional survey of 400 adults."
    assert audit_manuscript_checklist(cross_sectional_only, "strobe")["red_flags"] == []


def test_red_flag_line_number_points_to_causal_claim() -> None:
    text = (
        "Background.\n"
        "We used a cross-sectional design.\n"
        "Methods are descriptive.\n"
        "The biomarker causes disease.\n"
    )
    result = audit_manuscript_checklist(text, "strobe", lang="en")
    assert len(result["red_flags"]) == 1
    assert result["red_flags"][0]["line"] == 4


def test_markdown_rendering_zh_and_en() -> None:
    text = "This cross-sectional study proves causality.\nOutcomes | sensitivity | specificity\n"
    result = audit_manuscript_checklist(text, "strobe", lang="zh")
    md_zh = render_checklist_markdown(result, lang="zh")
    md_en = render_checklist_markdown(result, lang="en")

    assert "EQUATOR 报告清单核查" in md_zh
    assert "编号" in md_zh
    assert "已报告" in md_zh
    assert "未报告" in md_zh
    assert "风险提示" in md_zh
    assert "cross_sectional_causality" in md_zh
    assert "Outcomes \\| sensitivity \\| specificity" in md_zh
    assert "| strobe_1 |" in md_zh

    assert "EQUATOR Reporting Checklist Audit" in md_en
    assert "Matched excerpt" in md_en
    assert "Red Flags" in md_en
    assert "Present" in md_en
    assert "Missing" in md_en
    assert "Outcomes \\| sensitivity \\| specificity" in md_en
    assert "sensitivity \\| specificity" in md_en
    # Every data row must keep the same pipe count after escaping excerpts.
    table_rows = [
        line for line in md_en.splitlines() if line.startswith("| strobe_")
    ]
    assert len(table_rows) == result["total_items"]
    assert {
        line.replace("\\|", "").count("|") for line in table_rows
    } == {9}


def test_markdown_omits_red_flag_section_when_absent() -> None:
    result = audit_manuscript_checklist("Outcomes are reported.", "strobe", lang="en")
    md_zh = render_checklist_markdown(result, lang="zh")
    md_en = render_checklist_markdown(result, lang="en")
    assert "风险提示" not in md_zh
    assert "Red Flags" not in md_en
    assert "| strobe_1 |" in md_en


def test_deep_copy_safety_for_summaries_and_checklists() -> None:
    first_summaries = list_reporting_checklists()
    baseline_summary = list_reporting_checklists()
    first_summaries[0]["name_zh"] = "mutated"
    first_summaries.append({"id": "injected"})
    assert list_reporting_checklists() == baseline_summary

    checklist = get_reporting_checklist("strobe")
    original_item_count = len(checklist["items"])
    original_name_en = checklist["name_en"]
    checklist["name_en"] = "mutated"
    checklist["items"][0]["title_en"] = "mutated"
    checklist["items"][0]["patterns"] = ()
    checklist["items"].clear()

    reloaded = get_reporting_checklist("strobe")
    assert reloaded["name_en"] == original_name_en
    assert len(reloaded["items"]) == original_item_count
    assert reloaded["items"][0]["title_en"] != "mutated"
    assert reloaded["items"][0]["patterns"]

    # Auditing twice must be deterministic and unaffected by caller mutations.
    assert audit_manuscript_checklist(RICH_ZH["strobe"], "strobe") == (
        audit_manuscript_checklist(RICH_ZH["strobe"], "strobe")
    )


def test_large_repetitive_input_completes_quickly() -> None:
    repetitive = (
        "cross-sectional analysis was repeated without new information. " * 900
    )
    assert len(repetitive) >= 50_000

    started = time.perf_counter()
    for checklist_id in CHECKLIST_IDS:
        result = audit_manuscript_checklist(repetitive, checklist_id, lang="en")
        assert result["checklist_id"] == checklist_id
        assert result["total_items"] >= 10
    elapsed = time.perf_counter() - started
    assert elapsed < 0.5, f"repetitive 50KB audit took {elapsed:.3f}s"


def test_large_repetitive_multiline_input_completes_quickly() -> None:
    repetitive = ("plain filler line with no checklist terms\n" * 1300)
    assert len(repetitive) >= 50_000

    started = time.perf_counter()
    for checklist_id in CHECKLIST_IDS:
        result = audit_manuscript_checklist(repetitive, checklist_id, lang="en")
        assert result["present_count"] == 0
    elapsed = time.perf_counter() - started
    assert elapsed < 0.5, f"multiline 50KB audit took {elapsed:.3f}s"


# ---------------------------------------------------------------------------
# Regressions: matching that missed or invented evidence
# ---------------------------------------------------------------------------


def _status(text: str, checklist_id: str, item_id: str) -> dict:
    result = audit_manuscript_checklist(text, checklist_id, lang="en")
    return next(item for item in result["items"] if item["id"] == item_id)


@pytest.mark.parametrize(
    "text",
    ["Our sample\nsize was 200.", "Our sample\r\n    size was 200.", "> Our sample  \nsize was 200."],
)
def test_phrases_match_across_a_hard_wrap(text) -> None:
    item = _status(text, "strobe", "strobe_9")
    assert (item["status"], item["matched_line"]) == ("present", 1)


def test_wrapped_hyphen_matches_but_paragraphs_do_not_join() -> None:
    assert _status("x\na case-\ncontrol study", "strobe", "strobe_1")["matched_line"] == 2
    assert _status("our sample\n\nsize matters", "strobe", "strobe_9")["status"] == "missing"


@pytest.mark.parametrize(
    ("text", "checklist_id", "item_id"),
    [
        ("Surgery took place on the 3rd day.", "arrive", "arrive_6"),
        ("Patients had grade 3 toxicity.", "prisma", "prisma_13"),
        ("Thieves rob banks.", "prisma", "prisma_8"),
        ("We report the per-protocol analysis.", "consort", "consort_14"),
    ],
)
def test_ordinary_words_are_not_checklist_evidence(text, checklist_id, item_id) -> None:
    assert _status(text, checklist_id, item_id)["status"] == "missing"


@pytest.mark.parametrize(
    ("text", "checklist_id", "item_id"),
    [
        ("We followed the 3Rs.", "arrive", "arrive_6"),
        ("Certainty was rated with GRADE.", "prisma", "prisma_13"),
        ("RoB 2 was used.", "prisma", "prisma_8"),
        ("Anaesthesia was isoflurane.", "arrive", "arrive_9"),
        ("The protocol is available online.", "consort", "consort_14"),
        # No space separates Latin terms from Chinese text.
        ("\u91c7\u7528GRADE\u8bc4\u4ef7", "prisma", "prisma_13"),
        ("\u6a21\u578bAUC\u4e3a0.81", "tripod_ai", "tripod_ai_8"),
    ],
)
def test_real_checklist_evidence_is_found(text, checklist_id, item_id) -> None:
    assert _status(text, checklist_id, item_id)["status"] == "present"


def test_excerpt_shows_the_match_in_a_long_line() -> None:
    line = "filler words " * 60 + "with a sample size of 40 " + "and more words " * 60
    excerpt = _status(line, "strobe", "strobe_9")["matched_excerpt"]
    assert "sample size" in excerpt and len(excerpt) <= 200


@pytest.mark.parametrize(
    "claim",
    [
        "Obesity caused hypertension.",
        "Obesity leads to hypertension.",
        "Inflammation drives fibrosis.",
        "Obesity not only causes hypertension.",
        "Data were not adjusted, but obesity causes hypertension.",
        "Obesity\ncauses hypertension.",
    ],
)
def test_causal_wording_is_flagged(claim) -> None:
    result = audit_manuscript_checklist("A cross-sectional study. " + claim, "strobe")
    assert [flag["code"] for flag in result["red_flags"]] == ["cross_sectional_causality"]


@pytest.mark.parametrize(
    "sentence",
    [
        "We recorded the causes of death.",
        "All causes were coded with ICD-10.",
        "We cannot say that obesity causes hypertension.",
        "It is unclear whether obesity leads to hypertension.",
        "This design never proves causality.",
    ],
)
def test_noncausal_wording_is_not_flagged(sentence) -> None:
    result = audit_manuscript_checklist("A cross-sectional study. " + sentence, "strobe")
    assert result["red_flags"] == []


def test_trial_citing_cross_sectional_work_is_not_flagged() -> None:
    text = "Unlike earlier cross-sectional studies, this randomized trial proves causality."
    assert audit_manuscript_checklist(text, "consort")["red_flags"] == []


@pytest.mark.parametrize(
    ("checklist_id", "item_id"),
    [("strobe", "strobe_14"), ("consort", "consort_14"), ("prisma", "prisma_14"), ("tripod_ai", "tripod_ai_14")],
)
def test_registration_and_funding_items_are_required(checklist_id, item_id) -> None:
    assert _status("", checklist_id, item_id)["required"] is True


def test_markdown_escapes_a_backslash_before_a_pipe() -> None:
    audit = audit_manuscript_checklist("sample size a\\|b", "strobe", lang="en")
    row = next(
        line for line in render_checklist_markdown(audit, lang="en").splitlines() if "| strobe_9 |" in line
    )
    assert "a\\\\\\|b" in row
