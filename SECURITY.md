# Security

If you discover a vulnerability, do not post credentials, cookie jars,
Telegram tokens, proxy URLs containing passwords, or user data in a public
issue. Use GitHub's private vulnerability reporting for this repository if
it is enabled, or contact the repository owner privately through their
GitHub profile. Rotate any credential you think was exposed.

The bot has access to Telegram tokens and, optionally, YouTube account
cookies. Keep `.env` and cookie files outside Git, readable only by the bot's
Unix user. Bind the optional PO-token and local Bot API services to loopback;
do not expose their ports on a public VPS interface. Bot API credentials
passed into Docker are visible to Docker administrators.

Age-verification rules are enforced by YouTube. This project does not bypass
account-level verification. Only test with accounts and videos you are
authorized to access.
