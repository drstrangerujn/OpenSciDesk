# Contributing to OpenSciDesk

Thank you for helping improve OpenSciDesk. Keep pull requests focused, small enough to review clearly, and free of private data.

Community participation is governed by [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), and security issues follow [SECURITY.md](../SECURITY.md).

## Ground rules

1. **`main` stays green.** Every change merged to `main` must pass backend tests, frontend checks, and the open-source cleanliness audit.
2. **Keep core runtime pure Python stdlib.** Do not add required third-party dependencies to the daemon core or stdlib web server. Optional scientific libraries must stay guarded by `try/except ImportError`.
3. **External PRs never receive secrets.** CI runs completely offline with read-only permissions (`contents: read`) and synthetic test fixtures.
4. **Keep personal & unpublished data out of commits.** Never commit API keys, tokens, hostnames, private research archives, or local file paths.

## Before opening a PR

Run the checks locally from the repository root:

```sh
# Backend checks (OpenSciDesk tests + citation & cleanliness audit)
PYTHONPATH=. pytest tests/test_osd_*.py tests/test_open_source_audit.py tests/test_citation_metadata.py -q

# Source security & CSS hygiene
python3 scripts/source_secret_scan.py
python3 scripts/audit_open_source_cleanliness.py
python3 scripts/check_css_tokens.py

# Frontend typecheck, unit tests, and bundle build
cd frontend && npx tsc --noEmit && npm test && npm run build
```

When modifying UI files in `frontend/`, rebuild and commit `openai4s/server/webui/dist/` alongside your source changes. When changing installation or deployment instructions, update both `README.md` and `README_zh.md`.

## Pull request checklist

- [ ] Backend tests pass (`tests/test_osd_*.py`, `test_open_source_audit.py`, `test_citation_metadata.py`).
- [ ] Frontend checks pass and `openai4s/server/webui/dist/` is rebuilt if `frontend/` changed.
- [ ] Cleanliness & secret scans pass with 0 findings.
- [ ] No secrets, private URLs, personal emails, or unpublished data in diffs or tests.
- [ ] Both `README.md` and `README_zh.md` stay aligned if user-facing behavior changed.
