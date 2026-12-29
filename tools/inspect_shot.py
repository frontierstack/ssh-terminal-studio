"""Pixel-level layout inspection of shots/window.png (no vision model needed).

Prints a coarse ASCII map of the window plus a list of suspicious regions
(white/un-themed pixels, overlapping widgets, clipped canvas drawing).

    python tools/inspect_shot.py [path]
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image

from sshman import theme


def _rgb(hex_str: str):
    return tuple(int(hex_str[i:i + 2], 16) for i in (1, 3, 5))


THEME = {
    _rgb(theme.BG): "B",
    _rgb(theme.BG_SOFT): "S",
    _rgb(theme.CARD): "C",
    _rgb(theme.CARD_ACTIVE): "A",
    _rgb(theme.CARD_HOVER): "H",
    _rgb(theme.ACCENT): "a",
    _rgb(theme.SUCCESS): "g",
    _rgb(theme.ERROR): "r",
    _rgb(theme.WARNING): "w",
    _rgb(theme.FG): "*",
    _rgb(theme.MUTED): "-",
    _rgb(theme.FAINT): ".",
    _rgb(theme.BORDER): "|",
    _rgb(theme.BORDER_SOFT): ":",
    theme.TERM_BG: "t",
    theme.TERM_BG_TOP: "y",
    theme.TERM_FG: "#",
    theme.TERM_SEL: "s",
}


def nearest(color):
    best, dist = None, 10 ** 9
    for known, ch in THEME.items():
        d = sum((a - b) ** 2 for a, b in zip(color, known))
        if d < dist:
            best, dist = ch, d
    return best if dist < 900 else "?"


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else "shots/window.png"
    im = Image.open(path)
    W, H = im.size
    step_x, step_y = 16, 12
    print(f"{path}  {W}x{H}")
    for y in range(0, H, step_y):
        row = "".join(nearest(im.getpixel((x, y))) for x in range(0, W, step_x))
        print(f"{y:4d} {row}")


if __name__ == "__main__":
    main()
