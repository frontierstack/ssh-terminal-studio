"""Build a standalone executable with PyInstaller, for the system it runs on.

    python -m pip install pyinstaller
    python tools/build_exe.py            # -> dist/SSH Terminal Studio.exe

The result is one file with Python and every dependency inside; it runs on
machines without Python. Data (profiles, known hosts, logs) is kept in
%APPDATA%/SSH Terminal Studio, on Linux in ~/.config/SSH Terminal Studio.

On Linux the result is dist/ssh-terminal-studio. It works on systems with the same
or a newer glibc than the Python it is built with. The DejaVu fonts of the build
machine are packed in, for systems that have no usable font.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NAME = "SSH Terminal Studio" if os.name == "nt" else "ssh-terminal-studio"
FONTS = "/usr/share/fonts/truetype/dejavu"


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
    if os.name != "nt":
        cmd[-1:-1] = ["--hidden-import", "PIL._tkinter_finder"]
        for file in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf", "DejaVuSansMono.ttf", "DejaVuSansMono-Bold.ttf"):
            if not os.path.exists(os.path.join(FONTS, file)):
                print(f"{file} is missing: install fonts-dejavu-core")
                return 1
            cmd[-1:-1] = ["--add-data", f"{os.path.join(FONTS, file)}:sshman/assets/fonts"]
    print(" ".join(f'"{c}"' if " " in c else c for c in cmd))
    if os.name != "nt":
        # the compiler's libraries are on every desktop; this machine's copies
        # would tie the result to systems as new as this one
        make = [sys.executable, "-m", "PyInstaller.utils.cliutils.makespec"]
        skip = {"--noconfirm", "--clean", "-m", "PyInstaller", sys.executable}
        args, drop = [], False
        for arg in cmd:
            if drop or arg in ("--distpath", "--workpath"):
                drop = not drop
            elif arg not in skip:
                args.append(arg)
        if subprocess.call(make + args, cwd=ROOT):
            return 1
        spec = os.path.join(ROOT, "build", NAME + ".spec")
        with open(spec, encoding="utf-8") as fh:
            text = fh.read()
        with open(spec, "w", encoding="utf-8") as fh:
            fh.write(text.replace("pyz = PYZ(", "a.binaries = [b for b in a.binaries if not "
                                  "b[0].startswith(('libstdc++', 'libgcc_s'))]\npyz = PYZ(", 1))
        cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--distpath", os.path.join(ROOT, "dist"),
               "--workpath", os.path.join(ROOT, "build"), spec]
    result = subprocess.call(cmd, cwd=ROOT)
    if result != 0:
        return result
    exe = os.path.join(ROOT, "dist", NAME + (".exe" if os.name == "nt" else ""))
    print(f"\nbuilt {exe} ({os.path.getsize(exe) / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
