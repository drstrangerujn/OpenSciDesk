# Contributing to OpenSciDesk

Thank you for helping improve OpenSciDesk. Keep pull requests focused, small enough to review clearly, and free of private data.

Community participation is governed by [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and security issues follow [SECURITY.md](../SECURITY.md).

## Ground rules

1. **`main` stays green.** Every change merged to `main` must pass backend tests, frontend checks, and the open-source cleanliness audit.
2. **Keep core runtime pure Python stdlib.** Do not add required third-party dependencies to the daemon core or stdlib web server. Optional scientific libraries must stay guarded by `try/except ImportError`.
3. **External PRs never receive secrets.** Default test suites run offline with synthetic fixtures (CI dependency installation uses the network). CI uses read-only permissions (`contents: read`).
4. **Keep personal & unpublished data out of commits.** Never commit API keys, tokens, hostnames, private research archives, or local file paths.

## Before opening a PR

Run the checks locally from the repository root:

```sh
# Strict core typecheck + OpenSciDesk backend & contract suites
mypy
PYTHONPATH=. pytest \
  tests/test_osd_*.py \
  tests/test_open_source_audit.py \
  tests/test_citation_metadata.py \
  tests/test_real_data_dir_guard.py \
  tests/test_ci_gate_independence.py \
  tests/test_marker_policy.py \
  tests/test_tools.py \
  tests/test_tool_schema.py \
  tests/test_webui_static_contract.py \
  tests/e2e/test_full_workbench_flow.py -q
PYTHONPATH=. pytest tests/test_egress_surface.py \
  -k test_openscidesk_non_connector_modules_have_no_raw_egress -q

# Source security & CSS hygiene
python3 scripts/source_secret_scan.py
python3 scripts/audit_open_source_cleanliness.py
python3 scripts/check_css_tokens.py

# Frontend typecheck, unit tests, and bundle build (must leave dist/ clean in git)
cd frontend && npm test && npm run build
```

When modifying UI files in `frontend/`, rebuild and commit `openai4s/server/webui/dist/` alongside your source changes (verified automatically in CI). When changing installation or deployment instructions, update both `README.md` and `README_zh.md`.

## Pull request checklist

- [ ] Backend, contract, E2E, and `mypy` checks pass.
- [ ] Frontend checks pass and `openai4s/server/webui/dist/` matches `npm run build`.
- [ ] Cleanliness & secret scans pass with 0 findings.
- [ ] No secrets, private URLs, personal emails, or unpublished data in diffs or tests.
- [ ] Both `README.md` and `README_zh.md` stay aligned if user-facing behavior changed.
