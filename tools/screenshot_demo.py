"""Render the real GUI and save PNG screenshots for visual review.

    python tools/screenshot_demo.py [--open]

Without --open it exits after writing shots/ ... . With --open the window stays
up so you can interact with it. Uses made-up profiles in a temporary folder, never
your own profiles.json, so the images are safe to share.
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tkinter as tk

from sshman import mcp_ui
from sshman.config import Profile, ProfileStore
from sshman.ui import App

DEMO = (
    b"\x1b[1;38;5;75mSSH Terminal Studio\x1b[0m   \x1b[38;5;120mdemo session\x1b[0m\r\n"
    b"\x1b[38;5;250m+----------------------------+--------+-----------+\r\n"
    b"\x1b[1;38;5;250mHost                       Port   Status      \x1b[0m\r\n"
    b"\x1b[38;5;250m+----------------------------+--------+-----------+\r\n"
    b"\x1b[38;5;120mprod.example.com           2222   connected   \x1b[0m\r\n"
    b"\x1b[38;5;203mlab.internal               22     timeout     \x1b[0m\r\n"
    b"\x1b[38;5;100mweb1                       2201   idle        \x1b[0m\r\n"
    b"\x1b[38;5;250m+----------------------------+--------+-----------+\r\n"
    b"\x1b[33m\xe2\x80\xba \x1b[0m\x1b[38;5;250mwhoami\x1b[0m\r\n"
    b"\x1b[38;5;120mdemo\x1b[0m  (\x1b[1mbold\x1b[0m, \x1b[4munderlined\x1b[0m, "
    b"\x1b[7mreverse\x1b[0m)\r\n"
)


def window_shot(root: tk.Tk):
    """Grab the window's own pixels via Win32 PrintWindow.

    Screen scraping (ImageGrab) only sees what is on top: any other open window
    paints over the app and the screenshot is wrong. PrintWindow asks the window
    to render itself into a memory DC, so the shot is clean regardless of what
    covers it on the desktop.
    """
    import ctypes

    from PIL import Image

    user32 = ctypes.windll.user32
    gdi = ctypes.windll.gdi32

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint32),
            ("biWidth", ctypes.c_int32),
            ("biHeight", ctypes.c_int32),
            ("biPlanes", ctypes.c_uint16),
            ("biBitCount", ctypes.c_uint16),
            ("biCompression", ctypes.c_uint32),
            ("biSizeImage", ctypes.c_uint32),
            ("biXPelsPerMeter", ctypes.c_int32),
            ("biYPelsPerMeter", ctypes.c_int32),
            ("biClrUsed", ctypes.c_uint32),
            ("biClrImportant", ctypes.c_uint32),
        ]

    w, h = root.winfo_width(), root.winfo_height()
    if w < 2 or h < 2:
        raise RuntimeError("window is not sized yet")

    hdc = gdi.CreateCompatibleDC(0)
    info = BITMAPINFO()
    info.biSize = ctypes.sizeof(BITMAPINFO)
    info.biWidth = w
    info.biHeight = -h  # top-down rows
    info.biPlanes = 1
    info.biBitCount = 32
    bits = ctypes.c_void_p()
    bmp = gdi.CreateDIBSection(hdc, ctypes.byref(info), 0, ctypes.byref(bits), None, 0)
    if not bmp or not bits:
        gdi.DeleteDC(hdc)
        raise RuntimeError("CreateDIBSection failed")
    previous = gdi.SelectObject(hdc, bmp)
    try:
        if not user32.PrintWindow(root.winfo_id(), hdc, 2):
            raise RuntimeError("PrintWindow failed")
        raw = ctypes.string_at(bits, w * h * 4)
    finally:
        gdi.SelectObject(hdc, previous)
        gdi.DeleteObject(bmp)
        gdi.DeleteDC(hdc)

    # the DIB is BGRA; PIL reads it as RGBA, so swap the two colour channels
    r, g, b, _a = Image.frombytes("RGBA", (w, h), raw).split()
    return Image.merge("RGB", (b, g, r))


def main() -> None:
    keep_open = "--open" in sys.argv
    os.makedirs("shots", exist_ok=True)
    data = tempfile.mkdtemp(prefix="sts-demo-")
    store = ProfileStore(os.path.join(data, "profiles.json"))
    for profile in list(store.profiles):
        store.delete(profile.id)
    for profile in (
        Profile(name="Local shell", type="local", work_dir=os.path.abspath(os.sep), tags=["demo"], favorite=True,
                accent="#3dd68c", quick_commands=["ls", "help", "date"]),
        Profile(name="Production web", host="prod.example.com", user="deploy", tags=["prod"], accent="#4f9cff"),
        Profile(name="Database", host="db.example.com", user="admin", tags=["prod"], accent="#a78bfa"),
        Profile(name="Lab box", host="lab.example.com", port=2222, user="demo", tags=["lab"], accent="#f5a524"),
    ):
        store.add(profile)
    root = tk.Tk()
    app = App(store, root=root, known_hosts=os.path.join(data, "known_hosts.json"))
    root.geometry("1280x800")
    if app.sidebar_collapsed:      # shots are always expanded first, then collapsed
        app.toggle_sidebar()

    local = next((p for p in store.profiles if p.type == "local"), store.profiles[0])
    app.connect(local.id)

    # wait for the widget to be sized, then inject scripted output
    for _ in range(60):
        root.update()
        if app.active and app.terminals[app.active].width:
            break
        time.sleep(0.05)

    term = app.terminals.get(app.active)
    if term:
        for i in range(40):
            term.feed(f"scrollback line {i:03d}\r\n".encode())
        term.feed(b"\x1b[2J\x1b[H" + DEMO)
        root.update()
        time.sleep(0.4)
        image = term.snapshot()
        if image:
            image.save(os.path.join("shots", "terminal.png"))
            print(f"saved shots/terminal.png  {image.size}")

    root.update_idletasks()
    root.update()

    def grab(name: str) -> None:
        root.update_idletasks()
        root.update()
        try:
            shot = window_shot(root)
            shot.save(os.path.join("shots", name))
            print(f"saved shots/{name}   {shot.size}")
        except Exception as exc:
            print(f"screenshot failed: {exc}")

    grab("window.png")

    app.toggle_sidebar()
    for _ in range(30):
        root.update()
        time.sleep(0.03)
    grab("window_collapsed.png")
    app.toggle_sidebar()
    for _ in range(30):
        root.update()
        time.sleep(0.03)

    for page, name in (("assistant", "settings_ai.png"), ("connect", "settings_connect.png")):
        app.open_settings(page)
        for _ in range(20):
            root.update()
            time.sleep(0.02)
        window_shot(app._settings_dlg).save(os.path.join("shots", name))
        print(f"saved shots/{name}")
    app._settings_dlg.destroy()
    app._settings_dlg = None

    box, done = {"dlg": None, "allow": False}, threading.Event()
    tab = {"name": "Production web",
           "session": SimpleNamespace(profile=next(p for p in store.profiles if p.name == "Production web"))}
    mcp_ui._show(app, "run_command", {"command": "sudo systemctl restart nginx"}, tab, "Claude", box, done)
    for _ in range(20):
        root.update()
        time.sleep(0.02)
    window_shot(box["dlg"]).save(os.path.join("shots", "approval.png"))
    print("saved shots/approval.png")
    box["dlg"].destroy()

    if keep_open:
        app.run()
    else:
        app.root.destroy()


if __name__ == "__main__":
    main()
