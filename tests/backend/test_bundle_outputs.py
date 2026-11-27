"""Bundle load output planning: checks happen before any database work."""

import hashlib
import os

import pytest

from health_assist.bundle.archive import BundleError
from health_assist.bundle.load import _plan_outputs


def _entry(path, data):
    return {"path": path, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _manifest(files=(), secrets=()):
    return {"files": list(files), "secrets": list(secrets)}


def test_nothing_present_plans_no_skips(tmp_path):
    manifest = _manifest([_entry("a/b.txt", b"synthetic")])
    assert _plan_outputs(manifest, str(tmp_path / "files"), str(tmp_path / "secrets")) == set()


def test_identical_existing_file_is_kept(tmp_path):
    data = b"synthetic evidence"
    target = tmp_path / "files" / "a" / "b.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(data)
    skip = _plan_outputs(_manifest([_entry("a/b.txt", data)]), str(tmp_path / "files"), None)
    assert skip == {os.path.realpath(target)}


def test_different_existing_file_stops_before_loading(tmp_path):
    target = tmp_path / "files" / "a" / "b.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"other content")
    with pytest.raises(BundleError, match="different content"):
        _plan_outputs(_manifest([_entry("a/b.txt", b"synthetic")]), str(tmp_path / "files"), None)


def test_existing_symlink_is_never_treated_as_identical(tmp_path):
    data = b"synthetic"
    real = tmp_path / "real.txt"
    real.write_bytes(data)
    files = tmp_path / "files"
    files.mkdir()
    (files / "b.txt").symlink_to(real)
    with pytest.raises(BundleError):
        _plan_outputs(_manifest([_entry("b.txt", data)]), str(files), None)


def test_identical_secret_is_kept(tmp_path):
    data = b"synthetic-token"
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "agent_token").write_bytes(data)
    entry = {"name": "agent_token", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    assert _plan_outputs(_manifest(secrets=[entry]), None, str(secrets)) == {os.path.realpath(secrets / "agent_token")}


def test_missing_output_directory_argument_is_refused(tmp_path):
    with pytest.raises(BundleError, match="--files-out"):
        _plan_outputs(_manifest([_entry("a.txt", b"x")]), None, None)
