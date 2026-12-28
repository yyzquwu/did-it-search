"""Run with each build on PYTHONPATH and compare the JSON lines by seed (POSIX)."""

import importlib
import json
import random
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from diditsearch.agent import diagnose_search
from diditsearch.explain import explain

search = importlib.import_module("diditsearch.explain")


def make_tree(root, seed):
    rng = random.Random(seed)
    inner = root / "inner"
    (inner / ".git").mkdir(parents=True)
    (root / ".ignore").write_text("/inner/decoy\n")
    (inner / ".gitignore").write_text("cache*/\nwide*\n")
    (inner / "decoy").write_bytes(b"needle")
    (inner / "binary").write_bytes(b"needle\0")
    for i in range(40):
        (inner / f"cache-generated-directory-with-a-long-name-{i}").mkdir()

    # Interleave a nested repository with runs of direct children.
    nested = inner / f"f{rng.randrange(65):02}-nested"
    (nested / ".git").mkdir(parents=True)
    (nested / ".gitignore").write_text("wide*\n")
    for parent in (inner, nested):
        for i in range(rng.choice([0, 12, 60])):
            (parent / f"wide-generated-sibling-with-a-long-name-{i}").write_bytes(b"needle")

    files = [inner / f"f{i:02}" for i in range(rng.randint(10, 65))]
    files.extend(nested / f"n{i:02}" for i in range(rng.randint(1, 12)))
    if seed % 2 == 0:
        for i in range(rng.randint(1, 20)):
            (inner / ("a" * 45 + f"\t{i}")).write_bytes(b"other")
    if seed % 3 == 0:
        files.extend(inner / f"z-{i:03}-dense-long-name.txt" for i in range(90))

    hit = rng.choice([p for p in files if p.parent == nested] if seed % 4 < 2 else files)
    for file in files:
        file.write_bytes(b"needle" if file == hit else b"other")
    return hit.relative_to(root).as_posix(), rng.choice([1800, 4000, 16000]), rng.choice([10, 20, 64])


if __name__ == "__main__":
    for seed in range(1000):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            hit, output, processes = make_tree(root, seed)
            with patch.multiple(search, _ARG_LIMIT=1200, _GLOB_LIMIT=1600,
                                _OUTPUT_LIMIT=output, _PROCESS_LIMIT=processes):
                report = explain("needle", root / "inner")
                agent = diagnose_search(root, "needle", "inner")
            assert report["status"] in ("matched", "partial"), (seed, report)
            assert agent["status"] in ("matched", "partial"), (seed, agent)
            assert agent["matching_paths"] == ([hit] if agent["status"] == "matched" else []), seed
            print(json.dumps([seed, report["status"], agent["status"]]), flush=True)
