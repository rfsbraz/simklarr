"""Simkl AUTH V2: authorize URL, code exchange, refresh, V1 compatibility."""

import base64
import hashlib
import html
import json
import logging
import os
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlparse

import pytest

_TMP = tempfile.mkdtemp(prefix="simklarr_test_")
os.environ.setdefault("SIMKLARR_CONFIG_DIR", os.path.join(_TMP, "config"))
os.environ.setdefault("SIMKLARR_STATE_DIR", os.path.join(_TMP, "state"))
os.makedirs(os.environ["SIMKLARR_CONFIG_DIR"], exist_ok=True)
os.makedirs(os.environ["SIMKLARR_STATE_DIR"], exist_ok=True)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app  # noqa: E402
import simkl_auth  # noqa: E402

REDIRECT = "https://simklarr.example/oauth/simkl"
V2_ID = "v2-client-id"
V2_SECRET = "v2-secret-value"
V1_ID = "v1-client-id"
V1_SECRET = "v1-secret-value"
ACCESS = "simkl_at_access-token-value"
REFRESH = "simkl_rt_refresh-token-value"


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise app.requests.HTTPError(f"{self.status_code} error", response=self)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(app, "AUTH_FILE", str(tmp_path / "auth.json"))
    monkeypatch.setattr(app, "REDIRECT_URIS", {})
    monkeypatch.setattr(app, "SYNC_PROVIDER", "none")
    monkeypatch.setattr(app, "save_provider", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_simkl_refresh_state", {"last_attempt": 0.0}, raising=False)
    for name in ("SIMKL_CLIENT_ID", "SIMKL_CLIENT_SECRET", "SIMKL_V2_CLIENT_ID",
                 "SIMKL_V2_CLIENT_SECRET", "SIMKL_ACCESS_TOKEN", "SIMKL_EXPIRES_AT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SIMKL_REDIRECT_URI", REDIRECT)
    return tmp_path


@pytest.fixture
def v2(env, monkeypatch):
    monkeypatch.setenv("SIMKL_V2_CLIENT_ID", V2_ID)
    monkeypatch.setenv("SIMKL_V2_CLIENT_SECRET", V2_SECRET)
    return env


@pytest.fixture
def client():
    c = app.app.test_client()
    with c.session_transaction() as sess:
        sess["authenticated"] = True
        sess["_csrf_token"] = "csrf"
    return c


def _stored():
    with open(app.AUTH_FILE, encoding="utf-8") as f:
        return json.load(f)


def _write_auth(simkl):
    with open(app.AUTH_FILE, "w", encoding="utf-8") as f:
        json.dump({"simkl": simkl}, f)


def _v1_authorize_url(client):
    resp = client.get("/authorize/simkl")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    start = text.index("https://simkl.com/oauth/authorize?")
    end = text.index('"', start)
    return html.unescape(text[start:end])


def _authorize_url(client):
    resp = client.get("/authorize/simkl")
    assert resp.status_code == 200
    text = resp.get_data(as_text=True)
    start = text.index("https://simkl.com/oauth2/authorize")
    end = text.index('"', start)
    return html.unescape(text[start:end])


def _capture_post(monkeypatch, response):
    calls = []

    def fake_post(url, data=None, json=None, headers=None, timeout=None, **kw):
        calls.append({"url": url, "data": data, "json": json, "headers": headers})
        return response

    monkeypatch.setattr(app.requests, "post", fake_post)
    return calls


def _token_response(**over):
    payload = {
        "access_token": ACCESS,
        "token_type": "Bearer",
        "expires_in": 604800,
        "refresh_token": REFRESH,
        "scope": "media:read media:write",
    }
    payload.update(over)
    return FakeResponse(200, payload)


# --- PKCE -----------------------------------------------------------------


def test_pkce_challenge_matches_rfc7636_vector():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert simkl_auth.pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


def test_new_pkce_pair_is_valid_s256():
    verifier, challenge = simkl_auth.new_pkce_pair()
    assert 43 <= len(verifier) <= 128
    digest = hashlib.sha256(verifier.encode()).digest()
    assert challenge == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


# --- authorize URL --------------------------------------------------------


def test_v2_authorize_url_has_pkce_state_and_scope(v2, client):
    url = _authorize_url(client)
    parsed = urlparse(url)
    q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert (parsed.scheme, parsed.netloc, parsed.path) == ("https", "simkl.com", "/oauth2/authorize")
    assert q["client_id"] == V2_ID
    assert q["redirect_uri"] == REDIRECT
    assert q["response_type"] == "code"
    assert q["scope"] == "media:read media:write"
    assert q["code_challenge_method"] == "S256"
    with client.session_transaction() as sess:
        saved = sess["simkl_oauth"]
        saved_state = sess["oauth_states"]["simkl"]["state"]
    assert q["state"] == saved_state and len(q["state"]) >= 16
    assert q["code_challenge"] == simkl_auth.pkce_challenge(saved["verifier"])
    assert V2_SECRET not in url


def test_without_v2_app_the_authorize_url_stays_v1(env, monkeypatch, client):
    monkeypatch.setenv("SIMKL_CLIENT_ID", V1_ID)
    resp = client.get("/authorize/simkl")
    text = resp.get_data(as_text=True)
    assert "https://simkl.com/oauth/authorize?response_type=code&amp;client_id=" + V1_ID in text
    assert "oauth2" not in text.split("auth-steps")[1]


# --- callback / code exchange --------------------------------------------


def test_callback_exchanges_code_at_v2_endpoint_with_secret_and_verifier(v2, client, monkeypatch):
    calls = _capture_post(monkeypatch, _token_response())
    q = parse_qs(urlparse(_authorize_url(client)).query)
    with client.session_transaction() as sess:
        verifier = sess["simkl_oauth"]["verifier"]

    resp = client.get(f"/oauth/simkl?code=abc123&state={q['state'][0]}")

    assert resp.status_code == 302 and resp.headers["Location"].endswith("/config")
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == "https://api.simkl.com/oauth2/token"
    assert call["data"] == {
        "grant_type": "authorization_code",
        "code": "abc123",
        "client_id": V2_ID,
        "client_secret": V2_SECRET,
        "redirect_uri": REDIRECT,
        "code_verifier": verifier,
    }
    assert call["headers"]["User-Agent"]
    stored = _stored()["simkl"]
    assert stored["access_token"] == ACCESS and stored["refresh_token"] == REFRESH
    assert stored["auth_version"] == 2 and stored["client_id"] == V2_ID
    assert abs(stored["expires_at"] - (time.time() + 604800)) < 60
    assert os.environ["SIMKL_ACCESS_TOKEN"] == ACCESS
    with client.session_transaction() as sess:
        assert "simkl_oauth" not in sess


def test_callback_rejects_wrong_state_without_calling_simkl(v2, client, monkeypatch):
    calls = _capture_post(monkeypatch, _token_response())
    _authorize_url(client)
    resp = client.get("/oauth/simkl?code=abc123&state=not-the-state")
    assert calls == []
    assert not os.path.exists(app.AUTH_FILE)
    assert "state" in resp.get_data(as_text=True).lower()


def test_callback_rejects_missing_state(v2, client, monkeypatch):
    calls = _capture_post(monkeypatch, _token_response())
    _authorize_url(client)
    client.get("/oauth/simkl?code=abc123")
    assert calls == []


def test_callback_without_started_flow_does_not_exchange(v2, client, monkeypatch):
    calls = _capture_post(monkeypatch, _token_response())
    client.get("/oauth/simkl?code=abc123&state=whatever")
    assert calls == []


def test_missing_secret_gives_clear_error(env, monkeypatch, client):
    monkeypatch.setenv("SIMKL_V2_CLIENT_ID", V2_ID)
    calls = _capture_post(monkeypatch, _token_response())
    page = client.get("/authorize/simkl").get_data(as_text=True)
    assert "SIMKL_V2_CLIENT_SECRET" in page
    assert "https://simkl.com/oauth2/authorize" not in page
    # No authorize URL was issued, so no state exists and the callback is rejected.
    resp = client.get("/oauth/simkl?code=abc123&state=x")
    assert resp.status_code == 400
    assert "state" in resp.get_data(as_text=True).lower()
    assert calls == []


def test_token_endpoint_error_is_reported_without_secrets(v2, client, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    calls = _capture_post(
        monkeypatch,
        FakeResponse(400, {"error": "invalid_grant", "error_description": "PKCE verification failed"}),
    )
    q = parse_qs(urlparse(_authorize_url(client)).query)
    resp = client.get(f"/oauth/simkl?code=abc123&state={q['state'][0]}")
    page = resp.get_data(as_text=True)
    assert len(calls) == 1
    assert "invalid_grant" in page
    assert not os.path.exists(app.AUTH_FILE)
    with client.session_transaction() as sess:
        assert "simkl_oauth" not in sess


# --- refresh --------------------------------------------------------------


def _v2_token(expires_in):
    return {
        "access_token": "old-access",
        "refresh_token": REFRESH,
        "expires_at": int(time.time()) + expires_in,
        "auth_version": 2,
        "client_id": V2_ID,
    }


def test_expiring_v2_token_is_refreshed_on_load(v2, monkeypatch):
    _write_auth(_v2_token(3600))
    calls = _capture_post(monkeypatch, _token_response(access_token="new-access"))

    assert app.load_simkl_tokens() is True

    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.simkl.com/oauth2/token"
    assert calls[0]["data"] == {
        "grant_type": "refresh_token",
        "refresh_token": REFRESH,
        "client_id": V2_ID,
        "client_secret": V2_SECRET,
    }
    assert os.environ["SIMKL_ACCESS_TOKEN"] == "new-access"
    stored = _stored()["simkl"]
    assert stored["access_token"] == "new-access"
    assert stored["refresh_token"] == REFRESH
    assert stored["auth_version"] == 2 and stored["client_id"] == V2_ID
    assert stored["expires_at"] > time.time() + 600000


def test_fresh_v2_token_is_not_refreshed(v2, monkeypatch):
    _write_auth(_v2_token(5 * 86400))
    calls = _capture_post(monkeypatch, _token_response())
    assert app.load_simkl_tokens() is True
    assert calls == []
    assert os.environ["SIMKL_ACCESS_TOKEN"] == "old-access"


def test_failed_refresh_keeps_token_and_backs_off(v2, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _write_auth(_v2_token(3600))
    calls = _capture_post(
        monkeypatch, FakeResponse(401, {"error": "invalid_client", "error_description": "bad secret"})
    )
    assert app.load_simkl_tokens() is True
    assert app.load_simkl_tokens() is True
    assert len(calls) == 1
    assert os.environ["SIMKL_ACCESS_TOKEN"] == "old-access"
    assert _stored()["simkl"]["access_token"] == "old-access"
    assert V2_SECRET not in caplog.text and REFRESH not in caplog.text


def test_refresh_without_secret_logs_clear_error(env, monkeypatch, caplog):
    monkeypatch.setenv("SIMKL_V2_CLIENT_ID", V2_ID)
    _write_auth(_v2_token(3600))
    calls = _capture_post(monkeypatch, _token_response())
    app.load_simkl_tokens()
    assert calls == []
    assert "SIMKL_V2_CLIENT_SECRET" in caplog.text


# --- V1 keeps working -----------------------------------------------------


V1_TOKEN = {"access_token": "v1-access", "refresh_token": None, "expires_at": None}


def test_existing_v1_token_loads_and_is_never_refreshed(env, monkeypatch):
    monkeypatch.setenv("SIMKL_CLIENT_ID", V1_ID)
    monkeypatch.setenv("SIMKL_V2_CLIENT_ID", V2_ID)
    monkeypatch.setenv("SIMKL_V2_CLIENT_SECRET", V2_SECRET)
    _write_auth(V1_TOKEN)
    calls = _capture_post(monkeypatch, _token_response())

    assert app.load_simkl_tokens() is True

    assert calls == []
    assert os.environ["SIMKL_ACCESS_TOKEN"] == "v1-access"
    assert app.get_simkl_client_id() == V1_ID


def test_v2_token_uses_the_v2_client_id_for_api_calls(env, monkeypatch):
    monkeypatch.setenv("SIMKL_CLIENT_ID", V1_ID)
    monkeypatch.setenv("SIMKL_V2_CLIENT_ID", V2_ID)
    monkeypatch.setenv("SIMKL_V2_CLIENT_SECRET", V2_SECRET)
    _write_auth(_v2_token(5 * 86400))
    app.load_simkl_tokens()
    assert app.get_simkl_client_id() == V2_ID


def test_v1_setup_still_exchanges_codes_at_v1_endpoint(env, monkeypatch, client):
    monkeypatch.setenv("SIMKL_CLIENT_ID", V1_ID)
    monkeypatch.setenv("SIMKL_CLIENT_SECRET", V1_SECRET)
    calls = _capture_post(monkeypatch, _token_response(access_token="v1-new", expires_in=None))
    q = parse_qs(urlparse(_v1_authorize_url(client)).query)
    resp = client.get(f"/oauth/simkl?code=abc123&state={q['state'][0]}")
    assert resp.status_code == 302
    assert calls[0]["url"] == "https://api.simkl.com/oauth/token"
    assert calls[0]["json"]["client_secret"] == V1_SECRET
    stored = _stored()["simkl"]
    assert stored["access_token"] == "v1-new" and "auth_version" not in stored


# --- secrets stay out of logs --------------------------------------------


def test_secrets_never_logged_during_connect(v2, client, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _capture_post(monkeypatch, _token_response())
    q = parse_qs(urlparse(_authorize_url(client)).query)
    with client.session_transaction() as sess:
        verifier = sess["simkl_oauth"]["verifier"]
    client.get(f"/oauth/simkl?code=the-auth-code&state={q['state'][0]}")
    for secret in (V2_SECRET, verifier, ACCESS, REFRESH, "the-auth-code"):
        assert secret not in caplog.text

def test_callback_rejects_non_ascii_state_cleanly(v2, client, monkeypatch):
    calls = _capture_post(monkeypatch, _token_response())
    _authorize_url(client)
    resp = client.get("/oauth/simkl?code=abc123&state=%C3%A9%E2%82%AC")
    assert resp.status_code == 400
    assert "state" in resp.get_data(as_text=True).lower()
    assert calls == []
    assert not os.path.exists(app.AUTH_FILE)


# --- Config page ------------------------------------------------------------


def test_config_page_warns_when_v2_secret_is_missing(env, monkeypatch, client):
    monkeypatch.setenv("SIMKL_V2_CLIENT_ID", V2_ID)
    page = client.get("/config").get_data(as_text=True)
    assert "SIMKL_V2_CLIENT_SECRET" in page


def test_config_page_has_no_warning_when_v2_is_complete_or_unused(v2, monkeypatch, client):
    assert "SIMKL_V2_CLIENT_SECRET" not in client.get("/config").get_data(as_text=True)
    monkeypatch.delenv("SIMKL_V2_CLIENT_ID")
    monkeypatch.delenv("SIMKL_V2_CLIENT_SECRET")
    assert "SIMKL_V2_CLIENT_SECRET" not in client.get("/config").get_data(as_text=True)

