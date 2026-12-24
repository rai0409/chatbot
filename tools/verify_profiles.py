"""Run the product, Stage 8 or Chroma compatibility selection with exact node IDs."""
from __future__ import annotations

import os
import sys
from collections import Counter

import pytest

LEGACY = (
    "tests/test_stage8_additions.py::test_migration_copies_vectors_without_reembedding",
    "tests/test_infra_hardening_20261127.py::test_store_does_not_import_chromadb_until_a_chroma_client_is_needed",
    "tests/test_retrieval_batching.py::test_get_vectorstore_reuses_client_and_reset_clears",
)


class Selection:
    def __init__(self, profile):
        self.profile = profile
        self.expected = LEGACY[:1] if profile == "stage8" else LEGACY
        self.phases = Counter()
        self.collected = False
        self.failed = False

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        moved = [item for item in items if item.nodeid in LEGACY]
        if Counter(item.nodeid for item in moved) != Counter(self.expected):
            raise pytest.UsageError("Chroma compatibility test IDs changed or duplicated")
        if self.profile == "legacy":
            if len(items) != len(moved):
                raise pytest.UsageError("Only the three compatibility tests may run here")
        else:
            items[:] = [item for item in items if item.nodeid not in LEGACY]
            config.hook.pytest_deselected(items=moved)
        self.collected = True

    def pytest_runtest_logreport(self, report):
        if self.profile == "legacy":
            self.phases[report.nodeid, report.when] += 1
            if not report.passed or hasattr(report, "wasxfail"):
                self.failed = True

    def complete(self):
        if self.profile != "legacy":
            return self.collected
        required = Counter((node, phase) for node in LEGACY for phase in ("setup", "call", "teardown"))
        return self.collected and not self.failed and self.phases == required


def main(args):
    if not args or args[0] not in {"product", "stage8", "legacy"}:
        raise SystemExit("usage: python -m tools.verify_profiles product|stage8|legacy [pytest options]")
    profile, *options = args
    if profile == "legacy":
        options.extend(LEGACY)
        os.environ["CI_FAIL_ON_UNEXPECTED_SKIP"] = "1"
    elif profile == "stage8":
        options.append("tests/test_stage8_additions.py")
    selection = Selection(profile)
    result = pytest.main(options, plugins=[selection])
    if result:
        return int(result)
    if not selection.complete():
        print("Incomplete test selection or compatibility phases", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
