"""Opt-in managed-store fixture. No global free-space override or real policy changes."""

import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def managed_volume(monkeypatch):
    from hbdata import backup, governance
    from hbdata.catalog import GiB

    lab = Path(__file__).resolve().parents[1] / ".lab"
    assert not lab.is_symlink()

    def register(root: Path):
        # Only a never-used test directory is eligible. Outside this directory
        # every call observes the real volume, even during an injected test.
        assert root.parent == lab and not root.exists() and not root.is_symlink()
        if os.environ.get("HBDATA_TEST_REAL_VOLUME") == "1":
            return
        real = shutil.disk_usage(lab.parent)
        if real.free >= 101 * GiB:
            return
        if real.free < GiB:
            pytest.fail("Less than 1 GiB free; refusing to create synthetic storage fixtures.")

        def usage(path):
            result = shutil.disk_usage(path)
            if Path(path).resolve().is_relative_to(root):
                return result._replace(free=result.free + 128 * GiB, total=result.total + 128 * GiB)
            return result

        for module in (backup, governance):
            monkeypatch.setattr(module, "shutil", SimpleNamespace(disk_usage=usage))

    return register
