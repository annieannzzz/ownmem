## What changed

<!-- A short description. Link the issue if there is one. -->

## Why

<!-- What problem does this solve? What would go wrong without it? -->

## Checklist

- [ ] `python -m compileall -q ownmem` passes
- [ ] All `tests/test_*.py` pass (see CONTRIBUTING.md)
- [ ] No new third-party dependencies
- [ ] No real user data, personal paths, account names or credentials in code, tests, docs or screenshots
- [ ] New storage writes go through `core/store.py` and leave an audit record
- [ ] Detection features report only; no silent auto-merge, auto-delete or auto-rewrite
- [ ] Old databases still open (schema changes have a migration path + legacy test)
- [ ] `CHANGELOG.md` updated under `[Unreleased]`
- [ ] User-facing docs updated (`README.md` / `README.en.md`)
