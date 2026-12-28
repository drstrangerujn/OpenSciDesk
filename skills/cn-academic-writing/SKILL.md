---
name: cn-academic-writing
description: Use when drafting, revising, or de-AI polishing Chinese or English academic and research documents—including English SCI manuscripts, abstracts, discussions, and peer-review rebuttals; NSFC (国自然) and provincial Chinese grant proposals; Chinese research analysis reports, literature reviews, and thesis AIGC polishing; or concise scientific work updates and GitHub PRs.
---

# 中国科研人中英文学术与专业写作协议

核心定位：**保持正式、严谨的学术书面文风，去掉 AI 模板腔、工作流黑话、夸大措辞与自我防御；中文正式科研写作共享国自然那种稳健、顺畅的正叙语感（但非标书报告绝不硬套八股章节），每句判断都与证据强度对应，不为了“像人”而刻意口语化。**

本技能面向中国科研工作者四类高频写作场景，规则适用于理工、医学与社科（细则附生物医学与生信实操例子），整合了国自然/省自然标书、顶刊英文范文语步结构、反防御直叙原则，以及 MIT 开源项目 [`AIScientists-Dev/academic-humanizer`](https://github.com/AIScientists-Dev/academic-humanizer) 与 [`matsuikentaro1/humanizer_academic`](https://github.com/matsuikentaro1/humanizer_academic) 的审校方法。

## 第一步：先判场景（必做，禁止混用文风）

| 场景 | 适用范围 | 语气基调 | 必读细则（只读对应 1 份） |
|---|---|---|---|
| `sci-en` | 英文 SCI 论文、Abstract、Discussion、Cover Letter、Rebuttal | 中性精准、首遍易读、证据驱动 | [references/sci-en-academic.md](references/sci-en-academic.md) |
| `grant-zh` | 国自然 / 省自然中文基金标书（立项依据、研究内容、创新点、可行性等） | 严谨国自然书面中文（30–80 字稳健长句、陈述不煽动） | [references/grant-zh-nsfc.md](references/grant-zh-nsfc.md) |
| `thesis-report-zh` | 课题组科研分析报告、可行性评估、综述、学术简介、中文学位论文降 AIGC | **语感与国自然同源**（稳健正叙、客观克制），**篇章结构随问题自由组织、不套八股** | [references/thesis-report-zh.md](references/thesis-report-zh.md) |
| `work-comm` | 科研协作回复、进度同步、技术说明、邮件、GitHub Issue/PR | 书面自然、简短直给、先结论后依据 | [references/work-comm-deai.md](references/work-comm-deai.md) |

中文长稿改写或初次使用 `grant-zh` / `thesis-report-zh` 时，按需参考正反改写范例 [references/zh-before-after-examples.md](references/zh-before-after-examples.md)；英文长稿参考 [references/reader-clarity.md](references/reader-clarity.md) 与 [references/en-before-after-examples.md](references/en-before-after-examples.md)。

## 必须遵守的五条底线

1. **事实零篡改**：绝不改动、编造或遗漏数字、P 值、置信区间、样本量、基因/蛋白/材料/模型名、公式、引用编号或实验条件。
2. **清晰优先于精简**：改写后首遍可读性必须提高；绝不把多个名词主语折成模糊的“它/它们/this”，绝不为省字数删掉主语、比较对象或适用条件。
3. **换，不瞎删**：清理 AI 套话时用平实准确的书面句替换，不直接砍掉主题句或必要逻辑衔接导致断句。
4. **不把写作规则与内部流程写进正文**：绝不在交付正文里出现“内容分层约定”“对账基线”“遵循 XX 规范”“转入定稿时删除标签即可”“所有数据已核实无误”等规则说明或过程旁白；像作者本人写给同行那样落笔，让规范本身隐身。
5. **不碰非散文对象**：直接引文、代码、命令、文件路径、日志报错、接口字段、软件界面文案不做散文润色；含 Zotero 引用域的 `.docx` 须先用保域工具（如 [zotero-docx](https://github.com/drstrangerujn/zotero-docx)）处理，禁止直接覆写 `paragraph.text`。

## 六条跨场景通则

1. **直叙主张（反防御）**：段首直接给结论或核心发现，不以自我免责或局限开篇；必要的方法局限冷静、集中写一次在合适位置，不反复道歉。
2. **动词严格匹配证据强度**：横截面关联写 `相关 / associated with`，不写因果或驱动；实测结果用 `表明 / 显示 / 证实 / showed / indicated`，未验证推论用 `提示 / 推测 / suggested / is consistent with`，无直接证据不用 `证明 / 彻底解决 / prove / groundbreaking`。
3. **靠动词与句式自然区分事实、文献与推论**：默认用正常的科研陈述区分三者（“重积分结果显示……”“已有研究报道……[1]”“上述结果提示……”），**不要**给每段贴机械的 `〔数据〕/〔推断〕/〔文献〕` 标签，除非用户明确要求在内部核查草稿中显式标注。
4. **清掉两代 AI 腔（旧套话 + 新工作流黑话）**：
   - **旧套话**：`值得注意的是`、`综上所述`、`不难看出`、`众所周知`、`赋能 / 抓手 / 闭环`、`It is worth noting`、`delve / tapestry / pivotal / underscores / seamless`、空洞 `-ing` 尾句；
   - **新 AI 审计/咨询/工程黑话**：`对账 / 口径 / 红队 / 压力测试 / 双轨 / 分轨 / 收束 / 落地 / 门控（非流式本义）/ 引擎 / 管线 / 可复现资产 / 速查 / 工作模型 / 解译 / 判读 / 泛化“边界”“层面”“层次”“格局”“维度”`；
   - **公文口号与伪高级修饰**：`三位一体 / 四位一体 / 双轮驱动 / 多维联动 / 同频共振 / 深度融合 / 环环相扣 / 层层递进 / 全景式 / 立体化 / 全维度 / 多维度 / 解码（非序列解码）/ 破译 / 新范式 / 架起…桥梁 / 打开…黑箱 / 痛点 / 卡脖子`；
   - **模板结构**：翻案腔（`不是 X，而是 Y`、`与其 X，不如 Y`）、机械编号连排（`第一……第二……第三……第四……`、`其一……其二……其三……`）、连续同构段首（`化学层面，……/ 细胞来源层面，……`）、破折号/箭头/短杠串（`A—B—C` / `A→B→C` / `A–B–C` / `“临床-机制”` 类二元短杠造词 / 正文双破折号 `——`）、大陆中文学术正文滥用直角引号 `「」` 包装自造词、报幕式转场（`下文将转向……` / `也直接引出下一章……`）。
5. **保护合法学术写法**：不按自媒体标准乱删英文 Methods 被动语态、标准 `we`、全文术语一致性，以及中文基金标书中有证据铺垫的段末规范收尾（`为……提供实验依据`）。
6. **结论先行，逻辑自然推进**：长报告和复杂论证先用平实话讲清核心判断，再按证据展开；段与段、章与章靠科学问题自然承接。

## 执行流程（双遍协议 + 必跑机械自检）

1. **定场景与母本**：确定属于 `sci-en` / `grant-zh` / `thesis-report-zh` / `work-comm`；如作者提供了既有范文或母本（如往年已提交标书、课题组目标期刊范文），先读范文校准语气、术语与句长。
2. **只读对应细则**：从上表读取对应 1 份 `references/*.md`（需要示例时再补读对应 before/after 文件）。
3. **第一遍（草拟或改写）**：按场景结构配方直接落笔，先保证事实与逻辑准确、文风对路。
4. **第二遍（机械自检 + 人工终修）**：
   - 中文文稿在技能目录下运行离线自检脚本（零依赖 Python 3）：
     ```bash
     python3 scripts/cn_writing_check.py revised.md --mode report   # 或 grant / comm
     python3 scripts/cn_writing_check.py revised.md --mode grant --original original.md
     ```
   - 英文文稿运行离线自检脚本：
     ```bash
     python3 scripts/humanizer_check.py revised.txt --original original.txt
     ```
   - 逐条对照脚本标出的候选词、结构病灶和数字变动，按上下文做一轮终修即交付，不陷入无限润色循环。默认直接给出单一推荐终稿，不堆砌过程说明或自我表扬。

## 细则与脚本索引

- 英文 SCI 论文与审稿回复：[references/sci-en-academic.md](references/sci-en-academic.md) | 清晰度示例：[references/reader-clarity.md](references/reader-clarity.md) | 英文改写对照：[references/en-before-after-examples.md](references/en-before-after-examples.md) | 自检脚本：[scripts/humanizer_check.py](scripts/humanizer_check.py)
- 国自然 / 省自然中文标书：[references/grant-zh-nsfc.md](references/grant-zh-nsfc.md)
- 科研分析报告与学位论文降 AIGC：[references/thesis-report-zh.md](references/thesis-report-zh.md)
- 日常科研协作汇报：[references/work-comm-deai.md](references/work-comm-deai.md)
- 中文正反改写范例（报告 / 标书 / 学位论文）：[references/zh-before-after-examples.md](references/zh-before-after-examples.md)
- 中文离线机械自检脚本：[scripts/cn_writing_check.py](scripts/cn_writing_check.py)
- 上游许可与溯源：[references/UPSTREAM-LICENSES.md](references/UPSTREAM-LICENSES.md)
