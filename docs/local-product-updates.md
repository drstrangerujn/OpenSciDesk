# OpenSciDesk 本机更新

在「设置 → 通用」查看正在运行的产品版本。工作台在浏览器标签可见时定期检查本机发布库，发现较新的版本后，管理员可点击「更新并重启」。普通成员可查看版本。GitHub 链接指向上游 OpenAI4S。

## 配置发布源

本机管理员维护一个仅管理员可写的裸 Git 仓库。在 `/etc/openscidesk/local-update.json` 指定该仓库的绝对路径、实际部署的工作树、实例数据目录、服务名和本机健康检查地址。配置文件权限为 0600。将 `scripts/openscidesk_local_update.py` 安装到 `/opt/openscidesk/openscidesk_local_update.py`，将 `deploy/systemd/openscidesk-update.service.example` 安装为 `openscidesk-update.service`，再执行 `systemctl daemon-reload`。

```json
{
  "source_repo": "/opt/openscidesk/releases.git",
  "install_repo": "/opt/openscidesk/source",
  "data_dir": "/var/lib/openscidesk",
  "unit": "openscidesk.service",
  "health_url": "http://127.0.0.1:8760/api/v1/osd/health"
}
```

发布标签格式为 `openscidesk-vX.Y.Z`。标签须指向已验证的提交，其中 `openscidesk/__init__.py` 的产品版本与标签一致。将标签写入裸库后即可发现，整个过程无需连接 GitHub。每个版本使用新的标签，保留旧标签用于追溯。

## 应用与恢复

更新器确认新提交能从当前版本快进、工作区干净、会话与计算任务空闲，再停止服务、备份 SQLite 数据、切换代码并启动。健康检查读取运行中服务返回的产品版本。新版本启动失败时，更新器尝试恢复旧代码与数据库；结果记录在实例数据目录的 `updates/product-result.json`。运行依赖或更新器自身有变动时，应由管理员先更新安装环境。

更新被拒绝时，`POST /api/v1/osd/updates/apply` 的 JSON 错误体包含数值型 HTTP `status`。HTTP 409 同时返回 `update_status: "failed"` 和具体的 `error_code`，供调用方识别更新状态和失败原因。
