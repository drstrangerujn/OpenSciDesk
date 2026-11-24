# Brand assets

[中文说明](README_zh.md)

Committed visual assets for packaging and repository documentation. The daemon never loads these files directly at runtime.

## Files

| File | Purpose |
| --- | --- |
| `app-icon-1024.png` | 1024×1024 application icon (`scripts/build_macos_dmg.sh` slices it into `.icns`; regenerate via `scripts/make_app_icon.py`). |

## Subdirectories

| Directory | Purpose |
| --- | --- |
| `screenshots/` | Clean synthetic-data screenshots embedded in `README.md` and `README_zh.md`: project dashboard with 52-week heatmap, interactive figure canvas, and model & 62-connector settings. |
