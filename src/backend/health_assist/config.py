"""Typed settings read from environment variables.

Every setting the backend understands is listed once in ``SETTINGS`` (name, default,
description). ``docs/configuration.md`` is generated from that table, and
``health-assist config show`` prints the effective values with their source.

Secrets are never passed as values: a setting that refers to a secret names a *file*
(``*_FILE``) holding it. Environment variables that look like secret values
(``HEALTH_*_PASSWORD``, ``HEALTH_*_TOKEN``, ``HEALTH_*_SECRET``) are refused.
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping


class ConfigError(Exception):
    """A setting is missing, malformed or unsafe. The message never contains a secret."""


@dataclass(frozen=True)
class Setting:
    """One environment variable: its name, default (as text), meaning and parser."""

    name: str
    default: str
    description: str
    attribute: str
    parse: Callable[[str, str], object]
    secret_file: bool = False


# ---- Parsers (value, setting name) -> typed value ----------------------------------------

def _text(value: str, name: str) -> str:
    return value.strip()


def _port(value: str, name: str) -> int:
    number = _integer(value, name)
    if not 1 <= number <= 65535:
        raise ConfigError(f"{name} must be a TCP port (1-65535)")
    return number


def _integer(value: str, name: str) -> int:
    try:
        return int(value.strip())
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None


def _positive(value: str, name: str) -> int:
    number = _integer(value, name)
    if number < 1:
        raise ConfigError(f"{name} must be at least 1")
    return number


def _non_negative(value: str, name: str) -> int:
    number = _integer(value, name)
    if number < 0:
        raise ConfigError(f"{name} must not be negative")
    return number


def _cache_seconds(value: str, name: str) -> int:
    number = _integer(value, name)
    if not 0 <= number <= 60:
        raise ConfigError(f"{name} must be between 0 and 60 seconds")
    return number


def _list(value: str, name: str) -> tuple[str, ...]:
    return tuple(item.strip().lower() for item in value.split(",") if item.strip())


def _optional_path(value: str, name: str) -> Path | None:
    return Path(value.strip()) if value.strip() else None


def _log_level(value: str, name: str) -> str:
    level = value.strip().upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR"):
        raise ConfigError(f"{name} must be DEBUG, INFO, WARNING or ERROR")
    return level


_SUBJECT_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


def _optional_subject(value: str, name: str) -> str | None:
    value = value.strip()
    if not value:
        return None
    if not _SUBJECT_KEY.match(value):
        raise ConfigError(f"{name} must be a subject key (lower-case letters, digits, '_' and '-')")
    return value


def _url(value: str, name: str) -> str:
    value = value.strip().rstrip("/")
    if not re.match(r"^https?://[^\s/?#]+$", value):
        raise ConfigError(f"{name} must be an http(s) URL without a path, e.g. http://medical-api:8000")
    return value


_LOCAL_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+$")


def _dev_identity(value: str, name: str) -> tuple[str, str] | None:
    value = value.strip()
    if not value:
        return None
    method, _, subject = value.partition(":")
    if method == "local" and _LOCAL_NAME.match(subject):
        return ("local", subject)
    if method == "google" and _EMAIL.match(subject) and len(subject) <= 254:
        return ("google", subject.lower())
    raise ConfigError(f"{name} must be local:<name> or google:<email>")


# ---- The settings table ---------------------------------------------------------------------

DB_LOGINS = ("migrator", "agent", "web_read", "web_write", "stats_writer", "intake_agent", "device_ingest")

_LOGIN_PURPOSE = {
    "migrator": "migrations, bundle load/export, `db status`",
    "agent": "medical API for the agent (read-only)",
    "web_read": "web reads and principal lookup (read-only); CLI `list` commands",
    "web_write": "web writes through SQL functions; CLI subject and access changes",
    "stats_writer": "stats refresh and the job worker",
    "intake_agent": "intake service for the agent: claims draft requests, writes transcriptions and proposals",
    "device_ingest": "device ingest service for PulsHealth uploads: authenticates connections, stores batches",
}

SETTINGS: tuple[Setting, ...] = (
    Setting("HEALTH_DB_HOST", "postgres", "PostgreSQL host name or address.", "db_host", _text),
    Setting("HEALTH_DB_PORT", "5432", "PostgreSQL port.", "db_port", _port),
    Setting("HEALTH_DB_NAME", "health", "Database name.", "db_name", _text),
    Setting("HEALTH_DB_CONNECT_TIMEOUT", "5",
            "Seconds to wait for a database connection (also the pool wait timeout).",
            "db_connect_timeout", _positive),
    Setting("HEALTH_DB_POOL_MAX_SIZE", "4", "Maximum connections per login pool in the web app.",
            "db_pool_max_size", _positive),
    *(Setting(f"HEALTH_DB_{login.upper()}_PASSWORD_FILE", f"/run/secrets/postgres_{login}_password",
              f"File holding the password of `health_{login}` ({_LOGIN_PURPOSE[login]}).",
              f"{login}_password_file", _optional_path, secret_file=True)
      for login in DB_LOGINS),
    Setting("HEALTH_SCHEMA_DIR", "",
            "Directory with the numbered schema files `NNN_*.sql`. Empty: `src/db/schema` of the "
            "source tree this package runs from.", "schema_dir", _optional_path),
    Setting("HEALTH_PROXY_TOKEN_FILE", "/run/secrets/health_proxy_token",
            "File holding the token the main (Google) listener of the proxy sends in "
            "`X-Health-Proxy-Token`. Required unless `HEALTH_DEV_IDENTITY` is set.",
            "proxy_token_file", _optional_path, secret_file=True),
    Setting("HEALTH_LOCAL_PROXY_TOKEN_FILE", "/run/secrets/health_local_proxy_token",
            "File holding the token the local-admin listener sends. `X-Health-Auth-Method: local` is "
            "accepted only with this token (it marks the listener). Missing file: local sign-in disabled.",
            "local_proxy_token_file", _optional_path, secret_file=True),
    Setting("HEALTH_ALLOWED_HOSTS", "localhost,127.0.0.1",
            "Comma-separated `Host` header values accepted (`name` matches any port, `name:port` only that "
            "port). Other hosts get 421.", "allowed_hosts", _list),
    Setting("HEALTH_ALLOWED_ORIGINS", "",
            "Comma-separated `Origin` values accepted when a request carries one. Empty: `http://` and "
            "`https://` of each allowed host.", "allowed_origins", _list),
    Setting("HEALTH_BIND_HOST", "127.0.0.1", "Address `web serve` binds to.", "bind_host", _text),
    Setting("HEALTH_BIND_PORT", "8600", "Port `web serve` listens on.", "bind_port", _port),
    Setting("HEALTH_DEV_IDENTITY", "",
            "Development only: `local:<name>` or `google:<email>` used for every request instead of the "
            "proxy headers. Refused unless `HEALTH_BIND_HOST` is a loopback address.",
            "dev_identity", _dev_identity),
    Setting("HEALTH_STATIC_DIR", "",
            "Built web app (`index.html` + `assets/`) served for non-API paths. Empty or missing: no UI.",
            "static_dir", _optional_path),
    Setting("HEALTH_PRINCIPAL_CACHE_SECONDS", "30",
            "Seconds a Google principal lookup is cached (0-60).", "principal_cache_seconds", _cache_seconds),
    Setting("HEALTH_READ_RATE_LIMIT", "600", "Read requests (GET/HEAD) per identity per minute.",
            "read_rate_limit", _positive),
    Setting("HEALTH_WRITE_RATE_LIMIT", "30", "Write requests (other methods) per identity per minute.",
            "write_rate_limit", _positive),
    Setting("HEALTH_MAX_BODY_BYTES", "8192", "Largest accepted request body for API writes.",
            "max_body_bytes", _positive),
    Setting("HEALTH_DOCUMENTS_DIR", "",
            "Directory holding the evidence files of bundle-imported documents (what `bundle load --files-out` "
            "wrote). The original of such a document is served from here only when its relative path and "
            "SHA-256 match `health.source_files`. Empty: those originals are unavailable.",
            "documents_dir", _optional_path),
    Setting("HEALTH_AGENT_TOKEN_FILE", "/run/secrets/medical_api_token",
            "File holding the bearer token of the agent API (URL-safe, 43-256 characters): the token itself or "
            "the legacy secret `{\"medical_api_token\": \"...\"}` that the Hermes MCP registration reads.",
            "agent_token_file", _optional_path, secret_file=True),
    Setting("HEALTH_AGENT_SUBJECT", "",
            "Subject the agent API answers for. Empty: the default subject (looked up per request).",
            "agent_subject", _optional_subject),
    Setting("HEALTH_AGENT_BIND_HOST", "127.0.0.1",
            "Address `agent serve` binds to (a container sets 0.0.0.0 on its internal network).",
            "agent_bind_host", _text),
    Setting("HEALTH_AGENT_BIND_PORT", "8000", "Port `agent serve` listens on.", "agent_bind_port", _port),
    Setting("HEALTH_AGENT_ALLOWED_HOSTS", "medical-api:8000,medical-api,localhost:8000,127.0.0.1:8000",
            "Comma-separated `Host` values the agent API's MCP endpoint accepts (DNS-rebinding protection).",
            "agent_allowed_hosts", _list),
    Setting("HEALTH_AGENT_RATE_LIMIT", "120",
            "Agent API requests per client address per minute (429 beyond).", "agent_rate_limit", _positive),
    Setting("HEALTH_AGENT_URL", "http://medical-api:8000",
            "Base URL `agent smoke` calls.", "agent_url", _url),
    Setting("HEALTH_INTAKE_TOKEN_FILE", "/run/secrets/medical_intake_token",
            "File holding the bearer token of the intake service (URL-safe, 43-256 characters), shared with Hermes.",
            "intake_token_file", _optional_path, secret_file=True),
    Setting("HEALTH_INTAKE_BIND_HOST", "127.0.0.1",
            "Address `intake serve` binds to (a container sets 0.0.0.0 on its internal network).",
            "intake_bind_host", _text),
    Setting("HEALTH_INTAKE_BIND_PORT", "8001", "Port `intake serve` listens on.", "intake_bind_port", _port),
    Setting("HEALTH_INTAKE_ALLOWED_HOSTS", "intake:8001,intake,localhost:8001,127.0.0.1:8001",
            "Comma-separated `Host` values the intake service's MCP endpoint accepts (DNS-rebinding protection).",
            "intake_allowed_hosts", _list),
    Setting("HEALTH_INTAKE_RATE_LIMIT", "240",
            "Intake service requests per client address per minute (429 beyond).", "intake_rate_limit", _positive),
    Setting("HEALTH_DEVICE_INGEST_BIND_HOST", "127.0.0.1",
            "Address `device-sync serve` binds to (a container sets 0.0.0.0 on its internal network).",
            "device_ingest_bind_host", _text),
    Setting("HEALTH_DEVICE_INGEST_BIND_PORT", "8450", "Port `device-sync serve` listens on.",
            "device_ingest_bind_port", _port),
    Setting("HEALTH_WORKER_POLL_SECONDS", "5",
            "Seconds the job worker (`jobs worker`) waits between queue checks when idle, while another worker "
            "holds the lock, and after a lost database connection.", "worker_poll_seconds", _positive),
    Setting("HEALTH_SECRETS_DIR", "/run/secrets",
            "Directory of the deployment secret files: `secrets init` creates the missing ones there and "
            "`backup create` copies the carried ones (TLS, local-admin htpasswd, agent token, Google sign-in) "
            "into the bundle. The tools container mounts `private/secrets` here.",
            "secrets_dir", _optional_path),
    Setting("HEALTH_BACKUP_DIR", "/backups",
            "Directory `backup create` writes encrypted backup bundles to (the tools container mounts "
            "`private/backups` here). Retention only ever deletes `health-assist-backup-*.bundle` files in it.",
            "backup_dir", _optional_path),
    Setting("HEALTH_BACKUP_PASSWORD_FILE", "/run/secrets/backup_password",
            "File holding the backup bundle password (mode 0600). Keep a copy off the host: without it a backup "
            "cannot be restored.", "backup_password_file", _optional_path, secret_file=True),
    Setting("HEALTH_BACKUP_KEEP", "7",
            "Backups `backup create` keeps (the newest N; older ones are deleted only after a successful new "
            "backup).", "backup_keep", _positive),
    Setting("HEALTH_BACKUP_MIN_FREE_MB", "1024",
            "Free space (MiB) the backup directory must have before a backup starts; the check also requires "
            "three times the size of the last backup.", "backup_min_free_mb", _non_negative),
    Setting("HEALTH_LOG_LEVEL", "INFO", "Log level: DEBUG, INFO, WARNING or ERROR.", "log_level", _log_level),
)

_SECRET_VALUE_NAME = re.compile(r"^HEALTH_\w*_(PASSWORD|TOKEN|SECRET)$")


@dataclass(frozen=True)
class Settings:
    """Effective settings. Build with ``Settings.from_env()``; ``sources`` says where each
    value came from (``env`` or ``default``)."""

    db_host: str
    db_port: int
    db_name: str
    db_connect_timeout: int
    db_pool_max_size: int
    migrator_password_file: Path | None
    agent_password_file: Path | None
    web_read_password_file: Path | None
    web_write_password_file: Path | None
    stats_writer_password_file: Path | None
    intake_agent_password_file: Path | None
    device_ingest_password_file: Path | None
    schema_dir: Path | None
    proxy_token_file: Path | None
    local_proxy_token_file: Path | None
    allowed_hosts: tuple[str, ...]
    allowed_origins: tuple[str, ...]
    bind_host: str
    bind_port: int
    dev_identity: tuple[str, str] | None
    static_dir: Path | None
    principal_cache_seconds: int
    read_rate_limit: int
    write_rate_limit: int
    max_body_bytes: int
    documents_dir: Path | None
    agent_token_file: Path | None
    agent_subject: str | None
    agent_bind_host: str
    agent_bind_port: int
    agent_allowed_hosts: tuple[str, ...]
    agent_rate_limit: int
    agent_url: str
    intake_token_file: Path | None
    intake_bind_host: str
    intake_bind_port: int
    intake_allowed_hosts: tuple[str, ...]
    intake_rate_limit: int
    device_ingest_bind_host: str
    device_ingest_bind_port: int
    worker_poll_seconds: int
    secrets_dir: Path | None
    backup_dir: Path | None
    backup_password_file: Path | None
    backup_keep: int
    backup_min_free_mb: int
    log_level: str
    sources: Mapping[str, str] = field(default_factory=dict, compare=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, **overrides) -> "Settings":
        """Parse every setting from ``environ`` (default: ``os.environ``). ``overrides``
        replace parsed values by attribute name (used by tests)."""
        environ = os.environ if environ is None else environ
        for name in environ:
            if _SECRET_VALUE_NAME.match(name):
                raise ConfigError(f"{name} looks like a secret value; pass secrets as files (*_FILE)")
        values, sources = {}, {}
        for setting in SETTINGS:
            raw = environ.get(setting.name)
            sources[setting.name] = "env" if raw is not None else "default"
            values[setting.attribute] = setting.parse(setting.default if raw is None else raw, setting.name)
        values.update(overrides)
        return cls(**values, sources=sources)

    def password_file(self, login: str) -> Path | None:
        """Password file of ``health_<login>``."""
        if login not in DB_LOGINS:
            raise ValueError(f"unknown database login {login}")
        return getattr(self, f"{login}_password_file")

    def effective_origins(self) -> frozenset[str]:
        """Allowed Origin values: the explicit list, or http(s) of each allowed host."""
        if self.allowed_origins:
            return frozenset(self.allowed_origins)
        return frozenset(f"{scheme}://{host}" for host in self.allowed_hosts for scheme in ("http", "https"))

    def resolved_schema_dir(self) -> Path:
        """The schema directory: the setting, else ``src/db/schema`` next to this package."""
        if self.schema_dir is not None:
            return self.schema_dir
        return Path(__file__).resolve().parents[2] / "db" / "schema"

    def check_web(self) -> None:
        """Startup checks for the web app (no database access). Raises ConfigError."""
        if self.dev_identity is not None and not is_loopback(self.bind_host):
            raise ConfigError("HEALTH_DEV_IDENTITY is only allowed when HEALTH_BIND_HOST is a loopback address")
        if self.dev_identity is None:
            read_secret(self.proxy_token_file, "HEALTH_PROXY_TOKEN_FILE", minimum_length=32)


def is_loopback(host: str) -> bool:
    """True for localhost, 127.0.0.0/8 and ::1."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def read_secret(path: Path | None, setting: str, minimum_length: int = 1) -> str:
    """Read a secret file (trailing newline removed). Refuses missing, empty and short
    files. File modes are not enforced here because container secret mounts are often
    root-owned and world-readable inside the container; `config show` reports open modes.
    Error messages name the setting, never the content."""
    if path is None:
        raise ConfigError(f"{setting} is not set")
    try:
        value = path.read_text(encoding="utf-8").rstrip("\r\n")
    except OSError as exc:
        raise ConfigError(f"{setting}: cannot read the file ({exc.strerror})") from None
    if len(value) < minimum_length:
        raise ConfigError(f"{setting}: the secret is empty or shorter than {minimum_length} characters")
    return value


def describe_secret_file(path: Path | None) -> str:
    """For `config show`: whether the file exists and its mode; never its content."""
    if path is None:
        return "not set"
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return "missing"
    warning = " (too open: group/other access)" if mode & 0o077 else ""
    return f"present, mode {mode:04o}{warning}"
