"""Palette, fonts and ttk styling for SSH Terminal Studio.

Colours are kept as hex strings for Tkinter and converted to RGB tuples for
the PIL terminal renderer so both surfaces share one source of truth. A theme
is a small base palette; every other token (surfaces, borders, hover states,
terminal colours, the 16-colour ANSI table) is derived from it, so switching
themes keeps contrast consistent.
"""
from __future__ import annotations

import os
from tkinter import ttk
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------- palettes --
# BG = window background, SURFACE = header/sidebar, FG = primary text.
PALETTES: Dict[str, Dict[str, object]] = {
    "midnight": dict(BG="#0d1117", SURFACE="#131922", FG="#e6edf3", ACCENT="#4c8dff",
                     SUCCESS="#3fb950", WARNING="#d29922", ERROR="#f85149",
                     VIOLET="#a371f7", TEAL="#39c5cf", LIGHT=False,
                     LABEL="Midnight"),
    "slate": dict(BG="#1a1d23", SURFACE="#20242b", FG="#dfe3ea", ACCENT="#7aa2f7",
                  SUCCESS="#73c991", WARNING="#e0af68", ERROR="#f7768e",
                  VIOLET="#bb9af7", TEAL="#7dcfff", LIGHT=False,
                  LABEL="Slate"),
    "graphite": dict(BG="#141414", SURFACE="#1b1b1c", FG="#e8e8e8", ACCENT="#e5a550",
                     SUCCESS="#7bc47f", WARNING="#e5c07b", ERROR="#ef6b6b",
                     VIOLET="#c49be0", TEAL="#5fbfb0", LIGHT=False,
                     LABEL="Graphite"),
    "forest": dict(BG="#0e1411", SURFACE="#131b17", FG="#e1ece5", ACCENT="#3fb68b",
                   SUCCESS="#58d699", WARNING="#d9b45a", ERROR="#ef767a",
                   VIOLET="#a48fd8", TEAL="#45b5ad", LIGHT=False,
                   LABEL="Forest"),
    "ember": dict(BG="#15110e", SURFACE="#1c1713", FG="#f1e7dc", ACCENT="#f07f4f",
                  SUCCESS="#6cc28c", WARNING="#f0c25c", ERROR="#ff6f69",
                  VIOLET="#cc7fb5", TEAL="#5ab3aa", LIGHT=False,
                  LABEL="Ember"),
    "aurora": dict(BG="#12111a", SURFACE="#181722", FG="#e8e6f3", ACCENT="#9d7cf5",
                   SUCCESS="#5fd4a0", WARNING="#e9b86a", ERROR="#f47a8a",
                   VIOLET="#c39bff", TEAL="#5ccfe0", LIGHT=False,
                   LABEL="Aurora"),
    "paper": dict(BG="#f3f4f6", SURFACE="#ffffff", FG="#1f2328", ACCENT="#2563eb",
                  SUCCESS="#1a7f37", WARNING="#9a6700", ERROR="#cf222e",
                  VIOLET="#8250df", TEAL="#1b7c83", LIGHT=True,
                  LABEL="Paper"),
}

THEMES = list(PALETTES)
THEME = "midnight"

# ANSI 16 tables. Dark themes keep bright, saturated colours; the light
# theme uses deeper tones so coloured output stays readable on white.
_ANSI_DARK = ["#1b1f27", "#f2545b", "#3fc56b", "#e3b341", "#4c8dff", "#b083f0", "#39c5cf", "#c9d1d9",
              "#6e7681", "#ff7b72", "#56d364", "#f2cc60", "#79b8ff", "#d2a8ff", "#56d4dd", "#f0f6fc"]
_ANSI_LIGHT = ["#24292f", "#cf222e", "#116329", "#7d4e00", "#0550ae", "#8250df", "#1b7c83", "#6e7781",
               "#57606a", "#a40e26", "#1a7f37", "#633c01", "#0969da", "#6639ba", "#3192aa", "#8c959f"]


def _rgb(value: str) -> Tuple[int, int, int]:
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


def _hex(rgb: Tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(c))) for c in rgb)


def _mix(a, b, t: float) -> str:
    if isinstance(a, str):
        a = _rgb(a)
    if isinstance(b, str):
        b = _rgb(b)
    return _hex(tuple(a[i] + (b[i] - a[i]) * t for i in range(3)))


mix = _mix


def _luma(value) -> float:
    r, g, b = _rgb(value) if isinstance(value, str) else value
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def readable_on(fill: str) -> str:
    """Black or white text, whichever reads better on `fill`."""
    return "#0b0f14" if _luma(fill) > 150 else "#ffffff"


def palette(name: str) -> Dict[str, object]:
    """Every colour token for a theme, derived from its base palette."""
    base = PALETTES.get(name, PALETTES["midnight"])
    light = bool(base.get("LIGHT"))
    bg, surface, fg = base["BG"], base["SURFACE"], base["FG"]
    accent = base["ACCENT"]
    white, black = "#ffffff", "#000000"
    if light:
        card = "#ffffff"
        card_hover = _mix(card, fg, 0.04)
        border = _mix(bg, fg, 0.16)
        border_soft = _mix(bg, fg, 0.09)
        input_bg = "#ffffff"
        term_bg = "#fbfbfc"
        accent_hover = _mix(accent, black, 0.12)
    else:
        card = _mix(surface, fg, 0.045)
        card_hover = _mix(surface, fg, 0.085)
        border = _mix(bg, fg, 0.16)
        border_soft = _mix(bg, fg, 0.09)
        input_bg = _mix(bg, fg, 0.035)
        term_bg = _mix(bg, black, 0.18)
        accent_hover = _mix(accent, white, 0.12)
    ansi = _ANSI_LIGHT if light else list(_ANSI_DARK)
    if not light:
        ansi = [term_bg if i == 0 else c for i, c in enumerate(ansi)]
        ansi[0] = _mix(term_bg, fg, 0.12)
    return {
        "LIGHT": light,
        "BG": bg,
        "BG_SOFT": surface,
        "SURFACE": surface,
        "CARD": card,
        "CARD_HOVER": card_hover,
        "CARD_ACTIVE": _mix(card, accent, 0.14 if light else 0.16),
        "INPUT_BG": input_bg,
        "BORDER": border,
        "BORDER_SOFT": border_soft,
        "BORDER_STRONG": _mix(bg, fg, 0.28),
        "FG": fg,
        "FG_DIM": _mix(bg, fg, 0.82),
        "MUTED": _mix(bg, fg, 0.58),
        "FAINT": _mix(bg, fg, 0.40),
        "ACCENT": accent,
        "ACCENT_HOVER": accent_hover,
        "ACCENT_FG": readable_on(accent),
        "ACCENT_DIM": _mix(bg, accent, 0.55),
        "ACCENT_SOFT": _mix(bg, accent, 0.80) if not light else _mix(bg, accent, 0.9),
        "ACCENT_WASH": _mix(bg, accent, 0.14),
        "FOCUS": _mix(bg, accent, 0.85),
        "SUCCESS": base["SUCCESS"],
        "SUCCESS_WASH": _mix(bg, base["SUCCESS"], 0.16),
        "WARNING": base["WARNING"],
        "ERROR": base["ERROR"],
        "ERROR_WASH": _mix(bg, base["ERROR"], 0.14),
        "VIOLET": base["VIOLET"],
        "TEAL": base["TEAL"],
        "ACCENTS": [accent, base["SUCCESS"], base["WARNING"],
                    base["VIOLET"], base["TEAL"], base["ERROR"]],
        "SHADOW": _mix(bg, black, 0.35),
        "TERM_BG": term_bg,
        "TERM_BG_TOP": term_bg,
        "TERM_FG": _mix(term_bg, fg, 0.92),
        "TERM_SEL": _mix(term_bg, accent, 0.32 if not light else 0.22),
        "TERM_SEARCH": _mix(term_bg, base["WARNING"], 0.38),
        "TERM_CHROME": _mix(term_bg, fg, 0.035),
        "TERM_BAND": _mix(term_bg, fg, 0.08),
        "TERM_MUTED": _mix(term_bg, fg, 0.48),
        "TERM_CURSOR": accent,
        "ANSI": [_rgb(c) for c in ansi],
    }


_ANSI_MAP: Dict[Tuple[int, int, int], Tuple[int, int, int]] = {}


def ansi_map() -> Dict[Tuple[int, int, int], Tuple[int, int, int]]:
    """Canonical 16-colour tuple (as stored by vterm) -> active theme colour."""
    return _ANSI_MAP


def set_theme(name: str) -> str:
    """Publish a palette as the module-level colours used by every surface."""
    global THEME
    values = palette(name)
    globals().update(values)
    THEME = name if name in PALETTES else "midnight"
    from .vterm import ANSI16
    _ANSI_MAP.clear()
    _ANSI_MAP.update(dict(zip(ANSI16, values["ANSI"])))
    return THEME


# Start on the default palette so importing this module is enough for the
# original look; set_theme() swaps it at runtime.
set_theme("midnight")

# ----------------------------------------------------------- font probing ---
FONT_DIR = os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")
USER_FONT_DIR = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "Windows", "Fonts")

# Linux: fonts sit in subfolders; a packaged build brings its own as a last resort
_LINUX_FONTS = ("/usr/share/fonts", "/usr/local/share/fonts", os.path.expanduser("~/.local/share/fonts"),
                os.path.expanduser("~/.fonts"), os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "fonts"))
_linux_index: Optional[Dict[str, str]] = None

MONO_CANDIDATES = [
    "CascadiaMono.ttf",
    "Cascadia.ttf",
    "consola.ttf",
    "courier.ttf",
    "JetBrainsMono-Regular.ttf",
    "DejaVuSansMono.ttf",
    "UbuntuMono-R.ttf",
    "LiberationMono-Regular.ttf",
    "NotoSansMono-Regular.ttf",
]
# (display name, font file) - the fixed list; anything else monospaced that is
# installed is picked up by available_mono_fonts() as well.
MONO_FONTS = [
    ("Cascadia Mono", "CascadiaMono.ttf"),
    ("Cascadia Code", "Cascadia.ttf"),
    ("Consolas", "consola.ttf"),
    ("Courier New", "courier.ttf"),
    ("Lucida Console", "lucon.ttf"),
    ("JetBrains Mono", "JetBrainsMono-Regular.ttf"),
    ("IBM Plex Mono", "IBMPlexMono-Regular.ttf"),
    ("Fira Mono", "FiraMono-Regular.ttf"),
    ("Fira Code", "FiraCode-Regular.ttf"),
    ("Roboto Mono", "RobotoMono-Regular.ttf"),
    ("Source Code Pro", "SourceCodePro-Regular.ttf"),
    ("Ubuntu Mono", "UbuntuMono-R.ttf"),
    ("DejaVu Sans Mono", "DejaVuSansMono.ttf"),
    ("Liberation Mono", "LiberationMono-Regular.ttf"),
    ("Hack", "Hack-Regular.ttf"),
    ("Noto Sans Mono", "NotoSansMono-Regular.ttf"),
]
_MONO_BOLD = {
    "CascadiaMono.ttf": "CascadiaMono.ttf", "consola.ttf": "consolab.ttf",
    "courier.ttf": "courbd.ttf", "JetBrainsMono-Regular.ttf": "JetBrainsMono-Bold.ttf",
    "DejaVuSansMono.ttf": "DejaVuSansMono-Bold.ttf", "UbuntuMono-R.ttf": "UbuntuMono-B.ttf",
    "LiberationMono-Regular.ttf": "LiberationMono-Bold.ttf", "NotoSansMono-Regular.ttf": "NotoSansMono-Bold.ttf",
}

UI_FONT_CHOICES = [
    ("Segoe UI", "segoeui.ttf"),
    ("Segoe UI Variable", "SegUIVar.ttf"),
    ("Calibri", "calibri.ttf"),
    ("Tahoma", "tahoma.ttf"),
    ("Verdana", "verdana.ttf"),
    ("Arial", "arial.ttf"),
    ("Consolas", "consola.ttf"),
    ("Cascadia Mono", "CascadiaMono.ttf"),
    ("Noto Sans", "NotoSans-Regular.ttf"),
    ("Ubuntu", "Ubuntu-R.ttf"),
    ("DejaVu Sans", "DejaVuSans.ttf"),
    ("Liberation Sans", "LiberationSans-Regular.ttf"),
]

UI_FAMILY = "Segoe UI"

# Regular-weight file and a semibold file for UI fonts drawn by PIL.
_UI_FILES = {
    "segoe ui": ("segoeui.ttf", "seguisb.ttf"),
    "segoe ui variable": ("SegUIVar.ttf", "seguisb.ttf"),
    "calibri": ("calibri.ttf", "calibrib.ttf"),
    "tahoma": ("tahoma.ttf", "tahomabd.ttf"),
    "verdana": ("verdana.ttf", "verdanab.ttf"),
    "arial": ("arial.ttf", "arialbd.ttf"),
    "consolas": ("consola.ttf", "consolab.ttf"),
    "cascadia mono": ("CascadiaMono.ttf", "CascadiaMono.ttf"),
    "noto sans": ("NotoSans-Regular.ttf", "NotoSans-Bold.ttf"),
    "ubuntu": ("Ubuntu-R.ttf", "Ubuntu-B.ttf"),
    "dejavu sans": ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"),
    "liberation sans": ("LiberationSans-Regular.ttf", "LiberationSans-Bold.ttf"),
}

_MONO_HINTS = ("mono", "consola", "cascadia", "courier", "lucon", "hack",
               "plex", "fira", "code", "iosevka", "fixed")
_MONO_SKIP = ("bold", "italic", "light", "semi", "extra", "thin", "medium", "black",
              "bd.", "bi.", "z.", "i.", "pl.", "nf.")


def _linux_fonts() -> Dict[str, str]:
    """File name -> path of every installed font."""
    global _linux_index
    if _linux_index is None:
        _linux_index = {}
        for top in _LINUX_FONTS:
            for base, _dirs, files in os.walk(top):
                for file in files:
                    if file.lower().endswith((".ttf", ".otf")):
                        _linux_index.setdefault(file, os.path.join(base, file))
    return _linux_index


def _font_path(file: str) -> Optional[str]:
    if os.name != "nt":
        return _linux_fonts().get(file)
    for folder in (FONT_DIR, USER_FONT_DIR):
        if folder:
            path = os.path.join(folder, file)
            if os.path.exists(path):
                return path
    return None


def available_mono_fonts() -> List[Tuple[str, str]]:
    """Monospaced fonts actually installed (regular weights only)."""
    found: List[Tuple[str, str]] = []
    seen = set()
    for display, file in MONO_FONTS:
        if _font_path(file):
            found.append((display, file))
            seen.add(file.lower())
            seen.add(display.lower())
    for folder in (FONT_DIR, USER_FONT_DIR) if os.name == "nt" else ("",):
        try:
            files = sorted(os.listdir(folder) if folder else [] if os.name == "nt" else _linux_fonts())
        except OSError:
            files = []
        for file in files:
            low = file.lower()
            if not low.endswith((".ttf", ".otf")) or low in seen:
                continue
            if not any(h in low for h in _MONO_HINTS):
                continue
            stem = low.rsplit(".", 1)[0]
            if any(s in low for s in _MONO_SKIP) or stem.endswith(("b", "i", "z")) and len(stem) <= 8:
                continue
            display = os.path.splitext(file)[0].replace("-Regular", "").replace("-", " ")
            if display.lower() in seen:
                continue
            found.append((display, file))
            seen.add(low)
            seen.add(display.lower())
    return found


def available_ui_fonts() -> List[Tuple[str, str]]:
    """Interface fonts present on this machine."""
    return [(name, file) for name, file in UI_FONT_CHOICES if _font_path(file)]


def set_ui_font(name: str) -> str:
    global UI_FAMILY
    UI_FAMILY = name or "Segoe UI"
    if os.name != "nt" and not _font_path(_UI_FILES.get(UI_FAMILY.lower(), ("",))[0]):
        # the default is a Windows font: take what looks closest
        here = [n for n, _f in available_ui_fonts() if "Mono" not in n]
        UI_FAMILY = next((n for n in ("Noto Sans", "Ubuntu", "DejaVu Sans") if n in here), (here or ["DejaVu Sans"])[0])
    return UI_FAMILY


def mono_family() -> str:
    """A fixed-width font for text drawn by Tk."""
    return "Consolas" if os.name == "nt" else "DejaVu Sans Mono"


_PIL_FONTS: Dict[tuple, object] = {}


def mono_font(size: int = 12, name: Optional[str] = None, bold: bool = False):
    from PIL import ImageFont

    key = ("mono", size, (name or "auto").lower(), bold)
    if key in _PIL_FONTS:
        return _PIL_FONTS[key]
    path = None
    if name and name.lower() != "auto":
        want = name.strip().lower()
        for display, file in MONO_FONTS + available_mono_fonts():
            if display.lower() == want or file.lower() == want:
                path = _font_path(file)
                if path:
                    if bold and file in _MONO_BOLD:
                        path = _font_path(_MONO_BOLD[file]) or path
                    break
    if not path:
        for candidate in MONO_CANDIDATES:
            path = _font_path(candidate)
            if path:
                if bold and candidate in _MONO_BOLD:
                    path = _font_path(_MONO_BOLD[candidate]) or path
                break
    font = ImageFont.truetype(path, size) if path else ImageFont.load_default()
    _PIL_FONTS[key] = font
    return font


def ui_pil_font(size: int = 10, bold: bool = False):
    """UI font as a PIL font (for chrome text drawn by the terminal)."""
    from PIL import ImageFont

    key = ("ui", UI_FAMILY, size, bold)
    if key in _PIL_FONTS:
        return _PIL_FONTS[key]
    regular, semibold = _UI_FILES.get(UI_FAMILY.lower(), ("segoeui.ttf", "seguisb.ttf"))
    font = None
    for file in ((semibold, regular) if bold else (regular,)) + ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf"):
        path = _font_path(file)
        if path:
            font = ImageFont.truetype(path, size)
            break
    font = font or ImageFont.load_default()
    _PIL_FONTS[key] = font
    return font


def ui_font(size: int = 11, bold: bool = False, family: Optional[str] = None):
    family = family or UI_FAMILY
    if bold and family == "Segoe UI":
        # Semibold reads cleaner than Bold at UI sizes
        return ("Segoe UI Semibold", size, "normal")
    return (family, size, "bold" if bold else "normal")


def apply_styles(root) -> ttk.Style:
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure(".", background=BG, foreground=FG, font=ui_font(10),
                    bordercolor=BORDER, lightcolor=CARD, darkcolor=CARD,
                    troughcolor=BG_SOFT, focuscolor=ACCENT)
    style.configure("TFrame", background=BG)
    style.configure("TLabel", background=BG, foreground=FG)
    style.configure("TEntry", fieldbackground=INPUT_BG, foreground=FG, bordercolor=BORDER,
                    insertcolor=FG, padding=6)
    style.configure("TButton", background=CARD, foreground=FG, bordercolor=BORDER,
                    padding=(12, 6))
    style.map("TButton", background=[("active", CARD_HOVER)])
    try:
        style.layout("Thin.Vertical.TScrollbar", [
            ("Vertical.Scrollbar.trough", {"sticky": "ns", "children": [
                ("Vertical.Scrollbar.thumb", {"expand": "1", "sticky": "nswe"})]})])
    except Exception:
        pass
    style.configure("Thin.Vertical.TScrollbar", gripcount=0, background=BORDER,
                    troughcolor=BG_SOFT, bordercolor=BG_SOFT, lightcolor=BORDER,
                    darkcolor=BORDER, arrowcolor=MUTED, arrowsize=8)
    style.map("Thin.Vertical.TScrollbar", background=[("active", BORDER_STRONG)])
    # native popups (file dialogs aside) pick these up
    root.option_add("*Menu.background", CARD)
    root.option_add("*Menu.foreground", FG)
    root.option_add("*Menu.activeBackground", ACCENT)
    root.option_add("*Menu.activeForeground", ACCENT_FG)
    root.option_add("*Menu.relief", "flat")
    return style
