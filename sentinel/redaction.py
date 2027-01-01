"""Secret redaction for log messages."""

import re

from sentinel.config import Settings


def redact_secrets(message: str, settings: Settings) -> str:
    """Remove configured credentials and common token formats before logging."""
    for secret in (
        settings.github_token,
        settings.github_webhook_secret,
        settings.openai_api_key,
        settings.github_app_private_key,
    ):
        if secret:
            message = message.replace(secret, "[REDACTED]")
    message = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]+", r"\1[REDACTED]", message)
    return re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b", "[REDACTED]", message)
