"""Identity and ownership for the workflow API."""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest
from urllib.parse import urlsplit

from fastapi import HTTPException

from app.config import settings

RUN_ID_PATTERN = r"^[A-Za-z0-9_-]{8,80}$"
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9._~-]{32,256}")
_ACTOR_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


@dataclass(frozen=True)
class Principal:
    actor: str
    owner: str


_LOCAL = Principal(actor="user", owner="local")
principal_var: ContextVar[Principal] = ContextVar("request_principal", default=_LOCAL)


def current_actor() -> str:
    return principal_var.get().actor


def current_run_owner() -> str:
    return principal_var.get().owner


def requires_authentication() -> bool:
    return settings.app_access_mode == "bearer"


@lru_cache(maxsize=1)
def _token_hashes(raw: str) -> dict[str, bytes]:
    if not raw.strip():
        return {}
    try:
        tokens = json.loads(raw, object_pairs_hook=_unique_token_map)
        if not isinstance(tokens, dict):
            raise TypeError("Expected a token mapping")
    except (TypeError, ValueError):
        raise RuntimeError("APP_ACCESS_TOKENS must be a JSON object of named tokens.") from None
    hashed = {}
    for actor, token in tokens.items():
        if not _ACTOR_PATTERN.fullmatch(actor) or not isinstance(token, str) or not _TOKEN_PATTERN.fullmatch(token):
            raise RuntimeError("APP_ACCESS_TOKENS requires valid names and 32–256 character URL-safe tokens.")
        hashed[actor] = sha256(token.encode()).digest()
    if len(set(hashed.values())) != len(hashed):
        raise RuntimeError("Each APP_ACCESS_TOKENS principal needs a distinct token.")
    return hashed


def _unique_token_map(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate principal names")
    return result


def validate_access_configuration() -> None:
    if settings.app_env.strip().casefold() in {"production", "prod"} and not requires_authentication():
        raise RuntimeError("Production requires APP_ACCESS_MODE=bearer.")
    if not requires_authentication():
        if settings.app_access_tokens.get_secret_value().strip():
            raise RuntimeError("Set APP_ACCESS_MODE=bearer to use APP_ACCESS_TOKENS.")
        return
    if not _token_hashes(settings.app_access_tokens.get_secret_value()):
        raise RuntimeError("Bearer access requires at least one named principal in APP_ACCESS_TOKENS.")
    origin = urlsplit(settings.web_origin)
    if origin.scheme != "https" and origin.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise RuntimeError("Bearer access requires an HTTPS WEB_ORIGIN outside loopback.")


def authenticate(authorization: str | None) -> Principal:
    if not requires_authentication():
        return _LOCAL
    scheme, _, token = (authorization or "").partition(" ")
    actor = None
    if scheme.casefold() == "bearer" and _TOKEN_PATTERN.fullmatch(token):
        supplied = sha256(token.encode()).digest()
        for name, configured in _token_hashes(settings.app_access_tokens.get_secret_value()).items():
            if compare_digest(supplied, configured):
                actor = name
    if actor is None:
        raise HTTPException(401, "A valid access token is required.", headers={"WWW-Authenticate": "Bearer"})
    return Principal(actor=actor, owner=f"bearer:{actor}")
