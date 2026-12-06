# Roadmap

Versions follow SemVer with pre-release tags. 2.0.0 stable requires every item under "Before 2.0.0".

## Before 2.0.0 (stable)

- [ ] Connect each mail/calendar connector to a real test account and record the result (Gmail, Google Calendar, Outlook, IMAP/SMTP, CalDAV).
- [ ] Run the `home-server` profile for two weeks on the 2012–2013 MacBook; publish measured RAM/CPU per service and recovery after a power cut.
- [ ] Owner-approved migration of the production Telegram bot from Tg-Azella (separate checklist in MIGRATION-SERVER.md).
- [ ] Console end-to-end browser tests.
- [ ] Strict type checking: resolve the ~76 findings currently disabled in `mypy.ini`.
- [ ] Publish versioned images to GHCR from a release tag.

## Planned

- Direct AZ Platform Document AI adapter (needs a stateless extraction endpoint or a service account flow there).
- Personal-Hub interoperability (shared calendar/tasks through its API) — no code coupling.
- Encrypted SQLite (SQLCipher) as an option.
- Streaming answers in the console and bots.
- Telegram inline approval buttons (currently `/approve <id>`).
- Voice replies in Telegram (TTS is available in the API).
- Per-user memory sharing between Telegram and Discord identities after account linking.
- Windows service registration for native Windows installs.

## Not planned

- Automating web chat interfaces of AI services or bypassing provider rate limits, CAPTCHAs or logins.
- Multi-tenant hosting for unrelated users on one instance.
