# Security policy

The latest stable release receives security fixes. Report a suspected vulnerability privately through the repository's Security tab using **Report a vulnerability**. Include the release, affected component and expected behavior. Redact bot tokens, IDs, database URLs and user data before sharing any logs or configuration.

Keep credentials in a restricted local `.env` or service environment. Use a test Telegram bot, Discord application and database for development. Review group bindings and scope Core credentials to the operations each bot needs. Keep optional write workers disabled until the destinations and permissions are verified.
