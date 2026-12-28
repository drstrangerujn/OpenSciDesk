import { LANG } from "../../i18n/runtime";

export type LabStarterTask = {
  id: string;
  title_zh: string;
  title_en: string;
  subtitle_zh: string;
  subtitle_en: string;
  deliverable_zh: string;
  deliverable_en: string;
  sample_hint_zh: string;
  sample_hint_en: string;
  prompt_zh: string;
  prompt_en: string;
  icon: string;
};

export const LAB_STARTER_TASKS: LabStarterTask[] = [
  {
    id: "clinical-table1",
    icon: "表",
    title_zh: "临床基线表（Table 1）与组间统计检验",
    title_en: "Clinical Table 1 with Group Comparisons",
    subtitle_zh: "上传队列数据，自动完成基线描述、组间检验与三线表排版",
    subtitle_en: "Turn cohort data into baseline characteristics, group tests, and a publication-ready table",
    deliverable_zh: "三线表 DOCX + 检验明细",
    deliverable_en: "Journal DOCX table + test log",
    sample_hint_zh: "CSV / XLSX：分组、年龄、性别、BMI",
    sample_hint_en: "CSV / XLSX with group, age, sex, and BMI",
    prompt_zh:
      "请读取我上传的临床队列数据，按分组变量生成投稿级临床基线表（Table 1）。连续变量先做正态性判断，正态分布用均数±标准差，偏态分布用中位数（四分位数间距）；分类变量报告频数和百分比。为每项变量标注合适的组间统计检验方法、检验统计量与 P 值，并输出三线表 Word 文档及检验明细表。",
    prompt_en:
      "Read the clinical cohort dataset I uploaded and build a publication-ready baseline characteristics table (Table 1) by study group. Check normality for continuous variables and report mean ± SD or median (IQR) as appropriate; report counts and percentages for categorical variables. Add the appropriate between-group test, test statistic, and P value for each variable, and deliver a journal-formatted Word table plus a test detail table.",
  },
  {
    id: "pub-figure",
    icon: "图",
    title_zh: "出版级矢量科研图（PDF + SVG + 300 DPI PNG）",
    title_en: "Publication-Ready Vector Figure (PDF + SVG + 300 DPI PNG)",
    subtitle_zh: "从数据生成符合期刊规范的组合图，统一字体、配色与误差线",
    subtitle_en: "Build a journal-style multi-panel figure with consistent fonts, colors, and error bars",
    deliverable_zh: "PDF + SVG + 300 DPI PNG",
    deliverable_en: "PDF + SVG + 300 DPI PNG",
    sample_hint_zh: "整洁数据表：分组、均值、误差",
    sample_hint_en: "Tidy table with groups, means, and error",
    prompt_zh:
      "请用我提供的数据绘制出版级多面板科研图。统一字体、字号、配色和线宽，补齐坐标轴单位、图例、误差线与显著性标注，确保各面板对齐。导出矢量 PDF、SVG 和 300 DPI PNG 三种格式，并附作图数据与参数说明。",
    prompt_en:
      "Create a publication-ready multi-panel scientific figure from the data I provide. Use consistent fonts, font sizes, colors, and line widths; include axis units, legends, error bars, and significance markers, and align all panels. Export vector PDF, SVG, and 300 DPI PNG versions, with the plotting data and parameters documented.",
  },
  {
    id: "scrna-de",
    icon: "基",
    title_zh: "单细胞 / 差异表达火山图与通路富集",
    title_en: "Single-Cell Differential Expression: Volcano Plot and Pathway Enrichment",
    subtitle_zh: "按细胞类型比较两组表达，输出火山图、差异基因表与富集结果",
    subtitle_en: "Compare two groups within each cell type and deliver a volcano plot, gene table, and enrichment results",
    deliverable_zh: "火山图 + 差异基因表 + 通路富集表",
    deliverable_en: "Volcano plot + DE table + enrichment table",
    sample_hint_zh: "表达矩阵或 AnnData / Seurat 对象",
    sample_hint_en: "Expression matrix or AnnData / Seurat object",
    prompt_zh:
      "请分析我上传的单细胞表达数据，按细胞类型比较两组间的差异表达基因。输出带基因标注的火山图、完整差异基因结果表，并对显著上调与下调基因分别做通路富集分析，整理为可复现的结果报告。",
    prompt_en:
      "Analyze the single-cell expression data I uploaded and compare differentially expressed genes between two groups within each cell type. Deliver an annotated volcano plot, a full differential expression table, and pathway enrichment results for significantly up- and down-regulated genes in a reproducible report.",
  },
  {
    id: "zotero-docx",
    icon: "稿",
    title_zh: "Zotero 保域 Word 论文润色与核查",
    title_en: "Zotero-Safe Word Polishing and Citation Check",
    subtitle_zh: "保留 Zotero 引文域，润色段落并核对引文、图表编号与参考文献",
    subtitle_en: "Keep Zotero citation fields intact while polishing prose and checking citations and numbering",
    deliverable_zh: "润色稿 DOCX + 核查清单",
    deliverable_en: "Polished DOCX + verification checklist",
    sample_hint_zh: "含 Zotero 引文域的 .docx",
    sample_hint_en: ".docx with Zotero citation fields",
    prompt_zh:
      "请润色我上传的 Word 论文稿件，保留所有 Zotero 引文域不被破坏。逐段修正语言表达与逻辑衔接，核对正文引文、图表编号和参考文献列表是否一致，并用修订或批注方式标明改动，另附一份核查清单。",
    prompt_en:
      "Polish the Word manuscript I uploaded while preserving every Zotero citation field intact. Improve language and logical flow paragraph by paragraph, check that in-text citations, figure and table numbers, and the reference list agree, mark changes with tracked changes or comments, and include a verification checklist.",
  },
  {
    id: "figure-markup",
    icon: "注",
    title_zh: "圈注改图与期刊版式微调",
    title_en: "Figure Markup and Journal Layout Touch-Ups",
    subtitle_zh: "在图上圈出需修改区域，生成清晰修改稿并保持原图尺寸与分辨率",
    subtitle_en: "Circle the areas to revise and get a clean revision that keeps original size and resolution",
    deliverable_zh: "标注对照图 + PNG/PDF",
    deliverable_en: "Markup comparison + PNG/PDF",
    sample_hint_zh: "原图 PNG / PDF + 圈注说明",
    sample_hint_en: "Original PNG / PDF with circled notes",
    prompt_zh:
      "请根据我在图上圈注的位置和说明修改科研图片：处理需要调整的元素，保持原图尺寸、分辨率和期刊版式要求，输出标注对照图与修改后的 PNG 和 PDF 文件，并列出每处改动。",
    prompt_en:
      "Revise the scientific figure according to the circled areas and notes I marked. Adjust the requested elements while preserving the original dimensions, resolution, and journal layout requirements. Deliver an annotated comparison image, the revised PNG and PDF files, and a list of every change.",
  },
  {
    id: "pubmed-review",
    icon: "文",
    title_zh: "PubMed 文献综述与真实引文核验",
    title_en: "PubMed Literature Review with Verified Citations",
    subtitle_zh: "围绕研究问题检索 PubMed，整理证据表并逐条核验真实文献",
    subtitle_en: "Search PubMed around your question, build an evidence table, and verify every reference",
    deliverable_zh: "证据表 + 综述提纲 + 核查引文",
    deliverable_en: "Evidence table + review outline + verified citations",
    sample_hint_zh: "研究问题 + 关键词 + 纳入标准",
    sample_hint_en: "Research question + keywords + eligibility",
    prompt_zh:
      "请围绕我的研究问题检索 PubMed，制定检索式并整理近五年的关键文献证据表（研究设计、样本量、主要结局、局限性）。基于真实可核验的文献撰写结构化综述提纲，逐条核对作者、期刊、年份、卷期和 DOI，不得编造引文。",
    prompt_en:
      "Search PubMed for my research question, define the search strategy, and build an evidence table of key studies from the last five years covering design, sample size, main outcomes, and limitations. Write a structured review outline based only on verifiable references, checking authors, journal, year, volume, pages, and DOI one by one without inventing citations.",
  },
];

export function LabHomeCards({
  onSelectPrompt,
  lang,
}: {
  onSelectPrompt: (prompt: string, id: string) => void;
  lang?: "zh" | "en";
}) {
  const isEn = (lang ?? (LANG === "en" ? "en" : "zh")) === "en";
  const labels = isEn
    ? {
        sectionLabel: "Start a lab task",
        deliverable: "Deliverable",
        sample: "Sample input",
      }
    : {
        sectionLabel: "实验室常用任务",
        deliverable: "交付物",
        sample: "样例输入",
      };

  return (
    <section class="osd-home-cards-section" aria-label={labels.sectionLabel}>
      <div class="osd-home-cards">
        {LAB_STARTER_TASKS.map((task) => {
          const title = isEn ? task.title_en : task.title_zh;
          const subtitle = isEn ? task.subtitle_en : task.subtitle_zh;
          const deliverable = isEn ? task.deliverable_en : task.deliverable_zh;
          const sampleHint = isEn ? task.sample_hint_en : task.sample_hint_zh;
          const prompt = isEn ? task.prompt_en : task.prompt_zh;
          return (
            <button
              key={task.id}
              type="button"
              class="osd-home-card"
              data-task-id={task.id}
              aria-label={`${title}${isEn ? ": " : "："}${deliverable}`}
              onClick={() => onSelectPrompt(prompt, task.id)}
            >
              <span class="osd-home-card-head">
                <span class="osd-home-card-icon" aria-hidden="true">{task.icon}</span>
                <span class="osd-home-card-title">{title}</span>
              </span>
              <span class="osd-home-card-subtitle">{subtitle}</span>
              <span class="osd-home-card-meta">
                <span class="osd-home-card-badge">
                  <span class="osd-home-card-meta-label">{labels.deliverable}：</span>
                  {deliverable}
                </span>
              </span>
              <span class="osd-home-card-hint">
                {labels.sample}：{sampleHint}
              </span>
            </button>
          );
        })}
      </div>
    </section>
  );
}
