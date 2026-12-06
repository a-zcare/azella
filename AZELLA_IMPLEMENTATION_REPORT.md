# Azella 2.0.0a1 — implementation report

Date: 2026-12-06 · Branch: `az/modular-platform` · PR: [a-zcare/azella#12](https://github.com/a-zcare/azella/pull/12) · Base: `main` @ `acb0dce`

This report separates **verified** results (commands run, output seen) from **not verified** items. Mocked tests are not counted as proof of real external integrations.

## 1. What was built

| Area | Package / file | Contents |
| --- | --- | --- |
| Core | `core/` (unchanged API, 2.0.0a1) | existing Core plus `automation_client.py` (HTTP client used by both bots) |
| Telegram | `telegram/` | all existing features kept; new `automation_bridge.py`: `/assistant` (text or voice reply), `/tasks`, `/approve`, `/reject`, `/memory`, `/kb`, `/jobs`, `/mail`, `/calendar`, `/models`, `/status`, private chats only, relay of notifications |
| Discord | `discord/` | existing commands kept; `automation.py` adds slash commands (assistant, tasks, approve, reject, memories, documents, reminders, mail, calendar, models, status), DMs only, never overrides existing names |
| AI Gateway | `modules/azella_modules/ai_gateway` | OpenAI-compatible / Ollama / Gemini / Anthropic providers, fallback chain, 429/5xx cooldown, budgets, local-only routing for sensitive workspaces |
| Memory | `modules/.../memory` | per-user memory, secret detection refuses passwords/keys/cards, forget/export |
| Knowledge | `modules/.../knowledge`, `documents` | ingestion (PDF, DOCX, XLSX, text, optional OCR), SQLite FTS5 search, cited answers; Office XML parsed with defusedxml |
| Voice | `modules/.../voice` | whisper.cpp / OpenAI-compatible STT, Piper/espeak TTS (optional binaries) |
| Security | `modules/.../security` | tokens with scopes, hash-chained audit log, redaction, AES-GCM secret box |
| Notifications | `modules/.../notifications` | owner channels; non-owner notifications never delivered to owner channels |
| Connectors | `integrations/` | Gmail, Outlook (Graph), IMAP/SMTP, Google Calendar, CalDAV, GitHub, web pages, filesystem allowlist; OAuth with PKCE, encrypted token storage |
| Automation | `automation/` | assistant tasks with tool calls, policy engine, digest-bound single-use expiring approvals, taint tracking for untrusted content, scheduler (cron/interval/one-shot, leases, retry, DST-safe), workflows (briefing, report, backup, web change), HTTP API + web console, MCP stdio server |
| Installer | `installer/`, `install.sh`, `install.ps1` | `azella setup/start/stop/restart/status/logs/doctor/update/backup/restore/modules/config`; profiles minimal, telegram, discord, bots, automation, studio, home-server, full, distributed roles; native (venv + systemd user units / process mode) or Docker |
| Docker | `docker-compose.yml`, `automation/Dockerfile` | profiles `telegram`, `discord`, `bots`, `automation`, `studio`, `postgres`, `home-server`, `full`, `ollama`, `n8n`; loopback-only ports, non-root, healthchecks, log rotation, memory limits |
| Ops | `deployments/` | systemd units, backup timer, logrotate |
| CI | `.github/workflows/ci.yml`, `release-images.yml` | 7-component test matrix, quality job (hygiene/secret scan, ruff, mypy, pip-audit, licenses), installer on ubuntu/macos/windows, Docker job; GHCR images only from tags |
| Docs | README, CHANGELOG, SECURITY, CONTRIBUTING, SUPPORT, CODEOWNERS, issue/PR templates, `docs/*` (16 guides) | installation, configuration, API, architecture, security model, backup, migration, troubleshooting, roadmap, testing with scenario matrix |

Size of the change: 147 files, ~13.9k lines added, 73 removed (before CI fixes).

Database compatibility: the Telegram/Studio schema and existing data files are untouched; new services use their own SQLite files (or PostgreSQL).

## 2. Bugs found and fixed while testing

| Bug | Severity | Fix |
| --- | --- | --- |
| Notifier could deliver another user's notification to the owner's channels | high (privacy) | only owner notifications are delivered to owner channels; test added |
| Office files parsed with stdlib XML (entity expansion) | high | `defusedxml`; test with an entity attack |
| Automation data files world-readable | medium | `umask 077` at service start |
| `.env` port ignored (argparse defaults read before `.env` load) | medium | load `.env` first |
| `setup --dry-run` wrote config; preflight created home dir | medium | dry run writes nothing |
| Process-mode `stop` waited 30 s on a zombie process | low | zombies reaped |
| Damaged backup raised a raw exception; two backups in one second collided | low | `BackupError`; millisecond names |
| Windows console encoding could crash the CLI | low | `errors='replace'` |
| Telegram `/profile` NameError (pre-existing on main) | medium | fixed |
| `.gitignore` entry `documents/` silently excluded `modules/azella_modules/documents` from Git (found by CI) | blocker | anchored to `/documents/` |

## 3. Verification (local, WSL2 Ubuntu, Python 3.12)

| Check | Result |
| --- | --- |
| core | 27 passed (needs `AZELLA_CATALOG_CHAT_ID`, as in CI) |
| telegram | 91 passed |
| discord | 51 passed |
| modules | 40 passed, 1 skipped (PostgreSQL URL not set) |
| integrations | 12 passed |
| automation | 31 passed |
| installer | 11 passed, 3 skipped (slow real installs) |
| real installs `AZELLA_TEST_REAL_INSTALL=1` (minimal, discord, automation) | 3 passed, also from a fresh clone with non-editable installs |
| `install.sh` smoke (automation profile, process mode) | setup → start → health → config validate → doctor → backup → stop OK |
| Docker | images build; Automation healthy, anonymous request → 401, token kept across restart; idle ~36 MiB on the dev machine |
| ruff | clean |
| mypy | clean in lenient profile (`mypy.ini` documents ~76 strict findings left) |
| gitleaks (branch history + tree), trufflehog `--only-verified` | 0 findings (3 synthetic test fixtures marked `gitleaks:allow` / `.gitleaksignore`) |
| repository hygiene scan | 0 problems |
| pip-audit | no known vulnerabilities |
| licenses | permissive except psycopg (LGPL-3.0, used as a library, unmodified) |

Image sizes (local build): telegram 473 MB, automation 259 MB, discord 235 MB.

### GitHub Actions

Run on `69d01b9` (PR #12): **13 of 13 checks passed**: tests (core, telegram, discord, modules, integrations, automation, installer), lint/types/supply chain, installer (ubuntu, macos, windows), docker compose, Optional Mute Sync. The three required checks (`tests (core)`, `tests (telegram)`, `tests (discord)`) are green; the PR is mergeable.

Failures found by CI and fixed on the branch:

1. First run: `modules`, `integrations`, `automation`, `installer (ubuntu)`, `docker compose` failed with `No module named 'azella_modules.documents'`. The `.gitignore` entry `documents/` had excluded the package from Git; local editable installs hid it. Fixed in `3687578`; re-verified from a fresh clone with non-editable installs and real installs.
2. Second run: `lint` failed on one ruff finding in the same previously ignored file (ruff skips ignored files locally). Fixed in `69d01b9`.

## 4. The 15 scenarios

Full mapping to tests: [docs/TESTING.md](docs/TESTING.md#scenario-coverage).

| # | Scenario | Status |
| --- | --- | --- |
| 1 | Telegram only | verified: profile dry run, Compose profile, bot tests |
| 2 | Discord only | verified: real install, start/stop |
| 3 | Automation only | verified: real install, smoke test, Docker |
| 4 | Telegram + Discord | verified: `bots` profile dry run and Compose build |
| 5 | Automation + Studio | verified: profile resolution, Compose config, Studio PostgreSQL tests in CI |
| 6 | Home server | config and dry run verified; **not run on the target MacBook** |
| 7 | Full | verified: dry run and Compose config |
| 8 | Distributed | verified: role resolution, public ↔ private node over HTTP in tests; not run across two physical machines |
| 9 | Update existing install | verified: update, pre-update backup, rollback on failure, refuses local changes (temporary Git repo) |
| 10 | Restore from backup | verified: checksums, encrypted backups, safety backup, corruption rejected |
| 11 | AI provider outage | verified with scripted providers: task deferred, not failed |
| 12 | Switch to backup model | verified with scripted providers and gateway tests |
| 13 | User rejects dangerous action | verified: rejection, changed arguments need new approval, expiry, digest mismatch → 403 |
| 14 | Restart during background task | verified: task resumes, interrupted runs marked, scheduler leases, container restart |
| 15 | Private data isolation from public bot | verified: delegated scopes, public workspace never owner, not-allowlisted → 401, notifier fix |

## 5. Not verified / limitations

- Mail, calendar, GitHub and AI provider connectors are tested only against mocked HTTP; no real accounts were connected.
- No measurements on the 2012–2013 MacBook; no performance claims are made for it.
- Production Telegram bot still runs from Tg-Azella on the Google Cloud VM; nothing there was changed. Migration stays an owner task (OPS-001).
- GHCR images are not published (only on a release tag).
- Strict mypy findings remain (documented).

## 6. GitHub repository settings

- Description set to: "Modular, self-hosted AI assistant and automation platform with Telegram, Discord, multi-provider AI, personal memory, knowledge management, integrations and scheduled workflows."
- 18 topics added as specified.
- Homepage left empty: there is no dedicated Azella website.
- Note: the new description describes 2.0, which reaches `main` only when PR #12 is merged.

## 7. Not done (by the constraints)

- No force push, no branch deletion, branch protection not bypassed.
- Tg-Azella, its data and the Google Cloud VM/IAM/SSH/billing untouched.
- No real secrets, personal documents or databases committed.

## 8. Next steps for the owner

1. Review and merge PR #12 once the required checks pass.
2. Connect real test accounts for each connector (roadmap gate for 2.0.0).
3. Run the `home-server` profile on the MacBook and record measurements.
4. Plan the production bot migration from Tg-Azella (OPS-001) separately.
