# Contributing to OwnMem

Thanks for taking the time. OwnMem is a small, zero-dependency project; the bar for a change is **"does it make the ledger more trustworthy?"**

## Ground rules

1. **No dependencies.** The whole point is that installing OwnMem pulls in nothing. If a change needs a third-party package, open an issue first.
2. **No real user data in this repository.** Test fixtures, examples, docs and screenshots must contain only synthetic content. Never paste real memory entries, account names, engagement metrics, personal paths or credentials — not even "just as an example". If a demo claims its data is synthetic, it must be synthetic all the way through.
3. **Every read and write stays auditable.** Features that touch storage go through `ownmem/core/store.py` and leave an audit record.
4. **The user decides.** Detection features report; they do not silently delete, merge or rewrite existing memories. This is why `duplicates` has no `--apply`.
5. **Backwards compatible.** Old databases must still open. Schema changes belong in `core/db.py` with a migration path and a test on a legacy database.

## Setup

```bash
git clone https://github.com/annieannzzz/ownmem.git
cd ownmem
pip install -e .
```

No virtualenv is required, but using one is fine. On Windows, set `PYTHONUTF8=1` if your console uses a legacy code page.

## Tests

All tests use a temporary data directory and never touch your real `~/.ownmem`.

```bash
PYTHONPATH=. python tests/test_e2e.py        # main end-to-end regression
PYTHONPATH=. python tests/test_dedup.py      # duplicate detection + audit
PYTHONPATH=. python scripts/test_gateway_proxy.py
```

Or run everything:

```bash
PYTHONPATH=. sh -c 'for f in tests/test_*.py; do python "$f" || exit 1; done'
```

CI runs the same suite on Python 3.10–3.14 (Linux and Windows) plus a ruff lint pass. If you add a feature, add a test — especially for anything that changes recall, the write gate or storage.

## Code style

- Standard library only. Keep functions small and give the *reason* for non-obvious choices in a comment; the codebase deliberately explains "why" more than "what".
- Chinese comments are fine (the original docs are Chinese), but user-facing strings added in new code should be easy to translate.
- Do not add a `requirements.txt`. Dependency-free is a feature, not an oversight.

## Pull requests

Describe **what** changed and **why**, and include the checklist from the PR template. Small, focused PRs are much easier to review than a bundle of unrelated improvements.

## Reporting security or privacy issues

If you find a way that memory leaks to a place the user did not consent to, please open an issue with a synthetic reproduction. Do not include real memory content in the report.
