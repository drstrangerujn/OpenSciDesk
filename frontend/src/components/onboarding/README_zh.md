# frontend/src/components/onboarding

[English](README.md)

M-01 首次运行向导视图。四个决策步骤、skip/清单，以及三态能力 badge。API key 是非受控 password 输入，绝不写入向导状态或文本节点。

## 文件

| 文件 | 职责 |
| --- | --- |
| [`CapabilityBadges.tsx`](CapabilityBadges.tsx) | `true` / `false` / `unknown` 胶囊；unknown 原因原样展示。 |
| [`HelpFaq.tsx`](HelpFaq.tsx) | 唯一的场景帮助 FAQ，由向导的「选择模型路径」一步与设置页共用（各自按主题取用）。每条都是原生 `<details>` 折叠（键盘/触控无需额外处理）。文案只描述当前行为：ChatGPT 订阅授权是在运行服务的那台电脑上，由应用所有者用 `openscidesk chatgpt-plan login` 完成的本机个人授权（网页界面没有远程登录入口）；拉取不到模型列表就直接手填模型 ID；更新来自本机配置的更新源。 |
| [`HelpFaq.test.tsx`](HelpFaq.test.tsx) | 恰好渲染请求的主题为折叠项；plan 的答案包含本机登录命令、不暗示远程登录；models 的答案是手动填写；updates 的答案是本机更新源；zh 走中文文案；无主题时什么都不渲染。 |
| [`index.ts`](index.ts) | 再导出 host、badge 与 readiness 面板。 |
| [`onboarding.css`](onboarding.css) | 车道本地遮罩；≤900px 时触控目标 ≥40px。 |
| [`ReadinessPanel.tsx`](ReadinessPanel.tsx) | 来自 GET `/onboarding` 的 standard-profile + 网络姿态。`EnvironmentCard` / `CopyCommand` 与「设置 → 计算」共用；复制走 `copyText`。 |
| [`ReadinessPanel.test.tsx`](ReadinessPanel.test.tsx) | 就绪卡片的复制在纯 http 下通过选区复制完成，没复制成功时如实提示；卡片头部带上宿主传入的操作按钮。 |
| [`SearchSetupCard.tsx`](SearchSetupCard.tsx) | 「环境与网络」一步里可选的网页搜索选项（Tavily / You.com / 仅内置 / Parallel）；向导仍然只有四个必需步骤。 |
| [`SearchSetupCard.test.tsx`](SearchSetupCard.test.tsx) | 引导里的搜索选项与 `openai4s init` 一致（包括 Parallel）；选择免 key 的 Parallel 时不显示 key 输入框，只提交 `primary`。 |
| [`Wizard.tsx`](Wizard.tsx) | `#onboarding` 对话框；路径 / Test / readiness / 项目。云端路径可以按所选协议明确获取端点的模型 id，在模型为空时填入端点确实提供的协议默认模型（否则第一个候选），并把这次获取计入供应商请求数，也仍允许手填；模型为空直接点「继续」时会先做同样的获取再保存。Test 运行时只禁用它自己的按钮：Skip、清单和 Continue 仍可使用，离开该步骤后，probe 迟到的结果会被丢弃。向导已保存过的云端或本机路径再点「继续」，会更新那个配置档，而不是再新建一个。 |
