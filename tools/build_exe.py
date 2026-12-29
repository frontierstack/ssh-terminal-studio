"""Build a standalone Windows executable with PyInstaller.

    python -m pip install pyinstaller
    python tools/build_exe.py            # -> dist/SSH Terminal Studio.exe

The result is one file with Python and every dependency inside; it runs on
machines without Python. Data (profiles, known hosts, logs) is kept in
%APPDATA%/SSH Terminal Studio.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "SSH Terminal Studio"


def main() -> int:
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        print("PyInstaller is not installed: python -m pip install pyinstaller")
        return 1
    sep = ";" if os.name == "nt" else ":"
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", NAME,
        "--icon", os.path.join(ROOT, "sshman", "assets", "app.ico"),
        "--add-data", f"{os.path.join(ROOT, 'sshman', 'assets')}{sep}sshman/assets",
        "--distpath", os.path.join(ROOT, "dist"),
        "--workpath", os.path.join(ROOT, "build"),
        "--specpath", os.path.join(ROOT, "build"),
        # not used by the app; keeps the file smaller
        "--exclude-module", "pytest", "--exclude-module", "numpy",
        "--exclude-module", "matplotlib", "--exclude-module", "IPython",
        os.path.join(ROOT, "app.py"),
    ]
    print(" ".join(f'"{c}"' if " " in c else c for c in cmd))
    result = subprocess.call(cmd, cwd=ROOT)
    if result != 0:
        return result
    exe = os.path.join(ROOT, "dist", NAME + (".exe" if os.name == "nt" else ""))
    print(f"\nbuilt {exe} ({os.path.getsize(exe) / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
