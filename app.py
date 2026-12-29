#!/usr/bin/env python3
"""SSH Terminal Studio - GUI SSH manager with an embedded animated terminal.

    python app.py                     # launch the GUI
    python app.py --profiles my.json  # custom profile store
    python app.py --connect "Lab box" # open a session for a profile on start
    python app.py --mcp-stdio         # bridge for MCP clients (started by them)
"""
from __future__ import annotations

import argparse
import os
import sys

from sshman.config import ProfileStore
from sshman.ui import App

APP_NAME = "SSH Terminal Studio"


def data_dir() -> str:
    """Where profiles, known hosts and logs live. From source: next to
    app.py. Packaged (.exe): %APPDATA%/SSH Terminal Studio, because a one-file
    executable runs from a temporary folder that is wiped on exit."""
    if getattr(sys, "frozen", False):
        base = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), ".config")
        path = os.path.join(base, APP_NAME)
        os.makedirs(path, exist_ok=True)
        return path
    return os.path.dirname(os.path.abspath(__file__))


def main(argv=None) -> int:
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        try:   # own taskbar group/icon instead of the generic python one
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SSHTerminalStudio.App")
        except Exception:
            pass
    if getattr(sys, "frozen", False) and sys.platform.startswith("linux"):
        # the package's own libraries are not for programs started from here
        os.environ.pop("LD_LIBRARY_PATH", None)
        before = os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
        if before:
            os.environ["LD_LIBRARY_PATH"] = before
        if not os.path.exists("/etc/fonts/fonts.conf"):
            # a system without any font setup: use the fonts packed with the app
            conf = os.path.join(sys._MEIPASS, "fonts.conf")
            with open(conf, "w", encoding="utf-8") as fh:
                fh.write(f'<?xml version="1.0"?><fontconfig><dir>{sys._MEIPASS}/sshman/assets/fonts</dir>'
                         f'<cachedir>{sys._MEIPASS}</cachedir></fontconfig>')
            os.environ.setdefault("FONTCONFIG_FILE", conf)
    home = data_dir()
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--profiles", default=os.path.join(home, "profiles.json"),
                        help="path to the profile JSON store (default: profiles.json)")
    parser.add_argument("--known-hosts", default=os.path.join(home, "known_hosts.json"),
                        help="path to the SSH known-host fingerprint file")
    parser.add_argument("--connect", help="name of a profile to open on startup")
    parser.add_argument("--font-size", type=int, default=None,
                        help="terminal font size for this run (default: the saved setting)")
    parser.add_argument("--mcp-stdio", action="store_true",
                        help="connect an MCP client on stdin/stdout to the running app")
    args = parser.parse_args(argv)

    if args.mcp_stdio:
        from sshman.mcp_server import run_stdio
        return run_stdio(args.profiles)

    store = ProfileStore(args.profiles)
    app = App(store, known_hosts=args.known_hosts)
    if args.font_size:
        # set before any --connect so the first terminal opens at that size
        app.settings["font_size"] = max(8, min(20, args.font_size))
        app.store.settings = dict(app.settings)
        for term in app.terminals.values():
            term.set_font_size(app.settings["font_size"], app.settings.get("font", "auto"))
    if args.connect:
        match = next((p for p in store.profiles
                      if p.name.lower() == args.connect.lower()), None)
        if match:
            app.connect(match.id)
        else:
            print(f"no profile named {args.connect!r}", file=sys.stderr)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
