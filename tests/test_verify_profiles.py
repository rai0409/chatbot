"""Required tests stay in the normal profiles."""
from types import SimpleNamespace

import pytest

from tools.verify_profiles import REQUIRED, Selection


def collect(profile, nodes):
    items = [SimpleNamespace(nodeid=node) for node in nodes]
    moved = []
    hook = SimpleNamespace(pytest_deselected=lambda items: moved.extend(items))
    selection = Selection(profile)
    selection.pytest_collection_modifyitems(SimpleNamespace(hook=hook), items)
    return selection, [item.nodeid for item in items], [item.nodeid for item in moved]


def test_selection_preserves_near_matches():
    other = REQUIRED[0] + "_different"
    for profile, expected in (("product", REQUIRED), ("stage8", REQUIRED[:1])):
        selection, kept, moved = collect(profile, [*expected, other])
        assert kept == [*expected, other] and not moved
        assert not selection.complete()


def test_missing_duplicate_ids_are_failures():
    for nodes in (REQUIRED[1:], (*REQUIRED, REQUIRED[0])):
        with pytest.raises(pytest.UsageError):
            collect("product", nodes)
    with pytest.raises(pytest.UsageError):
        collect("stage8", REQUIRED)


@pytest.mark.parametrize("fault", ["none", "skip", "omit", "repeat", "xfail"])
def test_requires_every_phase_once(fault):
    selection, kept, moved = collect("product", REQUIRED)
    assert tuple(kept) == REQUIRED and not moved
    for node in REQUIRED:
        for phase in ("setup", "call", "teardown"):
            target = node == REQUIRED[0] and phase == "call"
            report = SimpleNamespace(nodeid=node, when=phase, passed=not (target and fault == "skip"))
            if target and fault == "xfail":
                report.wasxfail = "unexpected"
            if not target or fault != "omit":
                selection.pytest_runtest_logreport(report)
            if target and fault == "repeat":
                selection.pytest_runtest_logreport(report)
    assert selection.complete() is (fault == "none")
