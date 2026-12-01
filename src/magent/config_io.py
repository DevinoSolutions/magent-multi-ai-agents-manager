"""Raw-dict config I/O: the round-tripping read and the ONE safe write.

The config editor and ``projects.py`` read the config as a raw dict (so keys
the typed loader does not model survive a read-modify-write) and write it back
through ``save``: validated by a round trip through ``load_config`` on a
throwaway copy, the current file copied to ``~/.magent/backups`` (newest 20
per config file kept), then written to a sibling temp file, fsynced and
swapped in with one ``os.replace`` -- so a crash mid-write leaves the old
config, never half of the new one. Lint rule MD011 keeps every save call in
the modules allowed to make one.

``locked`` is the read-modify-write guard: threads of one process queue on a
``threading.Lock`` first, then the file lock ``~/.magent/config.lock`` is
taken with a bounded wait, so two API requests (or a cli and the daemon)
racing over the config serialise instead of one being refused.

Stdlib + ``config`` + ``fsutil`` + ``lockfile`` only; never prints or exits (the
cli module of the same name wraps these for the editor's exit-on-error style).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from magent.config import SCHEMA_VERSION, load_config, migrate_config_text
from magent.fsutil import REPLACE_RETRIES as REPLACE_RETRIES
from magent.fsutil import REPLACE_SLEEP_S as REPLACE_SLEEP_S
from magent.fsutil import replace_retrying
from magent.lockfile import LockHeld, persistent_lock

if TYPE_CHECKING:
    from collections.abc import Generator

BACKUP_KEEP = 20
# Fixed-width, so a lexical sort of the names is a sort by time.
BACKUP_STAMP = "%Y%m%dT%H%M%S%f"
BACKUP_TICK = timedelta(microseconds=1)
LOCK_NAME = "config"
# How long one writer waits for another process's config lock before giving
# up with ``LockHeld``. Far longer than one validate + backup + write; a
# writer still waiting after this is behind a hung process and says so.
LOCK_WAIT_S = 2.0

# Threads of ONE process (serve's request handlers) queue here first, so two
# concurrent API writes wait on a cheap lock instead of polling the file lock
# against each other -- the same shape as ``nodes.map_lock``.
_WRITE_LOCK = threading.Lock()


class ConfigWriteError(ValueError):
    """The new content would not load as a config; nothing was written."""


def backups_dir() -> Path:
    """``~/.magent/backups``, resolved per call (a redirected HOME moves it)."""
    return Path.home() / ".magent" / "backups"


def load_raw(path: Path) -> dict[str, object]:
    """The config file as a raw dict. ``FileNotFoundError`` when absent,
    ``ValueError`` when it is not JSON, ``TypeError`` when it is JSON but
    not an object."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"Config at {path} is not a JSON object")
    return data


def validate_text(text: str) -> str | None:
    """``None`` when TEXT would load as a valid config, else the reason it
    would not. Runs against a throwaway copy: ``load_config`` reads a path.

    Known limit: ``load_config`` prints its non-fatal warnings (an unknown
    key, an old schema version) to stderr, so a validation inside ``serve``
    writes them to the daemon's stderr rather than to the API caller."""
    with tempfile.TemporaryDirectory(prefix="magent-cfgcheck-") as td:
        probe = Path(td) / "config.json"
        probe.write_text(text, encoding="utf-8")
        try:
            load_config(str(probe))
        except (ValueError, OSError) as e:
            return str(e)
    return None


def backup_prefix(path: Path) -> str:
    """``config-<hash8>-``: the backup file prefix for one config file, so
    the backups of an alternate ``--config`` file and the default one keep
    separate retention counts instead of evicting each other."""
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:8]
    return f"config-{digest}-"


def _newest_stamp(folder: Path, prefix: str) -> datetime | None:
    """The stamp of PREFIX's newest backup in FOLDER, None when it has none
    (a name that does not parse as a stamp is not one of ours)."""
    newest: datetime | None = None
    for p in folder.glob(f"{prefix}*Z.json"):
        with contextlib.suppress(ValueError):
            stamp = p.name[len(prefix) : -len("Z.json")]
            at = datetime.strptime(stamp, BACKUP_STAMP).replace(tzinfo=timezone.utc)
            if newest is None or at > newest:
                newest = at
    return newest


def backup(path: Path, *, keep: int = BACKUP_KEEP) -> Path | None:
    """Copy the current config to ``backups/<prefix><UTC stamp>Z.json`` and
    drop all but the newest ``keep`` of that config's backups. None when
    there is no file to back up yet.

    Never overwrites a backup: the stamp is stepped 1 µs past the newest one
    already there (Windows' clock can return one microsecond twice, and a
    clock stepped back would sort a new backup before an old one), and the
    file is created exclusively, stepping again if another process took the
    name first. So two backups in one tick still sort in the order they were
    made."""
    if not path.exists():
        return None
    folder = backups_dir()
    folder.mkdir(parents=True, exist_ok=True)
    prefix = backup_prefix(path)
    content = path.read_bytes()
    at = datetime.now(timezone.utc)
    newest = _newest_stamp(folder, prefix)
    if newest is not None and at <= newest:
        at = newest + BACKUP_TICK
    while True:
        dest = folder / f"{prefix}{at.strftime(BACKUP_STAMP)}Z.json"
        try:
            with dest.open("xb") as fh:
                fh.write(content)
        except FileExistsError:
            at += BACKUP_TICK
        else:
            break
    for old in sorted(folder.glob(f"{prefix}*.json"))[:-keep]:
        with contextlib.suppress(OSError):
            old.unlink()
    return dest


def write_atomic(path: Path, data: dict[str, object]) -> None:
    """Write DATA over PATH via a sibling temp file, fsync and one
    ``os.replace`` (retried while a reader holds the file). Sibling, not
    tempdir: ``os.replace`` is only atomic within one filesystem."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        replace_retrying(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def save(
    path: Path,
    data: dict[str, object],
    *,
    validate: bool = True,
    keep_backup: bool = True,
) -> None:
    """THE config write: validate (``ConfigWriteError`` and nothing written
    if it would not load), back up the current file, write atomically. An
    ``OSError`` from the backup or the write propagates; the config is then
    still the old file (the swap is the last step and all-or-nothing)."""
    if validate:
        why = validate_text(json.dumps(data))
        if why is not None:
            raise ConfigWriteError(why)
    if keep_backup:
        backup(path)
    write_atomic(path, data)


@dataclass(frozen=True)
class Migrated:
    """What ``auto_migrate`` did: the schema versions it moved the file
    between, and where the untouched pre-migration copy was kept."""

    from_version: int
    to_version: int
    backup: Path


def premigrate_prefix(path: Path, version: int) -> str:
    """``premigrate-<hash8>-v<N>-``: the name of a pre-migration copy. Not a
    ``config-<hash8>-`` name on purpose, so ``backup``'s keep-the-newest-20
    rotation never evicts it: it is the one copy an older magent can read."""
    return f"premigrate-{backup_prefix(path)[len('config-') :]}v{version}-"


def _file_version(text: str) -> int | None:
    """The ``version`` TEXT declares (absent means 0, as the loader reads
    it), or None when TEXT is not a JSON object with an int version -- the
    loader, not the migration, reports a file like that."""
    try:
        raw = json.loads(text)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    version = raw.get("version", 0)
    if isinstance(version, bool) or not isinstance(version, int):
        return None
    return version


def auto_migrate(path: Path) -> Migrated | None:
    """Bring an old-schema config at PATH up to ``SCHEMA_VERSION`` the way
    ``magent config migrate`` does (under the lock, validated, atomic),
    first copying the file as it stands to ``backups/premigrate-...json``.
    None when there is nothing to do: no file, a file already current (or
    from a newer magent), or one the loader would have to report anyway.

    Raises ``LockHeld`` when another writer keeps the config, ``ValueError``
    (``ConfigError``/``ConfigWriteError``) when the migrated file still would
    not load -- nothing is written then -- and ``OSError`` from the copy or
    the write, after which the config is still the old file."""
    if not path.exists():
        return None
    version = _file_version(path.read_text(encoding="utf-8"))
    if version is None or version >= SCHEMA_VERSION:
        return None
    with locked():
        content = path.read_bytes()
        # Re-read under the lock: another magent may have migrated it while
        # this one waited.
        version = _file_version(content.decode("utf-8"))
        if version is None or version >= SCHEMA_VERSION:
            return None
        raw, _changed = migrate_config_text(content.decode("utf-8"))
        why = validate_text(json.dumps(raw))
        if why is not None:
            raise ConfigWriteError(why)
        kept = _copy_exclusive(backups_dir(), premigrate_prefix(path, version), content)
        save(path, raw, validate=False)
    return Migrated(from_version=version, to_version=SCHEMA_VERSION, backup=kept)


def _copy_exclusive(folder: Path, prefix: str, content: bytes) -> Path:
    """Write CONTENT to a new ``FOLDER/<prefix><UTC stamp>Z.json``, never
    over an existing file (stepping the stamp 1 µs on a clash)."""
    folder.mkdir(parents=True, exist_ok=True)
    at = datetime.now(timezone.utc)
    while True:
        dest = folder / f"{prefix}{at.strftime(BACKUP_STAMP)}Z.json"
        try:
            with dest.open("xb") as fh:
                fh.write(content)
        except FileExistsError:
            at += BACKUP_TICK
        else:
            return dest


@contextlib.contextmanager
def locked(wait_s: float | None = None) -> Generator[None, None, None]:
    """Hold the config exclusively across threads AND processes for one
    read-modify-write, waiting up to ``wait_s`` (default ``LOCK_WAIT_S``) in
    all for it. Raises ``lockfile.LockHeld`` when it stays taken. The file
    lock is ``~/.magent/config.lock``, a persistent sidecar that is never
    deleted (``lockfile.persistent_lock``), so a waiter can never lock a file
    the holder is about to unlink.

    NOT reentrant: a nested ``locked()`` on the same thread waits ``wait_s``
    on the thread lock and then raises ``LockHeld``. Never nest it; do one
    read-modify-write per hold."""
    if wait_s is None:
        wait_s = LOCK_WAIT_S
    deadline = time.monotonic() + wait_s
    if not _WRITE_LOCK.acquire(timeout=max(wait_s, 0.0)):
        raise LockHeld("the config is held by another writer in this process")
    try:
        remaining = max(deadline - time.monotonic(), 0.0)
        with persistent_lock(LOCK_NAME, wait_s=remaining):
            yield
    finally:
        _WRITE_LOCK.release()
