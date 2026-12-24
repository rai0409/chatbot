"""The product and compatibility invocations form an exact partition."""
from types import SimpleNamespace

import pytest

from tools.verify_profiles import LEGACY, Selection


def collect(profile, nodes):
    items = [SimpleNamespace(nodeid=node) for node in nodes]
    moved = []
    hook = SimpleNamespace(pytest_deselected=lambda items: moved.extend(items))
    selection = Selection(profile)
    selection.pytest_collection_modifyitems(SimpleNamespace(hook=hook), items)
    return selection, [item.nodeid for item in items], [item.nodeid for item in moved]


def test_exact_partition_preserves_near_matches():
    other = LEGACY[0] + "_different"
    for profile, expected in (("product", LEGACY), ("stage8", LEGACY[:1])):
        selection, kept, moved = collect(profile, [*expected, other])
        assert kept == [other] and tuple(moved) == expected
        assert selection.complete()


def test_missing_duplicate_and_extra_are_failures():
    for nodes in (LEGACY[1:], (*LEGACY, LEGACY[0]), (*LEGACY, "other")):
        with pytest.raises(pytest.UsageError):
            collect("legacy", nodes)
    with pytest.raises(pytest.UsageError):
        collect("product", LEGACY[1:])


@pytest.mark.parametrize("fault", ["none", "skip", "omit", "repeat", "xfail"])
def test_requires_every_phase_once(fault):
    selection, kept, moved = collect("legacy", LEGACY)
    assert tuple(kept) == LEGACY and not moved
    for node in LEGACY:
        for phase in ("setup", "call", "teardown"):
            target = node == LEGACY[0] and phase == "call"
            report = SimpleNamespace(nodeid=node, when=phase, passed=not (target and fault == "skip"))
            if target and fault == "xfail":
                report.wasxfail = "unexpected"
            if not target or fault != "omit":
                selection.pytest_runtest_logreport(report)
            if target and fault == "repeat":
                selection.pytest_runtest_logreport(report)
    assert selection.complete() is (fault == "none")
