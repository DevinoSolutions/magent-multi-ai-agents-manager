"""The ONE scan behind the reaches-past-HOME pin laws.

Three env vars guard things no HOME redirect contains -- the psmux priority
sweep (by image name), the node sync daemon (real ssh to real machines) and
the MCP relay (the developer's real ``stealthy`` CLI). Every explicit child
``env=`` in this suite turns all three off in ONE contiguous block, always in
this order::

    env["MAGENT_PSMUX_BOOST"] = "0"
    env["MAGENT_NODE_SYNC"] = "0"
    env["MAGENT_MCP_RELAY"] = "0"

The scan is indexed on the boost line. For every non-comment line that assigns
the boost (subscript, ``setenv``, keyword and dict-literal forms alike, and
whatever value it carries), the value must be ``"0"`` and each twin must sit
at its fixed offset below it as the SAME line with only the name swapped. Comparing whole
lines, not per-file counts, is the point: a commented-out twin, a twin moved
to another function, or a boost pin rewritten into a shape the twins no
longer mirror each fail, naming the file and the line.

``tests/conftest.py`` is skipped: its pins sit in separate commented blocks,
and the ``get_env()`` tests prove them. ``_SENTINELS`` are files that must
carry a boost pin, so a drift in the pin's shape fails loudly instead of the
scan silently shrinking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
BOOST = "MAGENT_PSMUX_BOOST"
# The twins, in the order they follow the boost line (offset = index + 1).
TWINS = ("MAGENT_NODE_SYNC", "MAGENT_MCP_RELAY")
# Any assignment of the boost: env["X"] = "v", setenv("X", "v"), update(X="v"),
# and the dict literal {"X": "v"}.
_BOOST_ASSIGN = re.compile(BOOST + r'"?\]?\s*[=,:]\s*"([^"]*)"')
_EXEMPT = {
    # The boost's own tests flip it on purpose; it has no twins to check.
    "test_psmux_boost.py",
    # This module names the pin in prose and in the regex above.
    Path(__file__).name,
}
_SENTINELS = (
    "e2e/test_up.py",
    "dist/test_packaged_serve.py",
)


@dataclass(frozen=True)
class ScanResult:
    scanned: frozenset[str]
    violations: tuple[str, ...]


def scan(twin: str) -> ScanResult:
    """Every boost pin in tests/ and whether ``twin`` sits at its offset."""
    offset = TWINS.index(twin) + 1
    scanned: set[str] = set()
    violations: list[str] = []
    for path in sorted(TESTS.rglob("*.py")):
        if path.name in _EXEMPT or path.name == "conftest.py":
            continue
        lines = path.read_text(encoding="utf-8").splitlines()
        rel = path.relative_to(TESTS).as_posix()
        for i, line in enumerate(lines):
            if line.lstrip().startswith("#"):
                continue
            match = _BOOST_ASSIGN.search(line)
            if match is None:
                continue
            scanned.add(rel)
            where = f"{rel}:{i + 1}"
            if match.group(1) != "0":
                violations.append(f'{where} (the boost pin is not "0")')
                continue
            expected = line.replace(BOOST, twin)
            j = i + offset
            actual = lines[j] if j < len(lines) else None
            if actual != expected:
                violations.append(
                    f"{where} (want {expected.strip()!r} at line {j + 1})"
                )
    return ScanResult(frozenset(scanned), tuple(violations))


def missing_sentinels(result: ScanResult) -> list[str]:
    return [s for s in _SENTINELS if s not in result.scanned]
