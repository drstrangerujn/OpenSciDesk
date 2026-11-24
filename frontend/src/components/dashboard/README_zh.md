# frontend/src/components/dashboard

[English](README.md)

F-13 工作台外壳。冻结 id 对齐 `tests/webui-contract.md`（`#dashboard`、`#dash-projects`、`#dash-sessions`、`#workspace`、`#messages`、`#dock-notebook`）。`#composer-hint` 带 `role=status aria-live=polite`。`#tab-close` 是真 button。断连横幅接管不存在的 `#conn-dot`。

## 文件

| 文件 | 职责 |
| --- | --- |
| [`DashActivity.tsx`](DashActivity.tsx) | 仪表盘的项目活动卡片：从项目目录渲染项目选择器，按项目真实活动跨度绘制按日热力图，日下钻列出当天的真实事件、所属会话以及账号可见的产物（产物索引按页行走，页数有上限并如实说明）。数据源是已按权限过滤的 action-timeline 与 artifact-index 路由；截断、无法定位日期的事件和读取失败都如实说明，绝不掩饰。每次读取都绑定其请求的项目 id（下钻绑定项目+日期对），渲染只显示仍然匹配的数据：切换选择器或目录变化使所选项目退场时，落到加载态——绝不会在新名称下闪现上一个项目的数据；打开的下钻随项目一起退役。首次真正显示时才开始读取（`#dashboard` 的 `.hidden` 是 `display:none`，由 IntersectionObserver 门控）。 |
| [`DashActivity.test.tsx`](DashActivity.test.tsx) | 以合成读取验证：网格只覆盖项目真实的周；下钻列出当天事件（点击打开其会话）与有权限的文件（点击经 artifacts 车道打开）；页数上限会说明；读取失败显示「活动数据不可用」；无活动的项目显示真实的空态。切换选择器、以及目录变化使所选项目退场时，都显示加载态直到新项目自己的回复到达——上一个项目的跨度绝不会在新名称下闪现。 |
| [`animatedCount.ts`](animatedCount.ts) | 仪表盘的动画计数器，只用于实时计数——运行中的页眉计数与每个项目的「运行中」徽标。首帧直接显示真实数字（不从零起跳，测试同步读取）；只有该元素已显示过的计数变化时才做动画，中途保持整数；`prefers-reduced-motion`、页面隐藏或没有帧调度器时立即写入。科学结果绝不经过这里。 |
| [`animatedCount.test.ts`](animatedCount.test.ts) | 注入帧时钟：首帧即终值；变化的计数以整数动画推进到精确目标值；被取代的动画落在最新目标上；reduced motion 与 `resetAnimatedCount` 跳过动画；非有限/负数目标钳到零；`format` 渲染翻译后的整句标签。 |
| [`DashHero.tsx`](DashHero.tsx) | `DashHeroText`：仪表盘的大标题和一句话介绍，文案来自 `copy.ts`，经 `onLanguageChange` 在切换语言时重绘。 |
| [`ModelSelect.tsx`](ModelSelect.tsx) | composer 里的 `#model-select`，由 Customize 的模型 store 渲染。打开某个会话时显示该会话自己固定的模型（`composerSelection`），固定的配置已不在列表里时显示一个禁用的占位项；否则显示服务端默认。切换时调用 `chooseComposerModel`。 |
| [`ModelSelect.test.tsx`](ModelSelect.test.tsx) | 每个 `/models` 条目一个选项且默认项选中；加载前只有一个空选项；切换 → `PUT /models/default`；被拒绝时恢复原选择。打开会话时：显示该会话的固定而非默认（未固定或属于别的会话 → 默认；不在列表里或修订号较早 → 禁用占位项，选该条目会改绑到它当前的修订号）；切换先改绑该会话（`POST /frames/{id}/model-binding {model_id}`）再 `PUT /models/default`，随后重新加载列表；改绑被拒时两者都不变并重读固定；选择已过期时重新加载列表；默认被拒（团队模式 `admin_only`）时保留会话的切换；两次快速选择按顺序发出且只有后一次会完成；已被取代的选择或用户已离开的会话收到的拒绝不改变任何东西；迟到的响应和慢到的固定读取都不会撤销切换；发送的 202 绑定会被采用，除非发送开始后又选过模型；列表里找不到的固定会让列表重新加载一次；较早选择的默认被拒不会撤销较新的选择；运行中的提示文案。没有打开的会话时，会告诉成员默认值由管理员设置。 |
| [`Shell.tsx`](Shell.tsx) | 仪表盘 + 工作台 + composer + 项目模态的标记。仪表盘主视觉区（`.dash-hero`）放大标题、`#dash-new-project`（主操作）和 `#dash-import-session`；注意力流作为第二列挂进这里。Projects 列标题带列表/文件夹视图切换（`dashProjectView`；列表保持默认），`<DashActivity />` 渲染在网格之后。侧栏导航项在其面板打开时由 `useSideNavActive` 标注 `aria-current` 和 `.active` 细导轨。`#dash-project-search` 是首页项目筛选框。会路由进工作台的路径（`routesToWorkspace`）首帧两个视图都不显示，只显示 `#route-loading`，因此深链接在语言分包加载期间不会先露出仪表盘。切换语言时 Shell 会重绘，所以其中不绑定任何由路由写入的值：`#conv-title` 用 `defaultValue`。 |
| [`Shell.test.tsx`](Shell.test.tsx) | 路由前的首帧：会话或项目深链接隐藏 `#dashboard` 并显示 `#route-loading`；根路径显示仪表盘并隐藏加载指示。「新建项目」是主视觉区里唯一的主按钮（`solid-btn`），它和「导入」都在主视觉区而不在页眉。重绘不会改动会话标题。 |
| [`sideNavActive.ts`](sideNavActive.ts) | 哪个侧栏项携带激活细导轨：Files 在侧面板打开于其标签页时；两个 OSD 覆盖层打开时；Customize 与 ⌘K 面板从文档读取（一个 body 级 MutationObserver；回调只比较两个布尔值）。优先级是上层表面：覆盖层 > 侧面板 > 模态 > 面板；动作项（新建）永远不激活。 |
| [`sideNavActive.test.ts`](sideNavActive.test.ts) | 纯优先级表：侧面板打开的 Files、两个覆盖层、Customize、⌘K 面板、上层优先的次序，以及朴素工作台上的 null。 |
| [`copy.ts`](copy.ts) | `dashT`：仪表盘的本功能双语 `{0}` 插值文案——主视觉区、列表/文件夹切换、文件夹卡片状态与活动卡片——不写进生成的 `i18n/en.ts` / `zh.ts`。 |
| [`dashboard.css`](dashboard.css) | `#conn-banner`、菜单焦点、`#route-loading`（任一视图显示后由兄弟选择器规则自动隐藏）、主视觉区布局、本地项目文件夹选择器/浏览器、文件夹卡片与视图切换，以及活动热力图/日下钻。全局 token 归 F-21。 |
| [`index.ts`](index.ts) | `Shell`，以及给后续产物瓦片 / 关标签钮车道用的键盘激活辅助函数。 |
