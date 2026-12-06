## What changes

## Why

## Checks
- [ ] Tests for the changed packages pass (`python -m pytest -q <package>/tests`)
- [ ] `ruff`, `mypy` and `scripts/check_repo_hygiene.py` pass for new code
- [ ] Docs and `CHANGELOG.md` updated
- [ ] No secrets, personal data or production endpoints added
- [ ] Actions that send, delete or change data require approval
- [ ] External integrations: states whether verified with a real account or only with mocks
