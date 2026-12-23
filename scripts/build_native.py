"""Build the optional host-specific directory reader. Run once per machine."""

import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4


def main():
    if sys.platform not in {"darwin", "linux"}:
        raise SystemExit("The optional reader requires macOS or Linux.")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from hbdata.native import available, build_path, private

    source, target = build_path()
    for path in (target.parent.parent, target.parent):
        path.mkdir(exist_ok=True, mode=0o700)
        if not private(path, True):
            raise SystemExit(f"Unsafe build directory {path}")
    if not target.exists():
        staged = target.with_name(f"build-{uuid4().hex}.so")
        mode = "-dynamiclib" if sys.platform == "darwin" else "-shared"
        subprocess.run(
            [
                "cc",
                "-std=c11",
                "-O3",
                "-Wall",
                "-Wextra",
                "-fPIC",
                "-pthread",
                mode,
                str(source),
                "-o",
                str(staged),
            ],
            check=True,
        )
        os.chmod(staged, 0o500)
        os.replace(staged, target)
    if not available():
        raise SystemExit("Native reader disabled or could not be loaded.")
    print(target)


if __name__ == "__main__":
    main()
