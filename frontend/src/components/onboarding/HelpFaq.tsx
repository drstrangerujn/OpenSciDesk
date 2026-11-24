import { copyLookup, type CopyTable } from "../../i18n/copy";

/**
 * The one context-help FAQ, shared by onboarding and Settings so the same
 * question is never answered twice by two bespoke blocks. Each entry renders
 * as a native <details> disclosure: keyboard and touch work without extra
 * handlers. Callers pick the topics that fit the surface; a view renders at
 * most one of these.
 *
 * The copy states the current behaviour only: ChatGPT plan authorization is
 * self-host personal auth done on the machine running OpenSciDesk (there is
 * no remote sign-in in the web UI), an empty model list is answered by manual
 * entry, and updates come from the locally configured update source.
 */
export type FaqTopic = "plan" | "models" | "updates";

const COPY: CopyTable = {
  zh: {
    "osd.faq.plan.q": "ChatGPT 订阅和 API Key 有什么区别？",
    "osd.faq.plan.a":
      "ChatGPT 订阅使用个人 ChatGPT 账号的订阅额度。授权由应用所有者在服务所在机器的终端运行 openscidesk chatgpt-plan login 完成（网页界面没有远程登录入口）；若服务部署在远程主机，可在本地通过 SSH 端口转发打开回环链接，或运行 openscidesk chatgpt-plan login --manual 在本地浏览器确认后粘贴回调地址。OpenSciDesk 遵循 OpenAI 独立授权规范，不跨应用复用其他工具的登录文件；API Key 则按模型配置档单独填写，两者凭据均只保存在本机。",
    "osd.faq.models.q": "拉取不到模型列表怎么办？",
    "osd.faq.models.a":
      "端点可能因网络、权限或网关限制不返回模型列表。此时直接手动填写模型 ID 即可保存。「本机目录」不会自动探测，模型 id 同样需要手填；专家模式下可先「扫描本机」查找 Ollama、LM Studio、vLLM 与 llama.cpp。",
    "osd.faq.updates.q": "「检查更新」从哪里更新？",
    "osd.faq.updates.a":
      "更新读取本机配置的更新源，在本机下载并应用，完成后服务自动重启。未配置更新源时会显示「尚未设置本机更新源」；受管部署中更新由管理员管理。OpenSciDesk 是自托管应用，没有在线账号服务。",
  },
  en: {
    "osd.faq.plan.q": "How does a ChatGPT plan differ from an API key?",
    "osd.faq.plan.a":
      "The ChatGPT plan uses your personal ChatGPT subscription. Authorization happens on the computer running OpenSciDesk: the app owner runs openscidesk chatgpt-plan login in a terminal and confirms in that machine's browser; the web UI has no remote sign-in. An API key is entered per model profile (or comes from the environment). Both credentials stay on this machine.",
    "osd.faq.models.q": "What if no model list is returned?",
    "osd.faq.models.a":
      "An endpoint may return no model list (network, permission, or gateway limits). Enter the model ID manually and save. The local catalogue is not probed, so its model id is typed too; in Expert mode, Scan this machine first looks for Ollama, LM Studio, vLLM, and llama.cpp.",
    "osd.faq.updates.q": "Where does \"Check for updates\" update from?",
    "osd.faq.updates.a":
      "Updates come from the update source configured on this machine, download and apply locally, and the service restarts afterwards. With no source configured it says the local update source is not set; on managed installs updates are handled by an administrator. OpenSciDesk is self-hosted; there is no online account service.",
  },
};

const ft = copyLookup(COPY);

const ENTRIES: Array<[FaqTopic, string, string]> = [
  ["plan", "osd.faq.plan.q", "osd.faq.plan.a"],
  ["models", "osd.faq.models.q", "osd.faq.models.a"],
  ["updates", "osd.faq.updates.q", "osd.faq.updates.a"],
];

export function HelpFaq({ topics }: { topics: FaqTopic[] }) {
  const wanted = new Set(topics);
  const entries = ENTRIES.filter(([topic]) => wanted.has(topic));
  if (!entries.length) return null;
  return (
    <div class="osd-faq">
      {entries.map(([topic, qKey, aKey]) => (
        <details key={topic} class="osd-faq-item" data-faq-topic={topic}>
          <summary>{ft(qKey)}</summary>
          <div class="osd-faq-body">{ft(aKey)}</div>
        </details>
      ))}
    </div>
  );
}
