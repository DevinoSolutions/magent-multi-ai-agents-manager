"""Unit-tier fixtures (the repo-wide ones live in tests/conftest.py)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from magent import upload_server

if TYPE_CHECKING:
    from collections.abc import Callable

# The supervisors `run_server` starts on daemon threads that nothing ever joins.
# Each one's first pass runs before any wait.
_SERVE_SUPERVISORS = ("_supervise_session_snapshot", "_supervise_psmux_priority")


def _inert(name: str) -> Callable[..., None]:
    """A stand-in supervisor that returns at once and touches nothing.

    One distinct function per name, so a wiring test that picks a thread out by
    ``target is upload_server.<name>`` can still tell the two apart.
    """

    def _supervisor(*_args: object, **_kwargs: object) -> None:
        return None

    _supervisor.__name__ = f"inert{name}"
    return _supervisor


@pytest.fixture(autouse=True)
def _no_real_serve_supervisors(monkeypatch: pytest.MonkeyPatch) -> None:
    """No unit test lets a real serve supervisor thread outlive its HOME redirect.

    A test that calls the real ``run_server`` starts daemon threads that are
    never joined, so a sweep can finish AFTER teardown has restored HOME and
    ``nodes.NODES_DIR``: measured with a 0.3 s sweep, 3 of 3 snapshot sweeps
    landed after their test and overwrote the REAL
    ``~/.magent/nodes/local/sessions.json`` (neither tripwire guard sees a
    thread). So the names ``run_server`` looks up are inert for every unit
    test, and a test cannot forget.

    This patches the MODULE attribute, which is the name ``run_server``
    resolves. A test that exercises a supervisor's real body imports it BY
    VALUE (``from magent.upload_server import _supervise_session_snapshot``),
    which is bound at collection, before this fixture runs.
    """
    for name in _SERVE_SUPERVISORS:
        monkeypatch.setattr(upload_server, name, _inert(name))
