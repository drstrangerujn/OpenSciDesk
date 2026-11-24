import { signal } from "@preact/signals";
import { useEffect, useState } from "preact/hooks";
import { LANG, languageRevision } from "../../i18n/runtime";
import { osd, type DomainPack, type ImportedSkill } from "./api";
import { Feedback, Section, useAction, useRead } from "./ui";

const copy = {
  en: {
    title: "Research domain packs", select: "Default domain pack",
    add: "Add private pack", edit: "Edit", save: "Save pack", cancel: "Cancel",
    id: "Pack ID", zhName: "Chinese name", enName: "English name", description: "Description",
    rules: "System rules", checklist: "Review checklist", banned: "Banned phrases",
    connectors: "Default connector IDs", recommendations: "Recommended skill IDs",
    lines: "One entry per line", frozen: "Require a frozen analysis plan",
    active: "Default", activate: "Set as default",
    importTitle: "Import private skills", repository: "GitHub repository",
    importSkills: "Import SKILL.md", imported: (n: number) => `Imported ${n} skills.`,
  },
  zh: {
    title: "研究领域包", select: "默认研究领域包",
    add: "新增私有领域包", edit: "编辑", save: "保存领域包", cancel: "取消",
    id: "领域包 ID", zhName: "中文名", enName: "英文名", description: "说明",
    rules: "系统规则", checklist: "审阅清单", banned: "禁用表述",
    connectors: "默认连接器 ID", recommendations: "推荐技能 ID",
    lines: "每行一项", frozen: "需冻结分析计划",
    active: "默认启用", activate: "设为默认",
    importTitle: "导入私有技能", repository: "GitHub 仓库",
    importSkills: "导入 SKILL.md", imported: (n: number) => `已导入 ${n} 项技能。`,
  },
};

const packRevision = signal(0);
export const activePack = signal<string | undefined>(undefined);

function packCopy() {
  void languageRevision.value;
  return copy[LANG === "zh" ? "zh" : "en"];
}

function packName(pack: DomainPack) {
  const names = LANG === "zh" ? [pack.name_zh, pack.name_en] : [pack.name_en, pack.name_zh];
  return names[0] || names[1] || pack.name || pack.title || pack.id;
}

function usePacks() {
  const read = useRead(osd.packs.list, packRevision.value);
  const save = useAction<string>();
  const current = read.data?.active?.id;
  useEffect(() => { activePack.value = current; }, [current]);
  return {
    ...read, selected: current, save,
    pick: (id: string) => save.run(async () => {
      const result = await osd.packs.activate(id);
      activePack.value = result.binding.pack_id;
      packRevision.value += 1;
      return id;
    }),
  };
}

export function DomainPackSelect() {
  const packs = usePacks();
  const labels = packCopy();
  return <div class="osd-pack-select">
    <select aria-label={labels.select} title={labels.select} value={packs.selected ?? ""}
      disabled={packs.save.busy || !packs.data?.packs?.length}
      onChange={(event) => {
        const select = event.currentTarget;
        const next = select.value;
        select.value = packs.selected ?? "";
        void packs.pick(next);
      }}>
      <option value="" disabled>{labels.select}</option>
      {packs.data?.packs?.map((pack) => <option key={pack.id} value={pack.id}>{packName(pack)}</option>)}
    </select>
    <Feedback error={packs.save.error || packs.error} retry={packs.error ? packs.reload : undefined} />
  </div>;
}

const listFields = [
  ["system_rules", "rules"],
  ["review_checklist", "checklist"],
  ["banned_phrases", "banned"],
  ["default_connectors", "connectors"],
  ["recommended_skill_ids", "recommendations"],
] as const;

function PackEditor({ pack, close }: { pack: DomainPack | null; close: () => void }) {
  const labels = packCopy();
  const save = useAction<{ pack: DomainPack }>();
  return <form onSubmit={async (event) => {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const read = (name: string) => String(fields.get(name) ?? "").trim();
    const draft: DomainPack = {
      id: pack?.id ?? read("id"),
      name_zh: read("name_zh"),
      name_en: read("name_en"),
      description: read("description"),
      require_frozen_plan: fields.has("frozen"),
    };
    for (const [key] of listFields) {
      draft[key] = read(key).split("\n").map((value) => value.trim()).filter(Boolean);
    }
    if (await save.run(() => pack ? osd.packs.update(draft) : osd.packs.create(draft))) {
      packRevision.value += 1;
      close();
    }
  }}>
    <label>{labels.id}
      <input name="id" defaultValue={pack?.id} readOnly={!!pack} required
        pattern="[a-z][a-z0-9_]{1,63}" placeholder="my_lab" />
    </label>
    <label>{labels.zhName}<input name="name_zh" defaultValue={pack?.name_zh} /></label>
    <label>{labels.enName}<input name="name_en" defaultValue={pack?.name_en} /></label>
    <label>{labels.description}<textarea name="description" defaultValue={pack?.description} /></label>
    {listFields.map(([key, label]) => <label key={key}>{labels[label]}
      <textarea name={key} defaultValue={pack?.[key]?.join("\n")} placeholder={labels.lines} />
    </label>)}
    <label><input type="checkbox" name="frozen" defaultChecked={pack?.require_frozen_plan} />
      {labels.frozen}
    </label>
    <button type="submit" disabled={save.busy}>{labels.save}</button>
    <button type="button" disabled={save.busy} onClick={close}>{labels.cancel}</button>
    <Feedback error={save.error} />
  </form>;
}

export function PackSettings() {
  const labels = packCopy();
  const packs = usePacks();
  const skills = useRead(osd.packs.skills);
  const imported = useAction<{ imported: ImportedSkill[] }>();
  const [repository, setRepository] = useState("");
  const [editing, setEditing] = useState<DomainPack | null | undefined>(undefined);
  return <>
    <Section id="osd-domain-packs" title={labels.title}>
      <Feedback busy={packs.busy || packs.save.busy} error={packs.save.error || packs.error}
        retry={packs.error ? packs.reload : undefined} />
      <button type="button" onClick={() => setEditing(null)}>{labels.add}</button>
      {editing !== undefined && <PackEditor key={editing?.id ?? "new"} pack={editing}
        close={() => setEditing(undefined)} />}
      <div class="osd-grid">
        {packs.data?.packs?.map((pack) => <article class="osd-card" key={pack.id}>
          <h4>{packName(pack)}</h4>
          <p>{pack.description}</p>
          {pack.require_frozen_plan && <p class="osd-muted">{labels.frozen}</p>}
          <button type="button" aria-pressed={pack.id === packs.selected} disabled={packs.save.busy || pack.id === packs.selected}
            onClick={() => void packs.pick(pack.id)}>{pack.id === packs.selected ? labels.active : labels.activate}</button>
          {pack.id !== "general_science" && <button type="button" onClick={() => setEditing(pack)}>{labels.edit}</button>}
        </article>)}
      </div>
    </Section>
    <Section id="osd-skill-import" title={labels.importTitle}>
      <form onSubmit={async (event) => {
        event.preventDefault();
        if (await imported.run(() => osd.packs.importGithub(repository.trim()))) {
          setRepository("");
          skills.reload();
        }
      }}>
        <label>{labels.repository}
          <input placeholder="owner/repo" required
            value={repository} onInput={(event) => setRepository(event.currentTarget.value)} />
        </label>
        <button disabled={imported.busy}>{labels.importSkills}</button>
      </form>
      <Feedback busy={imported.busy || skills.busy} error={imported.error || skills.error}
        retry={skills.error ? skills.reload : undefined} />
      {imported.data && !imported.error && <p role="status">{labels.imported(imported.data.imported.length)}</p>}
      {!!skills.data?.skills?.length && <ul class="osd-list">
        {skills.data.skills.map((skill) => <li key={skill.name}><strong>{skill.name}</strong> {skill.description}</li>)}
      </ul>}
    </Section>
  </>;
}
