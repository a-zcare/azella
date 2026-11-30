# Contributing

Use Python 3.12 and work on a branch. Describe the behavior you changed and the existing functional checks you ran when opening a pull request. Contributions are licensed under the repository's MIT license. Include the source, license and attribution for any material you bring in.

```sh
python -m pip install ./core './telegram[dev,studio,documents,gemini]' './discord[dev]'
python -m pytest -q telegram/tests
python -m pytest -q discord/tests
python -m pytest -q core/tests
```

For the PostgreSQL integration tests, set `STUDIO_TEST_DATABASE_URL` to a disposable database and `AZELLA_CATALOG_CHAT_ID=-1000000000042` in the isolated test environment. The tests create and drop temporary schemas. Keep personal data, bot tokens, production endpoints and private exports outside the checkout. Use synthetic fixtures and clear any inherited environment before running the tests.

Build from the root with `python -m build core`, `python -m build telegram` and `python -m build discord`.
