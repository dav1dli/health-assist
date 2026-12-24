"""Settings, CLI help completeness and generated documentation freshness."""

import os
import subprocess
import sys

import pytest
from conftest import ROOT

from health_assist import cli
from health_assist.cli import docs
from health_assist.config import SETTINGS, ConfigError, Settings, describe_secret_file


# ---- Settings -------------------------------------------------------------------------------

def test_defaults_parse():
    settings = Settings.from_env({})
    assert settings.db_host == "postgres" and settings.db_port == 5432
    assert all(source == "default" for source in settings.sources.values())


@pytest.mark.parametrize("name", ["HEALTH_DB_PASSWORD", "HEALTH_PROXY_TOKEN", "HEALTH_API_SECRET"])
def test_secret_values_in_environment_are_refused(name):
    with pytest.raises(ConfigError, match="secret"):
        Settings.from_env({name: "value"})


@pytest.mark.parametrize("name, value", [
    ("HEALTH_DB_PORT", "abc"), ("HEALTH_DB_PORT", "70000"), ("HEALTH_PRINCIPAL_CACHE_SECONDS", "61"),
    ("HEALTH_DEV_IDENTITY", "root"), ("HEALTH_DEV_IDENTITY", "google:not-an-email"), ("HEALTH_LOG_LEVEL", "LOUD"),
])
def test_malformed_settings_are_refused(name, value):
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({name: value})


def test_every_setting_has_a_unique_name_and_description():
    names = [s.name for s in SETTINGS]
    assert len(names) == len(set(names))
    assert all(s.name.startswith("HEALTH_") and s.description for s in SETTINGS)
    assert all(s.name.endswith("_FILE") for s in SETTINGS if s.secret_file)


def test_secret_file_description_never_shows_content(tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("very-secret-value")
    secret.chmod(0o644)
    text = describe_secret_file(secret)
    assert "very-secret-value" not in text and "0644" in text and "too open" in text
    assert describe_secret_file(tmp_path / "absent") == "missing"


def test_config_show_never_prints_secrets(base_env, secrets_dir):
    result = run_cli(["config", "show"], env=base_env)
    assert result.returncode == 0
    assert "HEALTH_DB_WEB_READ_PASSWORD_FILE" in result.stdout and "present, mode 0600" in result.stdout
    for path in secrets_dir.iterdir():
        assert path.read_text().strip() not in result.stdout


# ---- CLI ------------------------------------------------------------------------------------

def run_cli(args, env=None, module="health_assist"):
    environment = {k: v for k, v in os.environ.items() if not k.startswith("HEALTH_")}
    environment.update(env or {})
    environment["PYTHONPATH"] = str(ROOT / "src" / "backend")
    return subprocess.run([sys.executable, "-m", module, *args], capture_output=True, text=True, env=environment,
                          timeout=60)


def test_every_command_is_fully_documented():
    _, parsers = cli.build_parser()
    assert set(parsers) == {c.full_name for c in cli.COMMANDS}
    for command in cli.COMMANDS:
        assert command.group in cli.GROUPS, command.full_name
        assert command.summary and "\n" not in command.summary and len(command.summary) <= 100, command.full_name
        assert len(command.description) >= 40, command.full_name
        assert command.login, command.full_name
        assert command.examples and all(e.startswith(f"health-assist {command.full_name}") or
                                        f" health-assist {command.full_name}" in e for e in command.examples), \
            command.full_name
        help_text = parsers[command.full_name].format_help()
        assert command.summary in help_text and "Database login:" in help_text and "Examples:" in help_text
        assert command.examples[0] in help_text


def test_required_commands_exist():
    names = {c.full_name for c in cli.COMMANDS}
    assert {"db status", "db migrate", "config show", "subjects list", "subjects create", "subjects set-default",
            "subjects rename", "subjects set-timezone", "access list", "access grant", "access revoke",
            "bundle export", "bundle verify", "bundle load", "bundle export-legacy", "docs cli"} <= names


def test_help_for_a_command_runs():
    result = run_cli(["access", "grant", "--help"])
    assert result.returncode == 0 and "health_web_write" in result.stdout


def test_no_arguments_prints_usage_and_exits_2():
    assert run_cli([]).returncode == 2
    assert run_cli(["db"]).returncode == 2


def test_bundle_module_still_works():
    result = run_cli(["--help"], module="health_assist.bundle")
    assert result.returncode == 0 and "export-legacy" in result.stdout


def test_cli_reports_unavailable_database(base_env):
    result = run_cli(["db", "status"], env=base_env)
    assert result.returncode == 1 and "database: unavailable" in result.stdout
    result = run_cli(["subjects", "list"], env=base_env)
    assert result.returncode == 1 and "database unavailable" in result.stderr
    assert "unit-test-" not in result.stdout + result.stderr


def test_bundle_verify_through_the_new_cli_reports_errors(tmp_path):
    password = tmp_path / "pw"
    password.write_text("synthetic password")
    password.chmod(0o600)
    result = run_cli(["bundle", "verify", "--bundle", str(tmp_path / "none.bundle"), "--password-file", str(password)])
    assert result.returncode == 1 and result.stderr.startswith("error:")


# ---- Generated documentation ----------------------------------------------------------------

def test_cli_doc_is_fresh():
    _, parsers = cli.build_parser()
    expected = docs.cli_markdown(cli.COMMANDS, parsers)
    assert (ROOT / "docs" / "cli.md").read_text() == expected, \
        "docs/cli.md is stale: run `python -m health_assist docs cli > docs/cli.md`"


def test_configuration_doc_is_fresh_and_complete():
    text = (ROOT / "docs" / "configuration.md").read_text()
    assert text == docs.config_markdown(), \
        "docs/configuration.md is stale: run `python -m health_assist docs config > docs/configuration.md`"
    for setting in SETTINGS:
        assert f"`{setting.name}`" in text


def test_cli_doc_mentions_every_command():
    text = (ROOT / "docs" / "cli.md").read_text()
    for command in cli.COMMANDS:
        assert f"### `{command.full_name}`" in text


def test_log_lines_start_with_a_utc_time_stamp():
    """Service logs (worker, device-ingest, web, ...) and progress lines: ``2026/12/24 18:00:52 ...``."""
    import logging
    import re
    import time

    from health_assist.cli import progress

    formatter = logging.Formatter(progress.LOG_FORMAT, progress.DATE_FORMAT)
    formatter.converter = time.gmtime
    record = logging.LogRecord("health_assist.device_ingest", logging.INFO, __file__, 1, "batch stored", None, None)
    record.created = 1798135252.0  # 2026-12-24 18:00:52 UTC
    assert formatter.format(record) == "2026/12/24 18:00:52 INFO health_assist.device_ingest: batch stored"
    assert re.fullmatch(r"\d{4}/\d\d/\d\d \d\d:\d\d:\d\d", progress.stamp())
    assert progress.duration(75) == "1m15s"
