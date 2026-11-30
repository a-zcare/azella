# Azella Core

The shared package contains AI providers, catalog normalization and search, and the Telegram command catalog. Telegram and Discord install this package independently. Standalone Discord uses its bounded Ollama and OpenAI transport.

The optional Core API is installed by Telegram Studio. It reuses Studio's PostgreSQL repository, account and publication policies. Its Discord client uses scoped credentials and a versioned HMAC protocol. Install the Telegram Studio extra when serving that API. Standalone Discord needs neither PostgreSQL nor a running Studio instance.

Use the [contribution guide](../CONTRIBUTING.md) to run the existing catalog, API and Discord contract tests against a disposable database.
