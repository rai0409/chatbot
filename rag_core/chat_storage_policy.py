"""Process-wide storage ceiling. Never consult request or tenant overrides."""
import os

# Match runtime_settings.TENANT_RE without importing its audit dependency.
TENANT_PATTERN = r"[A-Za-z0-9_.-]{1,64}"


def minimal_storage() -> bool:
    """Only an omitted setting or explicit compat permits compatibility storage."""
    return os.environ.get("CHAT_STORAGE_MODE", "compat").strip().casefold() != "compat"
