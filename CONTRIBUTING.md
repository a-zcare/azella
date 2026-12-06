# Contributing

Use Python 3.12, work on a branch and open a pull request. Describe the behaviour you changed and the checks you ran. Contributions are licensed under the repository's MIT license; include source, license and attribution for any material you bring in.

## Setup

```sh
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ./core -e './telegram[dev,studio,documents,gemini]' -e './discord[dev]' -e ./installer \
  -e './modules[dev,security,documents,postgres]' -e ./integrations -e './automation[dev,integrations,documents]'
```

## Checks

```sh
for p in core telegram discord modules integrations automation installer; do (cd $p && python -m pytest -q tests); done
ruff check modules integrations automation installer scripts
mypy modules/azella_modules integrations/azella_integrations automation/azella_automation installer/azella_cli
python scripts/check_repo_hygiene.py
```

For the PostgreSQL tests set `STUDIO_TEST_DATABASE_URL` and `AZELLA_TEST_POSTGRES_URL` to a disposable database, and `AZELLA_CATALOG_CHAT_ID=-1000000000042`. The tests create and drop temporary schemas. See [docs/TESTING.md](docs/TESTING.md).

## Rules

- Synthetic fixtures only: no personal data, real tokens, production endpoints or private exports in the repository. Mark unavoidable credential-shaped test strings with `pragma: allowlist secret`.
- Mock external services in tests, and do not describe a mocked integration as verified.
- New tools that send, delete or change data must have a risk class that requires approval.
- Keep packages free of circular dependencies (see [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)); bots talk to Automation over HTTP only.
- Update the documentation and `CHANGELOG.md` with behaviour changes.

Build packages with `python -m build <folder>` (core, telegram, discord, modules, integrations, automation, installer).
