"""Single source of runtime model, date, and retrieval settings."""

from datetime import date
import os

# Exercise date: Monday, February 15, 2027. Keep the date in this one place.
FIXED_TODAY = date(2027, 2, 15)

# Keep the chat model configured in one place for the entire application.
CHAT_MODEL = "gpt-4o-mini"
EMBEDDING_MODEL = "text-embedding-3-small"
EMBEDDING_DIMENSIONS = 1536

CHUNK_SIZE_CHARS = 1000
CHUNK_OVERLAP_CHARS = 150
TOP_K_CHUNKS = 5
POLICY_SOURCE_NAME = "Ferncastle_Home_Policy.pdf"
LANGSMITH_PROJECT = "ferncastle-support-bot"


def get_secret(name: str, required: bool = True) -> str | None:
    """Read Colab Secrets first, then a process environment fallback.

    Secret values are never printed or included in raised error text.
    """
    value = None
    try:
        from google.colab import userdata  # type: ignore[import-not-found]

        value = userdata.get(name)
    except Exception:
        # Outside Colab, or when a secret has not been added, use the fallback.
        value = None

    if not value:
        value = os.environ.get(name)

    if value:
        return value.strip()
    if required:
        raise RuntimeError(
            f"Missing {name}. Add it to Colab Secrets or the process environment."
        )
    return None


def configure_langsmith() -> bool:
    """Enable optional in-memory LangSmith tracing using the Colab secret."""
    key = get_secret("LANGSMITH_API_KEY", required=False)
    if not key:
        os.environ["LANGSMITH_TRACING"] = "false"
        return False
    # In-memory process configuration only. Never persist or print the key.
    os.environ["LANGSMITH_API_KEY"] = key
    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGSMITH_PROJECT"] = LANGSMITH_PROJECT
    return True


def langsmith_key_present() -> bool:
    """Compatibility helper; configures tracing without revealing the key."""
    return configure_langsmith()
