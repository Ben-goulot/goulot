"""Anthropic SDK client on the allowlist transport (CLAUDE.md, rule 6).

Budget, Batch, prompt construction and output validation arrive with the first AI calls (phase 2).
Every AI call goes through goulot/llm/ (CLAUDE.md, rule 8).
"""

from __future__ import annotations

import anthropic
import httpx2

from goulot.net.allowlist import Allowlist
from goulot.net.client import build_client
from goulot.security.secrets import MAP_KEY_NAME, get_secret

MAX_RETRIES = 2
# The SDK would otherwise inherit the sources' 30 s read timeout: a structured-output call can stay silent longer
# than that while its schema compiles and the model thinks. Between two streamed chunks, 5 minutes at most.
TIMEOUT = httpx2.Timeout(connect=10.0, read=300.0, write=60.0, pool=10.0)


class AtlasKeyMissing(RuntimeError):
    """No key for the world map in the keychain: nothing is sent."""

    def __init__(self, message: str = "Clé de la carte absente : lancez « ./bin/goulot atlas set-key »") -> None:
        super().__init__(message)


def secret_for_budget(budget: str) -> str:
    """The keychain name of the key that pays for this budget's calls."""
    return MAP_KEY_NAME if budget == "atlas" else "anthropic"


def make_anthropic_client(api_key: str, http_client: httpx2.Client) -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=api_key, http_client=http_client, max_retries=MAX_RETRIES, timeout=TIMEOUT)


def build_anthropic_client(api_key: str, allowlist: Allowlist) -> anthropic.Anthropic:
    return make_anthropic_client(api_key, build_client(allowlist))


def build_atlas_client(allowlist: Allowlist) -> anthropic.Anthropic:
    """The map's client, on its own key: never the app's, so that the map cannot spend the watch's limit."""
    key = get_secret(secret_for_budget("atlas"))
    if not key:
        raise AtlasKeyMissing
    return build_anthropic_client(key, allowlist)
