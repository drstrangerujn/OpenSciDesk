# OpenSciDesk WebUI Static Assets

[中文说明](README_zh.md)

Bundled static assets and built Preact/Vite workbench shell served by `openscidesk.v1_app.mount_frontend`. Third-party libraries under `vendor/` (3Dmol, fonts, Ketcher) are kept unmodified and excluded from per-file README generation.

## Files

| File | Responsibility |
| --- | --- |
| `favicon.js` | Dynamic status-aware favicon controller. |
| `favicon_anim_64.gif` | Animated workbench icon served at `/static/favicon_anim_64.gif`. |
| `ketcher-page.js` | Bridge script for the embedded `/ketcher` structure editor. |
| `scientific_renderers.js` | UMD scientific artifact parsers loaded by the artifact viewer. |
| `style.css` | Shared design tokens and workbench stylesheet. |
| `theme-bootstrap.js` | Blocking classic script setting `data-theme` and `html[lang]` before first paint. |

## Subdirectories

| Directory | Responsibility |
| --- | --- |
| `dist/` | Committed Vite build output (`index.html` and hashed `assets/`). |
