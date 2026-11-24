# Contributing

Open an issue to discuss a change that affects public interfaces or security
defaults. For a patch, describe the behavior you changed and the checks you
ran. Keep the daemon and orchestration core on the Python standard library.

- Use synthetic data in tests. Keep provider keys, personal infrastructure,
  private archives, and unpublished data out of commits.
- Record the source and license of third-party material. Update [NOTICE](NOTICE)
  when adding third-party code or assets that require attribution.
- Update both languages when changing setup or deployment instructions.
- Run the tests for the affected code and the source audit before proposing
  a release.

```sh
PYTHONPATH=. pytest tests/test_open_source_audit.py -v
python3 scripts/audit_open_source_cleanliness.py
```

See the [repository workflow](.github/CONTRIBUTING.md) for inherited
test gates and [Security](SECURITY.md) for private vulnerability reports.

## 贡献指南

改动公开接口或安全默认值前，先在议题中讨论。提交补丁时写明行为变化和实际运行的检查。
服务和调度核心只依赖 Python 标准库。

- 测试使用合成数据。提交中须排除密钥、私人基础设施信息、私有归档和未公开数据。
- 记录第三方材料的来源和许可证。加入需要署名的代码或素材时更新 [NOTICE](NOTICE)。
- 修改安装或部署说明时，同步更新中英文版本。
- 提议发布前运行受影响模块的测试和源码审计，命令见上文。

仓库测试门槛见[项目协作说明](.github/CONTRIBUTING.md)，漏洞私密报告见[安全说明](SECURITY.md)。
