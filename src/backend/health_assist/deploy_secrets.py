"""Deployment secrets: one file per need in ``HEALTH_SECRETS_DIR`` (``private/secrets``).

``secrets init`` creates what is missing and never overwrites a file:

1. *adopt*: secrets carried by a bundle (``bundle load --secrets-out``) are copied in when
   the target file is missing (TLS pair, local-admin htpasswd, agent token, Google
   sign-in files). Legacy names are accepted and the legacy JSON agent token is unwrapped.
2. *generate*: random database passwords, proxy tokens, the agent token, the oauth2-proxy
   cookie secret and the backup password; a self-signed TLS pair for the given host
   names; the local-admin htpasswd from a password given on stdin or in a file.

Values are never printed or logged; every file is written 0600 with ``O_EXCL``.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


class SecretsError(Exception):
    """A secret cannot be created or adopted. The message never contains a value."""


@dataclass(frozen=True)
class Spec:
    name: str
    purpose: str
    users: str
    kind: str  # "random" | "cookie" | "tls" | "htpasswd" | "operator"


DB_PASSWORDS = tuple(f"postgres_{login}_password"
                     for login in ("superuser", "migrator", "agent", "web_read", "web_write", "stats_writer",
                                   "intake_agent", "device_ingest"))

SPECS: tuple[Spec, ...] = (
    Spec("postgres_superuser_password", "PostgreSQL superuser (init, roles.sql)", "postgres", "random"),
    Spec("postgres_migrator_password", "health_migrator", "postgres, tools", "random"),
    Spec("postgres_agent_password", "health_agent (read-only)", "postgres, agent-api, tools", "random"),
    Spec("postgres_web_read_password", "health_web_read (read-only)", "postgres, web, tools", "random"),
    Spec("postgres_web_write_password", "health_web_write", "postgres, web, tools", "random"),
    Spec("postgres_stats_writer_password", "health_stats_writer", "postgres, worker, tools", "random"),
    Spec("postgres_intake_agent_password", "health_intake_agent (drafts only)", "postgres, intake", "random"),
    Spec("postgres_device_ingest_password", "health_device_ingest (PulsHealth uploads only)", "postgres, device-ingest",
         "random"),
    Spec("health_proxy_token", "token of the main (Google) listener", "proxy, web", "random"),
    Spec("health_local_proxy_token", "token of the local-admin listener", "proxy, web", "random"),
    Spec("medical_api_token", "bearer token of the agent API", "agent-api, hermes, tools", "random"),
    Spec("medical_intake_token", "bearer token of the intake service", "intake, hermes", "random"),
    Spec("backup_password", "password of backup bundles (keep a copy off the host)", "tools", "random"),
    Spec("local_admin.htpasswd", "local-admin Basic Auth user", "proxy", "htpasswd"),
    Spec("tls.crt", "TLS certificate of both listeners", "proxy", "tls"),
    Spec("tls.key", "TLS private key", "proxy", "tls"),
    Spec("oauth2_cookie_secret", "oauth2-proxy cookie secret", "oauth2-proxy", "cookie"),
    Spec("oauth2_client_secret", "Google OAuth client secret (from the Google console)", "oauth2-proxy", "operator"),
    Spec("oauth2_allowed_emails", "Google accounts allowed to sign in, one per line", "oauth2-proxy", "operator"),
)
NAMES = tuple(spec.name for spec in SPECS)

# Carried by backup bundles and adopted from a loaded bundle. Database passwords and proxy
# tokens are not carried: every host generates its own.
CARRIED = ("tls.crt", "tls.key", "local_admin.htpasswd", "medical_api_token", "medical_intake_token", "oauth2_client_secret",
           "oauth2_cookie_secret", "oauth2_allowed_emails")

# Target name -> names accepted in a bundle's secrets, preferred first (legacy names last).
ADOPT_ALIASES = {
    "tls.crt": ("tls.crt", "reviewer-ui.crt"),
    "tls.key": ("tls.key", "reviewer-ui.key"),
    "local_admin.htpasswd": ("local_admin.htpasswd", "reviewer-ui.htpasswd"),
    "medical_api_token": ("medical_api_token", "medical_api_token.json"),
    "medical_intake_token": ("medical_intake_token",),
    "oauth2_client_secret": ("oauth2_client_secret", "reviewer-google-client-secret"),
    "oauth2_cookie_secret": ("oauth2_cookie_secret", "reviewer-google-cookie-secret"),
    "oauth2_allowed_emails": ("oauth2_allowed_emails", "reviewer-google-allowed-emails"),
}

LOCAL_USER = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HOST = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{43,256}$")
MIN_ADMIN_PASSWORD = 12
MAX_SECRET_BYTES = 1 << 20


# ---- Files ----------------------------------------------------------------------------------

def write_new(path: Path, data: bytes) -> None:
    """Create ``path`` 0600 with ``data``; refuses to overwrite (O_EXCL)."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise SecretsError(f"{path.name} already exists; not overwritten") from None
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def _read_regular(path: Path) -> bytes:
    """Bytes of a regular file (no symlinks, bounded size)."""
    if path.is_symlink() or not path.is_file():
        raise SecretsError(f"{path.name} is not a regular file")
    if path.stat().st_size > MAX_SECRET_BYTES:
        raise SecretsError(f"{path.name} is too large")
    return path.read_bytes()


def describe(path: Path) -> str:
    """``present (0600)`` / ``missing`` / ``present (0644, too open)``; never the content."""
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return "missing"
    return f"present ({mode:04o}{', too open' if mode & 0o077 else ''})"


# ---- Generators -----------------------------------------------------------------------------

def random_secret() -> bytes:
    """43 URL-safe characters (256 bits): fits every consumer (tokens, passwords, nginx)."""
    return (secrets.token_urlsafe(32) + "\n").encode()


def cookie_secret() -> bytes:
    """oauth2-proxy needs exactly 16, 24 or 32 bytes: 32 URL-safe characters."""
    return secrets.token_urlsafe(24).encode()


def _openssl() -> str:
    path = shutil.which("openssl")
    if path is None:
        raise SecretsError("openssl is not installed (it is in the health-assist image; run this in the tools container)")
    return path


def htpasswd_line(user: str, password: str) -> bytes:
    """``user:$6$...`` (SHA-512 crypt; nginx verifies it with the system crypt())."""
    if not LOCAL_USER.match(user):
        raise SecretsError("the local admin user name may only use letters, digits, '.', '_' and '-' (max 64)")
    if len(password) < MIN_ADMIN_PASSWORD or "\n" in password or "\r" in password:
        raise SecretsError(f"the local admin password must be one line of at least {MIN_ADMIN_PASSWORD} characters")
    result = subprocess.run([_openssl(), "passwd", "-6", "-stdin"], input=password + "\n", capture_output=True,
                            text=True, timeout=30)
    digest = result.stdout.strip()
    if result.returncode != 0 or not digest.startswith("$6$"):
        raise SecretsError("openssl could not hash the local admin password")
    return f"{user}:{digest}\n".encode()


def parse_hosts(text: str) -> list[str]:
    hosts = []
    for item in (part.strip() for part in text.split(",")):
        if not item:
            continue
        try:
            ipaddress.ip_address(item)
        except ValueError:
            if not _HOST.match(item):
                raise SecretsError(f"not a host name or IP address: {item!r}") from None
        if item not in hosts:
            hosts.append(item)
    if not hosts:
        raise SecretsError("--hosts names no host")
    return hosts


def self_signed_tls(hosts: list[str], days: int = 825) -> tuple[bytes, bytes]:
    """(certificate PEM, key PEM): ECDSA P-256, subjectAltName = every host."""
    names = []
    for host in hosts:
        try:
            ipaddress.ip_address(host)
            names.append(f"IP:{host}")
        except ValueError:
            names.append(f"DNS:{host}")
    with tempfile.TemporaryDirectory(prefix="ha-tls-") as work:
        key, cert = Path(work) / "key.pem", Path(work) / "cert.pem"
        result = subprocess.run(
            [_openssl(), "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
             "-days", str(days), "-subj", f"/CN={hosts[0]}", "-addext", "subjectAltName=" + ",".join(names),
             "-addext", "basicConstraints=critical,CA:FALSE", "-addext", "extendedKeyUsage=serverAuth",
             "-keyout", str(key), "-out", str(cert)],
            capture_output=True, text=True, timeout=60)
        if result.returncode != 0 or not key.is_file() or not cert.is_file():
            raise SecretsError("openssl could not create the self-signed certificate")
        return cert.read_bytes(), key.read_bytes()


# ---- Adoption -------------------------------------------------------------------------------

def _agent_token(data: bytes, source: str) -> bytes:
    """Plain token from a plain file or the legacy JSON ``{"medical_api_token": "..."}``."""
    text = data.decode("utf-8", "replace").strip()
    if source.endswith(".json") or text.startswith("{"):
        try:
            value = json.loads(text)["medical_api_token"]
        except (ValueError, KeyError, TypeError):
            raise SecretsError(f"{source}: not a medical_api_token JSON secret") from None
        text = value if isinstance(value, str) else ""
    if not _TOKEN.match(text):
        raise SecretsError(f"{source}: the agent token must be 43-256 URL-safe characters")
    return (text + "\n").encode()


def adopt(directory: Path, source: Path) -> list[tuple[str, str]]:
    """Copy carried secrets from ``source`` into ``directory`` where missing.
    Returns (name, original name) pairs that were adopted."""
    if not source.is_dir():
        raise SecretsError(f"adopt directory {source} does not exist")

    def find(name):
        for alias in ADOPT_ALIASES[name]:
            if (source / alias).is_file():
                return alias
        return None

    adopted = []
    crt, key = find("tls.crt"), find("tls.key")
    if (crt is None) != (key is None):
        raise SecretsError("the bundle carries only one half of the TLS pair; nothing adopted for TLS")
    # The TLS pair is adopted only as a pair, and only when neither file exists yet.
    take_tls = bool(crt and key) and not (directory / "tls.crt").exists() and not (directory / "tls.key").exists()
    for name in CARRIED:
        if name in ("tls.crt", "tls.key") and not take_tls:
            continue
        alias = find(name)
        if alias is None or (directory / name).exists():
            continue
        data = _read_regular(source / alias)
        if name == "medical_api_token":
            data = _agent_token(data, alias)
        write_new(directory / name, data)
        adopted.append((name, alias))
    return adopted


# ---- init -----------------------------------------------------------------------------------

@dataclass
class InitReport:
    rows: list[tuple[str, str, str]]  # name, status, purpose
    missing_required: list[str]


def init(directory: Path, *, hosts: list[str], admin_user: str, admin_password: str | None,
         adopt_from: Path | None = None, only: frozenset[str] | None = None) -> InitReport:
    """Create the missing secrets in ``directory`` (see the module docstring). ``only``
    restricts generation (not adoption) to those names, e.g. the database passwords that
    must exist before PostgreSQL starts, while a bundle may still bring the others."""
    if only is not None and not only <= set(NAMES):
        raise SecretsError("unknown secret name in --only: " + ", ".join(sorted(only - set(NAMES))))
    wanted = (lambda name: True) if only is None else (lambda name: name in only)
    if directory.is_symlink():
        raise SecretsError("the secrets directory must not be a symlink")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    status: dict[str, str] = {name: "present" for name in NAMES if (directory / name).exists()}
    if adopt_from is not None:
        for name, alias in adopt(directory, adopt_from):
            status[name] = "adopted from bundle" + ("" if alias == name else f" ({alias})")

    for spec in SPECS:
        if spec.name in status or not wanted(spec.name):
            continue
        if spec.kind == "random":
            write_new(directory / spec.name, random_secret())
            status[spec.name] = "generated"
        elif spec.kind == "cookie":
            write_new(directory / spec.name, cookie_secret())
            status[spec.name] = "generated"
        elif spec.kind == "htpasswd" and admin_password is not None:
            write_new(directory / spec.name, htpasswd_line(admin_user, admin_password))
            status[spec.name] = f"generated (user {admin_user})"

    crt, key = directory / "tls.crt", directory / "tls.key"
    if crt.exists() != key.exists():
        raise SecretsError("only one of tls.crt and tls.key exists; add the other or remove it")
    if not crt.exists() and wanted("tls.crt") and wanted("tls.key"):
        cert_pem, key_pem = self_signed_tls(hosts)
        write_new(key, key_pem)
        write_new(crt, cert_pem)
        status["tls.crt"] = status["tls.key"] = "generated (self-signed: " + ", ".join(hosts) + ")"

    main, local = directory / "health_proxy_token", directory / "health_local_proxy_token"
    if main.exists() and local.exists() and main.read_bytes().strip() == local.read_bytes().strip():
        raise SecretsError("health_proxy_token and health_local_proxy_token must differ")

    rows, missing = [], []
    for spec in SPECS:
        state = status.get(spec.name)
        if state is None:
            if spec.kind == "operator":
                state = "missing (needed for Google sign-in only)"
            elif not wanted(spec.name):
                state = "missing (not requested)"
            else:
                state = "MISSING"
                missing.append(spec.name)
        rows.append((spec.name, state, spec.purpose))
    return InitReport(rows, missing)


def status_rows(directory: Path) -> list[tuple[str, str, str]]:
    return [(spec.name, describe(directory / spec.name), spec.purpose) for spec in SPECS]


HTPASSWD = "local_admin.htpasswd"
SLOW_BCRYPT_COST = 10  # nginx verifies Basic Auth on every request; bcrypt at this cost adds ~50 ms+ each


def htpasswd_hint(path: Path) -> str | None:
    """A warning for a local-admin htpasswd whose hash makes every request slow, else None.

    Legacy files often use bcrypt with a high cost. nginx checks the password on every request,
    so a page load of ~20 requests then takes seconds. Fix: ``secrets set-admin-password``.
    """
    try:
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if ":" in line]
    except (OSError, UnicodeDecodeError):
        return None
    for line in lines:
        digest = line.split(":", 1)[1]
        match = re.match(r"^\$2[abxy]?\$(\d{2})\$", digest)
        if match and int(match.group(1)) >= SLOW_BCRYPT_COST:
            return f"slow bcrypt cost {int(match.group(1))}: every request waits; run secrets set-admin-password"
    return None


def set_admin_password(directory: Path, user: str, password: str, now: str) -> Path | None:
    """Replace the local-admin htpasswd. The new file is written first (0600, O_EXCL), then the
    previous file (if any) is kept as ``local_admin.htpasswd.previous-<now>``. Returns that path."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    line = htpasswd_line(user, password)
    target = directory / HTPASSWD
    staged = directory / f".{HTPASSWD}.new-{now}"
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        previous = None
        if target.exists():
            previous = directory / f"{HTPASSWD}.previous-{now}"
            os.link(target, previous)  # keep the old file under a new name, never overwrite one
        os.replace(staged, target)
        return previous
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
