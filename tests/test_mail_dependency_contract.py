"""Verify the CPU wheel dependency closure against the CI locks."""
from importlib import metadata
from pathlib import Path

import torch
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]


def pins(filename):
    result = {}
    for line in (ROOT / filename).read_text().replace("\\\n", " ").splitlines():
        if "==" in line and not line.startswith("#"):
            spec, *hashes = line.split()
            name, version = spec.split("==")
            result[canonicalize_name(name)] = (version, set(hashes))
    return result


def test_cpu_dependency_closure():
    base = pins("requirements.lock.txt")
    additions = pins("requirements-mail-eval.lock.txt")
    cpu = pins("requirements-mail-torch.lock.txt")
    embedding = pins("requirements-embedding.lock.txt")
    assert len(additions) == 23
    assert "lightgbm" not in (base | additions | cpu | embedding)
    assert {"python-dateutil", "six", "scikit-learn"} <= additions.keys()
    assert {"filelock", "fsspec"} <= cpu.keys()
    assert not (base.keys() & additions.keys() or cpu.keys() & (base.keys() | additions.keys()))
    installed = base | additions | cpu
    for name, (version, _) in installed.items():
        assert metadata.version(name) == version
    pending = ["torch"]
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        for value in metadata.requires(name) or ():
            req = Requirement(value)
            if req.marker and not req.marker.evaluate({"extra": ""}):
                continue
            dep = canonicalize_name(req.name)
            assert installed[dep][0] in req.specifier
            pending.append(dep)
    assert visited - base.keys() - additions.keys() == cpu.keys()
    for name in cpu:
        assert cpu[name] == embedding[name]
    assert torch.__version__ == "2.14.1+cpu"
    assert torch.version.cuda is None
    assert torch.tensor([2.0], device="cpu").square().item() == 4.0
