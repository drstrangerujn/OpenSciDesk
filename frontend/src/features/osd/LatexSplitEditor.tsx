import { useMemo, useState } from "preact/hooks";
import { renderToString } from "katex";
import { downloadText, Feedback, useAction } from "./ui";

function MathFormula({ source, display = false }: { source: string; display?: boolean }) {
  const html = useMemo(() => {
    try { return renderToString(source, { output: "mathml", displayMode: display, trust: false, maxExpand: 200, maxSize: 20 }); }
    catch { return ""; }
  }, [source, display]);
  return html
    ? <span class={display ? "osd-math-block" : undefined} dangerouslySetInnerHTML={{ __html: html }} />
    : <code title="公式无法预览">{source}</code>;
}

function Inline({ text }: { text: string }) {
  const tokens = text.split(/(\$[^$\n]+\$|\\\([^\n]*?\\\)|\\(?:textbf|emph|textit)\{[^{}]*\})/g);
  return <>{tokens.map((token, index) => {
    if (token.startsWith("$") && token.endsWith("$") && token.length > 2) {
      return <MathFormula key={index} source={token.slice(1, -1)} />;
    }
    if (token.startsWith("\\(") && token.endsWith("\\)")) {
      return <MathFormula key={index} source={token.slice(2, -2)} />;
    }
    const style = /^\\(textbf|emph|textit)\{([^{}]*)\}$/.exec(token);
    if (style) return style[1] === "textbf" ? <strong key={index}>{style[2]}</strong> : <em key={index}>{style[2]}</em>;
    return token;
  })}</>;
}

function Structure({ source }: { source: string }) {
  const document = /\\begin\{document\}([\s\S]*?)(?:\\end\{document\}|$)/.exec(source)?.[1] ?? source;
  const title = /\\title\{([^{}]*)\}/.exec(source)?.[1];
  const parts = document.replace(/(^|[^\\])%[^\n]*/g, "$1").split(
    /(\$\$[\s\S]*?\$\$|\\\[[\s\S]*?\\\]|\\begin\{equation\*?\}[\s\S]*?\\end\{equation\*?\}|\\(?:subsubsection|subsection|section)\*?\{[^{}]*\}|\\maketitle)/g,
  );
  return <>{parts.map((part, index) => {
    if (part === "\\maketitle") return title && <h2 key={index}><Inline text={title} /></h2>;
    const heading = /^\\(section|subsection|subsubsection)\*?\{([^{}]*)\}$/.exec(part);
    if (heading) {
      const Tag = heading[1] === "section" ? "h3" : heading[1] === "subsection" ? "h4" : "h5";
      return <Tag key={index}><Inline text={heading[2] ?? ""} /></Tag>;
    }
    const formula = /^(?:\$\$|\\\[|\\begin\{equation\*?\})([\s\S]*?)(?:\$\$|\\\]|\\end\{equation\*?\})$/.exec(part);
    if (formula) return <MathFormula key={index} source={formula[1] ?? ""} display />;
    return part.split(/\n\s*\n/).map((paragraph, i) => paragraph.trim() &&
      <p key={`${index}:${i}`}><Inline text={paragraph.trim()} /></p>);
  })}</>;
}

export function LatexSplitEditor({ filename, initial = "" }: { filename: string; initial?: string }) {
  const [source, setSource] = useState(initial);
  const [opened, setOpened] = useState(filename);
  const upload = useSourceFile(setSource, setOpened);
  const preview = useMemo(() => <Structure source={source} />, [source]);
  return <>
    <div class="osd-actions">
      <label>打开 .tex 源文件<input type="file" accept=".tex,text/x-tex,text/plain" onChange={upload.open} /></label>
      <button type="button" disabled={!source} onClick={() => downloadText(opened || "document.tex", source)}>下载 .tex</button>
    </div>
    <Feedback error={upload.error} />
    <div class="osd-latex-split">
      <label>LaTeX 源码
        <textarea rows={18} value={source} spellcheck={false} onInput={(event) => setSource(event.currentTarget.value)} />
      </label>
      <article class="osd-paper" aria-label="LaTeX 预览">
        {source.trim() ? preview : <p class="osd-muted">打开 .tex 文件或输入源码。</p>}
      </article>
    </div>
  </>;
}

function useSourceFile(setSource: (text: string) => void, setOpened: (name: string) => void) {
  const read = useAction<string>();
  return {
    error: read.error,
    open: async (event: Event) => {
      const file = (event.currentTarget as HTMLInputElement).files?.[0];
      if (!file) return;
      const bytes = await read.run(async () => {
        if (file.size > 500_000) throw new Error("LaTeX 源文件超过 500 KB");
        return file.text();
      });
      if (bytes != null) { setSource(bytes); setOpened(file.name); }
    },
  };
}
