"""Simkl AUTH V2 (OAuth 2.0 with PKCE) helpers.

Docs: https://api.simkl.org/api-reference/auth-v2
These helpers do no storage and never log request bodies or tokens.
"""

import base64
import hashlib
import os
import secrets
from typing import Tuple
from urllib.parse import quote, urlencode

import requests

AUTHORIZE_URL = "https://simkl.com/oauth2/authorize"
TOKEN_URL = "https://api.simkl.com/oauth2/token"
# Sync writes to the user's lists, so it needs write access. Omitting the scope
# would give a read-only token.
SCOPE = "media:read media:write"
# Access tokens last 7 days. Refresh when less than a day is left.
REFRESH_MARGIN_SECONDS = 24 * 60 * 60


class SimklAuthError(Exception):
    """A failure that is safe to show to the user (never contains secrets)."""


def v2_client_id() -> str:
    return os.environ.get("SIMKL_V2_CLIENT_ID", "").strip()


def v2_client_secret() -> str:
    return os.environ.get("SIMKL_V2_CLIENT_SECRET", "").strip()


def v2_enabled() -> bool:
    """True when a Simkl V2 app is configured, which makes V2 the default."""
    return bool(v2_client_id())


def require_v2_credentials() -> Tuple[str, str]:
    client_id, secret = v2_client_id(), v2_client_secret()
    if not client_id:
        raise SimklAuthError("SIMKL_V2_CLIENT_ID is not set.")
    if not secret:
        raise SimklAuthError(
            "SIMKL_V2_CLIENT_SECRET is not set. Register the Simkl app as a "
            "Server app and set its client secret."
        )
    return client_id, secret


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def new_pkce_pair() -> Tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    return verifier, pkce_challenge(verifier)


def build_authorize_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        },
        quote_via=quote,
    )
    return f"{AUTHORIZE_URL}?{query}"


def _post_token(form: dict, user_agent: str) -> dict:
    try:
        resp = requests.post(
            TOKEN_URL,
            data=form,
            headers={"User-Agent": user_agent},
            timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.HTTPError as exc:
        detail = ""
        try:
            body = exc.response.json()
            detail = ": ".join(
                str(body[k]) for k in ("error", "error_description") if body.get(k)
            )
        except Exception:  # noqa: BLE001
            pass
        status = getattr(exc.response, "status_code", "error")
        raise SimklAuthError(f"Simkl rejected the request ({status}) {detail}".strip()) from None
    except Exception as exc:  # noqa: BLE001
        raise SimklAuthError(f"Could not reach Simkl: {type(exc).__name__}") from None
    if not isinstance(data, dict) or not data.get("access_token"):
        raise SimklAuthError("Simkl returned no access token.")
    return data


def exchange_code(code: str, redirect_uri: str, verifier: str, user_agent: str) -> dict:
    client_id, secret = require_v2_credentials()
    return _post_token(
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client_id,
            "client_secret": secret,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        },
        user_agent,
    )


def refresh_tokens(refresh_token: str, client_id: str, user_agent: str) -> dict:
    """Refresh a grant. The token must be refreshed by the app that issued it."""
    own_id, secret = require_v2_credentials()
    if client_id != own_id:
        raise SimklAuthError(
            "The stored Simkl token belongs to a different V2 app than SIMKL_V2_CLIENT_ID. "
            "Reconnect Simkl."
        )
    return _post_token(
        {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": own_id,
            "client_secret": secret,
        },
        user_agent,
    )
