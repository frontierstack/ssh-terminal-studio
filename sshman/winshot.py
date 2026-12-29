"""Copy the pixels of one of our own widgets (Windows only).

Reads the window's own surface, not the screen: other windows on top of it are
not in the picture. Used to show a still of a heavy panel while it is resized.
"""
from __future__ import annotations

import ctypes
import sys
from typing import Optional

from PIL import Image

SRCCOPY = 0x00CC0020


def _load():
    from ctypes import wintypes as wt
    user, gdi = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
    num = ctypes.c_int
    for fn, result, args in (
            (user.GetDC, wt.HDC, [wt.HWND]),
            (user.ReleaseDC, num, [wt.HWND, wt.HDC]),
            (gdi.CreateCompatibleDC, wt.HDC, [wt.HDC]),
            (gdi.DeleteDC, wt.BOOL, [wt.HDC]),
            (gdi.CreateCompatibleBitmap, wt.HBITMAP, [wt.HDC, num, num]),
            (gdi.SelectObject, wt.HGDIOBJ, [wt.HDC, wt.HGDIOBJ]),
            (gdi.DeleteObject, wt.BOOL, [wt.HGDIOBJ]),
            (gdi.BitBlt, wt.BOOL, [wt.HDC, num, num, num, num, wt.HDC, num, num, wt.DWORD]),
            (gdi.GetDIBits, num, [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                                  ctypes.c_void_p, wt.UINT])):
        fn.restype, fn.argtypes = result, args
    return user, gdi


_LIBS = None


def grab(widget) -> Optional[Image.Image]:
    """The widget as it is on screen now, children included. None if it can't be read."""
    global _LIBS
    if sys.platform != "win32" or not widget.winfo_viewable():
        return None
    w, h = widget.winfo_width(), widget.winfo_height()
    if _LIBS is None:
        _LIBS = _load()
    user, gdi = _LIBS
    top = widget.winfo_toplevel()
    hwnd = top.winfo_id()
    x, y = widget.winfo_rootx() - top.winfo_rootx(), widget.winfo_rooty() - top.winfo_rooty()
    # the window may just have become smaller: what is past its edge is gone
    w, h = min(w, top.winfo_width() - x), min(h, top.winfo_height() - y)
    if w < 2 or h < 2:
        return None
    source = user.GetDC(hwnd)
    if not source:
        return None
    memory = gdi.CreateCompatibleDC(source)
    bitmap = gdi.CreateCompatibleBitmap(source, w, h)
    try:
        before = gdi.SelectObject(memory, bitmap)
        copied = gdi.BitBlt(memory, 0, 0, w, h, source, x, y, SRCCOPY)
        gdi.SelectObject(memory, before)
        # BITMAPINFOHEADER: 32 bits per pixel, rows from the top (negative height)
        header = (ctypes.c_uint32 * 10)(40, w, -h & 0xFFFFFFFF, 1 | 32 << 16)
        pixels = ctypes.create_string_buffer(w * h * 4)
        if not copied or gdi.GetDIBits(memory, bitmap, 0, h, pixels, header, 0) != h:
            return None
        return Image.frombuffer("RGB", (w, h), pixels, "raw", "BGRX", 0, 1)
    finally:
        gdi.DeleteObject(bitmap)
        gdi.DeleteDC(memory)
        user.ReleaseDC(hwnd, source)
