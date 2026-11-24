# frontend/src/components/customize

[English](README.md)

F-19 Customize 模态。九个 tab 组件、嵌套编辑层，以及 `vendors/` 卡。类名（`#cust`、`.cust-tab`、`.prof-row`、`.cust-row`、`.toggle`）与 E2E 契约一致。Tab unmount 会 dispose 定时器租约。

## 文件

| 文件 | 职责 |
| --- | --- |
| [`ComputeTab.tsx`](ComputeTab.tsx) | Compute、远程 GPU、jobs。Job 轮询只有一条链，1500ms 绑在租约上；新的读取取代旧的。就绪卡片用 onboarding 的 `EnvironmentCard`；状态来自 send 的 `refreshEnvironmentStatus`。 |
| [`ComputeTab.test.tsx`](ComputeTab.test.tsx) | 提交和取消任务都会重读任务列表，但不会再开第二条轮询链；晚到的旧读取结果被丢弃。 |
| [`ConnectorsTab.tsx`](ConnectorsTab.tsx) | Connector 目录和自定义条目。 |
| [`Customize.tsx`](Customize.tsx) | `#cust` 外壳、tablist、Esc / 背景关闭。 |
| [`Customize.test.tsx`](Customize.test.tsx) | 在输入框里拖选文字、到 Customize 或嵌套编辑器的遮罩上才松开，弹窗保持打开；在遮罩上按下仍会关闭。加载状态变化或嵌套编辑器开关不会让模态重新渲染；Skills 与 Memory tab 只在项目变化时重新渲染，不随每次会话列表更新重新渲染。 |
| [`GeneralTab.tsx`](GeneralTab.tsx) | 主题预览、布局、语言、API key 快捷入口、「版本与更新」一行与本机更新 FAQ。选主题、布局或语言只在原处更新自己的控件；主题控件是无障碍的单选组，内含浅色/深色/系统的迷你预览（固定配色小窗，带中文界面示例，绑定持久化的 `os-theme` 偏好）；语言控件还提供「跟随系统」（按浏览器语言顺序），在用户选定语言之前显示的就是它。 |
| [`GeneralTab.test.tsx`](GeneralTab.test.tsx) | 选主题或布局只移动它自己的控件，不重新挂载，也不重新读取整个 tab；语言控件提供「跟随系统」，未保存选择时显示它，并把每次选择交给 `setLang`。 |
| [`UpdateCheck.tsx`](UpdateCheck.tsx) | U2「版本与更新」一行（附录 B.2）：挂载只读本地 `GET /updates/status`；「检查更新」发 `{refresh:false}`、「强制重新检查」发 `{refresh:true}`。显示运行/最新版本、安装渠道、缓存年龄、检查时间、两词信任摘要（作者身份始终「未验证」），`unknown` 时显示原因码与上次已知答案及时间；只有 `up_to_date` 才显示「已是最新版本」。渠道的 refusal 命令仅作可复制文本、绝不执行——无下载、安装、重启、一键升级或轮询。 |
| [`UpdateCheck.test.tsx`](UpdateCheck.test.tsx) | Vitest（HTTP 替身）：挂载只发一次本地 GET、无 POST；两个按钮分别恰发一次 `{refresh:false}` / `{refresh:true}`；双击只发一次 POST；429 显示有界等待；`unknown` 显示原因与上次答案；`admin_only` 拒绝后隐藏按钮；畸形载荷降级为「无法读取」；refusal 命令可复制且不存在安装/下载/重启动作；卸载后到达的答复被丢弃。 |
| [`ProductUpdate.tsx`](ProductUpdate.tsx) | 基于本机 `/osd/updates` 服务的「版本与更新」一行：挂载只读 `GET /osd/updates/status`；「检查更新」重读它；「更新并重启」仅当服务声明 `can_apply` 时 POST `/osd/updates/apply`，然后（有界）等待重启后的服务重新连上。被拒（403）的成员看到「更新由管理员管理」；409 指出有任务或本地改动未完成；运行版本变化后提供「刷新页面」。没有远程账号服务——更新源配置在本机。 |
| [`ProductUpdate.test.tsx`](ProductUpdate.test.tsx) | 显示真实的运行版本、只在点击时应用，并在重启后重新连上；被拒成员没有应用入口；未知/畸形状态绝不当作当前状态显示；更新失败后回滚，显示真实的运行版本。 |
| [`DiagnosticsTab.tsx`](DiagnosticsTab.tsx) | 被动安全姿态、显式检查、脱敏支持包下载。挂在 General 下。 |
| [`DiagnosticsTab.test.tsx`](DiagnosticsTab.test.tsx) | 页面加载只发一次 status GET；检查与下载包要等点击；请求 id 在纯 http 下也能复制，没复制成功时如实提示。 |
| [`MemoryTab.tsx`](MemoryTab.tsx) | Memory 开关 / 添加 / 编辑 / 删除，作用域显式发送。 |
| [`MemoryTab.test.tsx`](MemoryTab.test.tsx) | 首次读取同时请求四项数据；写入进行中无论按几次保存，只添加一条记忆。 |
| [`ModelsTab.tsx`](ModelsTab.tsx) | 配置档、本机扫描、probe、capability-receipt badge，以及「ChatGPT 订阅与 API Key」「拉取不到模型列表」FAQ。没有激活的配置档时，把 `GET /config/llm` 的在用模型（环境变量或已保存设置）显示为当前行。删除配置档在该行内做两步确认（问题 + 确认/取消，Esc 或超时自动取消）；整个项目的删除在别处保留更强的确认。 |
| [`ModelsTab.test.tsx`](ModelsTab.test.tsx) | 只靠 `.env` 配置、没有配置档的安装会显示在用模型，而不是「还没有配置模型」；已有激活配置档时不重复加行；读不到配置也不遮住配置档列表；靠环境变量密钥运行的配置档标成「密钥来自环境变量」，而不是「无密钥」；写入进行中无论按几次添加，本机模型只添加一次；新增、删除（两步：先按出确认，再点删除）配置档或添加本机模型后，重新读取输入框旁 `#model-select` 的列表。 |
| [`ThemePreview.tsx`](ThemePreview.tsx) | General 的无障碍迷你主题预览：单选组（原生方向键/空格/触控），内含固定配色的浅色、深色与对半的「系统」小窗，带中文界面示例，绑定 `setTheme`/`getTheme`。 |
| [`ThemePreview.test.tsx`](ThemePreview.test.tsx) | 组内是三个同名单选，选中态跟随当前值；选择会把模式交给 `onPick`；小窗仅作装饰，可访问名称来自主题词典。 |
| [`TwoStepDelete.tsx`](TwoStepDelete.tsx) | 面向小而可恢复删除的行内两步确认（模型配置档行、保留的草稿）：第一次按下把触发按钮换成该行的问题与确认/取消按钮；Esc、取消或 6 秒超时都会解除并归还焦点。状态按实例保存，处于确认状态的问题始终属于被按下的那一行。整个项目的删除保留更强的确认。 |
| [`TwoStepDelete.test.tsx`](TwoStepDelete.test.tsx) | 空闲时只有触发按钮；第一次按下显示问题；确认恰好删除一次；取消与 Esc 不删除并解除；超时自行解除；两行各自独立，确认其中一行不会触发另一行。 |
| [`NestedEditor.tsx`](NestedEditor.tsx) | Skill / specialist / connector / job 输出覆盖层。编辑表单要等第一次读取成功后才能保存。 |
| [`NestedEditor.test.tsx`](NestedEditor.test.tsx) | Skill 或 specialist 读取失败时显示错误和重试并禁止保存，空白字段不会覆盖服务端内容。 |
| [`SkillImport.test.tsx`](SkillImport.test.tsx) | 导入审阅在启用前展示 requirements、网络模式与 readiness；导入一落地，背后的 Skills 列表就重新读取，不管审阅面板用哪种方式关闭。 |
| [`NetworkTab.tsx`](NetworkTab.tsx) | allowlist、搜索引擎及 telemetry。 |
| [`PermissionsTab.tsx`](PermissionsTab.tsx) | 按作用域的审批规则。规则的决定是乐观更新，服务端拒绝时回到原值。 |
| [`SearchEngines.tsx`](SearchEngines.tsx) | 「网络」页的搜索引擎顺序：搜索引擎可拖动或用箭头排序、可开关，并可填写 Tavily / You.com key。 |
| [`PermissionsTab.test.tsx`](PermissionsTab.test.tsx) | 服务端接受的决定保持显示；被拒绝的决定回到规则原来的值（会触发重新渲染，下拉框随之复位）。 |
| [`refresh.test.tsx`](refresh.test.tsx) | 写入返回前用户已切到别的 tab 或打开了另一个嵌套编辑器，返回后不把用户拉回去；写入时 tab 仍在显示的，原地重读，不重新挂载。 |
| [`SkillsTab.tsx`](SkillsTab.tsx) | 个人 / 项目 / collection Skills。 |
| [`SpecialistsTab.tsx`](SpecialistsTab.tsx) | 自定义 specialist 与内置角色。 |
| [`switches.test.tsx`](switches.test.tsx) | 网络出站与记忆开关在第一次读取落地前保持禁用；写入进行中再次点击不生效；写入失败时回到服务端确认过的值。Skill、specialist 与连接器行上的开关显示之后读取带来的值，服务端已接受的写入不会被更早的读取覆盖。 |
| [`customize.css`](customize.css) | 车道本地模态样式，直到 F-21 移植 `style.css`。 |
| [`icons.tsx`](icons.tsx) | `Icon`：只从共享的 `features/icons/paths.ts` 表取图形，自己不再保留任何图形。 |
| [`icons.test.tsx`](icons.test.tsx) | 模态用到的每个图标名都能画出；共享表里有的名字取自共享表；未知名字不画任何东西。 |
| [`hooks.ts`](hooks.ts) | `useTabRead`：tab 的读取，挂载时读一次，写入后经 `refreshCustTab` 原地重读；只有最新一次读取生效，第一次读取结算面板的加载状态。`useOptimistic` / `useOptimisticToggle`：绑定某项服务端设置的控件，在 tab 第一次读取落地前（`null`）保持禁用；点击后立即变化，同一时间只允许一次写入，写入失败时回到服务端确认过的值。 |
| [`index.ts`](index.ts) | 再导出 `Customize`。 |
| [`ui.tsx`](ui.tsx) | 共用的 `Hdr` / `CustRow` / `Seg` / `Toggle` / `Pill`。 |
| [`use-timer-lease.ts`](use-timer-lease.ts) | 绑 unmount 的 `useTimerLease` / `useAlive`。 |
| [`ExperimentsTab.tsx`](ExperimentsTab.tsx) | General 上的实验性语义判断区块：披露确认、能力开关、TypeSafe key、连接测试。 |
| [`ExperimentsTab.test.tsx`](ExperimentsTab.test.tsx) | 未确认披露不能打开；`env_off` 置灰开关；key 不回显；连接测试覆盖 ok / unavailable / disabled。 |

## 子目录

| 目录 | 职责 |
| --- | --- |
