"""MAGENT_MCP_RELAY is a test-isolation law, not a preference: a real serve
with the relay on would drive the developer's REAL stealthy CLI."""

from __future__ import annotations

from magent import env as env_mod
from tests.unit import _env_pin_scan


class TestTheRelayIsOffUnderTest:
    def test_the_suite_pins_the_relay_off(self):
        assert env_mod.get_env().mcp_relay is False

    def test_every_boost_pin_is_followed_by_its_relay_twin(self):
        result = _env_pin_scan.scan("MAGENT_MCP_RELAY")
        assert _env_pin_scan.missing_sentinels(result) == [], (
            "these files should carry an explicit-env boost pin -- has the "
            "pin's shape drifted, or was a file removed?"
        )
        assert result.violations == (), (
            "these boost pins are not followed, two lines down (after the "
            "node-sync pin), by a MAGENT_MCP_RELAY off pin of the same shape "
            "(a real serve there would drive the real stealthy CLI): "
            + ", ".join(result.violations)
        )
