"""MAGENT_MCP_RELAY is a test-isolation law, not a preference: a real serve
with the relay on would drive the developer's REAL stealthy CLI."""

from __future__ import annotations

import re
from pathlib import Path

from magent import env as env_mod

_TESTS = Path(__file__).resolve().parents[1]
# Files that are ABOUT the psmux boost and flip it on purpose.
_ABOUT_THE_BOOST = {"test_psmux_boost.py"}
_BOOST_PIN = re.compile(r"MAGENT_PSMUX_BOOST\"\]?\s*(?:=|,)\s*\"0\"")
_RELAY_PIN = re.compile(r"MAGENT_MCP_RELAY\"\]?\s*(?:=|,)\s*\"0\"")


class TestTheRelayIsOffUnderTest:
    def test_the_suite_pins_the_relay_off(self):
        assert env_mod.MagentEnv().mcp_relay is False

    def test_the_default_outside_the_suite_is_on(self, monkeypatch):
        monkeypatch.delenv("MAGENT_MCP_RELAY", raising=False)
        assert env_mod.MagentEnv().mcp_relay is True

    def test_every_child_env_that_pins_the_boost_pins_the_relay(self):
        missing = []
        for path in sorted(_TESTS.rglob("*.py")):
            if path.name in _ABOUT_THE_BOOST or path.name == Path(__file__).name:
                continue
            text = path.read_text(encoding="utf-8")
            boost = len(_BOOST_PIN.findall(text))
            if boost and len(_RELAY_PIN.findall(text)) < boost:
                missing.append(str(path.relative_to(_TESTS)))
        assert missing == [], (
            "set MAGENT_MCP_RELAY=0 next to MAGENT_PSMUX_BOOST=0 in: "
            + ", ".join(missing)
        )
