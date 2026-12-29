# OpenSciDesk 离线科研工具箱使用手册

[English](research-toolkit.md) · [零基础快速上手](lab-quickstart_zh.md) · [返回项目介绍](../README_zh.md)

OpenSciDesk 内置一组在本机离线运行的生物医学科研辅助工具，覆盖临床数据体检与脱敏、样本量与功效、统计方法选择、期刊图版预检、报告规范自查、文献引文核对、投稿打包七项工作。核心计算只依赖 Python 标准库，不联网、不调用云端模型、不上传文件；同一份输入在同一版本下会得到一致结果。

关于 Token：这些工具在本地执行时本身不消耗 Token。如果你在对话里让助手调用工具或解释结果，那一轮对话仍按正常模型用量计费。安装与模型连接步骤见[零基础快速上手](lab-quickstart_zh.md)，英文说明见 [English handbook](research-toolkit.md)。

## 速查表

| 你要解决的事 | 什么时候用 | 对应模块 | 本地执行是否消耗 Token |
| --- | --- | --- | --- |
| 临床数据体检、隐私信息扫描、可逆匿名化 | 把表格发给模型、同事或上传之前 | `openscidesk/preview/data_health.py` | 否 |
| 样本量、检验效能与失访率校正 | 写标书、伦理申请或论文方法学部分之前 | `openscidesk/sample_size.py` | 否 |
| 选择统计检验、生成 Table 1 脚注 | 统计分析前，或表格定稿前 | `openscidesk/stat_advisor.py` | 否 |
| 期刊图版预检与出图参数 | 图做好后、投稿前 | `openscidesk/documents/journal_specs.py` | 否 |
| EQUATOR 报告规范查漏补缺 | 投稿前检查方法学和结果是否漏报 | `openscidesk/review/reporting_checklists.py` | 否 |
| 文献库解析、去重与引文交叉核对 | 改稿或投稿前整理 `.bib` / `.ris` | `openscidesk/documents/bib_audit.py` | 否 |
| 一键打包图、表、方法草稿与 ZIP | 交稿、存档或发给合作者 | `openscidesk/documents/deliverable_bundle.py` | 否 |

表中“否”指工具在本地执行本身不消耗 Token；把结果交给对话里的模型解读或改写，仍按该轮对话计费。

## 开始前：三种使用方式

1. **在对话里使用**：直接告诉助手文件在哪里、想做什么，由助手在本地调用这些函数。适合不写代码的同学。注意对话轮次会消耗模型 Token，只把真正需要模型判断的部分放进对话。
2. **本机 Python 脚本（批量处理推荐，0 Token）**：把下面的示例保存成 `.py` 文件，在终端进入项目目录后运行 `PYTHONPATH=. python3 你的脚本.py`。桌面版已内置 Python 环境，一般不需要另外安装。示例中的路径和数字只用于演示，替换成你自己的文件与参数即可。
3. **本地 HTTP 接口（供界面或二次开发集成，0 Token）**：工具接口挂在 `/api/v1/osd/toolkit/` 下，例如 `GET /api/v1/osd/toolkit/journals`、`POST /api/v1/osd/toolkit/sample-size`、`POST /api/v1/osd/toolkit/bib-audit`。数据体检另有接口 `GET /api/v1/osd/preview/data-health`。接口清单以 `openscidesk/research_toolkit_routes.py` 为准。

---

## 1. 临床数据体检与可逆脱敏

**什么时候用**：拿到临床表格、文献库、PDF 或单细胞矩阵，准备分析或发给别人之前。先看清编码、缺失、重复和列类型，再确认有没有能直接认出患者的身份信息。

**对应模块**：`openscidesk/preview/data_health.py`

| 函数 | 用途 | 关键说明 |
| --- | --- | --- |
| `inspect_data_health(path, *, max_rows=2000, filename=None)` | 生成一份数据健康卡片 | 行数会完整统计，列统计使用前 `max_rows` 行；超过时会在 `warnings` 中说明 |
| `scan_file_pii(path, *, max_rows=500)` | 只扫描表格中的个人身份信息 | 默认看前 500 行；只返回脱敏示例，不返回原始值 |
| `is_valid_prc_id_18(value)` | 校验 18 位中国居民身份证号 | 检查格式、出生日期和 ISO 7064 Mod 11-2 校验码 |
| `anonymize_tabular_file(src_path, out_path, mapping_dir, *, columns=None)` | 生成匿名副本和可逆映射文件 | `mapping_dir` 必须在输出工作区之外；可指定只处理某些列 |
| `deanonymize_table(src_path, mapping_path, out_path)` | 在本机把匿名表还原成原表 | `out_path` 不能覆盖原文件 |

### 支持的文件与检查内容

| 文件类型 | 检查内容 |
| --- | --- |
| `.csv`、`.tsv`、`.xlsx` | 自动识别编码：优先 `UTF-8-SIG`（带 BOM 的 UTF-8），其次 `UTF-8`，最后 `GB18030`；识别旧版中文编码时给出提示。自动识别分隔符（TSV 固定用制表符，CSV 在 `,`、`\t`、`;`、`|` 中判断）。输出行列数、缺失单元格比例、抽样行中的重复行数、每列推断类型、缺失率、唯一值数量、最小值、中位数和最大值；缺失率超过 30%、常量列、数值与文本混用会给出提示。含隐私信息的列不显示数值极值。 |
| `.bib`、`.ris` | 文献条目数量；BibTeX 还会按条目类型统计。没有发现条目时给出提示。 |
| `.pdf` | 粗略估计页数（扫描未压缩的页面对象），并检查是否存在嵌入文字线索；如果像纯图片 PDF，会提醒可能需要 OCR。页数只是启发式估计。 |
| `.h5ad`、`.rds` | 检查文件头是否符合 HDF5 或 RDS 序列化签名；文件大于 100 MB 时提醒改用远端计算或抽样读取。 |

### 个人身份信息（PII）检测

工具会根据列名和单元格内容识别以下类别。注意列名匹配同时支持常见中文列名和英文列名（例如 `patient_name`、`phone`、`mrn`、`email`、`dob`、`address`）。

| 类别代码 | 说明 | 风险级别 |
| --- | --- | --- |
| `prc_national_id` | 18 位中国居民身份证号（严格校验出生日期与校验码） | 高 |
| `phone` | 手机号或联系电话（大陆与国际号码） | 高 |
| `mrn` | 病历号、住院号、门诊号或患者 ID | 高 |
| `patient_name` | 患者姓名 | 高 |
| `email` | 电子邮箱 | 低 |
| `address` | 街道地址或住址 | 低 |
| `dob` | 出生日期 | 低 |

只要命中任一高风险类别，整体风险等级就是 `high`；没有高风险但发现其他类别时为 `low`；完全没有发现时为 `none`。返回的 `findings` 只包含脱敏示例（例如保留首尾少量字符、其余用 `*` 代替）和命中次数，**不会返回原始隐私值**。

### 匿名化与还原

发现高风险信息后，先在本地生成匿名副本：

1. 调用 `anonymize_tabular_file`，在同一个工作区写出匿名化副本；原始文件保持不动。
2. 默认把所有识别出的敏感列替换成可读编号：患者姓名 `PAT_0001`、身份证 `ID_0001`、电话 `TEL_0001`、病历号 `MRN_0001`、邮箱 `EML_0001`、地址 `ADR_0001`、出生日期 `DOB_0001`。相同的原始值会映射到相同的编号，便于后续按列分析。
3. 可逆映射文件保存在工作区之外。应用流程中的默认位置是 `~/.openscidesk/pii-mappings/<session_id>/<文件名>.mapping.json`，目录权限 `0700`，文件权限 `0600`。接口只返回映射文件路径和 SHA-256，不返回映射内容。
4. 需要还原时，在本机调用 `deanonymize_table` 并指定新的输出文件。映射文件相当于钥匙，不要上传、不要随工作区或分享包发送，也不要放进版本库。

**示例**：

```python
from pathlib import Path
from openscidesk.preview.data_health import (
    anonymize_tabular_file,
    deanonymize_table,
    inspect_data_health,
)

card = inspect_data_health("data/cohort.csv")
print(card["encoding"], card["pii"]["risk_level"])
for warning in card["warnings"]:
    print(warning)

mapping_dir = Path.home() / ".openscidesk" / "pii-mappings" / "demo-session"
anon = anonymize_tabular_file(
    "data/cohort.csv",
    "data/cohort_anon.csv",
    mapping_dir,  # 必须在输出工作区之外
)
print(anon["anonymized_columns"], anon["mapping_sha256"])

restored = deanonymize_table(
    "data/cohort_anon.csv",
    anon["mapping_path"],
    "data/cohort_restored.csv",
)
print(restored["restored_values"])
```

**操作提醒**：

- 编码识别不能修复内容乱码。如果表格仍显示异常，先用表格软件另存为 UTF-8 再导入。
- 隐私检测依赖列名和正则规则，是初筛而非穷尽审计。命中 `low` 或 `none` 也要人工看一眼是否有遗漏，确认后再共享。
- 匿名化针对表格文件（CSV、TSV、XLSX）。写出 `.xlsx` 需要可选包 `openpyxl`；环境没有时，可先另存为 CSV 再匿名化。
- 匿名化工具不替代伦理审查、知情同意和数据使用协议。即使已经脱敏，也要按所在机构要求管理数据和映射文件。

---

## 2. 样本量与功效计算器

**什么时候用**：写基金申请书、伦理申请或论文方法学部分，需要说明每组需要多少例、为什么是这个数、失访后要招多少人时。

**对应模块**：`openscidesk/sample_size.py`

| 函数 | 适用场景 | 必填参数 | 可选参数（默认值） |
| --- | --- | --- | --- |
| `sample_size_two_means(mean_diff, sd, ...)` | 两组独立样本的均值比较（连续结局） | 均值差 `mean_diff`、标准差 `sd` | `alpha=0.05`、`power=0.80`、`ratio=1.0`、`two_sided=True`、`dropout_rate=0.0` |
| `sample_size_two_proportions(p1, p2, ...)` | 两组率或比例的优效性比较 | 两组比例 `p1`、`p2`（不能相等） | `alpha=0.05`、`power=0.80`、`ratio=1.0`、`two_sided=True`、`continuity_correction=False`、`dropout_rate=0.0` |
| `sample_size_paired_means(mean_diff, sd_diff, ...)` | 配对设计（自身前后或匹配对）的均值差 | 差值均值 `mean_diff`、差值标准差 `sd_diff` | `alpha=0.05`、`power=0.80`、`two_sided=True`、`dropout_rate=0.0` |
| `sample_size_survival_logrank(hr, event_prob, ...)` | 生存时间或时间-事件结局，Schoenfeld 对数秩公式 | 风险比 `hr`（不能等于 1）、总体事件发生概率 `event_prob` | `alpha=0.05`、`power=0.80`、`ratio=1.0`、`two_sided=True`、`dropout_rate=0.0` |
| `sample_size_single_proportion_ci(expected_prop, half_width, ...)` | 单组率的估计精度（置信区间半宽），不是两组检验效能 | 预期比例 `expected_prop`、目标半宽 `half_width` | `confidence=0.95`、`dropout_rate=0.0` |
| `format_grant_justification(result, *, lang="zh")` | 把计算结果整理成一段可直接粘贴的样本量依据 | 上述任一函数返回的结果字典 | `lang="zh"` 输出中文，`lang="en"` 输出英文 |
| `norm_cdf(z)`、`norm_ppf(p)` | 标准正态分布的累积分布与分位数函数 | `z` 或概率 `p` | 供需要自行推导时使用，日常一般不用直接调用 |

说明：

- `ratio` 是第二组与第一组的样本量之比 `n2 / n1`，默认 `1.0` 表示两组等量；设计不均衡时按实际分配比填写。
- `dropout_rate` 是预计失访或无效病例的比例，取值必须在 `[0, 1)` 内。工具按**每组**向上取整校正：`ceil(n / (1 - dropout_rate))`，两组分别计算，而不是只在总样本上加一个比例。
- 返回结果包含 `method`、`formula_name`、`params`、`n_group1`、`n_group2`、`n_total`、`n_group1_with_dropout`、`n_group2_with_dropout`、`n_total_with_dropout`；生存分析结果还包含 `required_events`（所需事件数）。
- 参数会严格校验。例如 `p1 == p2`、`hr == 1.0`、`ratio <= 0`、`alpha` 不在 `(0, 1)`、`dropout_rate` 不在 `[0, 1)` 或存在无穷值时，函数会抛出 `ValueError`，不会悄悄返回一个看似合理的数字。
- `format_grant_justification` 适合基金申请书（中文段落）、伦理申请和英文论文方法学部分；它只排版已有结果，不会改动参数，也不会编造依据。请自行在段落前后补充参数来源（既往研究、预实验或临床最小重要差异）。

**示例（参数仅作演示）**：

```python
from openscidesk.sample_size import format_grant_justification, sample_size_two_means

result = sample_size_two_means(
    mean_diff=5.0,
    sd=10.0,
    alpha=0.05,
    power=0.80,
    ratio=1.0,
    two_sided=True,
    dropout_rate=0.15,
)
print(result["n_group1"], result["n_group2"], result["n_total_with_dropout"])
print(format_grant_justification(result, lang="zh"))
print(format_grant_justification(result, lang="en"))
```

以上示例会得到每组 63 例、合计 126 例；按 15% 失访率向上取整后，每组 75 例、合计 150 例。换用你自己的参数时，请同时检查结果是否符合临床可行性和伦理要求。

---

## 3. 统计方法顾问与 Table 1 脚注

**什么时候用**：不确定该用哪种检验；写 Table 1 或方法学部分，需要一条规范、完整的脚注；想确认横断面研究、小样本或多重比较场景下的表述边界时。

**对应模块**：`openscidesk/stat_advisor.py`

`recommend_stat_test` 的参数如下：

```python
recommend_stat_test(
    outcome_type,
    group_count,
    *,
    paired=False,
    normal=None,
    equal_variance=None,
    min_group_n=None,
    min_expected_cell=None,
    study_design="observational",
    multiple_comparisons=1,
)
```

它返回首选检验、备选检验、应报告的效应量指标、需要检查的前提假设、Python 与 R 的调用提示、中英文理由，以及必须遵守的提醒列表 `guards`。它只给建议，不读取或运行你的数据。

### 七种结局类型

`OUTCOME_TYPES` 共七种：

| 取值 | 含义 | 常见例子 |
| --- | --- | --- |
| `continuous` | 连续变量 | 血压、BMI、量表得分 |
| `binary` | 二分类结局 | 有效/无效、阳性/阴性 |
| `categorical` | 无序多分类结局 | 血型、病理亚型 |
| `ordinal` | 有序分类结局 | 疾病分期、等级评分 |
| `survival` | 生存时间与删失 | 无进展生存期、总生存期 |
| `count` | 计数或发生率 | 住院次数、不良事件数 |
| `correlation` | 两个连续变量的相关性 | 指标 A 与指标 B 的相关程度 |

### 六种研究设计

`STUDY_DESIGNS` 共六种：`observational`（观察性，默认）、`cross_sectional`（横断面）、`cohort`（队列）、`case_control`（病例对照）、`rct`（随机对照试验）、`experimental`（实验性研究）。

### 几条固定规则

- **独立两组连续结局默认 Welch's t 检验**，不要求方差齐性。只有你明确传入 `equal_variance=True`（已通过检查确认方差齐）时才会建议 Student's t 检验。
- **二分类结局、独立分组且最小期望频数小于 5**（`min_expected_cell < 5`）时，首选 Fisher 精确检验；更大的稀疏列联表会建议 Fisher-Freeman-Halton 精确检验或 Monte Carlo 卡方。
- `normal=None` 表示“尚未确认正态性”：样本不小时按近似正态处理，最小分组样本量小于 15 时自动转向非参数或精确检验。`normal=True` 可以明确要求参数方法，但小样本提醒仍会出现。
- `min_group_n`、`min_expected_cell`、`multiple_comparisons` 只影响提醒和部分默认选择，不会替你修改数据或计算结果。

### 必查提醒（guards）

| 代码 | 触发条件 | 级别 | 需要做什么 |
| --- | --- | --- | --- |
| `no_causal_claim` | `study_design="cross_sectional"` | high | 横断面研究只能报告关联，禁用“因果”“驱动”“导致”等表述；说明残余混杂和研究设计局限。 |
| `small_sample` | `min_group_n < 15` | medium | 不要只凭 Shapiro-Wilk 检验判断正态性；优先精确检验或非参数方法，并报告效应量及 95% 置信区间。 |
| `multiple_testing` | `multiple_comparisons > 1` | medium | 用 Benjamini-Hochberg FDR 或 Holm-Bonferroni 校正，同时报告未校正和校正后的 p 值。 |
| `effect_size_and_ci` | 每次都会出现 | high | 必须同时报告效应量及其 95% 置信区间（95% CI），不得只报告 p 值，并说明方向和临床或生物学意义。 |

### Table 1 脚注

`format_table1_footnote(tests_used, *, alpha=0.05, two_sided=True, fdr_method=None, lang="zh")` 接收检验名称的字符串或列表（重复名称会按大小写不敏感的方式去重），输出一段可直接放进 Table 1 表注或方法学的完整文字。内容涵盖连续与分类变量的表示方式、单侧或双侧、检验水准、多重比较校正方式，以及“所有效应量均报告 95% 置信区间”。`fdr_method` 支持常用写法，例如 `BH`、`FDR`、`Benjamini-Hochberg`、`Holm`、`Holm-Bonferroni`、`Bonferroni`、`BY` 或 `Benjamini-Yekutieli`；不填写时会明确写出未进行多重比较校正。`lang` 可选 `zh` 或 `en`。

**示例**：

```python
from openscidesk.stat_advisor import format_table1_footnote, recommend_stat_test

plan = recommend_stat_test(
    "continuous",
    2,
    paired=False,
    normal=None,
    equal_variance=None,
    min_group_n=40,
    study_design="cross_sectional",
    multiple_comparisons=3,
)
print(plan["primary_test"])              # Welch's t-test
print([g["code"] for g in plan["guards"]])

footnote = format_table1_footnote(
    ["Welch's t-test", "Chi-square test", "Welch's t-test"],
    alpha=0.05,
    two_sided=True,
    fdr_method="Benjamini-Hochberg",
    lang="zh",
)
print(footnote)
```

**操作提醒**：顾问给出的是通用医学统计默认建议，不能替代统计师结合研究目的、数据分布和样本量做的判断。真正跑分析前，仍要画分布图、检查离群值和前提假设，并在方法学部分说明实际采用的检验。

---

## 4. 期刊图版预检与出版级出图

**什么时候用**：图已经用 matplotlib、R 或其他软件画好，准备投稿；或者刚开始画图，想先拿到目标期刊的栏宽、字号、分辨率、字体和配色设置。

**对应模块**：`openscidesk/documents/journal_specs.py`

### 六套期刊预设

| 预设 ID | 期刊 | 单栏宽（mm） | 双栏宽（mm） | 最大高度（mm） | 最低 DPI（线条图 / 组合图 / 照片） | 推荐交付格式 | 最小字号（pt） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `nature` | Nature | 89.0 | 183.0 | 247.0 | 1000 / 600 / 300 | PDF、SVG、EPS | 5 |
| `science` | Science | 55.0 | 175.0 | 240.0 | 1000 / 600 / 300 | PDF、EPS、SVG | 6 |
| `cell` | Cell | 85.0 | 178.0 | 230.0 | 1000 / 600 / 300 | PDF、EPS、SVG | 6 |
| `nejm` | New England Journal of Medicine | 86.0 | 178.0 | 220.0 | 1200 / 600 / 300 | PDF、EPS、TIFF | 6 |
| `lancet` | The Lancet | 90.0 | 190.0 | 240.0 | 1000 / 600 / 300 | PDF、EPS、TIFF | 6 |
| `general_sci` | 通用科学期刊（默认） | 85.0 | 170.0 | 240.0 | 600 / 300 / 300 | PDF、SVG、EPS | 6 |

`list_journal_specs()` 返回全部预设的深拷贝，`get_journal_spec(journal_id)` 返回指定预设；预设 ID 不存在时抛出 `KeyError`。这些数字来自模块内的整理，投稿前仍建议对照目标期刊最新作者须知核对。

### 色盲友好配色

`OKABE_ITO_PALETTE` 提供 Okabe-Ito 色盲友好八色：`#000000`（黑）、`#E69F00`（橙）、`#56B4E9`（天蓝）、`#009E73`（蓝绿）、`#F0E442`（黄）、`#0072B2`（蓝）、`#D55E00`（朱红）、`#CC79A7`（紫红）。每套预设的 `palette` 字段都指向这组颜色，分组图优先按顺序使用。

### 图版预检

`audit_figure_for_journal(path, journal_id="general_sci", *, layout="single_column", kind="combo")` 检查单张图：

- `layout`：`single_column`（单栏）或 `double_column`（双栏）。
- `kind`：`lineart`（线条图）、`combo`（组合图）或 `photo`（照片/连续色调图）。
- 支持 PNG、PDF、SVG，单个文件上限 64 MB；未知期刊 ID 抛 `KeyError`，非法 `layout` 或 `kind` 抛 `ValueError`。缺失、损坏或不支持的文件不会抛异常，而是写入 `issues`。
- 返回 `status`（`pass`、`warn` 或 `fail`）、`ok`、`measured` 与 `issues`；每条问题包含 `code`、`severity` 和中英文说明。

| 格式 | 实际检查的内容 |
| --- | --- |
| PNG | 解析 `IHDR` 得到像素宽高，解析 `pHYs` 得到真实 DPI 和物理尺寸；缺少有效 `pHYs` 时警告；DPI 低于预设要求、物理宽度超过栏宽或高度超过最大高度时报错；同目录下没有同名 `.pdf` 或 `.svg` 矢量文件时警告。 |
| PDF | 解析 `/MediaBox` 得到页面物理尺寸，检查宽度和高度是否超限；缺少 `/MediaBox` 时警告；检测到 `/Subtype /Type3` 字体时警告，建议改用 TrueType（`pdf.fonttype = 42`）。 |
| SVG | 发现 `<!DOCTYPE` 或 `<!ENTITY` 声明（XXE 风险）直接报错并拒绝解析；检查 `width`、`height`、`viewBox` 能否确定物理尺寸；使用 `textLength` 属性时警告；检测到铺满画布的不透明白色背景矩形时警告。 |

### 出版级 matplotlib 设置

`generate_matplotlib_rc_snippet(journal_id="general_sci", *, layout="single_column", include_cjk=False)` 返回一段可直接执行的 matplotlib `rcParams` 代码，包含：

- 字体内嵌：`pdf.fonttype = 42`、`ps.fonttype = 42`，避免 PDF 中出现 Type3 字体；
- SVG 保留可编辑文字：`svg.fonttype = "none"`；
- 字体优先 `Arial`，其次 `Helvetica`、`DejaVu Sans`；`include_cjk=True` 时追加思源黑体、苹方、微软雅黑等中文字体并关闭负号乱码；
- 字号、画布宽度按所选期刊和单/双栏生成；
- 草稿预览 `figure.dpi = 300`，最终导出 `savefig.dpi = 600`，`savefig.transparent = True`、`savefig.bbox = "tight"`，图形与坐标区背景透明。

**示例**：

```python
from openscidesk.documents.journal_specs import (
    audit_figure_for_journal,
    generate_matplotlib_rc_snippet,
)

snippet = generate_matplotlib_rc_snippet("nature", layout="double_column")
print(snippet)

report = audit_figure_for_journal(
    "figures/fig1.png",
    "nature",
    layout="double_column",
    kind="lineart",
)
print(report["status"], report["measured"].get("dpi"))
for issue in report["issues"]:
    print(issue["code"], issue["severity"], issue["message_zh"])
```

**操作提醒**：

- 线条图、散点图、森林图优先交矢量 PDF/SVG/EPS；PNG 更适合照片、热图预览或期刊明确要求的位图，并确认 DPI 达标。
- 把同名 `.pdf` 或 `.svg` 和 `.png` 放在同一目录，方便预检识别“矢量伙伴”。
- 报告 `pass` 只表示通过了当前工具的尺寸、DPI、字体或 SVG 结构检查，不等于期刊投稿系统一定接受；投稿前仍要逐项对照作者须知。

---

## 5. EQUATOR 报告规范自查

**什么时候用**：论文初稿或修回稿写完后，对照国际通用的 EQUATOR 报告清单做一次查漏补缺，确认方法、结果、局限性和资助信息有没有明显缺项。

**对应模块**：`openscidesk/review/reporting_checklists.py`

### 五份清单

| 清单 ID | 中文名称 | 适用范围 | 核心条目 | 其中必报 |
| --- | --- | --- | --- | --- |
| `strobe` | STROBE 观察性研究报告清单 | 队列研究、病例对照研究、横断面研究 | 14 | 13 |
| `consort` | CONSORT 随机对照试验报告清单 | 两组平行随机对照试验 | 14 | 13 |
| `prisma` | PRISMA 系统评价与 Meta 分析报告清单 | 系统评价与 Meta 分析 | 14 | 13 |
| `arrive` | ARRIVE 动物研究报告清单 | 动物实验 | 14 | 14 |
| `tripod_ai` | TRIPOD+AI 临床预测模型报告清单 | 临床预测模型，含人工智能模型 | 14 | 12 |

`list_reporting_checklists()` 返回各清单的名称、适用范围、条目数和必报条目数；`get_reporting_checklist(checklist_id)` 返回完整定义。

### 核查与报告导出

`audit_manuscript_checklist(text, checklist_id, *, lang="zh")` 把稿件全文或指定章节文本按清单逐条匹配，返回：

- `total_items`、`present_count`、`missing_count`、`required_missing_count`、`coverage_pct`；
- `items`：每条的状态（`present` 或 `missing`）、命中的行号和摘录、条目标题与填写建议；
- `red_flags`：额外风险提醒。

`render_checklist_markdown(audit_result, *, lang="zh")` 把核查结果渲染成可直接保存或贴入文档的 GitHub 风格 Markdown 报告（含汇总表与逐条状态）。`lang` 支持 `zh` 和 `en`。

### 横断面因果措辞提醒

当文本既出现横断面设计字样（例如 `cross-sectional`、`cross sectional`、`横断面`、`横截面`），又出现因果断言措辞（例如 `proves causality`、`proved causality`、`causal driver`、`causes `、`因果驱动`、`证明因果`、`证明了因果`）时，`red_flags` 中会出现 `cross_sectional_causality`，严重级别为 `warning`，并标出因果措辞所在行。把相关句子改为“相关/关联”，并补充设计局限和残余混杂说明。

**示例**：

```python
from pathlib import Path
from openscidesk.review.reporting_checklists import (
    audit_manuscript_checklist,
    render_checklist_markdown,
)

text = Path("manuscript.md").read_text(encoding="utf-8")
result = audit_manuscript_checklist(text, "strobe", lang="zh")
print(result["coverage_pct"], result["required_missing_count"])
print(render_checklist_markdown(result, lang="zh"))
```

**操作提醒**：自查按关键词判断条目是否“出现”，不理解语义，也不能判断数字、统计或逻辑是否正确。`present` 只说明文中出现了相关词句，`missing` 只说明没有匹配到关键词；每一条都要人工回读原文核实，不能把自查结果当作投稿合规证明。

---

## 6. 离线文献引文体检

**什么时候用**：投稿或改稿前，检查 `.bib` 或 `.ris` 文献库是否有重复条目、缺失字段、错误年份或 DOI、占位文字，以及正文引用与文献库是否对得上。整个过程在本地完成，不上传文献库。

**对应模块**：`openscidesk/documents/bib_audit.py`

| 函数 | 作用 |
| --- | --- |
| `parse_bibtex(text)` | 解析 BibTeX 文本，返回条目列表（含 `format`、`entry_type`、`citekey`、`fields`、`line`）。支持 `@string` 宏，跳过 `@comment` 和 `@preamble`。 |
| `parse_ris(text)` | 解析 RIS 记录，返回规范化条目；支持作者列表、起止页码和常见字段。 |
| `extract_manuscript_citations(text)` | 从正文提取 LaTeX 引用（`\cite`、`\citep`、`\citet`、`\parencite`、`\textcite`、`\autocite` 及其带星号形式）和 Pandoc/Markdown 方括号引用（如 `[@key1; @key2]`），按首次出现的顺序去重。会忽略围栏代码块和行内代码；普通邮箱地址不会被当作引文。 |
| `audit_bibliography(entries, *, manuscript_text=None)` | 体检文献条目；传入正文后还会做双向交叉核对。 |
| `deduplicate_entries(entries)` | 按规范化 citekey 或 DOI 合并重复条目，保留字段最完整的条目；字段数相同时保留最早出现的条目。返回 `kept`、`removed` 与 `duplicate_groups`。 |

### 体检会报告什么

| 返回字段 | 含义 |
| --- | --- |
| `total_entries` | 条目总数 |
| `duplicate_keys`、`duplicate_dois`、`duplicate_titles` | 重复的 citekey、规范化后重复的 DOI、标题与年份相同的重复条目 |
| `missing_fields` | 缺少必填字段的条目：所有条目都需要 `title`、`author`、`year`；`article` / `jour` 还需要 `journal`，`inproceedings` / `conf` 还需要 `booktitle`，`book` 还需要 `publisher` |
| `malformed_years` | 年份不是四位数字，或不在 1800–2100 范围内 |
| `malformed_dois` | 去掉 `https://doi.org/`、`http://dx.doi.org/` 或 `doi:` 前缀后，不符合 `10.xxxx/...` 格式的 DOI |
| `placeholder_entries` | 任一字段中出现 `TODO`、`TBD`、`XXXX`、单独的 `0000` 或 `???` 等占位内容 |
| `missing_in_bib` | 正文引用了，但文献库里找不到的 citekey |
| `uncited_in_manuscript` | 文献库里有，但正文没有引用的 citekey |
| `ok` | 上述所有问题列表都为空时为 `true` |

`ok=true` 只表示格式和一致性检查没有发现问题，不代表文献真实存在、引用内容正确或引用位置合适。离线工具不联网查库，关键文献仍应回出版商页面或原文核对。

**示例**：

```python
from pathlib import Path
from openscidesk.documents.bib_audit import (
    audit_bibliography,
    deduplicate_entries,
    extract_manuscript_citations,
    parse_bibtex,
    parse_ris,
)

bib_text = Path("refs/library.bib").read_text(encoding="utf-8")
entries = parse_bibtex(bib_text)
# 如果使用 RIS，改为：
# entries = parse_ris(Path("refs/library.ris").read_text(encoding="utf-8"))

draft = Path("manuscript.md").read_text(encoding="utf-8")
print(extract_manuscript_citations(draft))

report = audit_bibliography(entries, manuscript_text=draft)
print(report["ok"])
print(report["missing_in_bib"], report["uncited_in_manuscript"])

cleaned = deduplicate_entries(entries)
print(len(cleaned["kept"]), len(cleaned["removed"]))
```

**操作提醒**：

- 先处理重复条目和缺失字段，再修正年份、DOI 与占位符，最后处理“正文有引用但库中缺条目”和“库中有条目但正文未引用”。
- 去重只会保留一条记录，不会合并两条记录里不同的字段；如果两条记录各有缺失，先补全再删除。
- 正文引用格式需要是 LaTeX 引用命令或 Markdown/Pandoc 方括号引用；纯文本“作者（年份）”写法不会被识别，请改用规范引用标记或人工核对。

---

## 7. 一键投稿打包与 Word 三线表

**什么时候用**：稿件准备提交、存档或发给合作者时，把图表、方法学草稿和清单整理成目录或 ZIP；或者只需要把 `.csv` / `.tsv` 表格转换成投稿用的 Word 三线表。

**对应模块**：`openscidesk/documents/deliverable_bundle.py`

| 函数 | 作用 |
| --- | --- |
| `export_deliverable_bundle(workspace_dir, out_dir, *, title="Research Deliverables", files=None, cells=None, table_csv_paths=None, make_zip=True)` | 汇总图、表、方法学草稿和清单；`out_dir` 不能与工作区相同；返回 `out_dir`、`zip_path`、`manifest_path`、`file_count`、`warnings`、`methods_detected` |
| `write_three_line_table_docx(headers, rows, out_docx, *, title=None, footnote=None)` | 用纯标准库写一个最小的 `.docx` 三线表，只画顶线、底线和表头下线，不画左右边框和内部横线 |
| `extract_statistical_methods_draft(cells, *, title="Research Deliverables")` | 从实际运行过的代码单元中检测语言、软件包、统计检验或模型，生成中英双语方法学草稿 |
| `inspect_png_dpi(path)` | 读取 PNG 的像素尺寸和 `pHYs` DPI，供打包时检查图表分辨率 |

### 输出结构

```text
<交付包>/
├── 01_figures/          # PDF / SVG / PNG 图表副本
├── 02_tables/           # XLSX / CSV / TSV / DOCX 表格副本，以及自动生成的三线表
├── 03_methods/
│   └── STATISTICAL_METHODS_DRAFT.md   # 中英双语统计方法草稿
└── MANIFEST.json        # 文件清单、SHA-256、警告与检测结果
```

### 打包规则

- **`01_figures/`**：复制 `.pdf`、`.svg`、`.png` 图表。对 PNG 读取真实 DPI；DPI 无法读取或低于 300 时写入 `warnings`；PNG 同目录没有同名 `.pdf` / `.svg` 矢量文件时也会提醒。
- **`02_tables/`**：复制 `.xlsx`、`.csv`、`.tsv`、`.docx` 表格。通过 `table_csv_paths` 指定的 `.csv` / `.tsv` 会额外生成 `<名称>_three_line.docx`：只保留顶线、底线和表头下线，最多写入前 200 行数据；超过时在表注中说明“First 200 data rows shown; see the source table for the full dataset.”。如果表格是通过 `files` 或自动发现纳入、但没有列在 `table_csv_paths` 中，则只复制原文件，不生成三线表。
- **`03_methods/`**：只根据传入的 `cells` 代码单元（字段 `code` 或 `source`，可带 `language`）中字面出现的软件包、函数和检验名，列出检测到的语言、软件和统计方法，并生成中英双语框架。不推断任何数值结果、样本量、P 值、效应量或文献引用；需要作者确认的地方用 `[TODO: ...]` 明确标出，例如样本量、纳入标准、显著性阈值、模型设定与协变量、多重比较校正、软件版本、随机种子和数据代码可用性。
- **`MANIFEST.json`**：记录标题、每个文件的相对路径、字节数、类别、SHA-256，以及全部警告和方法检测结果。
- **ZIP**：`make_zip=True` 时在 `out_dir` 的同级目录生成 `<交付包名称>.zip`。压缩包使用固定时间戳（1980-01-01）、条目排序和固定压缩方式，同样的输入会得到字节级一致的压缩包。

**示例**：

```python
from openscidesk.documents.deliverable_bundle import export_deliverable_bundle

result = export_deliverable_bundle(
    workspace_dir="workspace",
    out_dir="deliverables/submission_bundle",
    title="Submission Bundle",
    files=["figures/fig1.pdf", "figures/fig1.png", "tables/table1.xlsx"],
    cells=[
        {
            "language": "python",
            "code": "import pandas as pd\nfrom scipy import stats\nstats.ttest_ind(a, b)",
        }
    ],
    table_csv_paths=["tables/baseline.csv"],
    make_zip=True,
)
print(result["out_dir"], result["zip_path"])
print(result["file_count"], result["warnings"])
```

**操作提醒**：

- `files`、`table_csv_paths` 应填写工作区内的相对路径，不能跳出工作区；不传 `files` 时会自动发现工作区中的受支持文件，并跳过输出目录和压缩包本身。
- 打包只整理已有文件，不会替你补齐图注、统计结果或参考文献。导出后打开 `03_methods/STATISTICAL_METHODS_DRAFT.md`，把 `[TODO: ...]` 逐条补成真实内容。
- 分享前检查 `MANIFEST.json` 中的 `warnings`，确认低分辨率 PNG、缺少矢量文件、表格被截断等问题已经处理；不要把匿名化映射文件放进交付包或压缩包。

---

## 常见问题

**这些工具需要联网或模型账号吗？** 不需要。七个模块在本地运行，核心只依赖 Python 标准库。本地执行本身不消耗 Token；在对话里让模型解释结果时，对话轮次仍按正常用量计费。

**工具会把我的数据上传到哪里吗？** 不会。体检、匿名化、统计计算、图版预检、文献解析和打包都在本机完成。匿名化映射文件保存在工作区之外的本机目录，不会被工作区同步或分享包带走。

**预检显示没有隐私信息，可以直接发出去吗？** 不建议只凭一次自动扫描下结论。隐私检测是初筛，列名不典型或格式特殊的隐私值可能漏检；共享临床数据前请按伦理和机构要求人工复核。

**检查通过就等于能发表吗？** 不是。图版预检、报告清单、引文体检和统计顾问都是确定性的结构或关键词检查，不能替代统计师、同行评审、伦理审查和期刊投稿系统的要求。

**为什么我的 PNG 被提示缺少 DPI 或 DPI 太低？** 很多截图或默认导出的 PNG 没有写入 `pHYs` 分辨率信息。用 matplotlib 导出时设置 `savefig.dpi=600` 和 `savefig.transparent=True`，并同时保留同名 PDF 或 SVG 矢量文件。

**CSV 打开是乱码怎么办？** 工具能识别 `UTF-8-SIG`、`UTF-8` 和 `GB18030`。如果仍有乱码，先用表格软件把源文件另存为 UTF-8，再重新体检或分析；不要带着乱码列名继续做统计。

**匿名化后还能恢复原表吗？** 可以，在本机用 `deanonymize_table` 和映射文件还原，并指定新的输出路径。映射文件是唯一的还原钥匙，丢失后无法还原，请按敏感数据管理要求保存。

**去哪里看安装、模型连接和交付包界面操作？** 见[零基础快速上手](lab-quickstart_zh.md)；数据隐私预检、交付包导出和环境检查分别在快速上手的第 5、7、8 节。
