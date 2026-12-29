"""Deterministic EQUATOR biomedical reporting checklist auditor.

Pure-stdlib, offline and deterministic. Each checklist uses high-signal bilingual
keyword/simple-regex patterns only, with no nested quantifiers, so auditing large
repetitive manuscripts remains linear time.
"""

from __future__ import annotations

import copy
import re
from bisect import bisect_right
from typing import Any

__all__ = [
    "REPORTING_CHECKLISTS",
    "audit_manuscript_checklist",
    "get_reporting_checklist",
    "list_reporting_checklists",
    "render_checklist_markdown",
]

_VALID_LANGS = frozenset({"zh", "en"})


def _item(
    item_id: str,
    section: str,
    required: bool,
    title_zh: str,
    title_en: str,
    guidance_zh: str,
    guidance_en: str,
    patterns: tuple[str, ...],
) -> dict[str, Any]:
    return {
        "id": item_id,
        "section": section,
        "required": required,
        "title_zh": title_zh,
        "title_en": title_en,
        "guidance_zh": guidance_zh,
        "guidance_en": guidance_en,
        "patterns": patterns,
    }


REPORTING_CHECKLISTS: dict[str, dict[str, Any]] = {
    "strobe": {
        "id": "strobe",
        "name_zh": "STROBE 观察性研究报告清单",
        "name_en": "STROBE Checklist for Observational Studies",
        "scope_zh": "队列研究、病例对照研究和横断面研究的报告规范核心条目。",
        "scope_en": "Core reporting items for cohort, case-control, and cross-sectional studies.",
        "items": [
            _item(
                "strobe_1",
                "title_abstract",
                True,
                "标题与摘要：在研究设计中明确观察性研究类型",
                "Title and abstract: indicate the study design",
                "在标题或摘要中使用可识别的常用术语（队列、病例对照或横断面），并在结构化摘要中概述设计与主要结果。",
                "Use common terms identifying an observational study (cohort, case-control, or cross-sectional) and summarize the design and key results in a structured abstract.",
                (
                    r"\babstract\b",
                    r"摘要",
                    r"\b(?:cohort|case[- ]control|cross[- ]sectional)\b",
                    r"队列|病例对照|横截面|横断面",
                ),
            ),
            _item(
                "strobe_2",
                "introduction",
                True,
                "背景与理由",
                "Background and rationale",
                "说明研究的科学背景、现有证据缺口以及开展本研究的理由。",
                "Explain the scientific background, existing evidence gaps, and rationale for the study.",
                (
                    r"\bbackground\b",
                    r"\brationale\b",
                    r"\bscientific context\b",
                    r"研究背景",
                    r"立题依据",
                    r"背景",
                ),
            ),
            _item(
                "strobe_3",
                "introduction",
                True,
                "研究目的",
                "Objectives",
                "明确陈述研究目的，包括预先设定的研究假设。",
                "State the specific objectives, including any prespecified hypotheses.",
                (
                    r"\bobjectives?\b",
                    r"\baims?\b",
                    r"\bhypothes[ie]s\b",
                    r"研究目的",
                    r"研究假设",
                    r"目的",
                ),
            ),
            _item(
                "strobe_4",
                "methods",
                True,
                "研究设计",
                "Study design",
                "在方法部分及早描述研究设计的关键要素，使读者能够判断研究类型。",
                "Present the key elements of the study design early in the methods so readers can identify the design.",
                (
                    r"\bstudy design\b",
                    r"\bobservational design\b",
                    r"\bcohort design\b",
                    r"研究设计",
                    r"设计类型",
                ),
            ),
            _item(
                "strobe_5",
                "methods",
                True,
                "研究现场与参与者",
                "Setting and participants",
                "描述研究现场、地点和相关时间；给出纳入与排除标准、来源人群及选择方法。",
                "Describe the setting, locations, and relevant dates; give eligibility criteria, sources, and selection methods for participants.",
                (
                    r"\bsetting\b",
                    r"\bstudy site\b",
                    r"\beligibility\b",
                    r"\binclusion criteria\b",
                    r"\bexclusion criteria\b",
                    r"研究现场",
                    r"研究地点",
                    r"纳入标准",
                    r"排除标准",
                    r"研究对象",
                ),
            ),
            _item(
                "strobe_6",
                "methods",
                True,
                "变量、暴露与结局",
                "Variables, exposures, and outcomes",
                "明确定义结局、暴露、预测因素、混杂因素和效应修饰因素。",
                "Clearly define outcomes, exposures, predictors, confounders, and effect modifiers.",
                (
                    r"\boutcomes?\b",
                    r"\bexposures?\b",
                    r"\bconfounders?\b",
                    r"\bcovariates?\b",
                    r"结局",
                    r"暴露",
                    r"混杂",
                    r"协变量",
                ),
            ),
            _item(
                "strobe_7",
                "methods",
                True,
                "数据来源与测量",
                "Data sources and measurement",
                "说明每个变量的数据来源及评估方法，使测量过程可以重复。",
                "For each variable, report the data sources and details of the assessment methods so measurement is reproducible.",
                (
                    r"\bdata sources?\b",
                    r"\bmeasurement\b",
                    r"\bassess(?:ment|ed)\b",
                    r"数据来源",
                    r"测量方法",
                    r"评估方法",
                ),
            ),
            _item(
                "strobe_8",
                "methods",
                True,
                "偏倚",
                "Bias",
                "描述为识别和减少潜在偏倚来源所采取的措施。",
                "Describe efforts to identify and address potential sources of bias.",
                (
                    r"\bbias\b",
                    r"\bselection bias\b",
                    r"\binformation bias\b",
                    r"偏倚",
                    r"选择偏倚",
                    r"信息偏倚",
                ),
            ),
            _item(
                "strobe_9",
                "methods",
                True,
                "研究样本量",
                "Study size",
                "解释样本量的确定依据，包括检验效能计算或实际可行性考虑。",
                "Explain how the study size was determined, including power calculations or practical constraints.",
                (
                    r"\bsample size\b",
                    r"\bstudy size\b",
                    r"\bpower calculation\b",
                    r"样本量",
                    r"检验效能",
                ),
            ),
            _item(
                "strobe_10",
                "methods",
                True,
                "统计方法",
                "Statistical methods",
                "描述定量变量的处理方式及主要分析、亚组分析、交互作用和缺失数据处理方法。",
                "Explain how quantitative variables were handled and describe methods for main analyses, subgroups, interactions, and missing data.",
                (
                    r"\bstatistical (?:methods?|analys[ie]s)\b",
                    r"\bregression\b",
                    r"\bmultivariable\b",
                    r"\bmissing data\b",
                    r"统计方法",
                    r"统计分析",
                    r"回归",
                    r"缺失数据",
                ),
            ),
            _item(
                "strobe_11",
                "results",
                True,
                "参与者与描述性数据",
                "Participants and descriptive data",
                "报告各阶段的参与者人数、未参与原因，并给出参与者特征和缺失数据情况。",
                "Report numbers of participants at each stage, reasons for non-participation, participant characteristics, and missing data.",
                (
                    r"\bparticipant flow\b",
                    r"\bflow diagram\b",
                    r"\bbaseline characteristics?\b",
                    r"\bdescriptive (?:data|statistics)\b",
                    r"参与者流程",
                    r"流程图",
                    r"基线特征",
                    r"描述性统计",
                ),
            ),
            _item(
                "strobe_12",
                "results",
                True,
                "主要结果与效应估计",
                "Main results and effect estimates",
                "报告未校正和校正后的效应估计值及其精确性（如 95% 置信区间）。",
                "Report unadjusted and adjusted effect estimates with precision, such as 95% confidence intervals.",
                (
                    r"\bconfidence interval\b",
                    r"\b95% ci\b",
                    r"\badjusted (?:odds|risk|hazard) ratio\b",
                    r"\beffect estimat(?:e|es)\b",
                    r"置信区间",
                    r"效应估计",
                    r"校正",
                    r"风险比",
                    r"比值比",
                ),
            ),
            _item(
                "strobe_13",
                "discussion",
                True,
                "局限性",
                "Limitations",
                "讨论研究的局限性，并评估潜在偏倚的方向和大小。",
                "Discuss limitations of the study and the direction and magnitude of potential bias.",
                (
                    r"\blimitations?\b",
                    r"\bpotential bias\b",
                    r"局限性",
                    r"研究不足",
                    r"局限",
                ),
            ),
            _item(
                "strobe_14",
                "other",
                True,
                "解释与资助",
                "Interpretation and funding",
                "谨慎解释总体结果，并说明研究资助来源及资助方的作用。",
                "Give a cautious overall interpretation and report funding sources and the role of funders.",
                (
                    r"\binterpretation\b",
                    r"\bgenerali[sz]ability\b",
                    r"\bfunding\b",
                    r"\bfunder\b",
                    r"解释",
                    r"外推性",
                    r"资助",
                    r"基金",
                ),
            ),
        ],
    },
    "consort": {
        "id": "consort",
        "name_zh": "CONSORT 随机对照试验报告清单",
        "name_en": "CONSORT Checklist for Randomized Controlled Trials",
        "scope_zh": "两组平行随机对照试验的受试者流程、随机化、盲法与结局报告核心条目。",
        "scope_en": "Core reporting items for parallel-group randomized trials, including flow, randomization, blinding, and outcomes.",
        "items": [
            _item(
                "consort_1",
                "title_abstract",
                True,
                "标题与摘要：识别为随机对照试验",
                "Title and abstract: identify a randomized trial",
                "在标题中识别为随机对照试验，并在结构化摘要中概述设计、方法、结果和结论。",
                "Identify the study as a randomized trial in the title and summarize design, methods, results, and conclusions in a structured abstract.",
                (
                    r"\brandomi[sz]ed (?:controlled )?trial\b",
                    r"\brandomi[sz]ed\b",
                    r"\babstract\b",
                    r"摘要",
                    r"随机对照",
                    r"随机试验",
                ),
            ),
            _item(
                "consort_2",
                "introduction",
                True,
                "背景与目的",
                "Background and objectives",
                "阐述科学背景、理由以及明确的研究目的或假设。",
                "Explain the scientific background, rationale, and specific objectives or hypotheses.",
                (
                    r"\bbackground\b",
                    r"\brationale\b",
                    r"\bobjectives?\b",
                    r"研究背景",
                    r"研究目的",
                    r"背景",
                ),
            ),
            _item(
                "consort_3",
                "methods",
                True,
                "试验设计",
                "Trial design",
                "描述试验设计类型（如平行组、析因或交叉）、分配比例和试验框架。",
                "Describe the trial design (such as parallel-group, factorial, or crossover), allocation ratio, and framework.",
                (
                    r"\btrial design\b",
                    r"\ballocation ratio\b",
                    r"\bparallel[- ]group\b",
                    r"\bfactorial\b",
                    r"\bcrossover\b",
                    r"试验设计",
                    r"分配比例",
                    r"平行组",
                    r"交叉设计",
                ),
            ),
            _item(
                "consort_4",
                "methods",
                True,
                "参与者",
                "Participants",
                "列出纳入和排除标准，并说明招募地点和数据收集环境。",
                "List eligibility criteria and describe settings and locations where data were collected.",
                (
                    r"\beligibility criteria\b",
                    r"\binclusion criteria\b",
                    r"\bexclusion criteria\b",
                    r"\bparticipants\b",
                    r"纳入标准",
                    r"排除标准",
                    r"受试者",
                    r"研究对象",
                ),
            ),
            _item(
                "consort_5",
                "methods",
                True,
                "干预措施",
                "Interventions",
                "详细描述各组干预措施，包括实施方式、剂量、时间和对照条件。",
                "Describe each intervention in detail, including administration, dose, timing, and control conditions.",
                (
                    r"\binterventions?\b",
                    r"\bcontrol group\b",
                    r"\bplacebo\b",
                    r"干预措施",
                    r"对照组",
                    r"安慰剂",
                ),
            ),
            _item(
                "consort_6",
                "methods",
                True,
                "结局指标",
                "Outcomes",
                "完整定义预设的主要和次要结局指标，包括测量方法和评估时间点。",
                "Completely define prespecified primary and secondary outcomes, including measurement methods and time points.",
                (
                    r"\bprimary outcome\b",
                    r"\bsecondary outcome\b",
                    r"\boutcomes?\b",
                    r"主要结局",
                    r"次要结局",
                    r"结局指标",
                ),
            ),
            _item(
                "consort_7",
                "methods",
                True,
                "样本量",
                "Sample size",
                "说明样本量如何确定，包括检验效能、效应量和脱落率假设。",
                "Explain how the sample size was determined, including power, effect size, and attrition assumptions.",
                (
                    r"\bsample size\b",
                    r"\bpower calculation\b",
                    r"\bpower analysis\b",
                    r"样本量",
                    r"检验效能",
                ),
            ),
            _item(
                "consort_8",
                "methods",
                True,
                "随机序列生成",
                "Randomization sequence generation",
                "描述生成随机分配序列的方法，包括区组和分层等限制条件。",
                "Describe the method used to generate the random allocation sequence, including restrictions such as blocking and stratification.",
                (
                    r"\brandom(?:ization|isation) sequence\b",
                    r"\ballocation sequence\b",
                    r"\brandom(?:ization|isation) method\b",
                    r"\bblock randomi[sz]ation\b",
                    r"随机序列",
                    r"随机分配",
                    r"区组随机",
                ),
            ),
            _item(
                "consort_9",
                "methods",
                True,
                "分配隐藏与盲法",
                "Allocation concealment and blinding",
                "描述分配隐藏机制，以及谁在实施、评估和分析阶段被设盲。",
                "Describe the allocation concealment mechanism and who was blinded after assignment during implementation, assessment, and analysis.",
                (
                    r"\ballocation concealment\b",
                    r"\bblind(?:ed|ing)?\b",
                    r"\bmasking\b",
                    r"分配隐藏",
                    r"盲法",
                    r"设盲",
                ),
            ),
            _item(
                "consort_10",
                "methods",
                True,
                "统计方法",
                "Statistical methods",
                "描述比较各组主要和次要结局的方法，以及亚组和校正分析。",
                "Describe methods for comparing primary and secondary outcomes, including subgroup and adjusted analyses.",
                (
                    r"\bstatistical (?:methods?|analys[ie]s)\b",
                    r"\bintention[- ]to[- ]treat\b",
                    r"\bper[- ]protocol\b",
                    r"\bsubgroup analys[ie]s\b",
                    r"统计方法",
                    r"统计分析",
                    r"意向性治疗",
                    r"亚组分析",
                ),
            ),
            _item(
                "consort_11",
                "results",
                True,
                "参与者流程",
                "Participant flow",
                "报告各组随机分配、接受干预和分析的人数，以及失访和排除原因。",
                "Report numbers randomly assigned, receiving the intervention, and analyzed in each group, with reasons for losses and exclusions.",
                (
                    r"\bparticipant flow\b",
                    r"\bflow diagram\b",
                    r"\bnumbers? (?:randomly )?assigned\b",
                    r"\bwere analyzed\b",
                    r"参与者流程",
                    r"流程图",
                    r"随机分配",
                    r"失访",
                ),
            ),
            _item(
                "consort_12",
                "results",
                True,
                "结果与不良事件",
                "Outcomes and harms",
                "报告各组主要和次要结局结果、效应量和精确性，以及重要不良事件。",
                "Report results for primary and secondary outcomes in each group, effect sizes with precision, and important adverse events or harms.",
                (
                    r"\badverse events?\b",
                    r"\bharms?\b",
                    r"\bconfidence interval\b",
                    r"\beffect size\b",
                    r"\bprimary outcome\b",
                    r"不良事件",
                    r"安全性",
                    r"置信区间",
                    r"效应量",
                    r"主要结局",
                ),
            ),
            _item(
                "consort_13",
                "discussion",
                True,
                "解释与局限性",
                "Interpretation and limitations",
                "结合研究结果、局限性及其他相关证据谨慎解释试验发现。",
                "Interpret the trial findings cautiously in light of the results, limitations, and other relevant evidence.",
                (
                    r"\blimitations?\b",
                    r"\binterpretation\b",
                    r"\bgenerali[sz]ability\b",
                    r"局限性",
                    r"解释",
                    r"外推性",
                ),
            ),
            _item(
                "consort_14",
                "other",
                True,
                "资助与注册",
                "Funding and registration",
                "报告试验注册编号、方案获取途径、资助来源及资助方作用。",
                "Report trial registration, where the protocol can be accessed, funding sources, and the role of funders.",
                (
                    r"\bfunding\b",
                    r"\bregistration\b",
                    r"(?<!per[- ])\bprotocol\b",
                    r"资助",
                    r"基金",
                    r"注册",
                    r"研究方案",
                ),
            ),
        ],
    },
    "prisma": {
        "id": "prisma",
        "name_zh": "PRISMA 系统评价与 Meta 分析报告清单",
        "name_en": "PRISMA Checklist for Systematic Reviews and Meta-Analyses",
        "scope_zh": "系统评价和 Meta 分析的检索、筛选、偏倚评估、合成与证据确定性报告核心条目。",
        "scope_en": "Core reporting items for systematic reviews and meta-analyses covering search, screening, bias assessment, synthesis, and certainty.",
        "items": [
            _item(
                "prisma_1",
                "title_abstract",
                True,
                "标题与摘要：识别为系统评价",
                "Title and abstract: identify a systematic review",
                "将研究识别为系统评价或 Meta 分析，并提供结构化摘要。",
                "Identify the report as a systematic review or meta-analysis and provide a structured abstract.",
                (
                    r"\bsystematic review\b",
                    r"\bmeta[- ]analys[ie]s\b",
                    r"\babstract\b",
                    r"摘要",
                    r"系统评价",
                    r"系统综述",
                    r"荟萃分析",
                    r"Meta分析",
                ),
            ),
            _item(
                "prisma_2",
                "introduction",
                True,
                "背景与目的",
                "Rationale and objectives",
                "说明研究背景、理由以及明确的研究问题（如 PICO 框架）。",
                "Describe the rationale in the context of existing knowledge and state the explicit research questions, such as PICO.",
                (
                    r"\brationale\b",
                    r"\bobjectives?\b",
                    r"\bPICO\b",
                    r"\bresearch question\b",
                    r"研究背景",
                    r"研究目的",
                    r"研究问题",
                    r"背景",
                ),
            ),
            _item(
                "prisma_3",
                "methods",
                True,
                "纳入与排除标准",
                "Eligibility criteria",
                "明确纳入和排除标准，包括研究对象、干预、结局和研究设计。",
                "Specify inclusion and exclusion criteria, including study characteristics, interventions, outcomes, and report characteristics.",
                (
                    r"\beligibility criteria\b",
                    r"\binclusion criteria\b",
                    r"\bexclusion criteria\b",
                    r"纳入标准",
                    r"排除标准",
                    r"纳入与排除",
                ),
            ),
            _item(
                "prisma_4",
                "methods",
                True,
                "信息来源",
                "Information sources",
                "列出所有检索的数据库、注册平台、检索日期及补充检索来源。",
                "List all databases, registers, and other information sources searched, with dates and supplementary sources.",
                (
                    r"\binformation sources?\b",
                    r"\bdatabases?\b",
                    r"\bPubMed\b",
                    r"\bEmbase\b",
                    r"数据库",
                    r"检索来源",
                    r"信息来源",
                ),
            ),
            _item(
                "prisma_5",
                "methods",
                True,
                "检索策略",
                "Search strategy",
                "提供至少一个数据库的完整电子检索策略，包括关键词和限定条件。",
                "Present the full electronic search strategy for at least one database, including keywords and limits.",
                (
                    r"\bsearch strategy\b",
                    r"\bsearch terms?\b",
                    r"\bkeywords?\b",
                    r"\bBoolean\b",
                    r"检索策略",
                    r"检索式",
                    r"关键词",
                ),
            ),
            _item(
                "prisma_6",
                "methods",
                True,
                "研究筛选流程",
                "Study selection process",
                "描述文献筛选方法、独立双人筛选以及分歧解决方法。",
                "Describe the methods for screening records, including independent duplicate screening and how disagreements were resolved.",
                (
                    r"\bstudy selection\b",
                    r"\bscreening\b",
                    r"\btwo reviewers\b",
                    r"\bduplicate screening\b",
                    r"文献筛选",
                    r"筛选流程",
                    r"双人独立",
                    r"查重",
                ),
            ),
            _item(
                "prisma_7",
                "methods",
                True,
                "数据提取",
                "Data collection",
                "描述数据提取方法、提取条目、核对过程和缺失数据处理。",
                "Describe data collection methods, data items sought, verification processes, and handling of missing data.",
                (
                    r"\bdata (?:collection|extraction)\b",
                    r"\bextracted data\b",
                    r"\bdata items\b",
                    r"数据提取",
                    r"资料提取",
                    r"提取条目",
                ),
            ),
            _item(
                "prisma_8",
                "methods",
                True,
                "偏倚风险评估",
                "Risk of bias assessment",
                "说明评估纳入研究偏倚风险或质量的方法、工具和评价者。",
                "Describe the methods, tools, and assessors used to evaluate risk of bias or methodological quality in included studies.",
                (
                    r"\brisk of bias\b",
                    r"\bquality assessment\b",
                    r"\b(?-i:RoB)\b",
                    r"\bNewcastle[- ]Ottawa\b",
                    r"偏倚风险",
                    r"质量评价",
                    r"风险评估",
                ),
            ),
            _item(
                "prisma_9",
                "methods",
                True,
                "合成方法",
                "Synthesis methods",
                "描述数据合成方法，包括效应量、模型选择、异质性和发表偏倚评估。",
                "Describe synthesis methods, including effect measures, model choice, heterogeneity assessment, and publication bias evaluation.",
                (
                    r"\bsynthesis methods?\b",
                    r"\bmeta[- ]analys[ie]s\b",
                    r"\bheterogeneity\b",
                    r"\brandom[- ]effects?\b",
                    r"\bpublication bias\b",
                    r"合成方法",
                    r"异质性",
                    r"随机效应",
                    r"发表偏倚",
                ),
            ),
            _item(
                "prisma_10",
                "results",
                True,
                "筛选结果",
                "Study selection results",
                "报告筛选、排除和最终纳入的研究数量及原因，并给出流程图。",
                "Report the numbers of records screened, excluded, and included, with reasons, and present a flow diagram.",
                (
                    r"\bflow diagram\b",
                    r"\bPRISMA flow\b",
                    r"\bstudies (?:were )?included\b",
                    r"\brecords (?:were )?screened\b",
                    r"流程图",
                    r"筛选结果",
                    r"纳入研究",
                    r"文献筛选",
                ),
            ),
            _item(
                "prisma_11",
                "results",
                True,
                "纳入研究特征",
                "Characteristics of included studies",
                "总结纳入研究的设计、对象、干预、结局和偏倚风险。",
                "Summarize the characteristics of included studies, including design, participants, interventions, outcomes, and risk of bias.",
                (
                    r"\bcharacteristics of (?:the )?included studies\b",
                    r"\bstudy characteristics?\b",
                    r"\bsummary of (?:findings|studies)\b",
                    r"纳入研究特征",
                    r"研究特征",
                    r"基线特征",
                ),
            ),
            _item(
                "prisma_12",
                "results",
                True,
                "合成结果",
                "Results of syntheses",
                "报告主要合成结果、汇总效应量及置信区间、异质性和发表偏倚。",
                "Report the main synthesis results, pooled effect estimates with confidence intervals, heterogeneity, and publication bias.",
                (
                    r"\bsummary (?:effect|estimate)\b",
                    r"\bpooled (?:effect|estimate|odds|risk)\b",
                    r"\bconfidence interval\b",
                    r"\bheterogeneity\b",
                    r"汇总效应",
                    r"合并效应",
                    r"置信区间",
                    r"异质性",
                ),
            ),
            _item(
                "prisma_13",
                "discussion",
                True,
                "证据总结与局限性",
                "Evidence summary and limitations",
                "总结证据确定性、研究局限性、结论及其对实践和研究的启示。",
                "Summarize the certainty of evidence, limitations, conclusions, and implications for practice and research.",
                (
                    r"\blimitations?\b",
                    r"\bcertainty of evidence\b",
                    r"\b(?-i:GRADE)\b",
                    r"\binterpretation\b",
                    r"证据总结",
                    r"证据确定性",
                    r"局限性",
                    r"结论",
                ),
            ),
            _item(
                "prisma_14",
                "other",
                True,
                "注册与资助",
                "Registration and funding",
                "报告系统评价方案注册信息、资助来源和利益冲突。",
                "Report the review protocol registration, funding sources, and conflicts of interest.",
                (
                    r"\bregistration\b",
                    r"\bPROSPERO\b",
                    r"\bfunding\b",
                    r"\bconflicts? of interest\b",
                    r"注册",
                    r"资助",
                    r"基金",
                    r"利益冲突",
                ),
            ),
        ],
    },
    "arrive": {
        "id": "arrive",
        "name_zh": "ARRIVE 动物研究报告清单",
        "name_en": "ARRIVE Checklist for Animal Research",
        "scope_zh": "动物实验的伦理、实验设计、随机化与盲法、样本量、饲养和结局报告核心条目。",
        "scope_en": "Core reporting items for animal studies covering ethics, design, randomization, blinding, sample size, husbandry, and outcomes.",
        "items": [
            _item(
                "arrive_1",
                "title_abstract",
                True,
                "标题与摘要：动物研究",
                "Title and abstract: animal research",
                "在标题和摘要中准确概括动物种类、研究设计和主要发现。",
                "Provide an accurate summary in the title and abstract, including the species, study design, and key findings.",
                (
                    r"\babstract\b",
                    r"摘要",
                    r"\banimal (?:study|research|experiment)\b",
                    r"\bmice\b",
                    r"\brats?\b",
                    r"动物实验",
                    r"实验动物",
                    r"小鼠",
                    r"大鼠",
                ),
            ),
            _item(
                "arrive_2",
                "introduction",
                True,
                "背景与目的",
                "Background and objectives",
                "说明科学背景、研究理由、明确目的及使用的动物种类。",
                "Explain the scientific background, rationale, specific objectives, and the animal species used.",
                (
                    r"\bbackground\b",
                    r"\brationale\b",
                    r"\bobjectives?\b",
                    r"研究背景",
                    r"研究目的",
                    r"背景",
                ),
            ),
            _item(
                "arrive_3",
                "methods",
                True,
                "伦理声明",
                "Ethical statement",
                "提供伦理委员会批准编号、许可证信息及遵循的动物福利法规。",
                "Provide the ethics committee approval number, permit information, and the animal welfare regulations followed.",
                (
                    r"\bethic(?:s|al)\b",
                    r"\bIACUC\b",
                    r"\bapproval (?:number|no\.?)\b",
                    r"\bpermit\b",
                    r"伦理",
                    r"伦理委员会",
                    r"批准号",
                    r"动物福利",
                ),
            ),
            _item(
                "arrive_4",
                "methods",
                True,
                "研究设计",
                "Study design",
                "描述实验设计、实验单元、样本分配以及随机化和盲法安排。",
                "Describe the experimental design, experimental unit, sample allocation, and arrangements for randomization and blinding.",
                (
                    r"\bstudy design\b",
                    r"\bexperimental design\b",
                    r"\bexperimental unit\b",
                    r"研究设计",
                    r"实验设计",
                    r"实验单元",
                ),
            ),
            _item(
                "arrive_5",
                "methods",
                True,
                "实验动物",
                "Animals",
                "报告物种、品系、来源、性别、年龄、体重和饲养条件。",
                "Report species, strain, source, sex, age, weight, and husbandry conditions.",
                (
                    r"\bspecies\b",
                    r"\bstrain\b",
                    r"\bsex\b",
                    r"\bhusbandry\b",
                    r"\banimal source\b",
                    r"物种",
                    r"品系",
                    r"性别",
                    r"饲养条件",
                    r"动物来源",
                ),
            ),
            _item(
                "arrive_6",
                "methods",
                True,
                "样本量",
                "Sample size",
                "说明样本量确定方法、检验效能分析和减少动物使用数量的考虑。",
                "Explain how sample size was determined, including power analysis and consideration of reducing animal use.",
                (
                    r"\bsample size\b",
                    r"\bpower analysis\b",
                    r"\bpower calculation\b",
                    r"样本量",
                    r"检验效能",
                    r"(?<![0-9A-Za-z])(?-i:3Rs?)(?![0-9A-Za-z])",
                ),
            ),
            _item(
                "arrive_7",
                "methods",
                True,
                "随机化与分配",
                "Randomization and allocation",
                "描述将动物分配到实验组的方法以及适用的分配隐藏。",
                "Describe the method used to allocate animals to experimental groups and any allocation concealment used.",
                (
                    r"\brandom(?:ization|isation|ly assigned|ly allocated)\b",
                    r"\ballocation\b",
                    r"随机化",
                    r"随机分组",
                    r"分配隐藏",
                ),
            ),
            _item(
                "arrive_8",
                "methods",
                True,
                "盲法",
                "Blinding",
                "说明对实验实施者、结局评估者和数据分析者的设盲方法。",
                "Describe how experimenters, outcome assessors, and data analysts were blinded.",
                (
                    r"\bblind(?:ed|ing)?\b",
                    r"\bmasking\b",
                    r"盲法",
                    r"设盲",
                    r"双盲",
                ),
            ),
            _item(
                "arrive_9",
                "methods",
                True,
                "实验流程",
                "Experimental procedures",
                "详细描述干预措施、麻醉镇痛、手术操作、给药和处死方法。",
                "Describe interventions, anesthesia and analgesia, surgical procedures, dosing, and methods of euthanasia in detail.",
                (
                    r"\bexperimental procedures?\b",
                    r"\ban(?:ae|e)sthesia\b",
                    r"\banalgesia\b",
                    r"\beuthanasia\b",
                    r"\bsurgical procedure\b",
                    r"实验流程",
                    r"麻醉",
                    r"镇痛",
                    r"处死",
                    r"手术",
                ),
            ),
            _item(
                "arrive_10",
                "methods",
                True,
                "结局指标",
                "Outcomes",
                "明确定义主要和次要结局指标、测量方法和观察时间点。",
                "Clearly define primary and secondary outcomes, measurement methods, and observation time points.",
                (
                    r"\boutcomes?\b",
                    r"\bprimary outcome\b",
                    r"\bsecondary outcome\b",
                    r"\bmeasured\b",
                    r"结局指标",
                    r"主要结局",
                    r"次要结局",
                    r"检测指标",
                ),
            ),
            _item(
                "arrive_11",
                "methods",
                True,
                "统计方法",
                "Statistical methods",
                "描述统计方法、分析单元、统计软件及离群值和缺失数据处理。",
                "Describe statistical methods, the unit of analysis, software, and handling of outliers and missing data.",
                (
                    r"\bstatistical (?:methods?|analys[ie]s)\b",
                    r"\banalysis unit\b",
                    r"\bsoftware\b",
                    r"统计方法",
                    r"统计分析",
                    r"分析单元",
                    r"统计软件",
                ),
            ),
            _item(
                "arrive_12",
                "results",
                True,
                "结果：样本与基线数据",
                "Results: numbers and baseline data",
                "报告各组纳入、排除和分析的动物数量及基线特征。",
                "Report the numbers of animals included, excluded, and analyzed in each group, with baseline characteristics.",
                (
                    r"\bnumbers? (?:of )?animals\b",
                    r"\bbaseline (?:data|characteristics?)\b",
                    r"\bexcluded\b",
                    r"动物数量",
                    r"基线数据",
                    r"基线特征",
                    r"排除",
                ),
            ),
            _item(
                "arrive_13",
                "results",
                True,
                "结果：结局与不良事件",
                "Results: outcomes and adverse events",
                "报告主要和次要结局结果、效应量、精确性以及死亡和不良事件。",
                "Report primary and secondary outcome results, effect sizes with precision, mortality, and adverse events.",
                (
                    r"\badverse events?\b",
                    r"\bmortality\b",
                    r"\bconfidence interval\b",
                    r"\beffect size\b",
                    r"不良事件",
                    r"死亡率",
                    r"置信区间",
                    r"效应量",
                ),
            ),
            _item(
                "arrive_14",
                "discussion",
                True,
                "讨论、局限性与资助",
                "Discussion, limitations, and funding",
                "解释结果、讨论局限性与外推性，并说明替代、减少和优化动物使用的考虑及资助来源。",
                "Interpret the results, discuss limitations and generalisability, and describe replacement, reduction, and refinement considerations and funding sources.",
                (
                    r"\blimitations?\b",
                    r"\binterpretation\b",
                    r"\bgenerali[sz]ability\b",
                    r"\bfunding\b",
                    r"\b3Rs?\b",
                    r"局限性",
                    r"解释",
                    r"外推性",
                    r"资助",
                    r"实验动物伦理",
                ),
            ),
        ],
    },
    "tripod_ai": {
        "id": "tripod_ai",
        "name_zh": "TRIPOD+AI 临床预测模型报告清单",
        "name_en": "TRIPOD+AI Checklist for Clinical Prediction Models",
        "scope_zh": "使用人工智能或机器学习方法开发与验证临床预测模型的报告规范核心条目。",
        "scope_en": "Core reporting items for clinical prediction models developed or validated with artificial intelligence or machine learning.",
        "items": [
            _item(
                "tripod_ai_1",
                "title_abstract",
                True,
                "标题与摘要：预测模型研究",
                "Title and abstract: prediction model study",
                "在标题和摘要中识别为使用人工智能的临床预测模型研究，并结构化概述目标、数据、方法和性能。",
                "Identify the report as a clinical prediction model study using artificial intelligence and provide a structured abstract covering objectives, data, methods, and performance.",
                (
                    r"\bprediction model\b",
                    r"\bclinical prediction\b",
                    r"\bmachine learning\b",
                    r"\bartificial intelligence\b",
                    r"\babstract\b",
                    r"预测模型",
                    r"人工智能",
                    r"机器学习",
                    r"摘要",
                ),
            ),
            _item(
                "tripod_ai_2",
                "introduction",
                True,
                "背景与目的",
                "Background and objectives",
                "说明临床背景、现有模型不足、研究目的和预期使用者。",
                "Explain the clinical context, limitations of existing models, study objectives, and intended users.",
                (
                    r"\bbackground\b",
                    r"\brationale\b",
                    r"\bobjectives?\b",
                    r"\bclinical context\b",
                    r"研究背景",
                    r"研究目的",
                    r"临床背景",
                    r"背景",
                ),
            ),
            _item(
                "tripod_ai_3",
                "methods",
                True,
                "数据来源与样本",
                "Data sources and sample",
                "描述数据来源、研究场所、时间范围、纳入排除标准及样本量确定。",
                "Describe the data sources, study setting, time period, eligibility criteria, and how sample size was determined.",
                (
                    r"\bdata sources?\b",
                    r"\bstudy population\b",
                    r"\bsample size\b",
                    r"\bstudy period\b",
                    r"数据来源",
                    r"研究人群",
                    r"样本量",
                    r"研究时间",
                ),
            ),
            _item(
                "tripod_ai_4",
                "methods",
                True,
                "参与者、预测因素与结局",
                "Participants, predictors, and outcome",
                "定义研究对象、结局指标、预测因素及其在预测时点的可获得性。",
                "Define participants, the outcome, predictors, and their availability at the time of prediction.",
                (
                    r"\beligibility criteria\b",
                    r"\boutcome definition\b",
                    r"\bpredictors?\b",
                    r"\bparticipants?\b",
                    r"研究对象",
                    r"纳入标准",
                    r"结局定义",
                    r"预测因素",
                    r"预测变量",
                ),
            ),
            _item(
                "tripod_ai_5",
                "methods",
                True,
                "人工智能模型类型",
                "AI model type and architecture",
                "说明模型类型、算法架构、版本、预训练数据来源以及是否使用迁移学习或微调。",
                "Describe the model type, algorithm and architecture, version, pretraining data, and whether transfer learning or fine-tuning was used.",
                (
                    r"\balgorithm\b",
                    r"\barchitecture\b",
                    r"\bneural network\b",
                    r"\bdeep learning\b",
                    r"\bpretrain(?:ed|ing)\b",
                    r"\bfine[- ]tun(?:ed|ing)\b",
                    r"算法",
                    r"模型架构",
                    r"神经网络",
                    r"深度学习",
                    r"预训练",
                    r"微调",
                ),
            ),
            _item(
                "tripod_ai_6",
                "methods",
                True,
                "预测因素定义与预处理",
                "Predictor definitions and preprocessing",
                "描述预测因素的定义、测量时点、缺失值处理、标准化和数据预处理流程。",
                "Describe predictor definitions, timing of measurement, missing value handling, standardization, and preprocessing steps.",
                (
                    r"\bpreprocessing\b",
                    r"\bmissing (?:data|values)\b",
                    r"\bimputation\b",
                    r"\bstandardization\b",
                    r"\bfeature (?:selection|engineering)\b",
                    r"预处理",
                    r"缺失值",
                    r"插补",
                    r"标准化",
                    r"特征工程",
                    r"特征选择",
                ),
            ),
            _item(
                "tripod_ai_7",
                "methods",
                True,
                "模型开发与内部验证",
                "Model development and internal validation",
                "描述训练集与验证集划分、超参数调优、内部验证方法以及避免过拟合的策略。",
                "Describe the training and validation splits, hyperparameter tuning, internal validation, and strategies to avoid overfitting.",
                (
                    r"\btraining (?:set|data|cohort)\b",
                    r"\bvalidation (?:set|cohort|data)\b",
                    r"\bhyperparameters?\b",
                    r"\bcross[- ]validation\b",
                    r"\binternal validation\b",
                    r"训练集",
                    r"验证集",
                    r"超参数",
                    r"交叉验证",
                    r"内部验证",
                ),
            ),
            _item(
                "tripod_ai_8",
                "methods",
                True,
                "模型性能评价",
                "Performance measures",
                "报告区分度、校准度等性能指标，以及阈值选择依据和临床适用性。",
                "Report performance measures such as discrimination and calibration, the rationale for thresholds, and clinical utility.",
                (
                    r"\bdiscrimination\b",
                    r"\bcalibration\b",
                    r"\bAUROC\b",
                    r"\bAUC\b",
                    r"\bC[- ]statistic\b",
                    r"\bF1 score\b",
                    r"\bsensitivity\b",
                    r"区分度",
                    r"校准",
                    r"受试者工作特征",
                    r"曲线下面积",
                    r"敏感度",
                ),
            ),
            _item(
                "tripod_ai_9",
                "methods",
                True,
                "公平性与偏倚",
                "Fairness and bias",
                "描述亚组和公平性分析、潜在偏倚来源以及对健康不平等的评估。",
                "Describe subgroup and fairness analyses, potential sources of bias, and assessment of health inequities.",
                (
                    r"\bfairness\b",
                    r"\bsubgroup\b",
                    r"\bbias\b",
                    r"\bequity\b",
                    r"\bunderrepresented\b",
                    r"公平性",
                    r"亚组",
                    r"偏倚",
                    r"健康公平",
                    r"不平等",
                ),
            ),
            _item(
                "tripod_ai_10",
                "methods",
                False,
                "外部验证与模型更新",
                "External validation and model updating",
                "报告外部验证队列、校准更新及模型可迁移性评估（如适用）。",
                "Report external validation cohorts, recalibration, and assessment of model transportability where applicable.",
                (
                    r"\bexternal validation\b",
                    r"\bexternal cohort\b",
                    r"\bmodel updat(?:e|ing)\b",
                    r"\brecalibration\b",
                    r"外部验证",
                    r"外部队列",
                    r"模型更新",
                    r"再校准",
                ),
            ),
            _item(
                "tripod_ai_11",
                "results",
                True,
                "结果：参与者流程与模型表现",
                "Results: participant flow and model performance",
                "报告参与者筛选流程、样本特征、模型参数以及内部和外部验证性能。",
                "Report participant flow, sample characteristics, model parameters, and internal and external validation performance.",
                (
                    r"\bparticipant flow\b",
                    r"\bflow diagram\b",
                    r"\bmodel performance\b",
                    r"\bconfidence interval\b",
                    r"参与者流程",
                    r"流程图",
                    r"模型性能",
                    r"置信区间",
                ),
            ),
            _item(
                "tripod_ai_12",
                "results",
                True,
                "结果：亚组表现与局限性",
                "Results: subgroup performance and limitations",
                "报告不同亚组的模型性能，并讨论局限性、潜在偏倚和适用边界。",
                "Report model performance across subgroups and discuss limitations, potential bias, and boundaries of applicability.",
                (
                    r"\blimitations?\b",
                    r"\bsubgroup analys[ie]s\b",
                    r"\bheterogeneity\b",
                    r"局限性",
                    r"亚组分析",
                    r"异质性",
                ),
            ),
            _item(
                "tripod_ai_13",
                "other",
                True,
                "可重复性与代码共享",
                "Reproducibility and code sharing",
                "说明模型代码、训练数据、参数配置和分析脚本的共享情况或获取途径。",
                "Describe the availability of model code, training data, parameter configurations, and analysis scripts.",
                (
                    r"\bcode (?:is )?available\b",
                    r"\bopen[- ]source\b",
                    r"\breproducib(?:le|ility)\b",
                    r"\bdata availability\b",
                    r"\bGitHub\b",
                    r"代码可用",
                    r"开源",
                    r"可重复",
                    r"数据共享",
                    r"代码共享",
                ),
            ),
            _item(
                "tripod_ai_14",
                "other",
                True,
                "伦理、注册与资助",
                "Ethics, registration, and funding",
                "报告伦理审批、研究注册、方案获取、资助来源和利益冲突。",
                "Report ethics approval, study registration, protocol access, funding sources, and conflicts of interest.",
                (
                    r"\bethic(?:s|al) approval\b",
                    r"\bregistration\b",
                    r"\bfunding\b",
                    r"\bconflicts? of interest\b",
                    r"伦理审批",
                    r"注册",
                    r"资助",
                    r"利益冲突",
                ),
            ),
        ],
    },
}

# Internal immutable snapshots so callers mutating public copies cannot alter audits.
_CHECKLISTS: dict[str, dict[str, Any]] = copy.deepcopy(REPORTING_CHECKLISTS)

# ASCII word boundaries, so a term is still found when Chinese text touches it.
_FLAGS = re.IGNORECASE | re.ASCII

_COMPILED_ITEMS: dict[str, list[tuple[dict[str, Any], re.Pattern[str]]]] = {}
for _checklist_id, _checklist in _CHECKLISTS.items():
    _compiled: list[tuple[dict[str, Any], re.Pattern[str]]] = []
    for _entry in _checklist["items"]:
        _combined = "|".join(f"(?:{pattern})" for pattern in _entry["patterns"])
        _compiled.append((_entry, re.compile(_combined, _FLAGS)))
    _COMPILED_ITEMS[_checklist_id] = _compiled

_CROSS_SECTIONAL_RE = re.compile(
    r"cross[- ]sectional|横截面|横断面",
    re.IGNORECASE,
)
_CAUSAL_CLAIM_RE = re.compile(
    r"\bprove[sd]? (?:causality|causation)\b|\bcausal driver\b"
    r"|(?<!all )(?<!other )(?<!these )(?<!common )(?<!possible )"
    r"\bcauses (?!of\b|and\b|or\b|are\b|were\b|for\b|in\b|include)"
    r"|\bcaused (?!by\b)|\bleads? to\b|\bdrives (?!of\b|and\b|or\b|are\b|were\b)"
    r"|因果驱动|证明因果|证明了因果",
    _FLAGS,
)
_NEGATION_RE = re.compile(
    r"\b(?:not(?! only)|cannot|can't|no|nor|never|neither|without|unable|whether)\b",
    _FLAGS,
)
_CLAUSE_END_RE = re.compile(r"[.;:!?,\n\u3002\uff1b\uff0c]|\bbut\b", _FLAGS)
# Only these checklists can describe a cross-sectional study.
_CROSS_SECTIONAL_CHECKLISTS = frozenset({"strobe", "tripod_ai"})
_NEGATION_WINDOW = 80


def _validate_lang(lang: Any) -> str:
    if not isinstance(lang, str) or lang not in _VALID_LANGS:
        raise ValueError("lang must be 'zh' or 'en'")
    return lang


def _validate_text(text: Any) -> str:
    if not isinstance(text, str):
        raise TypeError("text must be a string")
    return text


def _excerpt(line: str, start: int = 0, limit: int = 200) -> str:
    """Trim ``line`` to ``limit`` characters around the match at ``start``."""
    lead = len(line) - len(line.lstrip())
    stripped = line.strip()
    if len(stripped) <= limit:
        return stripped
    begin = max(0, min(start - lead - limit // 4, len(stripped) - limit + 3))
    head = "..." if begin else ""
    body = stripped[begin:]
    if len(head) + len(body) <= limit:
        return head + body
    return head + body[: limit - 3 - len(head)].rstrip() + "..."


def _unwrap(lines: list[str]) -> tuple[str, list[int]]:
    """Join hard-wrapped lines so phrases match across a line break.

    Blank lines stay as paragraph breaks.  The second value holds the offset at
    which each source line starts in the joined text.
    """
    parts: list[str] = []
    starts: list[int] = []
    offset = 0
    for index, line in enumerate(lines):
        body = line.strip()
        starts.append(offset)
        if not body or index + 1 >= len(lines) or not lines[index + 1].strip():
            separator = "\n"
        else:
            separator = "" if body.endswith("-") else " "
        parts.append(body + separator)
        offset += len(body) + len(separator)
    return "".join(parts), starts


def _first_causal_claim(joined: str) -> int | None:
    for match in _CAUSAL_CLAIM_RE.finditer(joined):
        before = joined[max(0, match.start() - _NEGATION_WINDOW) : match.start()]
        clause = _CLAUSE_END_RE.split(before)[-1]
        if _NEGATION_RE.search(clause) is None:
            return match.start()
    return None


def list_reporting_checklists() -> list[dict[str, Any]]:
    """Return deep-copied summary metadata for all available checklists."""
    summaries: list[dict[str, Any]] = []
    for checklist in _CHECKLISTS.values():
        items = checklist["items"]
        summaries.append(
            {
                "id": checklist["id"],
                "name_zh": checklist["name_zh"],
                "name_en": checklist["name_en"],
                "scope_zh": checklist["scope_zh"],
                "scope_en": checklist["scope_en"],
                "item_count": len(items),
                "required_count": sum(1 for item in items if item["required"]),
            }
        )
    return copy.deepcopy(summaries)


def get_reporting_checklist(checklist_id: str) -> dict[str, Any]:
    """Return a deep copy of a single checklist definition."""
    if not isinstance(checklist_id, str) or checklist_id not in _CHECKLISTS:
        raise KeyError(checklist_id)
    return copy.deepcopy(_CHECKLISTS[checklist_id])


def audit_manuscript_checklist(
    text: str,
    checklist_id: str,
    *,
    lang: str = "zh",
) -> dict[str, Any]:
    """Audit manuscript text against one EQUATOR reporting checklist."""
    _validate_lang(lang)
    text = _validate_text(text)
    if not isinstance(checklist_id, str) or checklist_id not in _COMPILED_ITEMS:
        raise KeyError(checklist_id)

    compiled_items = _COMPILED_ITEMS[checklist_id]
    matched: dict[int, tuple[int, str]] = {}
    lines = text.splitlines()
    joined, starts = _unwrap(lines)
    for index, (_entry, pattern) in enumerate(compiled_items):
        match = pattern.search(joined)
        if match is None:
            continue
        line_index = bisect_right(starts, match.start()) - 1
        column = match.start() - starts[line_index]
        matched[index] = (line_index + 1, _excerpt(lines[line_index].strip(), column))

    lang_key = "zh" if lang == "zh" else "en"
    items_out: list[dict[str, Any]] = []
    present_count = 0
    required_missing_count = 0
    for index, (entry, _pattern) in enumerate(compiled_items):
        hit = matched.get(index)
        status = "present" if hit is not None else "missing"
        if hit is not None:
            present_count += 1
            matched_line, matched_excerpt = hit
        else:
            matched_line, matched_excerpt = None, None
            if entry["required"]:
                required_missing_count += 1
        items_out.append(
            {
                "id": entry["id"],
                "section": entry["section"],
                "required": entry["required"],
                "status": status,
                "matched_line": matched_line,
                "matched_excerpt": matched_excerpt,
                "title": entry[f"title_{lang_key}"],
                "guidance": entry[f"guidance_{lang_key}"],
            }
        )

    red_flags: list[dict[str, Any]] = []
    causal_at: int | None = None
    if checklist_id in _CROSS_SECTIONAL_CHECKLISTS and _CROSS_SECTIONAL_RE.search(joined):
        causal_at = _first_causal_claim(joined)
    if causal_at is not None:
        red_flags.append(
            {
                "code": "cross_sectional_causality",
                "severity": "warning",
                "message_zh": "文本将横断面研究设计表述为因果推断；横断面数据通常只能支持关联而非因果。",
                "message_en": "The text makes causal claims for a cross-sectional design; cross-sectional data generally support associations rather than causality.",
                "line": bisect_right(starts, causal_at),
            }
        )

    total_items = len(compiled_items)
    missing_count = total_items - present_count
    coverage_pct = (
        round(100.0 * present_count / total_items, 1) if total_items else 0.0
    )
    return {
        "checklist_id": checklist_id,
        "total_items": total_items,
        "present_count": present_count,
        "missing_count": missing_count,
        "required_missing_count": required_missing_count,
        "coverage_pct": coverage_pct,
        "items": items_out,
        "red_flags": red_flags,
    }


def _md_cell(value: Any) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return text.replace("\\", "\\\\").replace("|", "\\|")


def render_checklist_markdown(
    audit_result: dict[str, Any],
    *,
    lang: str = "zh",
) -> str:
    """Render an audit result as a submission-ready GitHub-Flavored Markdown report."""
    _validate_lang(lang)
    if not isinstance(audit_result, dict):
        raise TypeError("audit_result must be a dict")

    checklist_id = str(audit_result.get("checklist_id", ""))
    checklist = _CHECKLISTS.get(checklist_id)
    if lang == "zh":
        title_name = checklist["name_zh"] if checklist else checklist_id
        heading = f"## EQUATOR 报告清单核查：{title_name}（{checklist_id}）"
        summary_labels = (
            "总条目",
            "已报告",
            "未报告",
            "必报条目缺失",
            "覆盖率",
        )
        headers = (
            "编号",
            "章节",
            "必报",
            "状态",
            "条目",
            "行号",
            "匹配摘录",
            "指导说明",
        )
        yes_label, no_label = "是", "否"
        present_label, missing_label = "已报告", "未报告"
        flag_heading = "### 风险提示"
        line_label = "第 {line} 行"
        flag_key = "message_zh"
    else:
        title_name = checklist["name_en"] if checklist else checklist_id
        heading = f"## EQUATOR Reporting Checklist Audit: {title_name} ({checklist_id})"
        summary_labels = (
            "Total items",
            "Present",
            "Missing",
            "Required missing",
            "Coverage",
        )
        headers = (
            "ID",
            "Section",
            "Required",
            "Status",
            "Item",
            "Line",
            "Matched excerpt",
            "Guidance",
        )
        yes_label, no_label = "Yes", "No"
        present_label, missing_label = "Present", "Missing"
        flag_heading = "### Red Flags"
        line_label = "line {line}"
        flag_key = "message_en"

    lines: list[str] = [heading, ""]
    coverage = audit_result.get("coverage_pct", 0.0)
    lines.extend(
        [
            f"- {summary_labels[0]}: {_md_cell(audit_result.get('total_items', 0))}",
            f"- {summary_labels[1]}: {_md_cell(audit_result.get('present_count', 0))}",
            f"- {summary_labels[2]}: {_md_cell(audit_result.get('missing_count', 0))}",
            f"- {summary_labels[3]}: {_md_cell(audit_result.get('required_missing_count', 0))}",
            f"- {summary_labels[4]}: {_md_cell(coverage)}%",
            "",
            "| " + " | ".join(headers) + " |",
            "| " + " | ".join("---" for _ in headers) + " |",
        ]
    )

    for item in audit_result.get("items", []) or []:
        status_raw = item.get("status", "missing")
        if status_raw == "present":
            status_label = present_label
        else:
            status_label = missing_label
        required_label = yes_label if item.get("required") else no_label
        line_value = item.get("matched_line")
        line_text = "" if line_value is None else line_value
        row = (
            item.get("id", ""),
            item.get("section", ""),
            required_label,
            status_label,
            item.get("title", ""),
            line_text,
            item.get("matched_excerpt", ""),
            item.get("guidance", ""),
        )
        lines.append("| " + " | ".join(_md_cell(cell) for cell in row) + " |")

    red_flags = audit_result.get("red_flags", []) or []
    if red_flags:
        lines.extend(["", flag_heading, ""])
        for flag in red_flags:
            code = _md_cell(flag.get("code", "flag"))
            severity = _md_cell(flag.get("severity", "warning"))
            line_value = flag.get("line")
            location = line_label.format(line=line_value) if line_value is not None else ""
            message = _md_cell(flag.get(flag_key, ""))
            prefix = f"- **{code}** ({severity}"
            if location:
                prefix += f", {location}"
            prefix += f"): {message}"
            lines.append(prefix)

    return "\n".join(lines) + "\n"
