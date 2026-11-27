"""Proxy header parsing and spoofing rejection (web-app.md §5.2)."""

import pytest
from conftest import GOOGLE_TOKEN, LOCAL_TOKEN, FakePrincipals, google_headers, local_headers
from fastapi.testclient import TestClient

from health_assist.config import ConfigError, Settings
from health_assist.web import create_app
from health_assist.web.identity import Identity, IdentityError, ProxyTokens, parse_identity
from health_assist.web.principals import Principal


def raw(*pairs):
    return [(k.lower().encode(), v.encode()) for k, v in pairs]


@pytest.fixture
def tokens(settings):
    return ProxyTokens(settings)


def test_valid_google_identity_is_lower_cased(tokens):
    identity = parse_identity(raw(*google_headers("Someone@Example.COM").items()), tokens)
    assert identity == Identity("google", "someone@example.com")
    assert identity.key == "google:someone@example.com"


def test_valid_local_identity(tokens):
    assert parse_identity(raw(*local_headers("admin").items()), tokens) == Identity("local", "admin")


@pytest.mark.parametrize("missing", ["X-Health-Auth-Method", "X-Health-Subject", "X-Health-Proxy-Token"])
def test_missing_header_is_rejected(tokens, missing):
    headers = {k: v for k, v in google_headers("a@example.com").items() if k != missing}
    with pytest.raises(IdentityError) as error:
        parse_identity(raw(*headers.items()), tokens)
    assert error.value.code == "identity_missing"


@pytest.mark.parametrize("duplicate", ["X-Health-Auth-Method", "X-Health-Subject", "X-Health-Proxy-Token"])
def test_duplicate_header_is_rejected(tokens, duplicate):
    headers = list(google_headers("a@example.com").items()) + [(duplicate, google_headers("b@example.com")[duplicate])]
    with pytest.raises(IdentityError) as error:
        parse_identity(raw(*headers), tokens)
    assert error.value.code == "identity_duplicated"


@pytest.mark.parametrize("headers, code", [
    (google_headers("a@example.com", token="x" * 40), "proxy_token_invalid"),
    (google_headers("a@example.com", token=""), "proxy_token_invalid"),
    # The token marks the listener: local needs the local token, google the main token.
    (google_headers("a@example.com", token=LOCAL_TOKEN), "proxy_token_invalid"),
    (local_headers("admin", token=GOOGLE_TOKEN), "proxy_token_invalid"),
    ({**google_headers("a@example.com"), "X-Health-Auth-Method": "basic"}, "identity_malformed"),
    ({**google_headers("a@example.com"), "X-Health-Auth-Method": ""}, "identity_malformed"),
    (google_headers("not-an-email"), "identity_malformed"),
    (google_headers(""), "identity_malformed"),
    (local_headers("admin user"), "identity_malformed"),
    (local_headers("x" * 65), "identity_malformed"),
])
def test_malformed_or_wrong_token_is_rejected(tokens, headers, code):
    with pytest.raises(IdentityError) as error:
        parse_identity(raw(*headers.items()), tokens)
    assert error.value.code == code


def test_local_sign_in_disabled_without_local_token(base_env, secrets_dir):
    (secrets_dir / "local_proxy_token").unlink()
    tokens = ProxyTokens(Settings.from_env(base_env))
    with pytest.raises(IdentityError):
        parse_identity(raw(*local_headers().items()), tokens)


def test_same_token_for_both_listeners_is_refused(base_env, secrets_dir):
    (secrets_dir / "local_proxy_token").write_text(GOOGLE_TOKEN)
    with pytest.raises(ConfigError):
        ProxyTokens(Settings.from_env(base_env))


def test_missing_proxy_token_file_fails_startup(base_env, secrets_dir):
    (secrets_dir / "proxy_token").unlink()
    with pytest.raises(ConfigError):
        create_app(Settings.from_env(base_env))


# ---- Through the app ------------------------------------------------------------------------

@pytest.fixture
def client(settings):
    principals = FakePrincipals({"reader@example.com": Principal("reader", "default")})
    with TestClient(create_app(settings, principals=principals)) as client:
        yield client


FORGED = {
    "X-Forwarded-Email": "reader@example.com",
    "X-Forwarded-User": "reader@example.com",
    "X-Auth-Request-Email": "reader@example.com",
    "X-Auth-Request-User": "reader@example.com",
    "Authorization": "Basic YWRtaW46YWRtaW4=",
}


def test_forged_upstream_headers_do_not_authenticate(client):
    response = client.get("/api/me", headers=FORGED)
    assert response.status_code == 401
    assert response.json()["error"] == "identity_missing"


def test_forged_upstream_headers_are_ignored_next_to_a_valid_identity(client):
    headers = {**google_headers("nobody@example.com"), **FORGED}
    body = client.get("/api/me", headers=headers).json()
    assert body["identity"] == "nobody@example.com"
    assert body["role"] is None


def test_wrong_token_is_401_on_every_api_route_except_healthz(client):
    headers = google_headers("reader@example.com", token="y" * 40)
    for path in ("/api/status", "/api/me", "/api/subjects"):
        response = client.get(path, headers=headers)
        assert response.status_code == 401, path
        assert response.json()["error"] == "proxy_token_invalid"
    assert client.get("/api/healthz").status_code == 200


def test_duplicate_identity_header_through_the_app(client):
    headers = list(google_headers("reader@example.com").items()) + [("X-Health-Subject", "admin@example.com")]
    response = client.get("/api/me", headers=headers)
    assert response.status_code == 401
    assert response.json()["error"] == "identity_duplicated"


def test_dev_identity_requires_loopback_bind(base_env):
    with pytest.raises(ConfigError):
        create_app(Settings.from_env({**base_env, "HEALTH_DEV_IDENTITY": "local:dev", "HEALTH_BIND_HOST": "0.0.0.0"}))


def test_dev_identity_on_loopback_replaces_headers(base_env):
    settings = Settings.from_env({**base_env, "HEALTH_DEV_IDENTITY": "google:Dev@Example.com",
                                  "HEALTH_BIND_HOST": "127.0.0.1"})
    principals = FakePrincipals({"dev@example.com": Principal("user", "default")})
    with TestClient(create_app(settings, principals=principals)) as client:
        body = client.get("/api/me", headers=local_headers()).json()
    assert body["identity"] == "dev@example.com" and body["auth_method"] == "google" and body["role"] == "user"


def test_dev_identity_refused_on_a_non_loopback_connection(base_env):
    """Even with a loopback bind setting, a request whose server address is a LAN
    address (e.g. uvicorn started by hand on 0.0.0.0) gets no development identity."""
    from health_assist.web.middleware import BoundaryMiddleware

    settings = Settings.from_env({**base_env, "HEALTH_DEV_IDENTITY": "local:dev"})
    middleware = BoundaryMiddleware(app=None, settings=settings, tokens=ProxyTokens(settings))
    with pytest.raises(IdentityError):
        middleware._identity({"server": ("192.168.1.10", 8600), "headers": []})
    assert middleware._identity({"server": ("127.0.0.1", 8600), "headers": []}) == Identity("local", "dev")
