# OpenSciDesk WebUI 静态资源

[English](README.md)

由 `openscidesk.v1_app.mount_frontend` 提供的内置静态资源与 Preact/Vite 工作台构建外壳。`vendor/` 下的第三方库（3Dmol、字体、Ketcher）保持原样，不参与逐目录 README 校验。

## 文件

| 文件 | 职责 |
| --- | --- |
| `favicon.js` | 动态状态 favicon 控制器。 |
| `favicon_anim_64.gif` | 通过 `/static/favicon_anim_64.gif` 提供的动态工作台图标。 |
| `ketcher-page.js` | 嵌入式 `/ketcher` 化学结构编辑器桥接脚本。 |
| `scientific_renderers.js` | 供产物查看器加载的 UMD 科学数据渲染解析器。 |
| `style.css` | 共享设计 token 与工作台样式表。 |
| `theme-bootstrap.js` | 首绘前设置 `data-theme` 与 `html[lang]` 的阻塞式经典脚本。 |

## 子目录

| 目录 | 职责 |
| --- | --- |
| `dist/` | 提交进仓库的 Vite 构建产物（`index.html` 及带哈希 `assets/`）。 |
