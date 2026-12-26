"""Keep one provider cache bucket for each conversation while the app runs."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from secrets import token_bytes

# Never stored. A restart unlinks later requests from earlier ones, and the
# provider cannot recover a conversation ID from the key it receives.
_SECRET = token_bytes(32)
_SCOPE = ContextVar("orsi_prompt_cache_scope", default=None)


@contextmanager
def conversation_cache(session_id):
    """Turns in one conversation resend its prefix, so they share a bucket."""
    token = _SCOPE.set(sha256(_SECRET + session_id.encode("utf-8")).hexdigest())
    try:
        yield
    finally:
        _SCOPE.reset(token)


def conversation_cache_scope():
    return _SCOPE.get()
