# 英文 SCI 论文与审稿回复细则 (`sci-en`)

整合 `AIScientists-Dev/academic-humanizer`、`matsuikentaro1/humanizer_academic`、反防御直叙原则，以及从顶刊多组学/临床研究范文（*Nature*、*Nature Communications*）拆解出的实证语步规律，适用于理工、医学与社科英文原创论著、综述、Abstract、Cover Letter 与 Rebuttal。

---

## 一、总原则：清晰优先于精简，中性精准即是人味

- 英文学术论文不需要强行加入幽默、感叹、博客式口语或碎短句；**中性、精确、逻辑连贯、首遍可读**（让非母语审稿人一次读懂）就是最好的学术文风。
- 绝不为精简字数删除动作主语、比较对象、实验条件或逻辑关系；删减优先砍空洞预告句（`In this section, we discuss...`）、重复总结句和低信息修饰词。

## 二、保护合法学术结构（绝不过度改写）

- **与证据绑定的严谨限定**：`suggests`、`is consistent with`、`may indicate`、`appears to`、`supports the hypothesis that`（绝不为了显得“有力”把 `suggest` 改成 `prove`）。
- **合理被动语态**：Methods 中操作者无关时保留（`Samples were normalized to total protein`、`Libraries were sequenced on...`）。
- **标准第一人称复数 `we`**：Results 与 Discussion 中自然使用 `we` 主动句（`We identified...`、`We evaluated...`），不必回避。
- **全文术语一致**：同一个变量、模型、细胞亚群、分型名或结局指标全文固定同一术语，**禁止**为了“丰富词汇”做同义词轮换（elegant variation）。
- **数字、统计量与引用零变动**：逐字逐号保持一致，主张尽量挂具体数值、范围、图表指针或文献。

## 三、从顶刊范文提炼的段落与结构配方

在改写或起草英文论文 Abstract / Introduction / Results / Discussion 时，按以下实证规律组织骨架：

1. **Introduction 精炼有节**：
   - 每个研究缺口只用 **1 个 `However`**，放在该段中后部，后接需求句（`... is therefore needed`）；
   - 末段（`Here, we...`）控制在 **3–4 句**，把下游验证压缩成 1 句、最多 2 项核心内容，避免塞进 5–6 个动词的目录式长句。
2. **核心发现句（Hero Sentence）直接给主结果与样本量**：
   - 方法紧接核心结果作为动词直接宾语：`Using/Through [method], we classified [disease] into [k] subtypes (Fig. 1A)`；
   - 各组样本量 `n` 紧跟在主语括号或分号后（`Subtype 1 (n = 34) was characterized by...`），不要推迟到第 4 句才交代人数。
3. **分组命名晚于表征，且必须由数据回收**：
   - 先给中性编号，或放在稳健性证据之后、逐组表征之前统一命名（`Based on the molecular characteristics described below, we designated these clusters as...`）；
   - 每个描述性名字必须在对应 Results 段末由实测数据回收（`..., suggesting [X-like] characteristics` 或 `Collectively, these results indicated that...`）。
4. **一段只做一件事，最迟第 2 句出论点**：
   - 优先论点先行；若以队列/方法起头（`A total of n samples were profiled...`），核心观察最迟在第 2 句出现（`Overall, we defined...`）。
5. **段末以综合结论收尾，不以局限或方法注释结尾**：
   - Results 段末用 `These results suggest that...` / `Collectively, these data indicate that...` 收尾；
   - 局部限制用段中让步从句自然嵌入（`..., although this difference was significant only in [subgroup]`），系统性局限集中、冷静写在 Discussion 局限段一次（仅改写单节且无 Discussion 段时，再以让步从句保留在段内，避免落成段末否定句）。
6. **严禁“自我定位句”与回指报幕**：
   - 顶刊正文从不写 `What this panel adds is...`、`This analysis is anchored in...`、`is contributed by the panel itself` 或 `As shown in the previous section, we next turn to...`；
   - 直接陈述数据**显示了什么**，用 `which suggests that...` 承担含义；节间过渡靠下一节首句的目的状语或前提句完成（`To determine whether...`、`Accordingly, we characterized...`）。
7. **小标题与段内事实严格一致**：
   - Results 小标题用简洁名词短语或完整结论句（主语为方法/特征，动词 `reveals / stratifies / was associated with`），且结论句必须与该节内全部主要结果一致，不可与次要指标矛盾。
8. **数字密度、句长与术语首现**：
   - 一句最多放 **1–2 组数字**；成串多组指标放进图表，正文给代表值加图指针（`(log-rank, p = 0.03, Fig. 4B)`）；百分比与 `n` 紧跟所修饰名词（`TP53 (12 tumors, 11.2%)`）；
   - 目标平均句长 **20–25 词**，拆分 >35 词的非列表长句；首次出现的非通用分析术语用简短同位语就地定义（`iCluster, a joint multivariate regression algorithm, was applied...`）。

## 四、证据与动词对齐（Claim-Evidence Discipline）

- **降级或补证的过度断言**：`prove`、`demonstrate definitively`、`establish`（无因果实验或形式化证明时）、`guarantee`；无假设检验与 P 值时禁用 `significantly`（改用 `substantially` 或直接给数值）。
- **量化或删除模糊夸大词**：`extensive/comprehensive experiments`、`a wide range of`、`numerous`、`somewhat`、`relatively`、`to some extent` → 直接写出数据集/队列数、名称、效应量与置信区间。
- **观察性 / 横截面研究**：关联写 `was associated with` / `correlated with`，不写 `drove`、`caused` 或偏口语的 `linked to`。

## 五、英文论文高频 AI 痕迹清理清单

### 词汇层（按上下文替换，非机械查找替换）
- **意义膨胀**：`paves the way for`、`pivotal`、`crucial step toward`、`of paramount importance`、`sheds light on`、`bridges the gap`、`groundbreaking`、`game-changer`、`revolutionize`、`a testament to`
- **高频 AI 词**：`delve into`、`underscore`、`showcase`、`foster`、`leverage`（非统计杠杆义）、`tapestry`、`intricate`、`landscape`（抽象泛指）、`realm`、`seamless`、`robust`（无稳健性检验时）、`yield`（泛指产生结果，优先 `produced / resulted in / showed`）
- **空洞修饰副词**：句首装饰性 `-ly` 副词（`Notably,`、`Importantly,`、`Interestingly,`、`Strikingly,`、`Compellingly,`）——重要与否靠事实本身体现。
- **系词回避**：`serves as` / `acts as` / `stands as` → 直接用 `is` / `functions as`。
- **高频微瑕疵**：`linked to` → `associated with`；过度滥用 `via` → `through / by / using`；非地点关系滥用 `where`（`a setting where...` → `in which` 或拆句）；段首滥用 `Beyond X, ...`。

### 句法与结构层
- **开篇套话**：删 `In recent years, X has attracted increasing attention`、`With the rapid development of...`、`Despite recent advances,...`，直接从具体科学或临床缺口切入。
- **高频对比拐杖词**：严格控频 `rather than`、`whereas`、`therefore`、`not only X, but also Y`、`not merely A, rather B`；不连续三句以 `Moreover / Furthermore / Additionally` 开头（转折/因果词不要裸删，靠“旧信息 → 新信息”衔接）。
- **空洞 `-ing` 尾句**：`..., highlighting the critical role of X in Y.` / `..., underscoring its therapeutic potential.` → 改写成有实质解释的独立句或直接删除。
- **破折号（em-dash `—`）**：SCI 正文尽量清零，改用逗号、括号、冒号或拆句。
- **堆叠从句与 `, and this/it...`**：嵌套 ≥3 层 `which/that/while/with` 的长句拆为两句，一句一核心意思。

## 六、反防御写作与审稿回复（Rebuttal）

- **Abstract / Introduction**：前几句直接建立“未解问题 → 缺口 → 本文方法 → 核心定量结果”，不在贡献立住之前塞免责声明。
- **Limitations**：集中、冷静写在 Discussion 局限段一次，用正面限定范围代替自我贬低（用 `Our cohort comprises surgical patients from a single tertiary center` 替代 `We do not claim our findings generalize to all patient populations`）。
- **Rebuttal**：直面问题、先给明确答复与修改位置（Page/Line/Figure），再贴修改前后对照；礼貌简短即可（`We thank the reviewer for raising this point.`），不写拍马屁套话（删 `We deeply thank the reviewer for this extraordinarily insightful comment`）。

## 七、第二遍机械自检脚本与延伸参考

完成英文初改后，在技能目录下运行内置离线脚本做机械复核（纯 Python 标准库，零外部依赖）：

```bash
python3 scripts/humanizer_check.py revised.txt --original original.txt
```

- **优先处理**：清理 `em-dash`、弯引号、句长极度均一的段落，并逐条核对“原稿未出现的新数字”（杜绝数值误改或漏项）。
- **按上下文裁决**：27 类候选词、`, and` 从句链、跨段重复短语与连续重复报道动词仅作提醒；专有名词和统计记号直接放行，只做一轮终修即可。
- **延伸参考（英文长稿按需补读）**：
  - 8 组“清晰优先于精简”诊断示例：[reader-clarity.md](reader-clarity.md)
  - 英文摘要 + NIH Specific Aims / NSF 基金摘要改写对照：[en-before-after-examples.md](en-before-after-examples.md)
  - 上游许可与固定提交：[UPSTREAM-LICENSES.md](UPSTREAM-LICENSES.md)
