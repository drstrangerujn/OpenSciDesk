# 工作台微交互与动效原语

配合 [`motion.css`](../../styles/motion.css) 使用的零外部依赖纯 MIT 交互工具层：

| 文件 | 职责 |
| :--- | :--- |
| [`sliding.ts`](sliding.ts) | 计算当前激活或悬停项坐标并写入 `--osd-slide-*` CSS 变量，驱动平滑滑块与指示条。 |
| [`AnimatedNumber.tsx`](AnimatedNumber.tsx) | 主机指标数字滚动过渡组件；在减弱动画偏好或 jsdom 测试环境自动直出确定值。 |
| [`install.ts`](install.ts) | 统一安装滑动指示组、列表级联延迟索引与 `<details>` 平滑手风琴折叠动效，并在销毁时完整解绑。 |
