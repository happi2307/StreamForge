"""Terraform compares archive hashes, so a rebuild must be byte-identical."""

from __future__ import annotations

import os
from pathlib import Path
from zipfile import ZipFile

from scripts import package_lambdas


def _build(root: Path, name: str, stamp: int, mode: int) -> bytes:
    source = root / name
    for relative in ("handler.py", "numpy/core.py", "numpy/Zlib.py", "bin/f2py", "numpy.dist-info/RECORD", "numpy.dist-info/METADATA"):
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        # Scripts and RECORD name the interpreter, which differs by machine.
        path.write_text(name if relative.endswith(("f2py", "RECORD")) else relative)
        path.chmod(mode)
        os.utime(path, (stamp, stamp))
    output = root / f"{name}.zip"
    with ZipFile(output, "w") as archive:
        package_lambdas.add_tree(archive, source)
    return output.read_bytes()


def test_the_same_source_builds_the_same_archive(tmp_path) -> None:
    first = _build(tmp_path, "laptop", 1_700_000_000, 0o600)
    assert first == _build(tmp_path, "runner", 1_800_000_000, 0o755)
    with ZipFile(tmp_path / "laptop.zip") as archive:
        assert archive.namelist() == ["handler.py", "numpy.dist-info/METADATA", "numpy/Zlib.py", "numpy/core.py"]
