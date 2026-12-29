# Security

## Reporting

Use the private vulnerability reporting form under this repository's
**Security → Advisories** tab. If the form is unavailable, ask a maintainer
for a private channel. Include the affected revision, platform, impact, and
a minimal reproduction with credentials and research data removed.

## Deployment and egress

- Keep the daemon on IPv4 loopback. If you use a tunnel, restrict access to
  named users and keep the workbench's authentication enabled.
- On Linux, set `OPENAI4S_KERNEL_SANDBOX=enforce` and use `openscidesk doctor`
  to check bubblewrap on the deployment host. Some container and systemd
  configurations prevent namespace creation. Verify isolation in the actual
  service environment before running untrusted code.
- Set `OPENAI4S_EGRESS=allowlist` to restrict supported Host network calls.
  Review and restrict provider, MCP, SSH, and tunnel traffic separately.
  Model calls and explicitly enabled tools can send research data to their
  configured destinations. Apply host firewall policy where needed.
- OpenSciDesk's telemetry sender has no destination and rejects sends.
  Check `telemetry_disabled` in the authenticated `/api/v1/osd/health`
  response. During a smoke run, inspect DNS and outbound connection logs
  for destinations outside the services you configured.

Before publishing, run `python3 scripts/audit_open_source_cleanliness.py`.
Use `--json` for structured results. The audit checks the tracked worktree
and reachable Git history for credential patterns, private infrastructure
identifiers, prohibited modules, and opaque payload formats. Findings give
locations and rules so you can inspect them locally. Pattern checks cover
known signatures. Review release files and data provenance separately.

## 安全报告与部署

通过本仓库 **Security → Advisories** 的私密表单报告漏洞。若表单不可用，请向维护者
索取私密渠道。提供受影响的提交、运行平台、影响和最小复现，删去密钥和研究数据。

- 服务仅监听 IPv4 回环地址。使用隧道时，限定可登录的用户，并保留工作台自身鉴权。
- Linux 上可设置 `OPENAI4S_KERNEL_SANDBOX=enforce`，用 `openscidesk doctor` 检查
  bubblewrap。容器或 systemd 的限制可能影响命名空间创建。执行不受信任的代码前，
  在实际服务环境中验证隔离。
- 设置 `OPENAI4S_EGRESS=allowlist` 限制受该策略管辖的 Host 出站请求。另行检查并限制
  模型服务、MCP、SSH 和隧道的出站流量。模型调用和已启用的工具可能向配置的目的地发送
  研究数据，必要时在主机防火墙上限制连接。
- OpenSciDesk 遥测发送器无目的地址，并拒绝发送。可在通过鉴权的
  `/api/v1/osd/health` 响应中核对 `telemetry_disabled`。试运行时检查 DNS 和出站日志，
  核对是否有发往配置之外的地址的流量。

发布前执行 `python3 scripts/audit_open_source_cleanliness.py`，加 `--json` 可取得结构化结果。
脚本检查 Git 跟踪的工作树文件及可达历史，按位置和规则报告密钥特征、私有基础设施标识、
禁用模块和不透明载荷格式。发布文件和数据来源仍需核对。
