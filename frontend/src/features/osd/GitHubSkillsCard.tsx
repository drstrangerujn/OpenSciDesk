import { useState } from "preact/hooks";
import { osd, type GitHubBundle, type GitHubPreviewSkill } from "./api";
import { Feedback, useAction, useRead } from "./ui";

type PreviewPayload = { ok: boolean; repo: string; ref: string; skills: GitHubPreviewSkill[] };
type UpdatesPayload = { ok: boolean; bundles: GitHubBundle[]; updates_count: number };

export function GitHubSkillsCard({ onChanged }: { onChanged?: () => void }) {
  const bundlesRead = useRead((signal) => osd.skills.bundles(signal));
  const [repo, setRepo] = useState("");
  const [ref, setRef] = useState("");
  const [selected, setSelected] = useState<Record<string, boolean>>({});
  const [overwrite, setOverwrite] = useState(false);
  const preview = useAction<PreviewPayload>();
  const install = useAction<{ ok: boolean; installed: unknown[] }>();
  const updates = useAction<UpdatesPayload>();

  const bundles = updates.data?.bundles ?? bundlesRead.data?.bundles ?? [];
  const previewSkills = preview.data?.skills ?? [];

  return (
    <details id="osd-github-skills" class="osd-card" style={{ marginBlock: "10px" }}>
      <summary style={{ cursor: "pointer", fontWeight: 600 }}>从 GitHub 仓库导入与更新技能</summary>
      <p class="osd-muted" style={{ marginTop: "6px" }}>
        输入 <code>owner/repo</code>（如 <code>MrGeDiao/shuorenhua</code>）先预览技能与开源协议；仅允许 MIT / Apache-2.0 / BSD-3-Clause / CC0 / ISC，不自动后台更新。
      </p>
      <div class="osd-columns">
        <label>
          GitHub 仓库（owner/repo）
          <input
            type="text"
            placeholder="owner/repo"
            value={repo}
            onInput={(event) => setRepo(event.currentTarget.value)}
          />
        </label>
        <label>
          分支或标签（可选）
          <input
            type="text"
            placeholder="默认 HEAD"
            value={ref}
            onInput={(event) => setRef(event.currentTarget.value)}
          />
        </label>
      </div>
      <div class="osd-actions">
        <button
          type="button"
          class="outline-btn small"
          disabled={!repo.trim() || preview.busy}
          onClick={async () => {
            const data = await preview.run(() =>
              osd.skills.previewGithub(repo.trim(), ref.trim() || undefined),
            );
            if (data) {
              setSelected(
                Object.fromEntries(
                  data.skills.map((item) => [
                    item.name,
                    item.permitted && !item.already_installed,
                  ]),
                ),
              );
            }
          }}
        >
          预览技能
        </button>
        {bundles.length ? (
          <button
            type="button"
            class="outline-btn small"
            disabled={updates.busy}
            onClick={() => void updates.run(() => osd.skills.checkUpdates())}
          >
            检查更新
          </button>
        ) : null}
      </div>
      <Feedback
        busy={bundlesRead.busy || preview.busy || install.busy || updates.busy}
        error={preview.error || install.error || updates.error || bundlesRead.error}
      />
      {previewSkills.length ? (
        <div class="osd-card" style={{ marginTop: "8px" }}>
          <strong>可导入技能列表（{preview.data?.repo}@{preview.data?.ref}）</strong>
          <ul class="osd-list">
            {previewSkills.map((skill) => (
              <li key={skill.name}>
                <label style={{ display: "flex", alignItems: "center", gap: "8px" }}>
                  <input
                    type="checkbox"
                    disabled={!skill.permitted}
                    checked={Boolean(selected[skill.name])}
                    onChange={(event) =>
                      setSelected((prev) => ({
                        ...prev,
                        [skill.name]: event.currentTarget.checked,
                      }))
                    }
                  />
                  <span>
                    <strong>{skill.name}</strong> ({skill.license || "未声明协议"})
                    {skill.already_installed ? " · 已安装" : ""}
                    {skill.blocked_reason ? ` · 已拦截（${skill.blocked_reason}）` : ""}
                  </span>
                </label>
                {skill.description ? <div class="osd-muted">{skill.description}</div> : null}
              </li>
            ))}
          </ul>
          <label class="osd-check">
            <input
              type="checkbox"
              checked={overwrite}
              onChange={(event) => setOverwrite(event.currentTarget.checked)}
            />
            覆盖已安装的同名技能
          </label>
          <div class="osd-actions">
            <button
              type="button"
              class="osd-primary"
              disabled={
                install.busy ||
                !previewSkills.some((item) => item.permitted && selected[item.name])
              }
              onClick={async () => {
                const chosen = previewSkills
                  .filter((item) => item.permitted && selected[item.name])
                  .map((item) => item.name);
                const result = await install.run(() =>
                  osd.skills.installGithub({
                    repo: preview.data!.repo,
                    ref: preview.data!.ref,
                    skill_names: chosen,
                    overwrite,
                  }),
                );
                if (result) {
                  bundlesRead.reload();
                  onChanged?.();
                }
              }}
            >
              导入所选
            </button>
            {install.data && !install.error && (
              <span role="status">已导入 {install.data.installed.length} 个技能</span>
            )}
          </div>
        </div>
      ) : null}
      {bundles.length ? (
        <div style={{ marginTop: "8px" }}>
          <strong>已导入 GitHub 仓库</strong>
          <ul class="osd-list">
            {bundles.map((bundle) => (
              <li key={`${bundle.repo}@${bundle.ref}`}>
                <code>{bundle.repo}@{bundle.ref}</code> · {bundle.skills.length} 个技能
                {bundle.update_available ? (
                  <span class="osd-badge" data-tone="candidate" style={{ marginInlineStart: "8px" }}>
                    发现新版本
                  </span>
                ) : updates.data ? (
                  <span class="osd-muted"> · 已是最新</span>
                ) : null}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </details>
  );
}
