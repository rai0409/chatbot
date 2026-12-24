"""Check required Qdrant tests in the product and Stage 8 profiles."""
from __future__ import annotations

import sys
from collections import Counter

import pytest

REQUIRED = (
    "tests/test_stage8_additions.py::test_qdrant_persists_vectors_without_reembedding",
    "tests/test_infra_hardening_20261127.py::test_store_uses_only_qdrant",
    "tests/test_retrieval_batching.py::test_get_vectorstore_reuses_client_and_reset_clears",
)


class Selection:
    def __init__(self, profile):
        self.profile = profile
        self.expected = REQUIRED[:1] if profile == "stage8" else REQUIRED
        self.phases = Counter()
        self.collected = False
        self.failed = False

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        selected = [item for item in items if item.nodeid in REQUIRED]
        if Counter(item.nodeid for item in selected) != Counter(self.expected):
            raise pytest.UsageError("Qdrant test IDs changed or duplicated")
        self.collected = True

    def pytest_runtest_logreport(self, report):
        if report.nodeid in self.expected:
            self.phases[report.nodeid, report.when] += 1
            if not report.passed or hasattr(report, "wasxfail"):
                self.failed = True

    def complete(self):
        required = Counter((node, phase) for node in self.expected for phase in ("setup", "call", "teardown"))
        return self.collected and not self.failed and self.phases == required


def main(args):
    if not args or args[0] not in {"product", "stage8"}:
        raise SystemExit("usage: python -m tools.verify_profiles product|stage8 [pytest options]")
    profile, *options = args
    if profile == "stage8":
        options.append("tests/test_stage8_additions.py")
    selection = Selection(profile)
    result = pytest.main(options, plugins=[selection])
    if result:
        return int(result)
    if not selection.complete():
        print("Incomplete test selection or Qdrant phases", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
