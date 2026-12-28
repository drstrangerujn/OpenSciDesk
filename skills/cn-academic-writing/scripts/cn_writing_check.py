#!/usr/bin/env python3
"""
cn_writing_check.py - Offline mechanical review script for Chinese academic
and professional writing (cn-academic-writing skill).

Catches what language models miss when self-editing Chinese prose:
- AI workflow, audit, consulting, and engineering buzzwords leaking into
  scientific prose (e.g., 对账, 口径, 边界, 红队, 压力测试, 双轨, 收束, 引擎)
- Skill/protocol leakage and mechanical inline tags (e.g., 〔数据〕, 内容分层约定)
- Generic "layer/level" filler (层面/多层次) and formulaic section signposting
- Contrarian/strawman templates (不是...而是..., 与其...不如...)
- Punctuation and formatting issues (→, —...—, 「」, grant CJK-ASCII spacing)
- High-density stylistic tics (须, 亦, 边界, 分层, 基线, consecutive closings)
- Sentence rhythm and numeric drift against --original

Zero external dependencies (Python 3 standard library only). Always exits 0.
Reports candidates with line numbers for contextual judgment; never auto-edits
and never assigns a fake "AI score".

Usage:
    python3 cn_writing_check.py draft.md
    python3 cn_writing_check.py draft.md --mode grant
    python3 cn_writing_check.py draft.md --mode report --original orig.md
    python3 cn_writing_check.py draft.md --mode comm
"""

import argparse
from collections import Counter
import re
import statistics
import sys

ORIGINAL_MARK = "===ORIGINAL==="
REVISED_MARK = "===REVISED==="

# ---------------------------------------------------------------------------
# Pattern definitions
# ---------------------------------------------------------------------------

# Category 1: High-signal AI workflow / audit / consulting / engineering jargon
WORKFLOW_JARGON = [
    (r"对账", "财务/审计腔，改用“核对/比对/复核”"),
    (r"口径", "审计/公文腔，改用“计算标准/统计方式/表述/结论”"),
    (r"红队", "演练/安全腔，改用“敏感性检验/稳健性核查/反向检验”"),
    (r"压力测试", "金融/工程腔，改用“敏感性分析/杠杆检验/稳健性检验”"),
    (r"双轨", "咨询/管理腔，改用具体对象（如“基金申报与论文投稿分开安排”）"),
    (r"(?<!打)分轨(?!道)", "咨询/管理腔，直说具体区分方案"),
    (r"收束", "高频AI书面词，改用“聚焦/限定/归纳/收尾”"),
    (r"落地", "管理/互联网黑话，改用“实施/开展/应用/验证”"),
    (r"预检", "工程流程词，按语境改为“前期核查/初步分析”"),
    (r"赋能", "商业黑话，改用具体动作动词"),
    (r"抓手", "商业黑话，改用具体方法或靶点"),
    (r"(?<!封)闭环", "商业/AI套话，改用具体验证链条（如“完成体外与体内验证”）"),
    (r"颗粒度", "商业黑话，改用“分辨率/精细程度”"),
    (r"拉通", "互联网黑话，改用“整合/统一”"),
    (r"打通", "互联网黑话，改用“衔接/贯通”"),
    (r"主干", "用于思路/报告结构时偏模板，直说“核心发现/主要内容”"),
    (r"支路", "工程/电路借喻，改用“分支/途径/备选方向”"),
    (r"引擎", "软件工程借喻，改用“方法/模型/软件”"),
    (r"管线", "生信流程黑话，正文宜改“分析流程/方法”"),
    (r"可复现资产", "SaaS/工程腔，改用“数据与脚本清单/原始结果文件”"),
    (r"资产目录", "SaaS/工程腔，改用“文件清单/数据索引”"),
    (r"交互视图", "产品腔，改用“交互式三维结构图/可视化文件”"),
    (r"速查", "工具手册腔，正文报告直给核心结论表即可"),
    (r"工作模型", "直译腔，改用“当前最符合数据的假设/优先验证假设”"),
    (r"退出分支", "流程工程腔，改用“备选处理方案/质控排查步骤”"),
    (r"解译", "生硬书面词，改用“解读/分析/说明”"),
    (r"判读", "高频AI词，非临床影像/病理判读时改用“解读/判断”"),
    (r"体量", "管理腔，改用“工作量/规模/经费范围”"),
    (r"审计维度", "审计腔，改用“核查项目/比较内容”"),
    (r"规划维度", "咨询腔，改用“项目/内容”"),
    (r"(?:分层|内容|写作|口径|报告)约定", "规范/协议腔，直接删去元规则说明"),
    (r"锚定", "咨询/AI隐喻，改用“对应/定位到/基于”"),
    (r"(?:目标|口径|证据|信息|认知)对齐", "互联网黑话，改用“一致/对应/核对”"),
    (r"全链路|底层逻辑|顶层设计|组合拳|兜底", "互联网/商业黑话，改用平实学术或具体动作表述"),
    (r"(?:证据|评估|能力|内容)矩阵", "咨询借喻（非数学/表达矩阵），改用“汇总表/对照表/体系”"),
    (r"复盘", "互联网/管理词，科研正文改用“回顾/总结/核查”"),
]

# Category 2: Generic "layer/level" filler, AI cliches, and coined labels
CLICHE_PATTERNS = [
    (r"层面", "泛化“层面”：改具体学科名词（如“在质谱定性上”“在转录组测序中”“在蛋白水平上”）"),
    (r"多层次|多个层次|四个层次|三个层次|层次取证", "泛化“层次”：直接说明具体实验类型或证据"),
    (r"值得注意的是|值得强调的是|需要指出的是|需要说明的是", "AI空场白：直接陈述核心事实或结论"),
    (r"不难看出|众所周知|综上所述|由此可见|总而言之|归根结底", "AI套话/空总结：直接删除或改为具体结论"),
    (r"系统刻画|已被系统刻画|系统性地", "AI夸饰/套话：改用“分析/研究/评估”或删去"),
    (r"同向验证|同向确认|因果锚点|多层级证据链|逻辑主线|双主线", "自造结构标签：用平实学术句子直接说明验证关系"),
    (r"首次揭示|国际上首次|彻底解决|根本性突破|完美证明|铁证|无可辩驳|震撼", "夸大/情绪词：改与证据强度对齐的客观动词"),
    (r"走两条不同路径|殊途同归|搭建起|筑起|勾勒|开启新篇章|共同结果|架起[^\n，。；]{0,10}桥梁|搭建[^\n，。；]{0,10}桥梁|构筑[^\n，。；]{0,10}防线|打开[^\n，。；]{0,10}黑箱|揭开[^\n，。；]{0,10}面纱|描绘[^\n，。；]{0,10}蓝图|重塑[^\n，。；]{0,10}格局|打破[^\n，。；]{0,10}壁垒|吹响[^\n，。；]{0,10}号角", "故事化/宣传化比喻：直接描述客观生物学现象或具体研究作用"),
    (r"三位一体|四位一体|五位一体|双轮驱动|多轮驱动|双擎驱动|同频共振|多维联动|协同发力|精准发力|靶向发力|持续发力|深度融合|有机融合|有机结合|有机统一|环环相扣|层层递进|点面结合|纵深推进|保驾护航|排头兵|风向标|压舱石", "公文/宣传四字口号：学术标书与报告大忌，直接说明具体研究内容与衔接关系"),
    (r"全景式|立体化|全维度|多维度|全方位|全链条|新范式|全新范式|范式转换|范式转移|颠覆性|里程碑式|深度耦合|高度耦合|有机耦合", "AI标书夸饰套话：删去空洞修饰，直接写具体方法、指标或比较结果"),
    (r"解码|破译", "高频AI伪学术动词（非碱基/密码子/信号解码或官方指南原名时）：改用“解析/阐明/揭示”"),
    (r"毋庸置疑|不言而喻|显而易见|毫无疑问|一言以蔽之", "空洞断定过渡词：删去，直接摆证据与结论"),
    (r"彰显|凸显|折射出|映射出", "新闻/评论腔动词：改用“表明/显示/反映/提示”"),
    (r"痛点|堵点|卡脖子|助力|助推|撬动", "互联网/行政汇报词：正式学术正文改用“关键问题/局限/促进/支持”"),
    (r"清除支路|合成支路|受众细胞|滑液暴露面", "生造词：改用“清除能力/合成途径/作用对象细胞/直接接触滑液的一侧”"),
]

# Category 3: Skill/protocol leakage, robotic inline tags, mechanical transitions
LEAKAGE_PATTERNS = [
    (r"`?〔(?:数据|推断|文献)〕`?", "机械证据标签：默认通过动词与句式区分事实、文献与推论，仅在用户明确要求内部核查标注时使用"),
    (r"`?〔源[：:]", "章节追溯条：除用户明确要求外，数据路径与脚本宜集中置于文末方法或附件清单"),
    (r"内容分层约定|分层标签|对账基线", "写作规范/元规则泄露进正文：直接删去，用正文逻辑自然区分"),
    (r"转入[^\n。]{0,20}定稿时|移除[^\n。]{0,10}标签", "提示词说明泄露进正文：直接删去"),
    (r"本报告系|本文档执行[^\n。]{0,20}规范|所有[^\n。]{0,15}均可回溯|已独立核实无误", "过程旁白/自我表扬：直接删去"),
    (r"下文将转向|也直接引出下一章|下一章据此|引出下一节|下一节将", "报幕式转场：删去，由下一章首句的科学问题自然衔接"),
]

# Category 4: Contrarian / strawman templates (翻案腔)
CONTRARIAN_PATTERNS = [
    (r"不是[^，。；\n]{1,25}，?而是", "翻案腔“不是…而是…”：若非实质纠偏，删前半句直接正面陈述"),
    (r"并非[^，。；\n]{1,25}，?而是", "翻案腔“并非…而是…”：若非实质对比，改正面陈述"),
    (r"不在于[^，。；\n]{1,25}，?而在于", "翻案腔“不在于…而在于…”：改正面陈述"),
    (r"与其[^，。；\n]{1,25}，?不如", "翻案腔“与其…不如…”：直接陈述推荐方案及理由"),
    (r"看似[^，。；\n]{1,25}，?实则", "翻案腔“看似…实则…”：直接陈述观察与结论"),
    (r"表面[^，。；\n]{1,25}，?实际", "翻案腔“表面…实际…”：直接陈述客观差异"),
]

# Category 5: Contextual density watch (OK occasionally or in strict technical sense; AI tell when clustered)
DENSITY_WATCH = [
    (r"边界", "边界", 3, "高频“边界”：检查是否用“统计边界/校准边界/落地边界”掩盖具体的局限、条件或范围"),
    (r"分层", "分层", 3, "高频“分层”：统计学/临床亚组分层可保留；用于“内容分层/靶点分层解读”则改平实说法"),
    (r"基线", "基线", 3, "高频“基线”：临床基线/实验基线可保留；用于“对账基线/对比基准”则改“对照/参考标准”"),
    (r"审计", "审计", 2, "高频“审计”：非合规/临床稽查本义时，改用“核查/复核/检验”"),
    (r"门控", "门控", 2, "高频“门控”：流式细胞/离子通道 gating 可保留；用于实验步骤名（门控实验）则改“首要确证实验”"),
    (r"格局", "格局", 2, "高频“格局”：AI偏好词，视语境改“分布/特征/差异”"),
    (r"维度", "维度", 2, "高频“维度”：AI偏好词，视语境改“方面/指标/项目”"),
    (r"(?<!必)须", "须", 4, "高频单字“须”：偏公文/说教腔，适当改用“需/需要/应”或直接陈述"),
    (r"亦", "亦", 4, "高频“亦”：过度文言化，适当改用“也/同样”"),
    (r"反观", "反观", 2, "高频“反观”：模板对比词，改用直接对比主语"),
    (r"与此同时", "与此同时", 2, "高频“与此同时”：翻译腔过渡词，改用“同时”或直接衔接"),
    (r"相比之下", "相比之下", 3, "高频“相比之下”：减少模板过渡，直接写出比较对象"),
]

# Category 6: Grant-specific checks
GRANT_CLICHES = [
    (r"我们|笔者", "标书人称：中文基金标书通常用“本项目/本研究/申请人”，不用“我们/笔者”"),
    (r"新建一组", "非学术口语：改用“建立/扩展……队列”"),
    (r"经过近[^\n。]{1,8}年持续投入|经过多年积累", "冗余铺垫：直接陈述已建立的研究基础"),
    (r"合作按月推进|持续调整", "显依赖表述：直接陈述本团队已具备的条件"),
    (r"困扰人类健康的重大疾病|极具挑战性的科学问题", "抒情/煽动开头：改用客观疾病负担数字与具体临床缺口"),
    (r"两方面|三方面", "枚举引导：能合并时用“既……也……”或直接陈述"),
]

GRANT_GENE_TO_PROTEIN = [
    (r"(?<![A-Za-z0-9_-])IL6(?![A-Za-z0-9_-])", "医学标书机制叙述通常写 IL-6（除非特指基因符号）"),
    (r"(?<![A-Za-z0-9_-])IL1B(?![A-Za-z0-9_-])", "医学标书机制叙述通常写 IL-1β（除非特指基因符号）"),
    (r"(?<![A-Za-z0-9_-])PTGS2(?![A-Za-z0-9_-])", "医学标书机制叙述通常写 COX-2（除非特指基因符号）"),
    (r"(?<![A-Za-z0-9_-])MMP13(?![A-Za-z0-9_-])", "医学标书机制叙述通常写 MMP-13（除非特指基因符号）"),
    (r"(?<![A-Za-z0-9_-])TNFA(?![A-Za-z0-9_-])", "医学标书机制叙述通常写 TNF-α（除非特指基因符号）"),
]

# Category 7: Work-comm specific checks
COMM_CLICHES = [
    (r"好问题|让我来为你|希望这对你有帮助|如果你需要我可以继续|随时告诉我", "AI客服腔：直接删除"),
    (r"一句话总结|先说结论|说白了|说穿了", "口号/播客腔：直接给结论"),
    (r"收窄|坐实|稳稳兜住|兜住|落盘|抠出来|补一刀|打透", "工程师表演腔：换回“定位到/确认/防止/写入/查出/修复”"),
    (r"绝绝子|狠狠|咱就是说|老铁|家人们", "网络口语腔：保持平实书面表达"),
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def split_original_and_revised(text: str):
    if ORIGINAL_MARK in text and REVISED_MARK in text:
        before, after = text.split(REVISED_MARK, 1)
        orig = before.split(ORIGINAL_MARK, 1)[1]
        return orig.strip(), after.strip()
    return None, text


def strip_code_blocks_preserve_lines(text: str):
    """Replace fenced code blocks with empty lines while keeping line numbers."""
    lines = text.splitlines()
    out = []
    in_fence = False
    for line in lines:
        if re.match(r"^\s*```", line):
            in_fence = not in_fence
            out.append("")
            continue
        out.append("" if in_fence else line)
    return out


def clean_markdown_for_prose(line: str, keep_inline_tags: bool = False) -> str:
    """Strip markdown URLs and normal inline code spans while preserving prose."""
    # Replace markdown links [label](url) with label
    s = re.sub(r"!?\[([^\]]*)\]\([^)]+\)", r"\1", line)
    # Remove raw URLs
    s = re.sub(r"https?://\S+", "", s)
    if keep_inline_tags:
        # Keep `〔数据〕` etc., strip other inline code spans
        s = re.sub(r"`(?!〔(?:数据|推断|文献|源))[^`]+`", "", s)
    else:
        s = re.sub(r"`[^`]+`", "", s)
    return s


def snippet(line: str, start: int, end: int, radius: int = 18) -> str:
    lo = max(0, start - radius)
    hi = min(len(line), end + radius)
    prefix = "…" if lo > 0 else ""
    suffix = "…" if hi < len(line) else ""
    return f"{prefix}{line[lo:hi].strip()}{suffix}"


def extract_numbers(text: str) -> Counter:
    """Extract numeric tokens from prose (excluding URLs, code blocks, list markers)."""
    lines = strip_code_blocks_preserve_lines(text)
    nums = Counter()
    for line in lines:
        s = clean_markdown_for_prose(line, keep_inline_tags=False)
        # Skip markdown heading numbers like "### 2.1 " or "1. "
        s = re.sub(r"^\s*#{1,6}\s*[\d.]+\s*", "", s)
        s = re.sub(r"^\s*\d+[.)、]\s*", "", s)
        # Remove markdown footnote/ref brackets like [1], [12]
        s = re.sub(r"\[\d+(?:[,，\-–—]\d+)*\]", "", s)
        # Match scientific notation, decimals, percentages, integers (skip embedded gene suffixes like S100A8 / IL-6)
        for m in re.finditer(r"(?<![A-Za-z_])(?:\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][+-]?\d+)?%?)(?![A-Za-z_])", s):
            tok = m.group(0).replace(",", "")
            nums[tok] += 1
    return nums


def analyze_sentences(lines):
    """Split Chinese prose paragraphs into sentences and compute length stats."""
    # Ignore headings, tables, blockquotes, list-only TOC lines, images
    sentences = []
    para_openers = []
    closing_hits = []
    closing_re = re.compile(r"为[^，。；\n]{1,22}(?:提供(?:新)?(?:依据|思路|视角|证据|参考)|奠定[^，。；\n]{0,8}基础|填补[^，。；\n]{0,10}空白)")

    for lineno, raw in enumerate(lines, 1):
        s = clean_markdown_for_prose(raw, keep_inline_tags=False).strip()
        if not s:
            continue
        if s.startswith(("#", "|", ">", "![", "---", "***")):
            continue
        # Skip pure bullet/TOC lines
        if re.match(r"^[-*]\s+", s) and len(s) < 60:
            continue
        # Remove markdown bold/italic markers
        plain = re.sub(r"[*_~]", "", s)
        cjk_count = len(re.findall(r"[\u4e00-\u9fff]", plain))
        if cjk_count < 15:
            continue

        # Record paragraph opener pattern (e.g., "XX层面，", "在XX上，", "XX策略上，")
        m_open = re.match(r"^(?:[\u4e00-\u9fffA-Za-z0-9]{1,8}(?:层面|方面|角度|维度)|在[\u4e00-\u9fffA-Za-z0-9]{2,10}上|[\u4e00-\u9fff]{3,8}上)[，,：:]", plain)
        if m_open:
            para_openers.append((lineno, m_open.group(0).rstrip("，,：:"), plain[:28]))

        # Record closing phrase hits per paragraph
        c_matches = list(closing_re.finditer(plain))
        if c_matches:
            closing_hits.append((lineno, [m.group(0) for m in c_matches]))

        # Split into sentences by Chinese terminal punctuation
        parts = re.split(r"[。！？!?]+", plain)
        for part in parts:
            part = part.strip()
            if not part:
                continue
            n_cjk = len(re.findall(r"[\u4e00-\u9fff]", part))
            if n_cjk >= 4:
                sentences.append((lineno, n_cjk, part))

    return sentences, para_openers, closing_hits


# ---------------------------------------------------------------------------
# Main check runner
# ---------------------------------------------------------------------------

def run_checks(text: str, mode: str, original: str = None):
    lines = strip_code_blocks_preserve_lines(text)
    total_cjk = sum(len(re.findall(r"[\u4e00-\u9fff]", clean_markdown_for_prose(l))) for l in lines)

    print(f"=== 中文写作机械自检报告（模式: {mode} | 中文正文约 {total_cjk} 字）===")
    print("说明：本脚本仅列出待按上下文复核的候选位置，不做机械打分，也不自动替换。\n")

    # 1. High-signal workflow / audit / consulting jargon
    jargon_hits = []
    for pat, advice in WORKFLOW_JARGON:
        locs = []
        rx = re.compile(pat)
        for idx, raw in enumerate(lines, 1):
            s = clean_markdown_for_prose(raw)
            for m in rx.finditer(s):
                locs.append((idx, m.group(0), snippet(s, m.start(), m.end())))
        if locs:
            label = locs[0][1]
            jargon_hits.append((label, len(locs), advice, locs))

    print("【1. AI 工作流 / 审计 / 咨询 / 工程黑话（优先改写）】")
    if not jargon_hits:
        print("  无命中。\n")
    else:
        for word, cnt, advice, locs in sorted(jargon_hits, key=lambda x: -x[1]):
            sample_str = " | ".join(f"L{ln}: {sn}" for ln, _, sn in locs[:3])
            more = f" (+{cnt - 3}处)" if cnt > 3 else ""
            print(f"  - “{word}”×{cnt} — {advice}")
            print(f"    示例：{sample_str}{more}")
        print()

    # 2. Cliché patterns & generic layer/level words
    cliche_hits = []
    for pat, advice in CLICHE_PATTERNS:
        locs = []
        rx = re.compile(pat)
        for idx, raw in enumerate(lines, 1):
            s = clean_markdown_for_prose(raw)
            for m in rx.finditer(s):
                locs.append((idx, m.group(0), snippet(s, m.start(), m.end())))
        if locs:
            cliche_hits.append((advice, len(locs), locs))

    print("【2. 泛化“层面/层次”、AI套话与自造词】")
    if not cliche_hits:
        print("  无命中。\n")
    else:
        for advice, cnt, locs in sorted(cliche_hits, key=lambda x: -x[1]):
            sample_str = " | ".join(f"L{ln}: {sn}" for ln, _, sn in locs[:3])
            more = f" (+{cnt - 3}处)" if cnt > 3 else ""
            print(f"  - 命中 {cnt} 处 — {advice}")
            print(f"    示例：{sample_str}{more}")
        print()

    # 3. Skill/protocol leakage & mechanical transitions (especially report/grant)
    if mode in ("report", "grant"):
        leak_hits = []
        for pat, advice in LEAKAGE_PATTERNS:
            locs = []
            rx = re.compile(pat)
            for idx, raw in enumerate(lines, 1):
                s = clean_markdown_for_prose(raw, keep_inline_tags=True)
                for m in rx.finditer(s):
                    locs.append((idx, snippet(s, m.start(), m.end())))
            if locs:
                leak_hits.append((advice, len(locs), locs))

        print("【3. 写作规范泄露、机械证据标签与报幕式转场】")
        if not leak_hits:
            print("  无命中。\n")
        else:
            for advice, cnt, locs in leak_hits:
                sample_str = " | ".join(f"L{ln}: {sn}" for ln, sn in locs[:3])
                more = f" (+{cnt - 3}处)" if cnt > 3 else ""
                print(f"  - 命中 {cnt} 处 — {advice}")
                print(f"    示例：{sample_str}{more}")
            print()

    # 4. Contrarian templates & structural/punctuation tells
    struct_issues = []
    for pat, advice in CONTRARIAN_PATTERNS:
        rx = re.compile(pat)
        locs = []
        for idx, raw in enumerate(lines, 1):
            s = clean_markdown_for_prose(raw)
            for m in rx.finditer(s):
                locs.append((idx, snippet(s, m.start(), m.end())))
        if locs:
            struct_issues.append((advice, len(locs), locs))

    # Arrow chains, 3-part dash chains, 2-part coined XX-XX labels, double em-dash ——, corner brackets
    arrow_locs = []
    dash_chain_locs = []
    emdash_locs = []
    corner_count = 0
    corner_locs = []
    enum_locs = []
    allowed_zh_hyphen = {
        "蛋白-蛋白", "蛋白-配体", "配体-受体", "受体-配体", "抗原-抗体", "酶-底物",
        "液相色谱-质谱", "气相色谱-质谱", "色谱-质谱", "剂量-效应", "剂量-反应",
        "构效-关系", "结构-活性", "肝-肠", "脑-肠", "心-肾", "骨-软骨", "母-胎",
    }
    rx_3chain = re.compile(
        r"—[^—\n]{1,35}—|"
        r"[\u4e00-\u9fff]{1,10}\s*[-–—－]\s*[\u4e00-\u9fff]{1,10}\s*[-–—－]\s*[\u4e00-\u9fff]{1,10}"
    )
    rx_2coined = re.compile(
        r"[“\"「『][\u4e00-\u9fffA-Za-z0-9]{1,8}\s*[-–—－]\s*[\u4e00-\u9fffA-Za-z0-9]{1,8}[”\"」』]|"
        r"(?:临床|基础|体外|体内|细胞|组织|动物|分子|表型|结构|功能|靶点|通路|代谢|免疫|局部|全身|上游|下游|合成|清除|干湿|医工)\s*[-–—－]\s*"
        r"(?:临床|基础|体外|体内|细胞|组织|动物|分子|表型|结构|功能|靶点|通路|代谢|免疫|局部|全身|上游|下游|合成|清除|干湿|机制|转化|交叉)"
    )
    for idx, raw in enumerate(lines, 1):
        s = clean_markdown_for_prose(raw)
        if not s.strip() or s.strip().startswith("|"):
            continue
        if "→" in s:
            m = re.search(r"→", s)
            arrow_locs.append((idx, snippet(s, m.start(), m.end())))
        for m in re.finditer(r"——", s):
            emdash_locs.append((idx, snippet(s, m.start(), m.end())))
        s_no_double_em = s.replace("——", "，")
        for m in rx_3chain.finditer(s_no_double_em):
            dash_chain_locs.append((idx, snippet(s, m.start(), m.end())))
        for m in rx_2coined.finditer(s_no_double_em):
            tok = m.group(0).strip("“”\"「」『』").replace(" ", "")
            tok_norm = re.sub(r"[-–—－]", "-", tok)
            if tok_norm not in allowed_zh_hyphen:
                dash_chain_locs.append((idx, snippet(s, m.start(), m.end())))
        cc = s.count("「")
        if cc:
            corner_count += cc
            m = re.search(r"「[^」]{1,30}」", s)
            if m:
                corner_locs.append((idx, m.group(0)))
        if (re.search(r"第一[，,].*第二[，,].*第三[，,]", s)
                or re.search(r"其一[，,].*其二[，,].*其三[，,]", s)
                or re.search(r"首先[，,].*其次[，,].*(?:最后|再次)[，,]", s)):
            enum_locs.append((idx, s[:60] + "…"))

    # Also check cross-paragraph consecutive "第一，/第二，/第三，"
    first_second_lines = []
    for idx, raw in enumerate(lines, 1):
        s = clean_markdown_for_prose(raw).strip()
        if re.match(r"^(?:第一|第二|第三|第四|其一|其二|其三|首先|其次)[，,]", s):
            first_second_lines.append((idx, s[:30]))

    print("【4. 模板句式、标点链与机械排比】")
    any_s = False
    for advice, cnt, locs in struct_issues:
        any_s = True
        sample_str = " | ".join(f"L{ln}: {sn}" for ln, sn in locs[:3])
        print(f"  - 命中 {cnt} 处 — {advice}")
        print(f"    示例：{sample_str}")
    if arrow_locs:
        any_s = True
        print(f"  - 箭头符号“→”×{len(arrow_locs)}（正文禁用 A→B→C 链，表/图注可酌情保留）："
              + " | ".join(f"L{ln}: {sn}" for ln, sn in arrow_locs[:3]))
    if dash_chain_locs:
        any_s = True
        print(f"  - 短杠/破折号概念串（XX-XX / XX-XX-XX）×{len(dash_chain_locs)}（改用“与/及”或拆成平实完整句）："
              + " | ".join(f"L{ln}: {sn}" for ln, sn in dash_chain_locs[:4]))
    if emdash_locs:
        any_s = True
        print(f"  - 双破折号“——”×{len(emdash_locs)}（标书与正式论文正文建议改用逗号、冒号、括号或拆句）："
              + " | ".join(f"L{ln}: {sn}" for ln, sn in emdash_locs[:3]))
    if corner_count >= 2:
        any_s = True
        print(f"  - 直角引号「」×{corner_count}（大陆中文学术正文统一用标准全角弯引号“”，且勿用引号包装自造口号）："
              + "、".join(f"L{ln}:{t}" for ln, t in corner_locs[:5]))
    if enum_locs:
        any_s = True
        print(f"  - 段内机械序号连排（第一/第二/第三 或 其一/其二/其三）×{len(enum_locs)}："
              + " | ".join(f"L{ln}: {sn}" for ln, sn in enum_locs[:3]))
    if len(first_second_lines) >= 3:
        any_s = True
        print(f"  - 连续段落以“第一/第二/第三/其一/首先/其次”起句 ×{len(first_second_lines)}："
              + " | ".join(f"L{ln}: {sn}" for ln, sn in first_second_lines[:4]))
    if not any_s:
        print("  无命中。")
    print()

    # 5. Contextual density watch
    density_alerts = []
    for pat, label, threshold, advice in DENSITY_WATCH:
        cnt = 0
        locs = []
        rx = re.compile(pat)
        for idx, raw in enumerate(lines, 1):
            s = clean_markdown_for_prose(raw)
            for m in rx.finditer(s):
                cnt += 1
                if len(locs) < 3:
                    locs.append((idx, snippet(s, m.start(), m.end())))
        if cnt >= threshold:
            density_alerts.append((label, cnt, advice, locs))

    print("【5. 结合语境复核的高频词（单次可合法，扎堆显AI腔）】")
    if not density_alerts:
        print("  均在正常频次内。\n")
    else:
        for word, cnt, advice, locs in sorted(density_alerts, key=lambda x: -x[1]):
            sample_str = " | ".join(f"L{ln}: {sn}" for ln, sn in locs)
            print(f"  - “{word}”×{cnt} — {advice}")
            print(f"    示例：{sample_str}")
        print()

    # 6. Mode-specific checks
    if mode == "grant":
        print("【6. 中文基金标书专属复核（grant）】")
        any_g = False
        # CJK-ASCII spacing check (exclude headings/tables/links/math operators)
        space_locs = []
        sp_re = re.compile(
            r"([\u4e00-\u9fff])[ \t]+([A-Za-z0-9αβγδεζηθικλμνξοπρστυφχψω])|"
            r"([A-Za-z0-9\)αβγδεζηθικλμνξοπρστυφχψω])[ \t]+([\u4e00-\u9fff])"
        )
        for idx, raw in enumerate(lines, 1):
            s = clean_markdown_for_prose(raw)
            if not s.strip() or s.strip().startswith(("#", "|", "![")):
                continue
            # Ignore annual-plan date-range heading lines like "2027.01–2027.12 标题"
            s_check = re.sub(r"^\s*\d{4}\.\d{2}[–\-]\d{4}\.\d{2}[ \t]+", "", s)
            for m in sp_re.finditer(s_check):
                space_locs.append((idx, snippet(s_check, m.start(), m.end(), radius=10)))
        if space_locs:
            any_g = True
            print(f"  - 中英文/数字/希腊字母间空格 ×{len(space_locs)}（如模板采用紧排规范，建议统一清除）：")
            print("    示例：" + " | ".join(f"L{ln}: {sn}" for ln, sn in space_locs[:5]))

        for pat, advice in GRANT_CLICHES:
            rx = re.compile(pat)
            locs = []
            for idx, raw in enumerate(lines, 1):
                s = clean_markdown_for_prose(raw)
                if s.strip().startswith(("#", ">")):
                    continue
                for m in rx.finditer(s):
                    locs.append((idx, snippet(s, m.start(), m.end())))
            if locs:
                any_g = True
                print(f"  - 命中 {len(locs)} 处 — {advice}")
                print("    示例：" + " | ".join(f"L{ln}: {sn}" for ln, sn in locs[:3]))

        for pat, advice in GRANT_GENE_TO_PROTEIN:
            rx = re.compile(pat)
            locs = []
            for idx, raw in enumerate(lines, 1):
                s = clean_markdown_for_prose(raw)
                for m in rx.finditer(s):
                    locs.append((idx, snippet(s, m.start(), m.end())))
            if locs:
                any_g = True
                print(f"  - 命中 {len(locs)} 处 — {advice}")
                print("    示例：" + " | ".join(f"L{ln}: {sn}" for ln, sn in locs[:3]))

        # Caption P/n check
        cap_locs = []
        for idx, raw in enumerate(lines, 1):
            s = clean_markdown_for_prose(raw).strip()
            if re.match(r"^(?:\*\*)?图\s*\d+|!\[", s):
                if re.search(r"[Pp]\s*[<>=]\s*0?\.\d|[Nn]\s*=\s*\d", s):
                    cap_locs.append((idx, s[:55] + "…"))
        if cap_locs:
            any_g = True
            print(f"  - 图注疑似含完整 P 值或 n 值 ×{len(cap_locs)}（标书图注宜精炼，确认是否放正文）：")
            print("    示例：" + " | ".join(f"L{ln}: {sn}" for ln, sn in cap_locs[:3]))

        if not any_g:
            print("  无明显标书格式或语体硬伤。")
        print()

    elif mode == "comm":
        print("【6. 日常书面协作专属复核（comm）】")
        any_c = False
        for pat, advice in COMM_CLICHES:
            rx = re.compile(pat)
            locs = []
            for idx, raw in enumerate(lines, 1):
                s = clean_markdown_for_prose(raw)
                for m in rx.finditer(s):
                    locs.append((idx, snippet(s, m.start(), m.end())))
            if locs:
                any_c = True
                print(f"  - 命中 {len(locs)} 处 — {advice}")
                print("    示例：" + " | ".join(f"L{ln}: {sn}" for ln, sn in locs[:3]))
        if not any_c:
            print("  无命中。")
        print()

    # 7. Sentence rhythm, opener repetition, closing density
    sentences, para_openers, closing_hits = analyze_sentences(lines)
    print("【7. 句子节奏、段首同构与段末收尾检查】")
    if sentences:
        lens = [n for _, n, _ in sentences]
        mean_len = statistics.mean(lens)
        cv = (statistics.stdev(lens) / mean_len) if len(lens) > 1 and mean_len > 0 else 0.0
        short_cnt = sum(1 for n in lens if n <= 11)
        long_sents = [(ln, n, p[:32] + "…") for ln, n, p in sentences if n > 100]
        print(f"  - 正文句数：{len(sentences)} | 平均句长：{mean_len:.1f} 汉字 | 句长变异系数 CV：{cv:.2f} | ≤11字短句：{short_cnt} ({short_cnt / len(sentences) * 100:.1f}%)")
        if mode == "grant" and mean_len < 24:
            print("  - 提示：标书正文平均句长偏短，注意是否拆得过碎（国自然正文常见稳健长句为 30–80 字）。")
        if short_cnt / len(sentences) > 0.20:
            print("  - 提示：≤11字碎句占比偏高，注意避免为了降AIGC硬拆碎句。")
        if long_sents:
            print(f"  - 超100汉字长句 ×{len(long_sents)}（建议核查可读性）："
                  + " | ".join(f"L{ln}({n}字): {p}" for ln, n, p in long_sents[:3]))
    else:
        print("  - 未提取到连续中文散文段落。")

    if len(para_openers) >= 2:
        print(f"  - 同构段首（“XX层面/方面/上，”）×{len(para_openers)}："
              + " | ".join(f"L{ln}({op})" for ln, op, _ in para_openers[:5]))

    if closing_hits:
        multi_same = [(ln, hs) for ln, hs in closing_hits if len(hs) >= 2]
        if multi_same:
            print(f"  - 同段多次出现“为……提供依据/奠定基础”收尾："
                  + " | ".join(f"L{ln}({len(hs)}次)" for ln, hs in multi_same))
        if len(closing_hits) >= 4:
            print(f"  - 全文“为……提供依据/奠定基础”类段末收尾共 {len(closing_hits)} 段，注意控制频次，避免连续两段收尾。")
    print()

    # 8. Numeric conservation check when --original is supplied
    if original is not None:
        print("【8. 改写前后数字守恒复核（对照原稿）】")
        orig_nums = extract_numbers(original)
        rev_nums = extract_numbers(text)
        added = rev_nums - orig_nums
        dropped = orig_nums - rev_nums
        if not added and not dropped:
            print("  全部数值与原稿一致，无新增或丢失。\n")
        else:
            if added:
                print("  - 改写稿新增/变动数字（请逐项核对是否误改）："
                      + ", ".join(f"{k} (×{v})" for k, v in added.most_common(20)))
            if dropped:
                print("  - 原稿存在但改写稿缺失的数字（请逐项核对是否漏掉）："
                      + ", ".join(f"{k} (×{v})" for k, v in dropped.most_common(20)))
            print()


def main():
    parser = argparse.ArgumentParser(
        description="Offline mechanical review for Chinese academic and professional writing."
    )
    parser.add_argument("file", nargs="?", help="Path to draft file (or read from stdin)")
    parser.add_argument(
        "--mode",
        choices=["report", "grant", "comm"],
        default="report",
        help="Writing register: report (default), grant (NSFC/provincial), or comm (work communication)",
    )
    parser.add_argument("--original", help="Optional original text file for numeric conservation check")
    args = parser.parse_args()

    if args.file:
        with open(args.file, "r", encoding="utf-8") as f:
            raw = f.read()
    else:
        raw = sys.stdin.read()

    orig_text = None
    if args.original:
        with open(args.original, "r", encoding="utf-8") as f:
            orig_text = f.read()
        rev_text = raw
    else:
        orig_text, rev_text = split_original_and_revised(raw)

    run_checks(rev_text, args.mode, orig_text)


if __name__ == "__main__":
    main()
