# Testing

```bash
pip install -e ./core -e './telegram[dev,studio,documents,gemini]' -e './discord[dev]' -e ./installer \
  -e './modules[dev,security,documents,postgres]' -e ./integrations -e './automation[dev,integrations,documents]'
for p in core telegram discord modules integrations automation installer; do (cd $p && python -m pytest -q tests); done
AZELLA_TEST_REAL_INSTALL=1 python -m pytest -q installer/tests      # real venv installs per profile (slow)
ruff check modules integrations automation installer scripts && mypy modules/azella_modules integrations/azella_integrations automation/azella_automation installer/azella_cli
python scripts/check_repo_hygiene.py
```

PostgreSQL tests run when `STUDIO_TEST_DATABASE_URL` / `AZELLA_TEST_POSTGRES_URL` point to a disposable database; core tests also need `AZELLA_CATALOG_CHAT_ID=-1000000000042`.

## CI jobs

| Job | What it checks |
| --- | --- |
| `tests (core\|telegram\|discord\|modules\|integrations\|automation\|installer)` | unit, integration and API tests (PostgreSQL service included), wheel + sdist build per package |
| `lint, types and supply chain` | repository hygiene/secret scan, ruff, mypy, `pip-audit` (known CVEs), dependency license policy |
| `installer (ubuntu, macos)` | preflight + dry run of every profile, real installs (minimal, discord, automation), install → start → health → doctor → backup → verify → stop |
| `installer (windows)` | `install.ps1` dry run and preflight |
| `docker compose` | every Compose profile resolves, images build, Automation container becomes healthy, rejects anonymous requests, keeps tokens across a restart |
| `Optional Mute Sync` | the separate Go service (unchanged) |

## External services

Mail, calendar, GitHub, AI provider and Telegram/Discord API calls are tested against **mocked HTTP responses** (httpx `MockTransport`, aiohttp test servers) and fakes. These tests show that requests and responses are handled as the providers document them; they are **not** evidence that a real account works. Real-account verification is a release gate in the [roadmap](ROADMAP.md).

## Scenario coverage

| # | Scenario | Covered by |
| --- | --- | --- |
| 1 | Telegram only | `installer/tests::test_setup_dry_run_and_check_only` (telegram profile), installer CI dry run, Compose `telegram` profile, `telegram/tests` |
| 2 | Discord only | `test_real_native_install[discord]`, `test_modules_list_and_config_validate`, `test_process_manager_start_stop`, `discord/tests` |
| 3 | Automation only | `test_real_native_install[automation]`, installer CI smoke (start/health/backup/stop), Docker job |
| 4 | Telegram and Discord | `bots` profile dry run, Compose `bots` profile build |
| 5 | Automation and Studio | `studio` profile resolution and dry run, Compose `full` config, Studio PostgreSQL tests in `telegram/tests` |
| 6 | Home server | `test_config_round_trip_and_validation` (home-server config), dry run; **not run on the target MacBook yet** |
| 7 | Full install | `full` profile dry run, Compose `full` config |
| 8 | Distributed | role resolution (`test_every_profile_resolves_without_cycles`), `--role private` dry run, `test_public_bot_user_gets_only_own_scope` (public node ↔ private node over HTTP) |
| 9 | Updating an existing install | `test_update_rollback_and_safety` (update, backup before update, failed install → code rollback, `--rollback`, refuses local changes) |
| 10 | Restore from backup | `test_backup_restore_and_integrity`, `test_encrypted_backup_includes_secrets`, `test_backup_workflow_creates_verifiable_archive`, CI `restore --verify-only` |
| 11 | AI provider outage | `test_provider_outage_defers_then_backup_model_answers` (task deferred, not failed), gateway tests for 429/5xx cooldown |
| 12 | Switch to a backup model | same test, second half; `modules/tests/test_gateway.py` fallback and local-only routing |
| 13 | User rejects a dangerous action | `test_user_rejects_dangerous_action`, `test_changed_arguments_need_new_approval_and_expiry`, `test_dangerous_action_waits_for_exact_approval` |
| 14 | Restart during a background task | `test_restart_during_background_task_resumes`, `test_assistant_job_creates_task_and_crash_marks_run_interrupted`, scheduler lease test, Docker restart check |
| 15 | Private data isolated from the public bot | `test_public_bot_user_is_isolated_from_owner_data`, `test_api_bot_delegation_and_isolation`, `test_public_bot_user_gets_only_own_scope`, `test_non_owner_cannot_schedule_tool_or_workflow`, notifier relay test |

Security-specific tests: prompt-injection taint (`test_untrusted_content_taints_followup_actions`), path escape (`test_files_tool_cannot_escape_allowlist`), secrets refused by memory, XML entity attacks in Office files, audit chain verification, token/scope checks, approval digest mismatch, single use and expiry.
