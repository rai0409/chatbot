"""Fast CI check for the installed environment and execution paths."""
import ast
import importlib.util
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def forbidden(source):
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            if any(alias.name.split(".")[0] == "chromadb" for alias in node.names):
                return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "chromadb":
            return True
        if isinstance(node, ast.Attribute) and node.attr in {"PersistentClient", "EphemeralClient"}:
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.lower() in {"chromadb", "chroma"}:
            return True
    return False


def test_qdrant_only():
    assert importlib.util.find_spec("chromadb") is None
    assert importlib.util.find_spec("qdrant_client") is not None
    paths = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
    for name in paths:
        path = ROOT / name
        if not path.is_file():
            continue
        if (path.name.startswith("requirements") or name.startswith("constraints/")) and name.endswith(".txt"):
            assert not re.search(r"(?im)^\s*chromadb\b", path.read_text()), name
        if path.suffix == ".py" and path.relative_to(ROOT).parts[0] in {
            "rag_core", "webapi", "tools", "eval", "scripts", "config.py"
        }:
            assert not forbidden(path.read_text()), name


def test_detector():
    assert forbidden("from chromadb.api import Client")
    assert forbidden("import chromadb as db")
    assert forbidden("db.PersistentClient()")
    assert not forbidden("# import chromadb\nkey = 'CHROMA_COLLECTION'")


def test_retired_entrypoints():
    import sys

    for args in (["bash", "tools/verify_all.sh", "--legacy-chroma"],
                 [sys.executable, "-m", "tools.verify_profiles", "legacy"],
                 [sys.executable, "scripts/scale_benchmark.py", "all", "--work", "unused", "--backend", "chroma"],
                 [sys.executable, "tools/eval_product_pipeline_jagov.py", "--backend", "chroma"]):
        result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=20)
        assert result.returncode in (1, 2) and ("usage:" in result.stderr or "unsupported option" in result.stderr)
        if "--backend" in args:
            assert "invalid choice" in result.stderr
