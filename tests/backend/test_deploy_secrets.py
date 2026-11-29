"""`secrets init` / `secrets status` (health_assist/deploy_secrets.py). Synthetic values only;
needs the openssl command (present in the test and runtime images)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

import pytest
from conftest import ROOT, cli

from health_assist import deploy_secrets

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")

PASSWORD = "synthetic admin password"


def init(directory, **overrides):
    options = {"hosts": ["health.example.test", "192.0.2.10"], "admin_user": "admin", "admin_password": PASSWORD}
    options.update(overrides)
    return deploy_secrets.init(directory, **options)


def test_init_generates_every_required_secret(tmp_path):
    directory = tmp_path / "secrets"
    report = init(directory)
    assert report.missing_required == []
    states = {name: state for name, state, _ in report.rows}
    assert states["oauth2_client_secret"].startswith("missing") and states["oauth2_allowed_emails"].startswith("missing")
    for spec in deploy_secrets.SPECS:
        if spec.kind != "operator":
            path = directory / spec.name
            assert path.is_file() and path.stat().st_mode & 0o777 == 0o600, spec.name
    assert directory.stat().st_mode & 0o777 == 0o700
    tokens = [(directory / name).read_text().strip() for name in deploy_secrets.DB_PASSWORDS
              + ("health_proxy_token", "health_local_proxy_token", "medical_api_token", "medical_intake_token",
                 "backup_password")]
    assert len(set(tokens)) == len(tokens) and all(len(token) == 43 for token in tokens)
    assert len((directory / "oauth2_cookie_secret").read_bytes()) == 32
    user, digest = (directory / "local_admin.htpasswd").read_text().strip().split(":", 1)
    assert user == "admin" and digest.startswith("$6$") and PASSWORD not in digest
    # The hash verifies with the same salt.
    salt = digest.split("$")[2]
    again = subprocess.run(["openssl", "passwd", "-6", "-salt", salt, "-stdin"], input=PASSWORD + "\n",
                           capture_output=True, text=True, check=True).stdout.strip()
    assert again == digest
    text = subprocess.run(["openssl", "x509", "-in", str(directory / "tls.crt"), "-noout", "-text"],
                          capture_output=True, text=True, check=True).stdout
    assert "DNS:health.example.test" in text and "IP Address:192.0.2.10" in text


def test_init_is_idempotent_and_never_overwrites(tmp_path):
    directory = tmp_path / "secrets"
    init(directory)
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    report = init(directory, admin_password=None, hosts=["other.example.test"])
    assert report.missing_required == []
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    assert all(state == "present" for name, state, _ in report.rows if not name.startswith("oauth2_c")
               and name != "oauth2_allowed_emails")


def test_only_generates_the_named_secrets(tmp_path):
    directory = tmp_path / "secrets"
    report = init(directory, admin_password=None, only=frozenset(deploy_secrets.DB_PASSWORDS))
    assert report.missing_required == []
    assert sorted(path.name for path in directory.iterdir()) == sorted(deploy_secrets.DB_PASSWORDS)
    assert dict((name, state) for name, state, _ in report.rows)["tls.crt"] == "missing (not requested)"
    with pytest.raises(deploy_secrets.SecretsError, match="unknown secret"):
        init(directory, only=frozenset({"nope"}))


def test_htpasswd_needs_a_password(tmp_path):
    report = init(tmp_path / "secrets", admin_password=None)
    assert report.missing_required == ["local_admin.htpasswd"]
    with pytest.raises(deploy_secrets.SecretsError, match="at least 12"):
        init(tmp_path / "other", admin_password="short")
    with pytest.raises(deploy_secrets.SecretsError, match="user name"):
        init(tmp_path / "third", admin_user="bad user")


def test_adopts_carried_secrets_with_legacy_names(tmp_path):
    bundle = tmp_path / "from-bundle"
    bundle.mkdir()
    token = "t" * 48
    (bundle / "medical_api_token.json").write_text(json.dumps({"medical_api_token": token}))
    (bundle / "reviewer-ui.htpasswd").write_text("legacy:$apr1$synthetic$hash\n")
    cert_pem, key_pem = deploy_secrets.self_signed_tls(["legacy.example.test"])
    (bundle / "reviewer-ui.crt").write_bytes(cert_pem)
    (bundle / "reviewer-ui.key").write_bytes(key_pem)
    (bundle / "oauth2_allowed_emails").write_text("someone@example.com\n")
    directory = tmp_path / "secrets"
    report = init(directory, admin_password=None, adopt_from=bundle)
    states = {name: state for name, state, _ in report.rows}
    assert states["medical_api_token"] == "adopted from bundle (medical_api_token.json)"
    assert states["local_admin.htpasswd"].startswith("adopted") and states["tls.crt"].startswith("adopted")
    assert states["oauth2_allowed_emails"] == "adopted from bundle"
    assert (directory / "medical_api_token").read_text() == token + "\n"
    assert (directory / "tls.key").read_bytes() == key_pem
    assert (directory / "medical_api_token").stat().st_mode & 0o777 == 0o600


def test_adoption_never_replaces_existing_files(tmp_path):
    directory = tmp_path / "secrets"
    init(directory)
    kept = (directory / "medical_api_token").read_bytes()
    bundle = tmp_path / "from-bundle"
    bundle.mkdir()
    (bundle / "medical_api_token").write_text("u" * 50 + "\n")
    init(directory, adopt_from=bundle)
    assert (directory / "medical_api_token").read_bytes() == kept


def test_rejects_half_a_tls_pair_and_bad_tokens(tmp_path):
    bundle = tmp_path / "half"
    bundle.mkdir()
    (bundle / "tls.crt").write_text("synthetic")
    with pytest.raises(deploy_secrets.SecretsError, match="one half"):
        init(tmp_path / "a", adopt_from=bundle)
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "medical_api_token").write_text("short\n")
    with pytest.raises(deploy_secrets.SecretsError, match="43-256"):
        init(tmp_path / "b", adopt_from=bad)
    directory = tmp_path / "c"
    directory.mkdir()
    (directory / "tls.key").write_text("synthetic")
    with pytest.raises(deploy_secrets.SecretsError, match="only one of"):
        init(directory)


def test_hosts_are_validated():
    assert deploy_secrets.parse_hosts("a.example.test, 192.0.2.1,a.example.test") == ["a.example.test", "192.0.2.1"]
    for bad in ("", "bad host", "x/y", "-a.example"):
        with pytest.raises(deploy_secrets.SecretsError):
            deploy_secrets.parse_hosts(bad)


def test_cli_init_and_status(tmp_path, base_env):
    directory = tmp_path / "s"
    env = {**base_env, "HEALTH_SECRETS_DIR": str(directory)}
    result = cli_with_input(env, PASSWORD + "\n", "secrets", "init", "--admin-password-stdin", "--hosts", "localhost")
    assert result.returncode == 0, result.stderr
    assert PASSWORD not in result.stdout
    for name in ("postgres_migrator_password", "tls.crt", "local_admin.htpasswd"):
        assert name in result.stdout and (directory / name).read_text().strip() not in result.stdout
    status = cli(env, "secrets", "status")
    assert status.returncode == 0 and "present (0600)" in status.stdout
    (directory / "health_proxy_token").unlink()
    status = cli(env, "secrets", "status")
    assert status.returncode == 1 and "missing" in status.stdout
    # Without a password the htpasswd stays missing and the command fails.
    result = cli({**env, "HEALTH_SECRETS_DIR": str(tmp_path / "t")}, "secrets", "init")
    assert result.returncode == 1 and "local_admin.htpasswd" in result.stderr


def cli_with_input(env, text, *args):
    environment = {k: v for k, v in os.environ.items() if not k.startswith("HEALTH_")}
    environment.update(env)
    environment["PYTHONPATH"] = str(ROOT / "src" / "backend")
    return subprocess.run([sys.executable, "-m", "health_assist", *args], input=text, capture_output=True, text=True,
                          env=environment, timeout=120)


def test_set_admin_password_replaces_and_keeps_previous(tmp_path):
    directory = tmp_path / "secrets"
    assert deploy_secrets.set_admin_password(directory, "admin", "first-synthetic-pass", "T1") is None
    first = (directory / "local_admin.htpasswd").read_text()
    assert first.startswith("admin:$6$")
    previous = deploy_secrets.set_admin_password(directory, "admin", "second-synthetic-pass", "T2")
    assert previous == directory / "local_admin.htpasswd.previous-T2"
    assert previous.read_text() == first
    assert (directory / "local_admin.htpasswd").read_text() != first
    assert oct((directory / "local_admin.htpasswd").stat().st_mode & 0o777) == "0o600"
    assert not list(directory.glob(".local_admin.htpasswd.new-*"))


def test_set_admin_password_rejects_short_password_and_keeps_file(tmp_path):
    directory = tmp_path / "secrets"
    deploy_secrets.set_admin_password(directory, "admin", "first-synthetic-pass", "T1")
    before = (directory / "local_admin.htpasswd").read_text()
    with pytest.raises(deploy_secrets.SecretsError):
        deploy_secrets.set_admin_password(directory, "admin", "short", "T2")
    assert (directory / "local_admin.htpasswd").read_text() == before
    assert not list(directory.glob("*.previous-*")) and not list(directory.glob(".local_admin.htpasswd.new-*"))


@pytest.mark.parametrize("digest, slow", [
    ("$2y$12$" + "a" * 53, True), ("$2b$10$" + "a" * 53, True), ("$2y$05$" + "a" * 53, False), ("$6$salt$hash", False)])
def test_htpasswd_hint_flags_expensive_bcrypt(tmp_path, digest, slow):
    path = tmp_path / "local_admin.htpasswd"
    path.write_text(f"admin:{digest}\n")
    assert (deploy_secrets.htpasswd_hint(path) is not None) == slow


def test_cli_set_admin_password_from_stdin(tmp_path, base_env):
    directory = tmp_path / "secrets"
    environment = {k: v for k, v in os.environ.items() if not k.startswith("HEALTH_")}
    environment.update({**base_env, "HEALTH_SECRETS_DIR": str(directory), "PYTHONPATH": str(ROOT / "src" / "backend")})
    result = subprocess.run([sys.executable, "-m", "health_assist", "secrets", "set-admin-password", "--password-stdin"],
                            input="synthetic-cli-password\n", capture_output=True, text=True, env=environment, timeout=120)
    assert result.returncode == 0, result.stderr
    assert "synthetic-cli-password" not in result.stdout + result.stderr
    assert (directory / "local_admin.htpasswd").read_text().startswith("admin:$6$")
    assert "docker compose restart proxy" in result.stdout
