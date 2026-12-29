"""Bundle container: AES-256 encrypted ZIP with a manifest (docs/reference/bundle.md).

Everything streams: members are written and read in chunks, and their SHA-256 is
computed on the way, so no plaintext copy of a member ever touches the disk.
"""

import contextlib
import datetime
import hashlib
import json
import os
import re
import signal
import stat
import zlib

import pyzipper

FORMAT = "health-assist-bundle-v1"
SCHEMA = "001_baseline"
# Applied schema files whose carried tables still have exactly the SCHEMA column layout,
# so a database at any of these versions can be exported and loaded as a SCHEMA bundle.
# A migration that changes a carried table's columns must not be listed here; it needs a
# new bundle schema (and a mapping step for older bundles) instead.
# 004_wellbeing only widens CHECKs (ingest_source 'manual_entry'), adds indexes and
# derived (never carried) tables. 005_backups adds ops.backups (backup history, never
# carried) and a lock id. 006_sleep_coverage adds columns to wellbeing.sleep_days (derived,
# never carried) and widens the flag vocabulary. 008_intake_discard widens two CHECKs of
# intake tables and adds functions. 017_bp_time_pairing changes a derived table's trigger and
# the flag vocabulary. 018_sync_identity_per_type changes a function and row flags. 019_synced_workouts
# widens the workout type check and adds a view. 020_sample_reads adds a read function and drops
# two derived tables.
LAYOUT_COMPATIBLE_MIGRATIONS = ("001_baseline", "002_admin_jobs", "004_wellbeing", "005_backups",
                                "006_sleep_coverage", "008_intake_discard", "017_bp_time_pairing",
                                "018_sync_identity_per_type", "019_synced_workouts", "020_sample_reads")
# Applied schema files that remove carried tables (and change nothing else a bundle
# carries). Bundles stay SCHEMA bundles: export from such a database omits the removed
# tables, and load into it requires their members to be empty (bundle/load.py).
TABLE_REMOVING_MIGRATIONS = {
    "003_profile_without_muscle_mass": ("profile.muscle_mass_entries",),
}
# Applied schema files that add new carried tables (and change no column of a table a
# 001_baseline bundle carries). Bundles stay SCHEMA bundles: export from such a database
# includes the added tables; a bundle without them loads with the tables left empty; a
# bundle with rows in them needs a target at that migration or later (bundle/load.py).
# 007_intake_write adds intake.uploads, intake.draft_requests and intake.events and widens
# the ops.jobs kind check ('intake_extract'). 009_intake_transcriptions adds intake.transcriptions,
# 010_intake_chat access.chat_links (loaded with the access tables), 011_assay_write
# assay.metric_links, 012_profile_sex_waist profile.attributes, 013_intake_answers intake.draft_answers,
# 014_device_sync the device_sync tables (settings, connections with token hashes, their events,
# received batches), 015_device_sync_import device_sync.batch_imports (it also widens the
# ingest_source checks to 'apple_health_sync' and the flag vocabulary, which needs no new layout), 016_device_sync_rebuild
# device_sync.rebuild_days.
TABLE_ADDING_MIGRATIONS = {
    "007_intake_write": ("intake.uploads", "intake.draft_requests", "intake.events"),
    "009_intake_transcriptions": ("intake.transcriptions",),
    "010_intake_chat": ("access.chat_links",),
    "011_assay_write": ("assay.metric_links",),
    "012_profile_sex_waist": ("profile.attributes",),
    "013_intake_answers": ("intake.draft_answers",),
    "014_device_sync": ("device_sync.settings", "device_sync.connections", "device_sync.connection_events",
                        "device_sync.batches"),
    "015_device_sync_import": ("device_sync.batch_imports",),
    "016_device_sync_rebuild": ("device_sync.rebuild_days",),
}
# Every schema file a SCHEMA bundle can be exported from or loaded into.
BUNDLE_COMPATIBLE_MIGRATIONS = tuple(sorted(LAYOUT_COMPATIBLE_MIGRATIONS + tuple(TABLE_REMOVING_MIGRATIONS)
                                            + tuple(TABLE_ADDING_MIGRATIONS)))
# "legacy-034": bundles exported from the retired legacy app; still loadable, no longer written.
SOURCES = ("legacy-034", "health-assist")
MANIFEST = "manifest.json"
CHUNK = 1 << 20
MAX_MANIFEST_BYTES = 64 << 20

_TABLE_NAME = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*$")
_COLUMN_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
_SECRET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SUBJECT_KEY = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_SHA256 = re.compile(r"^[a-f0-9]{64}$")

# What decryption, HMAC, decompression or truncation failures raise while reading.
_READ_ERRORS = (RuntimeError, pyzipper.BadZipFile, ValueError, OSError, EOFError, zlib.error,
                NotImplementedError)


class BundleError(Exception):
    """A bundle problem the user must fix; the message never contains member contents."""


# ---- Passwords --------------------------------------------------------------------------

def read_password(path):
    """Read the bundle password from a file only the owner can access."""
    try:
        info = os.stat(path)
    except OSError as exc:
        raise BundleError(f"password file {path}: {exc.strerror}") from None
    if not stat.S_ISREG(info.st_mode):
        raise BundleError(f"password file {path} is not a regular file")
    if info.st_mode & 0o077:
        raise BundleError(f"password file {path} is accessible by group or others (chmod 600 it)")
    with open(path, "rb") as handle:
        password = handle.read()
    if password.endswith(b"\n"):
        password = password[:-1]
    if password.endswith(b"\r"):
        password = password[:-1]
    if not password:
        raise BundleError(f"password file {path} is empty")
    return password


# ---- Member names -----------------------------------------------------------------------

def check_relative_path(path):
    """Refuse anything that could escape a directory when written out (traversal, absolute,
    drive letters, backslashes, empty or dot segments, control characters)."""
    if not isinstance(path, str) or not path or len(path) > 1024:
        raise BundleError("invalid member path")
    if path.startswith("/") or "\\" in path or ":" in path.split("/")[0]:
        raise BundleError(f"unsafe member path {path!r}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in path):
        raise BundleError("member path contains control characters")
    for part in path.split("/"):
        if part in ("", ".", ".."):
            raise BundleError(f"unsafe member path {path!r}")
    return path


def table_member(name):
    return f"tables/{name}.csv"


# Evidence files and secrets get opaque, sequential member names (files/000001, ...):
# ZIP member names are not encrypted, so real paths and secret names are kept only in the
# encrypted manifest. Table member names are schema names, which are public.

def file_member(index):
    """Member name of the index-th (1-based) file in the manifest."""
    return f"files/{index:06d}"


def secret_member(index):
    """Member name of the index-th (1-based) secret in the manifest."""
    return f"secrets/{index:06d}"


def check_secret_name(name):
    if not isinstance(name, str) or not _SECRET_NAME.match(name):
        raise BundleError(f"invalid secret name {name!r}")
    return name


# ---- Writing ----------------------------------------------------------------------------

class Terminated(BaseException):
    """Raised by the SIGTERM/SIGHUP handler so cleanup runs like on Ctrl-C."""


@contextlib.contextmanager
def _terminate_as_exception():
    def handler(signum, _frame):
        raise Terminated(f"terminated by signal {signum}")
    previous = {}
    for signum in (signal.SIGTERM, signal.SIGHUP):
        previous[signum] = signal.signal(signum, handler)
    try:
        yield
    finally:
        for signum, old in previous.items():
            signal.signal(signum, old)


class BundleWriter:
    """Writes a bundle to '<output>.partial' (O_EXCL, 0600) and renames it on success.

    Use as a context manager; on any exception (including Ctrl-C and SIGTERM) the
    partial file is removed and the exception propagates.
    """

    def __init__(self, output, password, source):
        if source not in SOURCES:
            raise BundleError(f"unknown source {source!r}")
        self.output = output
        self.partial = output + ".partial"
        self.password = password
        self.manifest = {"format": FORMAT, "schema": SCHEMA,
                         "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                         "source": source, "subjects": [], "tables": [], "files": [], "secrets": []}
        self._members = set()

    def __enter__(self):
        if os.path.lexists(self.output):
            raise BundleError(f"output {self.output} already exists; refusing to overwrite")
        self._signals = _terminate_as_exception()
        self._signals.__enter__()
        try:
            fd = os.open(self.partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            self._signals.__exit__(None, None, None)
            raise BundleError(f"{self.partial} exists (another export running, or a stale file to remove)") from None
        self._file = os.fdopen(fd, "w+b")
        self._zip = pyzipper.AESZipFile(self._file, "w", compression=pyzipper.ZIP_DEFLATED,
                                        encryption=pyzipper.WZ_AES, allowZip64=True)
        self._zip.setpassword(self.password)
        self._zip.setencryption(pyzipper.WZ_AES, nbits=256)
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self._finish()
                os.rename(self.partial, self.output)
            else:
                self._abort()
        except BaseException:
            self._abort()
            raise
        finally:
            self._signals.__exit__(None, None, None)
        return False

    def _finish(self):
        data = json.dumps(self.manifest, indent=2, sort_keys=True).encode()
        self._zip.writestr(MANIFEST, data)
        self._zip.close()
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()

    def _abort(self):
        for closer in (getattr(self._zip, "close", None), self._file.close):
            with contextlib.suppress(Exception):
                closer()
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.partial)

    @contextlib.contextmanager
    def member(self, name):
        """Open a member for streaming writes; yields a write(bytes) callable.
        Returns (via the 'result' dict) the sha256 and byte count when closed."""
        if name in self._members or name == MANIFEST:
            raise BundleError(f"duplicate member {name}")
        self._members.add(name)
        digest = hashlib.sha256()
        result = {"bytes": 0}
        with self._zip.open(name, "w", force_zip64=True) as handle:
            def write(data):
                data = bytes(data)
                digest.update(data)
                result["bytes"] += len(data)
                handle.write(data)
            yield write, result
        result["sha256"] = digest.hexdigest()

    def add_table(self, name, columns, rows, write_csv):
        """Stream one table: write_csv(write) must emit the CSV (with header)."""
        member = table_member(name)
        with self.member(member) as (write, result):
            write_csv(write)
        self.manifest["tables"].append({"name": name, "columns": list(columns), "rows": rows,
                                        "member": member, "sha256": result["sha256"],
                                        "bytes": result["bytes"]})

    def add_file(self, relative_path, source_path):
        check_relative_path(relative_path)
        member = file_member(len(self.manifest["files"]) + 1)
        with self.member(member) as (write, result), open(source_path, "rb") as handle:
            while chunk := handle.read(CHUNK):
                write(chunk)
        self.manifest["files"].append({"path": relative_path, "member": member,
                                       "sha256": result["sha256"], "bytes": result["bytes"]})

    def add_secret(self, name, source_path):
        check_secret_name(name)
        member = secret_member(len(self.manifest["secrets"]) + 1)
        with self.member(member) as (write, result), open(source_path, "rb") as handle:
            while chunk := handle.read(CHUNK):
                write(chunk)
        self.manifest["secrets"].append({"name": name, "member": member,
                                         "sha256": result["sha256"], "bytes": result["bytes"]})


# ---- Reading and verification ------------------------------------------------------------

def _open_error(exc):
    text = str(exc)
    if isinstance(exc, RuntimeError) and "password" in text.lower():
        return BundleError("wrong password (or the bundle is not encrypted with it)")
    return BundleError(f"bundle is corrupt or tampered with ({type(exc).__name__})")


class BundleReader:
    """Opens a bundle read-only and validates its manifest structure (not the hashes;
    call verify() for that)."""

    def __init__(self, path, password):
        self.path = path
        try:
            self._zip = pyzipper.AESZipFile(path, "r")
        except (OSError, pyzipper.BadZipFile) as exc:
            raise BundleError(f"cannot open bundle {path}: {type(exc).__name__}") from None
        self._zip.setpassword(password)
        self.manifest = self._read_manifest()

    def close(self):
        self._zip.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def _read_manifest(self):
        names = self._zip.namelist()
        if len(names) != len(set(names)):
            raise BundleError("bundle contains duplicate member names")
        if MANIFEST not in names:
            raise BundleError("bundle has no manifest.json")
        info = self._zip.getinfo(MANIFEST)
        if info.file_size > MAX_MANIFEST_BYTES:
            raise BundleError("manifest.json is too large")
        if not info.flag_bits & 0x1:
            raise BundleError("manifest.json is not encrypted")
        try:
            with self._zip.open(MANIFEST) as handle:
                data = handle.read(MAX_MANIFEST_BYTES + 1)
        except _READ_ERRORS as exc:
            raise _open_error(exc) from None
        try:
            manifest = json.loads(data)
        except ValueError:
            raise BundleError("manifest.json is not valid JSON") from None
        _check_manifest(manifest)
        return manifest

    def expected_members(self):
        """member name -> (sha256, bytes) for every member the manifest declares."""
        expected = {}
        for section in ("tables", "files", "secrets"):
            for entry in self.manifest[section]:
                if entry["member"] in expected:
                    raise BundleError(f"manifest lists member {entry['member']} twice")
                expected[entry["member"]] = (entry["sha256"], entry["bytes"])
        return expected

    def verify(self):
        """Check member set, encryption, sizes and SHA-256 of every member."""
        expected = self.expected_members()
        actual = set(self._zip.namelist()) - {MANIFEST}
        if actual - set(expected):
            raise BundleError(f"bundle contains {len(actual - set(expected))} member(s) not in the manifest")
        if set(expected) - actual:
            missing = sorted(set(expected) - actual)[0]
            raise BundleError(f"bundle is missing member {missing}")
        for name, (sha256, size) in expected.items():
            info = self._zip.getinfo(name)
            if not info.flag_bits & 0x1:
                raise BundleError(f"member {name} is not encrypted")
            if info.file_size != size:
                raise BundleError(f"member {name} size does not match the manifest")
            digest, count = hashlib.sha256(), 0
            with self.open_member(name) as handle:
                while chunk := handle.read(CHUNK):
                    digest.update(chunk)
                    count += len(chunk)
            if count != size or digest.hexdigest() != sha256:
                raise BundleError(f"member {name} does not match its manifest hash")
        return self.manifest

    @contextlib.contextmanager
    def open_member(self, name):
        """Stream a member; decryption and HMAC errors surface as BundleError."""
        try:
            with self._zip.open(name) as handle:
                yield _GuardedReader(handle)
        except _READ_ERRORS as exc:
            raise _open_error(exc) from None

    def stream_member(self, name, expected_sha256, expected_bytes):
        """Yield the member's chunks and fail at the end if size or hash differ."""
        digest, count = hashlib.sha256(), 0
        with self.open_member(name) as handle:
            while chunk := handle.read(CHUNK):
                digest.update(chunk)
                count += len(chunk)
                yield chunk
        if count != expected_bytes or digest.hexdigest() != expected_sha256:
            raise BundleError(f"member {name} does not match its manifest hash")


class _GuardedReader:
    def __init__(self, handle):
        self._handle = handle

    def read(self, size=-1):
        try:
            return self._handle.read(size)
        except _READ_ERRORS as exc:
            raise _open_error(exc) from None


def _require(condition, message):
    if not condition:
        raise BundleError(f"invalid manifest: {message}")


def _check_entry(entry, keys):
    _require(isinstance(entry, dict) and set(entry) == set(keys), f"entry keys must be {sorted(keys)}")
    _require(isinstance(entry["sha256"], str) and _SHA256.match(entry["sha256"]), "bad sha256")
    _require(isinstance(entry["bytes"], int) and entry["bytes"] >= 0, "bad byte count")


def _check_manifest(manifest):
    _require(isinstance(manifest, dict), "not an object")
    _require(set(manifest) == {"format", "schema", "created_at", "source", "subjects",
                               "tables", "files", "secrets"}, "unexpected top-level keys")
    _require(manifest["format"] == FORMAT, f"format is not {FORMAT}")
    _require(manifest["schema"] == SCHEMA, f"schema is not {SCHEMA}")
    _require(manifest["source"] in SOURCES, "unknown source")
    _require(isinstance(manifest["created_at"], str), "created_at")
    _require(isinstance(manifest["subjects"], list)
             and all(isinstance(s, str) and _SUBJECT_KEY.match(s) for s in manifest["subjects"])
             and len(set(manifest["subjects"])) == len(manifest["subjects"]), "subjects")
    for key in ("tables", "files", "secrets"):
        _require(isinstance(manifest[key], list), key)
    names = set()
    for entry in manifest["tables"]:
        _check_entry(entry, ("name", "columns", "rows", "member", "sha256", "bytes"))
        _require(isinstance(entry["name"], str) and _TABLE_NAME.match(entry["name"]), "table name")
        _require(entry["name"] not in names, f"table {entry['name']} listed twice")
        names.add(entry["name"])
        _require(entry["member"] == table_member(entry["name"]), "table member name")
        _require(isinstance(entry["columns"], list) and entry["columns"]
                 and all(isinstance(c, str) and _COLUMN_NAME.match(c) for c in entry["columns"])
                 and len(set(entry["columns"])) == len(entry["columns"]), f"columns of {entry['name']}")
        _require(isinstance(entry["rows"], int) and entry["rows"] >= 0, "row count")
    paths = set()
    for index, entry in enumerate(manifest["files"], 1):
        _check_entry(entry, ("path", "member", "sha256", "bytes"))
        _require(entry["member"] == file_member(index), "file member name")
        try:
            check_relative_path(entry["path"])
        except BundleError as exc:
            raise BundleError(f"invalid manifest: {exc}") from None
        _require(entry["path"] not in paths, "file listed twice")
        paths.add(entry["path"])
    secrets = set()
    for index, entry in enumerate(manifest["secrets"], 1):
        _check_entry(entry, ("name", "member", "sha256", "bytes"))
        _require(entry["member"] == secret_member(index), "secret member name")
        try:
            check_secret_name(entry["name"])
        except BundleError as exc:
            raise BundleError(f"invalid manifest: {exc}") from None
        _require(entry["name"] not in secrets, "secret listed twice")
        secrets.add(entry["name"])


def summary_lines(manifest):
    """Human summary: counts only, never contents."""
    lines = [f"format {manifest['format']}, schema {manifest['schema']}, source {manifest['source']}, "
             f"created {manifest['created_at']}",
             f"subjects: {', '.join(manifest['subjects']) or '-'}",
             f"tables: {len(manifest['tables'])}, rows: {sum(t['rows'] for t in manifest['tables'])}"]
    width = max((len(t["name"]) for t in manifest["tables"]), default=0)
    for table in manifest["tables"]:
        lines.append(f"  {table['name']:<{width}}  {table['rows']:>10}")
    lines.append(f"files: {len(manifest['files'])} ({sum(f['bytes'] for f in manifest['files'])} bytes)")
    lines.append(f"secrets: {len(manifest['secrets'])}")
    return lines
