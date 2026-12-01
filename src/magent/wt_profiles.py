"""Per-project Windows Terminal tab icons, shipped as a magent-owned profile fragment.

Windows Terminal has no per-tab icon flag. The icon in a tab, in the tab-switcher
and in the jump list is the icon of the PROFILE the tab was opened with, and
magent passes no ``-p`` today, so every magent tab wears the default profile's
``>_``. The fix that stays inside Windows Terminal's own extension point is a
JSON *fragment*: WT reads every ``*.json`` under
``%LOCALAPPDATA%\\Microsoft\\Windows Terminal\\Fragments\\<app>\\`` and merges its
``profiles`` into the user's. magent owns the ``magent`` folder there
completely -- one ``magent.json`` plus one icon file per project beside it --
and a launch opens each tab with ``-p "magent: <project>"``.

Two things Windows Terminal does with a fragment shape the rest (measured on
1.25):

  * A RUNNING Terminal never sees a fragment written after it started: ``-p``
    then silently opens the default profile. It re-reads its fragments when
    ``settings.json`` changes, so after a sync that changed the fragment (or
    left a needed profile unloaded) magent bumps that file's modification time
    -- ``os.utime`` only, the bytes are never touched -- and waits, bounded by
    ``RELOAD_WAIT_S``, for the stub below to appear. ``-p`` is passed only for
    a profile the running Terminal has confirmed. With no Terminal running
    there is nothing to wait for: a cold start loads the fragment first.
  * Loading a fragment makes Windows Terminal record a stub per profile in
    ``settings.json`` (``profiles.list``, ``"source": "magent"``), which it
    never removes. magent removes the stubs of profiles it dropped -- evicted
    at ``MAX_PROFILES``, or every one on ``remove`` -- through ``wt_keys``'s
    writer (backup, strict JSON only, atomic). A file with comments is left
    alone and ``magent terminal icons`` says so.

The icon for a project is, first match wins:

  1. the project's ``icon`` in the config (relative to the project, or absolute);
  2. a logo the repository already ships (a favicon, an app icon) -- PNG or ICO,
     validated by magic bytes and capped in size, found with a bounded number of
     stat calls;
  3. a generated badge: the project's own tab colour with its initial on it,
     drawn by ``magent.icons`` (stroke font, so it stays crisp at high DPI).

Four laws:

  * Never the reason a launch fails. Every write is guarded; a failure is logged
    and the spawn simply passes no ``-p`` -- the tab opens with the default icon,
    exactly as before this module existed.
  * ``-p`` only for a profile that is on disk. ``profile_for`` reads the fragment
    the spawn site is about to rely on and answers None for anything it does not
    list, so no tab is ever opened against a profile Windows Terminal cannot find.
  * Icon files are named by their CONTENT, so a changed logo is a new path and
    Windows Terminal cannot serve a cached old one; an unchanged one is not
    rewritten, which keeps the sync cheap enough to run on every launch.
  * The fragment is MERGED, not replaced: an attach to a host adds its sessions'
    profiles beside the ones a local launch wrote, and the oldest fall off at
    ``MAX_PROFILES``. Windows Terminal dropping a profile out from under an open
    tab would be worse than a stale hidden profile. An entry keeps its place in
    the file until its content changes, so re-syncing an unchanged window is a
    no-op on disk (bytes and mtime) however many other profiles sit beside it.
  * A launch pays for the fragment at most once. Callers hand ``sync`` every
    window of a phase in ONE call; a held lock costs one bounded wait
    (``LOCK_WAIT_S``) and then ``begin_launch``'s flag keeps every later sync of
    that launch from waiting again. Logo discovery is cached by (path, size,
    mtime) in a sidecar, so an unchanged logo costs a ``stat`` -- never a read,
    which on a cloud-synced file would hydrate it on every launch.

A bare relative ``icon`` in a fragment profile resolves against the fragment's
own folder from Windows Terminal 1.24; older versions honour only web URLs there.

This module is a leaf: stdlib + ``magent.env`` + ``magent.icons`` + ``magent.log``
+ ``magent.lockfile`` + ``magent.wt_keys`` (+ ``magent.procs`` in-body) only, no
cli import. ``fragments_root`` is THE seam for the folder, ``settings_path``
for Windows Terminal's settings.json and ``terminal_running`` for the process
check; ``tests/conftest.py`` replaces all three for every test, so no test can
write into a real Fragments folder or touch a real settings.json.
"""

from __future__ import annotations

import colorsys
import contextlib
import hashlib
import json
import os
import re
import stat
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path

from magent import icons, wt_keys
from magent.lockfile import LockHeld, persistent_lock
from magent.log import get_logger

APP_NAME = "magent"
FRAGMENT_FILE = "magent.json"
PROFILE_PREFIX = "magent: "
# Keeps the per-project profiles out of Windows Terminal's new-tab menu: they
# exist only to carry an icon for a tab magent opens itself. Verified live on
# Windows Terminal 1.25: `wt -p "<name>"` opens a hidden profile.
HIDE_PROFILES = True
# The ``source`` Windows Terminal writes on a stub for one of our profiles: the
# fragment FOLDER's name.
STUB_SOURCE = APP_NAME
TERMINAL_IMAGE = "WindowsTerminal.exe"
# How long a spawn waits for a running Terminal to load a changed fragment
# before it gives up on the icon (and passes no ``-p``), and how often it looks.
RELOAD_WAIT_S = 3.0
RELOAD_POLL_S = 0.1
MAX_PROFILES = 256
MAX_ICON_BYTES = 1_000_000
BADGE_PX = 48
LOCK_NAME = "wt-profiles"
# Not ``*.json``: Windows Terminal reads every .json in the folder as a fragment.
ICON_CACHE_FILE = "icon-cache.dat"
MAX_CACHE_ENTRIES = 512
LOCK_WAIT_S = 1.0
# Bumped when render_badge's output changes, so a stored badge is redrawn.
BADGE_VERSION = "1"

SOURCE_CONFIG = "config"
SOURCE_DISCOVERED = "discovered"
SOURCE_GENERATED = "generated"
_SOURCE_TAGS = {
    SOURCE_CONFIG: "cfg",
    SOURCE_DISCOVERED: "auto",
    SOURCE_GENERATED: "gen",
}
_TAG_SOURCES = {tag: source for source, tag in _SOURCE_TAGS.items()}

# Where a repository keeps a logo, in the order they are tried. Relative to the
# project directory, so the whole probe is len(this) stat calls per project.
DISCOVERY_CANDIDATES: tuple[str, ...] = (
    "favicon.ico",
    "favicon.png",
    "public/favicon.ico",
    "public/favicon.png",
    "public/icon.png",
    "public/logo.png",
    "app/favicon.ico",
    "app/icon.png",
    "src/app/favicon.ico",
    "src/app/icon.png",
    "static/favicon.ico",
    "static/favicon.png",
    "src/favicon.ico",
    "src/favicon.png",
    "assets/favicon.ico",
    "assets/favicon.png",
    "assets/icon.ico",
    "assets/icon.png",
    "assets/logo.png",
    "src/assets/icon.png",
    "src/assets/logo.png",
    "resources/icon.png",
    "build/icon.ico",
    "build/icon.png",
    "icon.ico",
    "icon.png",
    "logo.png",
)

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_ICO_MAGIC = b"\x00\x00\x01\x00"
_MIN_PIXELS = 16
_MAX_ICO_IMAGES = 256
_MAX_PIXELS = 2048
# A wide banner squeezed into a 16px tab is unreadable; only a roughly square
# discovered logo is used. An explicitly configured icon is never judged on shape.
_MAX_ASPECT = 2.0
_UNSAFE_NAME_CHARS = re.compile(r'[;"\x00-\x1f]')
_SLUG_CHARS = re.compile(r"[^A-Za-z0-9_-]+")
_REPLACE_ATTEMPTS = 3
_REPLACE_RETRY_S = 0.05
_PRUNED_SUFFIXES = frozenset({".png", ".ico", ".tmp"})
# Everything magent writes into its folder: the manifest, the sidecar, and the
# files ``_prune`` owns by suffix. ``remove`` deletes exactly this and no more.
_OWNED_NAMES = frozenset({FRAGMENT_FILE, ICON_CACHE_FILE})


@dataclass
class _LaunchState:
    """What one launch learned that its later syncs and spawns must honour
    (``begin_launch`` starts it afresh).

    ``lock_lost``: a sync found the lock held; later syncs skip instead of
    waiting again. ``reload_lost``: a running Terminal did not load the fragment
    within ``RELOAD_WAIT_S``; later syncs do not wait again. ``unloaded``:
    profile names the running Terminal has not confirmed -- ``profile_for``
    answers None for them, so their tabs open without ``-p``.
    """

    lock_lost: bool = False
    reload_lost: bool = False
    unloaded: set[str] = field(default_factory=set)


_launch = _LaunchState()


def settings_path() -> Path | None:
    """Windows Terminal's settings.json, or None when there is none.

    THE seam for that file (``tests/conftest.py`` answers None for every test):
    the same locator ``magent terminal install`` uses."""
    return wt_keys.find_settings()


def terminal_running() -> bool:
    """Whether a Windows Terminal process is running now. A process list we
    could not read counts as "not running": that is how magent behaved before
    it looked, and a cold start loads the fragment by itself.

    THE seam for the check (``tests/conftest.py`` answers False for every test).
    """
    from magent.procs import count_processes  # in-body: a Toolhelp walk

    return (count_processes(TERMINAL_IMAGE) or 0) > 0


def fragments_root() -> Path | None:
    """``%LOCALAPPDATA%\\Microsoft\\Windows Terminal\\Fragments``, or None where
    LOCALAPPDATA is unset (every non-Windows host).

    THE seam, in the same sense as ``wt_keys.candidate_paths``: tests patch this
    function and nothing else resolves the folder. The None is load-bearing --
    ``env.localappdata_dir()`` answers ``Path('')`` off Windows, and building a
    path from that would WRITE relative to the working directory.
    """
    from magent.env import localappdata_dir

    local = localappdata_dir()
    if local == Path():
        return None
    return local / "Microsoft" / "Windows Terminal" / "Fragments"


def fragment_dir() -> Path | None:
    root = fragments_root()
    return None if root is None else root / APP_NAME


def enabled() -> bool:
    """Whether ``MAGENT_WT_ICONS`` permits any of this. Same degradation
    doctrine as ``psmux.boost_enabled``: an environment that fails to validate
    must not take a launch down over a cosmetic feature."""
    from pydantic import ValidationError

    from magent.env import get_env

    try:
        return get_env().wt_icons
    except ValidationError:
        return True


def begin_launch() -> None:
    """Start a launch with a clean slate: a lock found held, or a Terminal that
    did not reload, during an earlier launch in this process (the interactive
    menu runs several) must not mute this one."""
    _launch.lock_lost = False
    _launch.reload_lost = False
    _launch.unloaded.clear()


def profile_name(key: str) -> str:
    """The Windows Terminal profile name for a window key (a psmux session name,
    an attach sid, or a plain window title).

    ``;`` is Windows Terminal's own command separator on its command line and a
    ``"`` would end the quoted ``-p`` value early, so neither survives. A key
    the mapping CHANGED also gets a short hash of the original appended, so
    ``a;b``, ``a"b`` and a real ``a_b`` stay three profiles instead of silently
    sharing one (and one icon). An untouched key keeps its plain name. The same
    mapping runs on write and on lookup, which is all stability needs.
    """
    clean = _UNSAFE_NAME_CHARS.sub("_", key).strip()
    if clean == key and clean:
        return PROFILE_PREFIX + clean
    digest = hashlib.sha1(  # reason: a disambiguating suffix, not security
        key.encode("utf-8", errors="replace")
    ).hexdigest()[:6]
    return f"{PROFILE_PREFIX}{clean or 'project'}-{digest}"


def _entry_key(key: str) -> str:
    return profile_name(key)[len(PROFILE_PREFIX) :]


def derived_color(key: str) -> str:
    """A stable ``#rrggbb`` for a key that has no configured colour (a remote
    session, whose colour lives in the host's config and not in the attach
    payload). Same hue-from-hash idea as the config's tab colour, none of its
    collision bookkeeping."""
    digest = hashlib.sha256(key.encode("utf-8", errors="replace")).digest()
    hue = int.from_bytes(digest[0:4], "big") / 0xFFFFFFFF
    sat = 0.55 + (digest[4] / 255) * 0.35
    light = 0.40 + (digest[5] / 255) * 0.25
    r, g, b = colorsys.hls_to_rgb(hue, light, sat)
    return f"#{int(r * 255):02x}{int(g * 255):02x}{int(b * 255):02x}"


@dataclass(frozen=True)
class IconSpec:
    """What one window's profile is built from.

    ``key`` is the window's identity (what ``profile_for`` is later asked for);
    ``label`` is the name the generated badge takes its initial from;
    ``project_dir`` is where to look for a repository logo (None for a project
    that lives on another machine); ``icon`` is the config's explicit path.
    ``only_if_missing`` is for a spec that is a guess about a window another
    source already described (an attach sid that equals a local project's
    window name): it never replaces or re-colours an existing profile, so the
    two writers cannot take turns changing the same tab's icon.
    """

    key: str
    label: str
    color: str | None = None
    project_dir: Path | None = None
    icon: str | None = None
    only_if_missing: bool = False


@dataclass(frozen=True)
class FragmentProfile:
    """One profile as read back from the fragment on disk."""

    key: str
    name: str
    icon: str
    source: str


@dataclass(frozen=True)
class SyncResult:
    """What a ``sync`` did. ``error`` is set when anything failed -- the caller
    logs/prints it and carries on; nothing here ever raises into a launch."""

    directory: Path | None
    profiles: tuple[FragmentProfile, ...] = ()
    changed: bool = False
    error: str | None = None
    skipped: str | None = None
    # Profile names this sync pushed out of the fragment (``MAX_PROFILES``).
    dropped: tuple[str, ...] = ()


# --- icon sources -------------------------------------------------------------


def _png_ok(data: bytes) -> tuple[int, int] | None:
    """``(width, height)`` of a PNG that is whole enough to draw, else None:
    a well-formed IHDR up front and an IEND chunk at the end. A download cut
    short keeps its magic and its IHDR, which is how it used to pass."""
    if len(data) < 33 or data[8:16] != b"\x00\x00\x00\rIHDR":
        return None
    end = data.rfind(b"IEND")
    if end < 33 or len(data) - end < 8:
        return None
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _ico_ok(data: bytes) -> bool:
    """An ICO whose directory is sane and whose every image lies inside the file."""
    if len(data) < 6:
        return False
    count = struct.unpack("<H", data[4:6])[0]
    table_end = 6 + 16 * count
    if not 1 <= count <= _MAX_ICO_IMAGES or table_end > len(data):
        return False
    for i in range(count):
        size, offset = struct.unpack("<II", data[6 + 16 * i + 8 : 6 + 16 * i + 16])
        if size == 0 or offset < table_end or offset + size > len(data):
            return False
    return True


def _classify(data: bytes, *, require_square: bool) -> str | None:
    """``"png"``/``"ico"`` for bytes Windows Terminal can draw as an icon, else
    None. Magic bytes, never the file's extension: a ``favicon.ico`` that is
    really an SVG is the common lie."""
    if data.startswith(_PNG_MAGIC):
        size = _png_ok(data)
        if size is None:
            return None
        width, height = size
        if min(width, height) < _MIN_PIXELS or max(width, height) > _MAX_PIXELS:
            return None
        if require_square and max(width, height) / min(width, height) > _MAX_ASPECT:
            return None
        return "png"
    if data.startswith(_ICO_MAGIC):
        return "ico" if _ico_ok(data) else None
    return None


def _read_icon_file(path: Path, *, require_square: bool) -> tuple[str, bytes] | None:
    """The ``(extension, bytes)`` of an icon file, or None when it is missing,
    too big, unreadable or not an image Windows Terminal draws."""
    try:
        size = path.stat().st_size
        if not 0 < size <= MAX_ICON_BYTES:
            return None
        data = path.read_bytes()
    except (OSError, ValueError):  # ValueError: an embedded NUL in the path
        return None
    ext = _classify(data, require_square=require_square)
    return None if ext is None else (ext, data)


def discover_icon(project_dir: Path) -> tuple[str, bytes] | None:
    """A logo the repository already ships, from ``DISCOVERY_CANDIDATES``."""
    for rel in DISCOVERY_CANDIDATES:
        found = _read_icon_file(project_dir / rel, require_square=True)
        if found is not None:
            return found
    return None


class _IconCache:
    """What was learned about candidate files, keyed by (path, size, mtime_ns).

    A hit answers "is this a usable icon, and what is its content stamp" from a
    ``stat`` alone -- the file is read only when its icon file is not already in
    the fragment. Invalid files are remembered too (an empty extension), so a
    ``favicon.ico`` that is really an SVG is not re-read every launch. Lives in
    a sidecar inside the fragment folder, so it follows ``fragments_root`` (the
    test seam) and ``remove``; best-effort end to end.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._rows: dict[str, list[object]] = {}
        self._dirty = False
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            rows = doc.get("rows") if isinstance(doc, dict) else None
            if isinstance(rows, dict):
                self._rows = {k: v for k, v in rows.items() if isinstance(v, list)}
        except (OSError, ValueError):
            pass

    def get(self, key: str, size: int, mtime_ns: int) -> tuple[str, str] | None:
        """``(ext, stamp)`` (ext ``""`` = known-unusable) or None for a miss."""
        row = self._rows.get(key)
        if (
            row is not None
            and len(row) == 4
            and row[0] == size
            and row[1] == mtime_ns
            and isinstance(row[2], str)
            and isinstance(row[3], str)
        ):
            return row[2], row[3]
        return None

    def put(self, key: str, size: int, mtime_ns: int, ext: str, stamp: str) -> None:
        self._rows.pop(key, None)
        self._rows[key] = [size, mtime_ns, ext, stamp]
        while len(self._rows) > MAX_CACHE_ENTRIES:
            del self._rows[next(iter(self._rows))]
        self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        with contextlib.suppress(OSError, ValueError):
            _atomic_write(self._path, json.dumps({"rows": self._rows}).encode("utf-8"))


def _stamp(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()[:8]  # reason: content name, not security


def _probe(
    path: Path, *, require_square: bool, cache: _IconCache
) -> tuple[str, str, bytes | None] | None:
    """``(ext, stamp, data)`` for a usable icon file, else None. ``data`` is None
    when the cache answered -- the caller reads the file only if it needs the
    bytes, and then checks them against the stamp."""
    try:
        st = path.stat()
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= MAX_ICON_BYTES:
        return None
    key = f"{'sq' if require_square else 'any'}|{path}"
    hit = cache.get(key, st.st_size, st.st_mtime_ns)
    if hit is not None:
        ext, stamp = hit
        return (ext, stamp, None) if ext else None
    found = _read_icon_file(path, require_square=require_square)
    if found is None:
        cache.put(key, st.st_size, st.st_mtime_ns, "", "")
        return None
    ext, data = found
    stamp = _stamp(data)
    cache.put(key, st.st_size, st.st_mtime_ns, ext, stamp)
    return ext, stamp, data


def _configured_path(spec: IconSpec) -> Path | None:
    if not spec.icon:
        return None
    path = Path(spec.icon).expanduser()
    if path.is_absolute():
        return path
    if spec.project_dir is None:
        get_logger("launch").warning(
            "terminal icon: %s is relative but %s has no project directory "
            "(a remote window); using the next source",
            spec.icon,
            spec.key,
        )
        return None
    return spec.project_dir / path


@dataclass(frozen=True)
class _Resolved:
    source: str
    ext: str
    stamp: str
    data: bytes | None  # None = not in hand: read ``path``, or draw the badge
    path: Path | None = None


def _resolve(spec: IconSpec, cache: _IconCache) -> _Resolved:
    """Which source supplies ``spec``'s icon, and a stamp that names its CONTENT."""
    configured = _configured_path(spec)
    if configured is not None:
        found = _probe(configured, require_square=False, cache=cache)
        if found is not None:
            return _Resolved(SOURCE_CONFIG, found[0], found[1], found[2], configured)
        get_logger("launch").warning(
            "terminal icon: %s is not a readable PNG/ICO under %d bytes; "
            "using the next source",
            configured,
            MAX_ICON_BYTES,
        )
    if spec.project_dir is not None:
        for rel in DISCOVERY_CANDIDATES:
            candidate = spec.project_dir / rel
            found = _probe(candidate, require_square=True, cache=cache)
            if found is not None:
                return _Resolved(
                    SOURCE_DISCOVERED, found[0], found[1], found[2], candidate
                )
    return _badge_resolved(spec)


def _badge_resolved(spec: IconSpec) -> _Resolved:
    color = spec.color or derived_color(spec.key)
    glyph = icons.badge_glyph(spec.label)
    stamp = hashlib.sha1(  # reason: content name, not security
        f"{BADGE_VERSION}|{BADGE_PX}|{glyph}|{color}".encode()
    ).hexdigest()[:8]
    return _Resolved(SOURCE_GENERATED, "png", stamp, None)


def _icon_bytes(spec: IconSpec, resolved: _Resolved) -> bytes:
    """The bytes to write for ``resolved``. A file the cache vouched for is read
    now, and refused (ValueError) if it no longer matches the stamp the
    filename was built from."""
    if resolved.source == SOURCE_GENERATED:
        return icons.render_badge(
            spec.label, spec.color or derived_color(spec.key), BADGE_PX
        )
    data = resolved.data
    if data is None and resolved.path is not None:
        data = resolved.path.read_bytes()
        if _stamp(data) != resolved.stamp:
            raise ValueError(f"{resolved.path} changed while it was being read")
    if data is None:
        raise ValueError("no icon bytes")
    return data


def _icon_filename(key: str, resolved: _Resolved) -> str:
    slug = _SLUG_CHARS.sub("-", key).strip("-")[:40] or "project"
    key_hash = hashlib.sha1(key.encode("utf-8", errors="replace")).hexdigest()[
        :6
    ]  # reason: file name, not security
    tag = _SOURCE_TAGS[resolved.source]
    return f"{slug}.{key_hash}.{tag}.{resolved.stamp}.{resolved.ext}"


def _source_of(icon_file: str) -> str:
    parts = icon_file.split(".")
    return _TAG_SOURCES.get(parts[-3], "unknown") if len(parts) >= 5 else "unknown"


# --- the fragment on disk -----------------------------------------------------


def read_fragment(directory: Path | None = None) -> list[FragmentProfile]:
    """The profiles currently in the fragment, oldest first. Never raises: a
    missing, unreadable or foreign-shaped file reads as an empty fragment."""
    directory = directory if directory is not None else fragment_dir()
    if directory is None:
        return []
    try:
        doc = json.loads((directory / FRAGMENT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    entries = doc.get("profiles") if isinstance(doc, dict) else None
    out: list[FragmentProfile] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        name, icon = entry.get("name"), entry.get("icon")
        if (
            isinstance(name, str)
            and isinstance(icon, str)
            and name.startswith(PROFILE_PREFIX)
        ):
            out.append(
                FragmentProfile(
                    key=name[len(PROFILE_PREFIX) :],
                    name=name,
                    icon=icon,
                    source=_source_of(icon),
                )
            )
    return out


def profile_for(key: str) -> str | None:
    """The profile name to open ``key``'s tab with, or None.

    None unless the feature is on AND the fragment on disk lists that profile
    with an icon file that exists AND no running Terminal is still missing it
    (``_launch.unloaded``, set by ``sync``'s reload wait) -- so ``-p`` never
    names a profile Windows Terminal cannot see. Never raises.
    """
    if not enabled():
        return None
    directory = fragment_dir()
    if directory is None:
        return None
    name = profile_name(key)
    if name in _launch.unloaded:
        return None
    for entry in read_fragment(directory):
        if entry.name == name:
            try:
                return name if (directory / entry.icon).is_file() else None
            except OSError:
                return None
    return None


def _manifest_text(profiles: list[FragmentProfile]) -> str:
    body = [
        {
            "name": p.name,
            "commandline": "cmd.exe",
            "icon": p.icon,
            "hidden": HIDE_PROFILES,
        }
        for p in profiles
    ]
    # ensure_ascii (the default): a project named in any script still lands as
    # plain ASCII escapes, so the file is valid UTF-8 whatever the console is.
    return json.dumps({"profiles": body}, indent=2) + "\n"


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, path)
            except PermissionError:
                # Windows Terminal reading the folder holds the file briefly.
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(_REPLACE_RETRY_S)
            else:
                return
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()


def _prune(directory: Path, keep: set[str]) -> None:
    """Delete the icon files (and stray temp files) nothing references. Only
    the suffixes magent writes: a .json it did not name is never touched."""
    try:
        children = list(directory.iterdir())
    except OSError:
        return
    for child in children:
        if child.suffix.lower() in _PRUNED_SUFFIXES and child.name not in keep:
            with contextlib.suppress(OSError):
                child.unlink()


def sync(specs: list[IconSpec], *, setting: bool = True) -> SyncResult:
    """Make the fragment carry a profile for every spec. Never raises.

    Pass every window of a phase in ONE call: the lock, the manifest read and
    the prune are paid once, and a held lock costs a single bounded wait.

    ``setting`` is ``settings.terminalIcons``: False removes magent's fragment
    (the user turned the feature off, so tabs go back to the default icon)
    instead of writing one. ``MAGENT_WT_ICONS=0`` is the process-wide kill
    switch above it and writes -- and removes -- nothing.
    """
    if not enabled():
        return SyncResult(directory=None, skipped="MAGENT_WT_ICONS=0")
    directory = fragment_dir()
    if directory is None:
        return SyncResult(directory=None, skipped="no LOCALAPPDATA")
    if not setting:
        changed = remove()
        if not directory.is_dir():
            # The fragment is gone, so every stub Windows Terminal kept for it
            # is a leftover (a no-op when there are none).
            remove_stubs(None)
        return SyncResult(directory=directory, changed=changed, skipped="disabled")
    if _launch.lock_lost:
        return SyncResult(directory=directory, skipped="fragment locked this launch")
    try:
        with persistent_lock(LOCK_NAME, wait_s=LOCK_WAIT_S):
            result = _sync_locked(directory, specs)
    except LockHeld:
        _launch.lock_lost = True
        return SyncResult(directory=directory, error="another magent is updating it")
    except (OSError, ValueError) as exc:
        get_logger("launch").warning("terminal icons: %s", exc)
        return SyncResult(directory=directory, error=str(exc))
    # Outside the lock: neither step needs the fragment held, and the reload
    # wait must not keep another magent from syncing. Stubs go first: removing
    # them rewrites settings.json, which a running Terminal reloads anyway.
    present = {p.name for p in result.profiles}
    _drop_stale_stubs(present)
    needed = [
        n for n in dict.fromkeys(profile_name(s.key) for s in specs) if n in present
    ]
    await_reload(needed, changed=result.changed)
    return result


def _drop_stale_stubs(present: set[str]) -> None:
    """Remove the stubs of profiles magent dropped: every magent stub whose
    profile the fragment no longer lists -- the ones this sync evicted
    (``SyncResult.dropped``) and any an earlier run could not clean up. A stub
    whose profile is still in the fragment is never touched, and nothing is
    written when there is no such stub."""
    path = settings_path()
    loaded = None if path is None else _loaded_names(path)
    stale = (loaded or set()) - present
    if stale:
        remove_stubs(frozenset(stale))


def _bump_mtime(path: Path) -> None:
    """Make Windows Terminal re-read its settings -- and with them its
    fragments -- by moving settings.json's modification time forward. Only the
    timestamp: the bytes are never opened for writing."""
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, max(time.time_ns(), st.st_mtime_ns + 1)))


def _loaded_names(path: Path) -> set[str] | None:
    """The magent profiles a Windows Terminal has recorded in ``path``, or None
    when the file cannot be read."""
    doc = wt_keys.read_settings_lenient(path)
    return None if doc is None else wt_keys.fragment_stub_names(doc, STUB_SOURCE)


def await_reload(names: list[str], *, changed: bool) -> None:
    """Make sure a running Windows Terminal has loaded the profiles ``names``
    before any tab is opened with them; whatever it has not loaded in time is
    put in ``_launch.unloaded``, where ``profile_for`` refuses it. Never raises.

    Nothing to do when no Terminal is running (a cold start loads the fragment
    first, so ``-p`` is safe) or there is no settings.json to watch. Otherwise,
    when the fragment ``changed`` or a needed profile has no stub yet, the
    settings file's timestamp is bumped and its stubs polled until every needed
    name has one or ``RELOAD_WAIT_S`` runs out. A timeout is remembered for the
    rest of the launch, so N windows cost one wait, not N.
    """
    if not names:
        return
    _launch.unloaded.difference_update(names)
    try:
        if not terminal_running():
            return
        path = settings_path()
        if path is None:
            return
        loaded = _loaded_names(path) or set()
        missing = [n for n in names if n not in loaded]
        if not changed and not missing:
            return
        if missing and _launch.reload_lost:
            _launch.unloaded.update(missing)
            return
        _bump_mtime(path)
        deadline = time.monotonic() + RELOAD_WAIT_S
        while missing and time.monotonic() < deadline:
            time.sleep(RELOAD_POLL_S)
            loaded = _loaded_names(path) or set()
            missing = [n for n in missing if n not in loaded]
    except OSError as exc:
        get_logger("launch").warning(
            "terminal icons: could not make Windows Terminal reload: %s", exc
        )
        _launch.reload_lost = True
        _launch.unloaded.update(names)
        return
    if missing:
        get_logger("launch").warning(
            "terminal icons: Windows Terminal did not load %s within %.0fs; "
            "those tabs open with the default icon",
            ", ".join(missing),
            RELOAD_WAIT_S,
        )
        _launch.reload_lost = True
        _launch.unloaded.update(missing)


@dataclass(frozen=True)
class StubCleanup:
    """What ``remove_stubs`` did. ``error`` set = the stubs were left alone."""

    path: Path | None
    removed: tuple[str, ...] = ()
    backup: Path | None = None
    error: str | None = None


JSONC_REFUSAL = (
    "settings.json has comments or trailing commas, and magent never rewrites "
    "such a file; remove the stubs by hand"
)


def remove_stubs(names: frozenset[str] | None) -> StubCleanup:
    """Remove from settings.json the stubs Windows Terminal kept for magent
    profiles: exactly those with ``"source": "magent"`` and a name in ``names``
    -- every magent stub when ``names`` is None. Nothing else in the file is
    touched. Never raises: a JSONC file or a failed write leaves the stubs
    where they are, logged, and the answer carries the reason.
    """
    path = settings_path()
    if path is None:
        return StubCleanup(path=None)
    try:
        report = wt_keys.remove_fragment_stubs(path, STUB_SOURCE, names)
    except wt_keys.SettingsParseError as exc:
        reason = JSONC_REFUSAL if exc.maybe_jsonc else f"cannot parse it: {exc}"
        get_logger("launch").warning("terminal icons: %s: %s", path, reason)
        return StubCleanup(path=path, error=reason)
    except OSError as exc:
        get_logger("launch").warning(
            "terminal icons: could not remove stubs from %s: %s", path, exc
        )
        return StubCleanup(path=path, error=str(exc))
    return StubCleanup(path=path, removed=tuple(report.removed), backup=report.backup)


@dataclass(frozen=True)
class StubStatus:
    """The magent stubs in settings.json, for ``terminal icons``/``doctor``."""

    path: Path | None
    names: frozenset[str] = frozenset()
    # Stubs of profiles the fragment no longer has; ``magent terminal icons
    # --remove`` clears them unless ``refusal`` says magent will not rewrite
    # the file.
    leftover: frozenset[str] = frozenset()
    refusal: str | None = None


def stub_status() -> StubStatus:
    """Read-only: what settings.json holds for magent. Never raises."""
    path = settings_path()
    if path is None:
        return StubStatus(path=None)
    names = _loaded_names(path)
    if names is None:
        return StubStatus(path=path, refusal="settings.json cannot be read")
    current = {p.name for p in read_fragment()}
    leftover = frozenset(names - current)
    refusal = None
    if leftover:
        try:
            wt_keys.load_settings(path)
        except wt_keys.SettingsParseError as exc:
            refusal = JSONC_REFUSAL if exc.maybe_jsonc else str(exc)
        except OSError as exc:
            refusal = str(exc)
    return StubStatus(
        path=path, names=frozenset(names), leftover=leftover, refusal=refusal
    )


def _apply_spec(
    directory: Path,
    entries: dict[str, FragmentProfile],
    spec: IconSpec,
    cache: _IconCache,
) -> None:
    """Add (or leave alone) ``spec``'s profile in ``entries``, writing its icon
    file if it is not there yet. Raises on a failure it cannot recover from;
    the caller isolates that to this one spec."""
    key = _entry_key(spec.key)
    existing = entries.get(key)
    if spec.only_if_missing and existing is not None:
        with contextlib.suppress(OSError):
            if (directory / existing.icon).is_file():
                return
    resolved = _resolve(spec, cache)
    filename = _icon_filename(spec.key, resolved)
    target = directory / filename
    if not target.is_file():
        try:
            data = _icon_bytes(spec, resolved)
        except (OSError, ValueError) as exc:
            # The chosen source went bad between the probe and the read (a
            # file replaced, a cloud placeholder that will not hydrate):
            # this window gets the badge instead of no icon at all.
            get_logger("launch").warning(
                "terminal icon: %s unusable (%s); drawing a badge", spec.key, exc
            )
            resolved = _badge_resolved(spec)
            filename = _icon_filename(spec.key, resolved)
            target = directory / filename
            data = None if target.is_file() else _icon_bytes(spec, resolved)
        if data is not None:
            _atomic_write(target, data)
    if existing is not None and existing.icon == filename:
        return  # unchanged: it keeps its place, so the manifest bytes stay put
    entries.pop(key, None)  # new or changed: the newest end
    entries[key] = FragmentProfile(
        key=key, name=profile_name(spec.key), icon=filename, source=resolved.source
    )


def _sync_locked(directory: Path, specs: list[IconSpec]) -> SyncResult:
    directory.mkdir(parents=True, exist_ok=True)
    entries = {p.key: p for p in read_fragment(directory)}
    cache = _IconCache(directory / ICON_CACHE_FILE)
    for spec in specs:
        # One bad spec costs that window its icon, not the batch -- and not the
        # files the specs before it already wrote.
        try:
            _apply_spec(directory, entries, spec, cache)
        except (OSError, ValueError) as exc:
            get_logger("launch").warning("terminal icons: %s: %s", spec.key, exc)
    cache.save()
    ordered = list(entries.values())
    profiles = ordered[-MAX_PROFILES:]
    dropped = tuple(p.name for p in ordered[: len(ordered) - len(profiles)])
    text = _manifest_text(profiles).encode("utf-8")
    manifest = directory / FRAGMENT_FILE
    try:
        changed = manifest.read_bytes() != text
    except OSError:
        changed = True
    if changed:
        _atomic_write(manifest, text)
    _prune(directory, {p.icon for p in profiles})
    return SyncResult(
        directory=directory,
        profiles=tuple(profiles),
        changed=changed,
        dropped=dropped,
    )


def _owned(child: Path) -> bool:
    return child.name in _OWNED_NAMES or child.suffix.lower() in _PRUNED_SUFFIXES


def remove() -> bool:
    """Delete what magent wrote into its fragment folder, then the folder.

    True when the folder is gone. Only files magent owns are deleted (the
    manifest, the sidecar, icon files and temp files -- the same set ``_prune``
    manages); anything else in there is somebody else's, so the folder stays
    and this answers False. Under the same lock ``sync`` takes, so it cannot
    pull files out from under a writer; a lock that stays held answers False.
    """
    directory = fragment_dir()
    if directory is None or not directory.is_dir():
        return False
    try:
        with persistent_lock(LOCK_NAME, wait_s=LOCK_WAIT_S):
            for child in directory.iterdir():
                if child.is_file() and _owned(child):
                    child.unlink()
            directory.rmdir()
    except LockHeld:
        get_logger("launch").warning(
            "terminal icons: %s is being updated by another magent", directory
        )
        return False
    except OSError as exc:
        get_logger("launch").warning(
            "terminal icons: could not remove %s: %s", directory, exc
        )
        return False
    return True
