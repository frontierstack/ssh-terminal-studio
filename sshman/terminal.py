"""Tkinter + PIL terminal widget: a VT100/xterm screen drawn into one canvas image.

Input model
-----------
* Selection is kept in *absolute* line numbers (scrollback + screen), so a
  highlight stays on the text it was made on while output scrolls. A plain
  click never paints a highlight; it clears any previous selection. Typing,
  Escape or a click anywhere clears it too.
* Copy:  drag (copies on release when copy_on_select is on), Ctrl+Shift+C,
  Ctrl+Insert, Ctrl+C while something is selected, or the right-click menu.
* Paste: Ctrl+V, Ctrl+Shift+V, Shift+Insert, middle click or the menu. Line
  breaks are sent as CR, and bracketed-paste mode is honoured. A large paste
  at a shell prompt is held as a "[Pasted · 120 lines]" chip first: Enter runs
  it, Esc discards it, any other key (or a click) inserts the full text.
* While an edge is dragged every frame is painted at the new size, but the grid
  (and the size the server is told) only changes once the drag pauses: one
  prompt redraw instead of dozens.

Drawing: finished text rows are kept as images and reused until their content
changes, and only the parts of a frame that differ from the last one are handed
to Tk. Typing or a blinking cursor costs a row, not the whole window.
"""
from __future__ import annotations

import time
import tkinter as tk
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageTk

from . import paste as pasting
from . import theme
from .vterm import Screen, BOLD, DIM, ITALIC, UNDERLINE, REVERSE, looks_like_prompt

FADE = 0.14          # optional line reveal duration, seconds
BLINK = 1.0          # cursor blink period, seconds
SCROLL_ANIM = 0.0    # kept for compatibility; output no longer slides
CHROME_H = 32        # in-terminal header strip
CORNER = 10          # rounded corner radius of the terminal card
TOAST_S = 1.4
RESIZE_DEBOUNCE_MS = 120

_CTRL, _SHIFT, _ALT = 0x0004, 0x0001, 0x20000
_MODIFIER_KEYS = {"Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R",
                  "Meta_L", "Meta_R", "Super_L", "Super_R", "Caps_Lock", "Num_Lock",
                  "Scroll_Lock", "Win_L", "Win_R", "App", "ISO_Level3_Shift"}
_WORD_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-./~:@%+=,")


def _to_rgb(value) -> Tuple[int, int, int]:
    if isinstance(value, tuple):
        return value[:3]
    return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))


def _blend(a, b, t: float) -> Tuple[int, int, int]:
    if t >= 1.0:
        return _to_rgb(b)
    if t <= 0.0:
        return _to_rgb(a)
    a, b = _to_rgb(a), _to_rgb(b)
    return (int(a[0] + (b[0] - a[0]) * t),
            int(a[1] + (b[1] - a[1]) * t),
            int(a[2] + (b[2] - a[2]) * t))


_LEGIBLE: Dict[tuple, tuple] = {}


def _legible_on_light(rgb: tuple) -> tuple:
    """Darken pale colours (meant for dark backgrounds) so they stay readable
    on a light terminal background."""
    out = _LEGIBLE.get(rgb)
    if out is None:
        r, g, b = rgb[:3]
        luma = 0.2126 * r + 0.7152 * g + 0.0722 * b
        if luma > 140:
            f = 125.0 / luma
            out = (int(r * f), int(g * f), int(b * f))
        else:
            out = rgb
        _LEGIBLE[rgb] = out
    return out


_PILL_CACHE: Dict[tuple, Image.Image] = {}


def _aa_round(w: int, h: int, r: int, fill, outline=None) -> Image.Image:
    """Anti-aliased rounded rectangle as an RGBA PIL image (cached)."""
    key = (w, h, r, _to_rgb(fill) if fill is not None else None,
           _to_rgb(outline) if outline is not None else None)
    img = _PILL_CACHE.get(key)
    if img is None:
        s = 3
        big = Image.new("RGBA", (w * s, h * s), (0, 0, 0, 0))
        ImageDraw.Draw(big).rounded_rectangle(
            (0, 0, w * s - 1, h * s - 1), radius=r * s,
            fill=None if fill is None else _to_rgb(fill) + (255,),
            outline=None if outline is None else _to_rgb(outline) + (255,),
            width=s if outline is not None else 0)
        img = big.resize((w, h), Image.LANCZOS)
        if len(_PILL_CACHE) > 400:
            _PILL_CACHE.clear()
        _PILL_CACHE[key] = img
    return img


class TerminalWidget:
    PAD_X = 24           # minimum gap between the card edge and the text grid
    PAD_Y = 16
    LINE_GAP = 0.32      # extra line spacing, as a fraction of the font size
    FRAME_MS = 16
    BAND_H = 40           # the frame reaches Tk as horizontal strips this tall
    SCROLL_LINES = 3

    def __init__(self, master, session, accent: Optional[str] = None, font_size: int = 12,
                 font_name: Optional[str] = None, chrome: bool = True,
                 cursor_style: str = "block", copy_on_select: bool = True,
                 animations: bool = False):
        self.session = session
        self.accent = self._rgb(accent, _to_rgb(theme.ACCENT))
        self.font_size = font_size
        self.font_name = font_name or "auto"
        self.chrome = chrome
        self.cursor_style = cursor_style
        self.copy_on_select = copy_on_select
        self.animations = animations
        self.connecting = False
        self.paste_chip = True                # hold large pastes as a chip
        self.pending_paste: Optional[str] = None
        self._paste_rect: Optional[Tuple[int, int, int, int]] = None
        self.agent: Optional[Tuple[str, str]] = None   # (who, doing) while an agent works here
        self.taps: List = []                  # callables given every chunk of output
        self.on_font_change = None            # app hook: persist zoom in settings
        self.links: List = []                 # links.Link: names that exist on the host
        self.over = False                     # the pointer is over this terminal
        self.pointed = None                   # the link under it
        self._pressed: Optional[tuple] = None    # (link, x, y) while button 1 is down on one
        self.ctrl = False                     # Ctrl is held over the terminal
        self.marked: Dict[str, object] = {}   # path -> link: chosen with Ctrl+click
        self.links_admin = None               # transfer.Admin if the links were found as root
        self.no_access = ""                   # folder whose names can't be read by this login
        self.on_upload = None                 # app hook: choose files to upload
        self.link_items = None                # app hook: menu items for a list of links
        self.on_link_drag = None              # app hook: (links, event, "start"|"move"|"drop"|"cancel")
        self.dragging = False                 # a link is being dragged out
        self.on_disconnect = None             # app hook: close this session
        self.on_reconnect = None              # app hook: reopen this session
        self.canvas = tk.Canvas(master, background=theme.BG, highlightthickness=0,
                                takefocus=1, cursor="xterm")
        self.canvas.pack(fill="both", expand=True)
        self.screen = Screen(rows=28, cols=100)
        self.width = 0
        self.height = 0
        self._bands: List[ImageTk.PhotoImage] = []
        self._photo_size: Tuple[int, int] = (0, 0)
        self._last_image: Optional[Image.Image] = None
        self.bg_img: Optional[Image.Image] = None
        self._row_cache: Dict[tuple, Image.Image] = {}
        self._chrome_cache: Optional[tuple] = None    # (key, image, rects)
        self._grid_for: Tuple[int, int] = (0, 0)      # window size the grid was made for
        self._live: Optional[Tuple[int, int]] = None  # window size while an edge is dragged
        self._live_photos: list = []
        self._live_dy = 0
        self.blink = True
        self.covered = False                  # behind another tab: nothing to paint
        self.font: Optional[ImageFont.ImageFont] = None
        self.font_bold: Optional[ImageFont.ImageFont] = None
        self.chrome_font: Optional[ImageFont.ImageFont] = None
        self.chrome_bold: Optional[ImageFont.ImageFont] = None
        self.cell_w = 8
        self.cell_h = 16
        self.text_top = self.PAD_Y
        self.text_left = self.PAD_X
        self.selection: Optional[Tuple[int, int, int, int]] = None
        self.sel_anchor: Optional[Tuple[int, int]] = None
        self.search = ""
        self._dirty = True
        self.history: List[str] = []
        self._hist_pos = 0              # 0 = the live line, 1 = most recent entry
        self._typed = ""                # characters sent since the last Return
        self._blink_on = False
        self._blink_epoch = time.monotonic()
        self._focused = False
        self._alive = True
        self._paused = False
        self._pending: Optional[Tuple[int, int]] = None
        self._resize_job = None
        self._session_size: Optional[Tuple[int, int]] = None
        self._disconnect_rect: Optional[Tuple[int, int, int, int]] = None
        self._reconnect_rect: Optional[Tuple[int, int, int, int]] = None
        self._jump_rect: Optional[Tuple[int, int, int, int]] = None
        self._toast: Optional[Tuple[str, float]] = None
        self._scrolled_at = 0.0
        self._last_state = None

        c = self.canvas
        c.bind("<Configure>", self._on_configure)
        c.bind("<Button-1>", self._on_click)
        # <B1-Motion> only fires while button 1 is held, so hovering after a
        # click can never stretch a highlight
        c.bind("<B1-Motion>", self._on_motion)
        c.bind("<Motion>", self._on_hover)
        c.bind("<Leave>", self._on_leave)
        for side in ("L", "R"):
            c.bind(f"<KeyPress-Control_{side}>", lambda e: self._on_ctrl(e, True))
            c.bind(f"<KeyRelease-Control_{side}>", lambda e: self._on_ctrl(e, False))
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<Double-Button-1>", self._on_double)
        c.bind("<Triple-Button-1>", self._on_triple)
        c.bind("<Button-2>", lambda _e: (c.focus_set(), self.paste()))
        c.bind("<Button-3>", self._on_right)
        c.bind("<MouseWheel>", self._on_wheel)
        c.bind("<Control-MouseWheel>", self._on_zoom)
        c.bind("<FocusIn>", lambda _e: self._set_focus(True))
        c.bind("<FocusOut>", lambda _e: self._set_focus(False))
        self.set_font_size(self.font_size, self.font_name)
        # key events are routed by the App (one owner, no double sends)

    # ---------------------------------------------------------------- helpers --
    @staticmethod
    def _rgb(value, default):
        if isinstance(value, tuple):
            return value
        try:
            return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))
        except Exception:
            return default

    def focus(self) -> None:
        try:
            self.canvas.focus_set()
        except tk.TclError:
            pass

    def _set_focus(self, on: bool) -> None:
        self._focused = on
        self._blink_epoch = time.monotonic()
        self._dirty = True

    def set_font_size(self, size: int, name: Optional[str] = None) -> None:
        self.font_size = max(8, min(20, int(size)))
        if name:
            self.font_name = name
        self.font = theme.mono_font(self.font_size, self.font_name)
        self.font_bold = theme.mono_font(self.font_size, self.font_name, bold=True)
        self.chrome_font = theme.ui_pil_font(12)
        self.chrome_bold = theme.ui_pil_font(12, bold=True)
        ascent, descent = self.font.getmetrics()
        self.cell_w = max(4, int(round(self.font.getlength("0"))))
        self.cell_h = max(10, ascent + descent + max(3, int(round(self.font_size * self.LINE_GAP))))
        self._ascent = ascent
        self._row_cache.clear()
        self._chrome_cache = None
        if self.width and self.height:
            self._apply_size(self.width, self.height)
        else:
            self._dirty = True

    def apply_theme(self) -> None:
        self.canvas.configure(bg=theme.BG)
        self.bg_img = None
        self._row_cache.clear()
        self._chrome_cache = None
        self.chrome_font = theme.ui_pil_font(12)
        self.chrome_bold = theme.ui_pil_font(12, bold=True)
        self._dirty = True

    def _apply_size(self, width: int, height: int) -> None:
        """Fit the grid to the window and tell the server."""
        self._resize_job = None
        self.width, self.height = self._grid_for = width, height
        chrome = CHROME_H if self.chrome else 0
        avail_w = width - 2 * self.PAD_X
        avail_h = height - chrome - 2 * self.PAD_Y
        cols = max(10, avail_w // self.cell_w)
        rows = max(6, avail_h // self.cell_h)
        # centre the grid: split the leftover pixels evenly on both sides
        # instead of leaving them all on the right and bottom
        self.text_left = self.PAD_X + max(0, (avail_w - cols * self.cell_w) // 2)
        self.text_top = chrome + self.PAD_Y + max(0, (avail_h - rows * self.cell_h) // 2)
        self.screen.resize(rows, cols)
        if self._session_size != (rows, cols):
            self._session_size = (rows, cols)
            self.session.resize(rows, cols)
        self._dirty = True
        if self._live and not self.covered:
            self._redraw()

    def pause_resize(self) -> None:
        """Keep the grid while the sidebar animates: frames follow the new size,
        the text reflows once at the end."""
        self._paused = True
        self._pending = None

    def resume_resize(self) -> None:
        self._paused = False
        if self._pending and self._pending != self._grid_for:
            self._cancel_resize_job()
            self._apply_size(*self._pending)
        self._pending = None

    def _cancel_resize_job(self) -> None:
        if self._resize_job is not None:
            try:
                self.canvas.after_cancel(self._resize_job)
            except tk.TclError:
                pass
            self._resize_job = None

    def _on_configure(self, event) -> None:
        if not self.font:
            self.set_font_size(self.font_size)
        if event.width < 40 or event.height < 40:
            return
        w, h = event.width, event.height
        if not self.width:
            self._apply_size(w, h)
            return
        if (w, h) == self._grid_for:
            self._end_live()
        elif not self.covered:
            self._draw_live(w, h)
        if self._paused:
            self._pending = (w, h)
            return
        self._cancel_resize_job()
        if (w, h) == self._grid_for:
            return
        # debounce: one relayout (and one SIGWINCH) once the drag pauses
        self._resize_job = self.canvas.after(RESIZE_DEBOUNCE_MS, lambda: self._apply_size(w, h))

    # -------------------------------------------------------------- clipboard --
    def selected_text(self) -> str:
        if not self.selection:
            return ""
        r0, c0, r1, c1 = self.selection
        lines: List[str] = []
        for absolute in range(r0, r1 + 1):
            row = self.screen.line_abs(absolute)
            if row is None:
                continue
            start = c0 if absolute == r0 else 0
            end = c1 + 1 if absolute == r1 else len(row)
            lines.append("".join(cell[0] for cell in row[start:end]).rstrip())
        return "\n".join(lines).strip("\n")

    def copy_selection(self, toast: bool = True) -> bool:
        text = self.selected_text()
        if not text:
            return False
        try:
            self.canvas.clipboard_clear()
            self.canvas.clipboard_append(text)
        except tk.TclError:
            return False
        if toast:
            self.show_toast(f"Copied {len(text)} character{'s' if len(text) != 1 else ''}")
        return True

    def paste(self, text: Optional[str] = None) -> None:
        if not self.session.alive:
            return
        if text is None:
            try:
                text = self.canvas.clipboard_get()
            except tk.TclError:
                text = ""
        if not text:
            return
        self.clear_selection()
        if self.screen.offset:
            self.screen.scroll(-self.screen.offset)
        self._blink_epoch = time.monotonic()
        self._dirty = True
        held = self.pending_paste
        if held is not None:
            self.pending_paste = held + text
        elif self.paste_chip and pasting.is_large(text) and self.shell_state() == "prompt":
            self.pending_paste = text
        else:
            self.insert_text(text)

    def insert_text(self, text: str, enter: bool = False, fold: str = "") -> None:
        """Send text the way a paste does, optionally pressing Enter after it.
        `fold` names a label that replaces the echo once the shell takes it."""
        text = pasting.normalize(text)
        if enter:
            text = text.rstrip("\n")
        payload = text.replace("\n", "\r")
        screen = self.screen
        if screen.bracketed_paste:
            if fold and enter:
                cols = max(1, screen.cols)
                rows = sum(len(line.expandtabs(8)) // cols + 1 for line in text.split("\n"))
                screen.fold_on_accept(fold, rows + 2)
            payload = "\x1b[200~" + payload.replace("\x1b[201~", "") + "\x1b[201~"
        self.session.send(payload + ("\r" if enter else ""))
        tail = text.rsplit("\n", 1)
        self._typed = "" if enter else (self._typed + text if len(tail) == 1 else tail[1])
        self._hist_pos = 0
        self._dirty = True

    def flush_paste(self, enter: bool = False) -> None:
        """Hand the held paste to the shell."""
        text, self.pending_paste = self.pending_paste, None
        self._paste_rect = None
        if text is not None and self.session.alive:
            self.insert_text(text, enter, pasting.label(text) if enter else "")

    def discard_paste(self) -> None:
        self.pending_paste = None
        self._paste_rect = None
        self.show_toast("Paste discarded")

    def shell_state(self) -> str:
        """prompt: a shell is waiting for a command. busy: something is running.
        app: a full-screen or interactive program owns the terminal. unknown:
        nothing to go by (a shell that sends no hints, or no prompt yet)."""
        busy = getattr(self.session, "busy", None)
        if busy is not None:
            return "busy" if busy else "prompt"
        s = self.screen
        if s.in_alt():
            return "app"
        if s.bracketed_paste:
            return "app" if s.app_drawing or not s.cursor_visible else "prompt"
        if looks_like_prompt(s.cursor_line()):
            return "prompt"
        return "busy" if s.prompt_count else "unknown"

    def set_agent(self, agent: Optional[Tuple[str, str]]) -> None:
        """Mark this terminal as the one an agent is working in."""
        if agent != self.agent:
            self.agent = agent
            self._dirty = True

    def select_all(self) -> None:
        total = self.screen.total_lines()
        last = total - 1
        # trim trailing blank lines
        while last > 0:
            row = self.screen.line_abs(self.screen.line_base + last)
            if row is not None and any(cell[0] != " " for cell in row):
                break
            last -= 1
        self.selection = (self.screen.line_base, 0, self.screen.line_base + last,
                          self.screen.cols - 1)
        self.sel_anchor = None
        self._dirty = True

    def clear_selection(self) -> None:
        if self.selection is not None or self.sel_anchor is not None:
            self.selection = None
            self.sel_anchor = None
            self._dirty = True

    def clear(self) -> None:
        """Clear screen and scrollback, keeping the prompt line."""
        self.screen.clear(keep_cursor_line=True)
        self.selection = None
        self.sel_anchor = None
        self._dirty = True

    def show_toast(self, text: str) -> None:
        self._toast = (text, time.monotonic() + TOAST_S)
        self._dirty = True

    # ----------------------------------------------------------------- input --
    def handle_key(self, event) -> bool:
        """Translate a Tk key event into bytes for the session. Returns True
        when the key was consumed."""
        keysym = event.keysym
        if self.dragging:
            if keysym == "Escape":
                self.cancel_drag()
            return True
        if keysym in _MODIFIER_KEYS:
            return False
        state = event.state or 0
        ctrl = bool(state & _CTRL)
        shift = bool(state & _SHIFT)
        alt = bool(state & _ALT) and not ctrl
        lower = keysym.lower()

        # clipboard and local view keys work even when the session is closed
        if (ctrl and shift and lower == "c") or (ctrl and keysym == "Insert"):
            self.copy_selection()
            return True
        if ctrl and lower == "c" and self.selection:
            self.copy_selection()
            self.clear_selection()
            return True
        if (ctrl and lower == "v") or (shift and keysym == "Insert"):
            self.paste()
            return True
        if ctrl and shift and lower == "a":
            self.select_all()
            return True
        if shift and keysym in ("Prior", "Page_Up", "Next", "Page_Down", "Home", "End"):
            page = self.screen.rows - 1
            if keysym in ("Prior", "Page_Up"):
                self.screen.scroll(page)
            elif keysym in ("Next", "Page_Down"):
                self.screen.scroll(-page)
            elif keysym == "Home":
                self.screen.scroll(len(self.screen.scrollback))
            else:
                self.screen.scroll(-self.screen.offset)
            self._scrolled_at = time.monotonic()
            self._dirty = True
            return True
        if keysym == "Escape" and self.selection:
            self.clear_selection()
            return True
        if not self._alive or not self.session.alive:
            return False

        if self.pending_paste is not None:
            if keysym in ("Return", "KP_Enter"):
                self.flush_paste(enter=True)
                return True
            if keysym in ("Escape", "BackSpace") or (ctrl and lower == "c"):
                self.discard_paste()
                return True
        payload = self._encode(keysym, event.char or "", ctrl, shift, alt)
        if payload is None:
            return False
        if self.pending_paste is not None:
            self.flush_paste()
        self.clear_selection()
        if self.screen.offset:
            self.screen.scroll(-self.screen.offset)
        self._blink_epoch = time.monotonic()

        # Up / Down walk the locally recorded history only for sessions without
        # their own line editor (the offline local shell); a real remote shell
        # and full-screen programs get the real arrow keys.
        if (keysym in ("Up", "Down") and not ctrl and self.history
                and self._local_history_enabled()):
            self._recall(1 if keysym == "Up" else -1)
            return True
        if keysym in ("Return", "KP_Enter"):
            line = self._typed.strip()
            if line and (not self.history or self.history[-1] != line):
                self.history.append(line)
                if len(self.history) > 200:
                    self.history.pop(0)
            self._typed = ""
            self._hist_pos = 0
        elif keysym == "BackSpace":
            self._typed = self._typed[:-1]
        elif len(payload) == 1 and payload >= " ":
            self._typed += payload
        elif ctrl and lower in ("c", "u"):
            self._typed = ""
        self.session.send(payload)
        self._dirty = True
        return True

    def _local_history_enabled(self) -> bool:
        return getattr(self.session, "kind", "") == "local" and not self.screen.in_alt()

    def _encode(self, keysym: str, char: str, ctrl: bool, shift: bool, alt: bool) -> Optional[str]:
        app = self.screen.app_cursor
        mod = 1 + (1 if shift else 0) + (2 if alt else 0) + (4 if ctrl else 0)
        arrows = {"Up": "A", "Down": "B", "Right": "C", "Left": "D"}
        if keysym in arrows:
            if mod > 1:
                return f"\x1b[1;{mod}{arrows[keysym]}"
            return ("\x1bO" if app else "\x1b[") + arrows[keysym]
        if keysym in ("Home", "End"):
            code = "H" if keysym == "Home" else "F"
            if mod > 1:
                return f"\x1b[1;{mod}{code}"
            return ("\x1bO" if app else "\x1b[") + code
        tilde = {"Insert": 2, "Delete": 3, "Prior": 5, "Page_Up": 5, "Next": 6, "Page_Down": 6,
                 "F5": 15, "F6": 17, "F7": 18, "F8": 19, "F9": 20, "F10": 21, "F11": 23, "F12": 24}
        if keysym in ("Prior", "Page_Up", "Next", "Page_Down") and not self.screen.in_alt():
            # on a plain shell prompt PgUp/PgDn page through scrollback
            page = self.screen.rows - 1
            self.screen.scroll(page if keysym in ("Prior", "Page_Up") else -page)
            self._scrolled_at = time.monotonic()
            self._dirty = True
            return None
        if keysym in tilde:
            n = tilde[keysym]
            return f"\x1b[{n};{mod}~" if mod > 1 else f"\x1b[{n}~"
        if keysym in ("F1", "F2", "F3", "F4"):
            code = "PQRS"[int(keysym[1]) - 1]
            return f"\x1b[1;{mod}{code}" if mod > 1 else f"\x1bO{code}"
        if keysym in ("Return", "KP_Enter"):
            return "\r"
        if keysym == "BackSpace":
            return "\x08" if ctrl else ("\x1b\x7f" if alt else "\x7f")
        if keysym in ("Tab", "ISO_Left_Tab"):
            return "\x1b[Z" if shift or keysym == "ISO_Left_Tab" else "\t"
        if keysym == "Escape":
            return "\x1b"
        if ctrl:
            special = {"space": "\x00", "at": "\x00", "bracketleft": "\x1b",
                       "backslash": "\x1c", "bracketright": "\x1d", "asciicircum": "\x1e",
                       "underscore": "\x1f", "slash": "\x1f", "2": "\x00", "question": "\x7f"}
            if keysym in special:
                return special[keysym]
            if len(keysym) == 1 and keysym.isalpha():
                return chr(ord(keysym.lower()) - 96)
            if char and ord(char[0]) < 32:
                return char
            return None
        if not char:
            return None
        if ord(char[0]) < 32 and char not in ("\t", "\r"):
            return None
        return ("\x1b" + char) if alt else char

    def _recall(self, direction: int) -> None:
        """Replace the line being typed with an earlier (or later) command.
        _hist_pos counts how many commands back from the live line we are:
        0 means the live line itself."""
        self._hist_pos = max(0, min(len(self.history), self._hist_pos + direction))
        if self._hist_pos == 0:
            if self._typed:
                self.session.send("\x7f" * len(self._typed))
                self._typed = ""
            self._dirty = True
            return
        command = self.history[-self._hist_pos]
        if self._typed:
            self.session.send("\x7f" * len(self._typed))
        self.session.send(command)
        self._typed = command
        self._dirty = True

    # ----------------------------------------------------------------- mouse --
    def _cell_from_pixel(self, x: int, y: int) -> Tuple[int, int]:
        """View-relative (row, col) under a pixel, clamped to the grid."""
        row = (y - self.text_top) // self.cell_h
        col = (x - self.text_left) // self.cell_w
        return (max(0, min(row, self.screen.rows - 1)),
                max(0, min(col, self.screen.cols - 1)))

    def _abs_from_pixel(self, x: int, y: int) -> Tuple[int, int]:
        row, col = self._cell_from_pixel(x, y)
        return self.screen.view_start_abs() + row, col

    @staticmethod
    def _inside(rect, x, y) -> bool:
        return bool(rect) and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]

    def _on_click(self, event) -> None:
        self.canvas.focus_set()
        if self.chrome and self._inside(self._disconnect_rect, event.x, event.y):
            if self.session.alive and self.on_disconnect:
                self.on_disconnect()
            self.sel_anchor = None
            return
        if self.chrome and self._inside(self._reconnect_rect, event.x, event.y):
            if self.on_reconnect:
                self.on_reconnect()
            self.sel_anchor = None
            return
        if self.pending_paste is not None and self._inside(self._paste_rect, event.x, event.y):
            self.flush_paste()
            self.sel_anchor = None
            return
        if self._inside(self._jump_rect, event.x, event.y):
            self.screen.scroll(-self.screen.offset)
            self.sel_anchor = None
            self._dirty = True
            return
        if self.chrome and event.y < CHROME_H:
            self.sel_anchor = None
            return
        if self._take_link(event):
            return
        self.marked = {}
        # a click clears the old highlight and arms a new drag; nothing is
        # painted until the pointer actually moves to another cell
        self.selection = None
        self.sel_anchor = self._abs_from_pixel(event.x, event.y)
        self._dirty = True

    # ----------------------------------------------------------------- links --
    def _still_there(self, link) -> bool:
        """The screen may have changed since the link was found."""
        row = self.screen.line_abs(link.line)
        return row is not None and "".join(c[0] for c in row[link.start:link.end + 1]) == link.text

    def link_at(self, x: int, y: int):
        if not self.links or self.screen.in_alt():
            return None
        row, col = (y - self.text_top) // self.cell_h, (x - self.text_left) // self.cell_w
        if not (0 <= row < self.screen.rows and 0 <= col < self.screen.cols):
            return None
        line = self.screen.view_start_abs() + row
        return next((k for k in self.links if k.line == line and k.start <= col <= k.end
                     and self._still_there(k)), None)

    def _on_hover(self, event) -> None:
        self.over = True
        self._point(event.x, event.y, bool(event.state & _CTRL))

    def _on_ctrl(self, event, held: bool) -> None:
        if self.over and held != self.ctrl:      # the key repeats while it is held
            self._point(event.x, event.y, held)
            if held and self.no_access:
                self.show_toast(f"{self.session.profile.user} may not read {self.no_access}, so nothing can be dragged from it")

    def _point(self, x: int, y: int, ctrl: bool) -> None:
        """Names can be picked up while Ctrl is held; show which one that is."""
        if self.dragging:
            return
        link = self.link_at(x, y) if ctrl else None
        if (link, ctrl) != (self.pointed, self.ctrl):
            self.pointed, self.ctrl = link, ctrl
            self.canvas.configure(cursor="hand2" if link else "xterm")
            self._dirty = True

    def _on_leave(self, _event=None) -> None:
        self.over = False
        if self.dragging or self._pressed:
            return
        if self.pointed or self.ctrl:
            self.pointed, self.ctrl = None, False
            self.canvas.configure(cursor="xterm")
            self._dirty = True

    def _take_link(self, event) -> bool:
        """Ctrl + button 1 on a name: a click or the start of a drag."""
        link = self.link_at(event.x, event.y) if event.state & _CTRL else None
        if link is None:
            return False
        self._pressed = (link, event.x, event.y)
        self.sel_anchor = None
        return True

    def _dragged_links(self, link) -> list:
        """Everything that is marked or in the text selection, if the link is
        part of that; otherwise just the link."""
        if link.path in self.marked:
            return list(self.marked.values())
        sel = self.selection
        if sel:
            chosen = {k.path: k for k in self.links if self._still_there(k)
                      and (k.line, k.end) >= sel[:2] and (k.line, k.start) <= sel[2:]}
            if link.path in chosen:
                return list(chosen.values())
        return [link]

    def cancel_drag(self) -> None:
        if self.dragging:
            self.dragging = False
            self._pressed = None
            self.canvas.configure(cursor="xterm")
            self.on_link_drag([], None, "cancel")

    def _draw_links(self, img, draw) -> None:
        if not self.links or self.screen.in_alt():
            return
        top = self.screen.view_start_abs()
        for link in self.links:
            row = link.line - top
            if not 0 <= row < self.screen.rows or not self._still_there(link):
                continue
            hot, marked = self.pointed == link, link.path in self.marked
            x0, x1 = (self.text_left + c * self.cell_w for c in (link.start, link.end + 1))
            y = self.text_top + row * self.cell_h
            if hot or marked:
                box = (x0 - 3, y, x1 + 3, y + self.cell_h)
                part = img.crop(box)
                pill = _aa_round(part.width, part.height, 4, theme.ACCENT).copy()      # it is cached
                pill.putalpha(pill.getchannel("A").point(lambda a: a * (90 if marked else 50) // 255))
                part.paste(pill, (0, 0), pill)
                img.paste(part, box[:2])
            y += self.cell_h - 2
            draw.line((x0, y, x1 - 2, y), width=2 if hot or marked else 1,
                      fill=_to_rgb(theme.ACCENT if hot or marked or self.ctrl else theme.BORDER_STRONG))

    def _on_motion(self, event) -> None:
        if self._pressed:
            link, x, y = self._pressed
            if not self.dragging and abs(event.x - x) + abs(event.y - y) > 8 and self.on_link_drag:
                self.dragging = True
                self.on_link_drag(self._dragged_links(link), event, "start")
            elif self.dragging:
                self.on_link_drag([], event, "move")
            return
        if not self.sel_anchor:
            return
        # dragging past the top / bottom edge scrolls the view
        if event.y < self.text_top:
            self.screen.scroll(1)
        elif event.y > self.text_top + self.screen.rows * self.cell_h:
            self.screen.scroll(-1)
        cur = self._abs_from_pixel(event.x, event.y)
        a = self.sel_anchor
        if cur == a and self.selection is None:
            return
        start, end = (a, cur) if a <= cur else (cur, a)
        self.selection = (start[0], start[1], end[0], end[1])
        self._dirty = True

    def _on_release(self, event) -> None:
        if self._pressed:
            link, self._pressed = self._pressed[0], None
            if self.dragging:
                self.dragging = self.over = False
                self.pointed = None
                self.canvas.configure(cursor="xterm")
                self.on_link_drag([], event, "drop")
                self.marked = {}
            else:
                if self.marked.pop(link.path, None) is None:
                    self.marked[link.path] = link
                self._dirty = True
            return
        self.sel_anchor = None
        if self.selection and self.copy_on_select:
            self.copy_selection()

    def _on_double(self, event) -> None:
        if self._take_link(event):
            return
        if self.chrome and event.y < CHROME_H:
            return
        absolute, col = self._abs_from_pixel(event.x, event.y)
        row = self.screen.line_abs(absolute)
        if row is None:
            return
        chars = [cell[0] for cell in row]
        if col >= len(chars) or chars[col] not in _WORD_CHARS:
            return
        c0 = col
        while c0 > 0 and chars[c0 - 1] in _WORD_CHARS:
            c0 -= 1
        c1 = col
        while c1 + 1 < len(chars) and chars[c1 + 1] in _WORD_CHARS:
            c1 += 1
        self.selection = (absolute, c0, absolute, c1)
        self.sel_anchor = None
        self._dirty = True

    def _on_triple(self, event) -> None:
        if self._take_link(event):
            return
        if self.chrome and event.y < CHROME_H:
            return
        absolute, _col = self._abs_from_pixel(event.x, event.y)
        row = self.screen.line_abs(absolute)
        if row is None:
            return
        text = "".join(cell[0] for cell in row).rstrip()
        self.selection = (absolute, 0, absolute, max(0, len(text) - 1))
        self.sel_anchor = None
        self._dirty = True

    def _on_right(self, event) -> None:
        from .widgets import PopupMenu
        self.canvas.focus_set()
        has_sel = bool(self.selection)
        alive = bool(self.session.alive)
        items = [
            ("Copy", lambda: self.copy_selection(), {"shortcut": "Ctrl+Shift+C", "enabled": has_sel}),
            ("Paste", self.paste, {"shortcut": "Ctrl+Shift+V", "enabled": alive}),
            ("Select all", self.select_all, {"shortcut": "Ctrl+Shift+A"}),
            None,
            ("Clear selection", self.clear_selection, {"shortcut": "Esc", "enabled": has_sel}),
            ("Clear terminal", self.clear, {"shortcut": "Ctrl+Shift+K"}),
            None,
            ("Zoom in", lambda: self._zoom_by(1), {"shortcut": "Ctrl +"}),
            ("Zoom out", lambda: self._zoom_by(-1), {"shortcut": "Ctrl −"}),
        ]
        if alive and self.session.kind == "ssh" and self.on_upload:
            items = [("Upload files…", self.on_upload), None] + items
        link = self.link_at(event.x, event.y)
        if link is not None and self.link_items:
            items = self.link_items(self._dragged_links(link)) + [None] + items
        if alive and self.on_disconnect:
            items += [None, ("Disconnect", self.on_disconnect, {"danger": True})]
        elif not alive and self.on_reconnect and not self.connecting:
            items += [None, ("Reconnect", self.on_reconnect, {})]
        PopupMenu(self.canvas, items, min_width=220).show(event.x_root, event.y_root)

    def _on_wheel(self, event) -> None:
        """Wheel up walks into scrollback, wheel down returns toward the live
        view. In full-screen programs the wheel sends arrow keys instead."""
        if not event.delta:
            return
        # Tk fires <MouseWheel> for ctrl+wheel too; without this guard the zoom
        # gesture would also scroll the view
        if event.state & _CTRL:
            return
        notches = max(1, abs(event.delta) // 120)
        lines = self.SCROLL_LINES * notches
        up = event.delta > 0
        if self.screen.in_alt():
            if self.session.alive:
                key = ("\x1bO" if self.screen.app_cursor else "\x1b[") + ("A" if up else "B")
                self.session.send(key * lines)
            return
        self.screen.scroll(lines if up else -lines)
        self._scrolled_at = time.monotonic()
        self._dirty = True

    def _zoom_by(self, step: int) -> None:
        size = max(8, min(20, self.font_size + step))
        if size == self.font_size:
            return
        self.set_font_size(size)
        if self.on_font_change:
            self.on_font_change(size)

    def _on_zoom(self, event) -> None:
        """Ctrl + mouse wheel: zoom the console font in/out."""
        self._zoom_by(1 if event.delta > 0 else -1)

    def feed(self, data: bytes) -> None:
        self.screen.feed(data)
        for tap in list(self.taps):
            tap(data)
        self._dirty = True

    def close(self) -> None:
        self._alive = False

    # --------------------------------------------------------------- rendering --
    def _background(self, width: int, height: int) -> Image.Image:
        """The empty card. Smoothing its corners at full size is slow, so a small
        card is drawn that way and stretched through its middle."""
        key = (width, height, bool(self.agent), self.chrome)
        if self.bg_img is not None and self._bg_key == key:
            return self.bg_img
        top = CHROME_H if self.chrome else CORNER + 2
        side, low = CORNER + 2, CORNER + 2
        small = self._small_card(side * 2 + 1, top + low + 1, bool(self.agent))
        sw, sh = small.size
        wide = Image.new("RGB", (width, sh))
        wide.paste(small.crop((side, 0, side + 1, sh)).resize((width, sh), Image.NEAREST), (0, 0))
        wide.paste(small.crop((0, 0, side, sh)), (0, 0))
        wide.paste(small.crop((sw - side, 0, sw, sh)), (width - side, 0))
        img = wide.crop((0, top, width, top + 1)).resize((width, height), Image.NEAREST)
        img.paste(wide.crop((0, 0, width, top)), (0, 0))
        img.paste(wide.crop((0, sh - low, width, sh)), (0, height - low))
        self.bg_img, self._bg_key = img, key
        return img

    def _small_card(self, width: int, height: int, marked: bool) -> Image.Image:
        s = 3

        def mask(edge):
            big = Image.new("L", (width * s, height * s), 0)
            ImageDraw.Draw(big).rounded_rectangle(
                (edge * s, edge * s, width * s - 1 - edge * s, height * s - 1 - edge * s),
                radius=(CORNER - edge) * s, fill=255)
            return big.resize((width, height), Image.LANCZOS)
        inner = mask(2 if marked else 1)
        img = Image.new("RGB", (width, height), _to_rgb(theme.BG))
        img.paste(_to_rgb(theme.ACCENT if marked else theme.BORDER), (0, 0), mask(0))
        img.paste(_to_rgb(theme.TERM_BG), (0, 0), inner)
        if self.chrome:
            img.paste(_to_rgb(theme.TERM_CHROME), (0, 0), inner.crop((0, 0, width, CHROME_H)))
            ImageDraw.Draw(img).line((1, CHROME_H - 1, width - 2, CHROME_H - 1),
                                     fill=_to_rgb(theme.BORDER_SOFT))
        return img

    def _chip(self, img: Image.Image, draw: ImageDraw.ImageDraw, x1: int, text: str,
              fill, outline, ink) -> Tuple[int, int, int, int]:
        font = self.chrome_bold
        tw = int(font.getlength(text))
        w, h = tw + 20, 22
        x0 = x1 - w
        y0 = (CHROME_H - h) // 2
        pill = _aa_round(w, h, 6, fill, outline)
        img.paste(pill, (x0, y0), pill)
        draw.text((x0 + 10, y0 + h // 2), text, font=font, fill=ink, anchor="lm")
        return (x0, y0, x0 + w, y0 + h)

    def _draw_chrome(self, frame: Image.Image, width: int) -> None:
        """Header strip inside the terminal: state, session, target, actions."""
        if not self.chrome:
            self._disconnect_rect = self._reconnect_rect = None
            return
        profile = getattr(self.session, "profile", None)
        name = profile.name if profile else "session"
        target = profile.display_host() if profile else ""
        alive = bool(self.session.alive)
        key = (width, name, target, alive, self.connecting, self.agent, bool(self.on_reconnect),
               self.screen.cols, self.screen.rows)
        if self._chrome_cache is None or self._chrome_cache[0] != key:
            self._disconnect_rect = self._reconnect_rect = None
            strip = frame.crop((0, 0, width, CHROME_H))
            self._paint_chrome(strip, ImageDraw.Draw(strip), width, name, target, alive)
            self._chrome_cache = (key, strip, (self._disconnect_rect, self._reconnect_rect))
        _key, strip, (self._disconnect_rect, self._reconnect_rect) = self._chrome_cache
        frame.paste(strip, (0, 0))

    def _paint_chrome(self, img, draw, width: int, name: str, target: str, alive: bool) -> None:
        cy = CHROME_H // 2
        if self.connecting:
            dot, state = theme.WARNING, "connecting"
        elif alive:
            dot, state = theme.SUCCESS, ""
        else:
            dot, state = theme.FAINT, "disconnected"
        draw.ellipse((14, cy - 4, 22, cy + 4), fill=_to_rgb(dot))
        x = 30
        f, fb = self.chrome_font, self.chrome_bold
        right_limit = width - 14

        # actions on the right
        x1 = right_limit
        if alive and not self.connecting:
            rect = self._chip(img, draw, x1, "Disconnect", theme.TERM_CHROME,
                              theme.BORDER, _to_rgb(theme.FG_DIM))
            self._disconnect_rect = (rect[0], rect[1] - 2, rect[2], rect[3] + 2)
            x1 = rect[0] - 10
        elif not alive and not self.connecting and self.on_reconnect:
            rect = self._chip(img, draw, x1, "Reconnect", theme.ACCENT, None,
                              _to_rgb(theme.ACCENT_FG))
            self._reconnect_rect = (rect[0], rect[1] - 2, rect[2], rect[3] + 2)
            x1 = rect[0] - 10
        if self.agent:
            who, doing = self.agent
            text = f"{who}: {doing}" if doing else f"{who} is working here"
            room = max(90, int((x1 - x) * 0.6))
            while len(text) > 4 and fb.getlength(text) + 20 > room:
                text = text[:-2] + "…"
            rect = self._chip(img, draw, x1, text, theme.ACCENT, None, _to_rgb(theme.ACCENT_FG))
            x1 = rect[0] - 10
        meta = f"{self.screen.cols}×{self.screen.rows}"
        meta_w = f.getlength(meta)
        if x1 - meta_w > x + 120:
            draw.text((x1 - meta_w, cy), meta, font=f, fill=_to_rgb(theme.TERM_MUTED), anchor="lm")
            x1 -= meta_w + 14

        label = name
        room = x1 - x
        while label and fb.getlength(label) > room:
            label = label[:-2] + "…" if len(label) > 2 else ""
        draw.text((x, cy), label, font=fb, fill=_to_rgb(theme.FG), anchor="lm")
        x += fb.getlength(label) + 10
        extra = state or target
        if extra and x1 - x > 40:
            while extra and f.getlength(extra) > x1 - x:
                extra = extra[:-2] + "…" if len(extra) > 2 else ""
            draw.text((x, cy), extra, font=f, fill=_to_rgb(theme.TERM_MUTED), anchor="lm")

    def _colours(self, cell) -> Tuple[tuple, Optional[tuple]]:
        amap = theme.ansi_map()
        fg, bg = cell[1], cell[2]
        if fg is not None:
            fg = amap.get(fg, fg)
            if theme.LIGHT and bg is None:
                fg = _legible_on_light(fg)
        if bg is not None:
            bg = amap.get(bg, bg)
        if cell[3] & REVERSE:
            fg, bg = (bg or _to_rgb(theme.TERM_BG)), (fg or _to_rgb(theme.TERM_FG))
        return (fg or _to_rgb(theme.TERM_FG)), bg

    def _draw_row(self, row, cols: int, hits, sel, alpha: float) -> Image.Image:
        """One text row as an image. `hits` are search matches and `sel` the
        selected columns, both (first, last + 1)."""
        cw, ch = self.cell_w, self.cell_h
        term_bg = _to_rgb(theme.TERM_BG)
        img = Image.new("RGB", (cols * cw, ch), term_bg)
        draw = ImageDraw.Draw(img)
        for c0, c1 in hits:
            draw.rectangle((c0 * cw, 0, c1 * cw - 1, ch - 1), fill=_to_rgb(theme.TERM_SEARCH))
        limit = min(cols, len(row))
        runs = []
        c = 0
        while c < limit:
            cell = row[c]
            start = c
            c += 1
            while c < limit and row[c][1:] == cell[1:]:
                c += 1
            fg, bg = self._colours(cell)
            runs.append((start, c, fg, bg, cell[3]))
            if bg is not None:
                draw.rectangle((start * cw, 0, c * cw - 1, ch - 1), fill=bg)
        if sel:
            draw.rectangle((sel[0] * cw, 0, sel[1] * cw - 1, ch - 1), fill=_to_rgb(theme.TERM_SEL))
        for start, end, fg, bg, attrs in runs:
            text = "".join(row[i][0] for i in range(start, end))
            if not text.strip():
                continue
            base_bg = bg if bg is not None else term_bg
            colour = fg
            if attrs & DIM:
                colour = _blend(base_bg, colour, 0.55)
            if alpha < 1.0:
                colour = _blend(base_bg, colour, alpha)
            font = self.font_bold if attrs & BOLD else self.font
            x0 = start * cw
            if text.isascii():
                draw.text((x0, 1), text, font=font, fill=colour)
            else:
                # glyphs outside ASCII may have other advances: pin each to its cell
                for i, chch in enumerate(text):
                    if chch != " ":
                        draw.text((x0 + i * cw, 1), chch, font=font, fill=colour)
            if attrs & UNDERLINE:
                draw.line((x0, ch - 2, end * cw - 1, ch - 2), fill=colour)
        return img

    def _redraw(self) -> None:
        if not self.width or not self.height or not self.font:
            return
        now = time.monotonic()
        screen = self.screen
        view = screen.view()
        img = self._background(self.width, self.height).copy()
        cols, ch = screen.cols, self.cell_h
        top_abs = screen.view_start_abs()

        hit_rows: Dict[int, list] = {}
        for r, c0, c1 in (screen.find(self.search, view) if self.search else []):
            hit_rows.setdefault(r, []).append((c0, c1))

        cache, used = self._row_cache, {}
        sel = self.selection
        for r, row in enumerate(view[:screen.rows]):
            alpha = 1.0
            if self.animations and row.revealed and now - row.revealed < FADE:
                alpha = max(0.15, (now - row.revealed) / FADE)
            # selection in absolute lines, so it follows the text
            absolute, span = top_abs + r, None
            if sel and sel[0] <= absolute <= sel[2]:
                span = (sel[1] if absolute == sel[0] else 0,
                        min(cols, sel[3] + 1 if absolute == sel[2] else cols))
            hits = tuple(hit_rows.get(r, ()))
            key = (tuple(row), cols, hits, span)
            strip = cache.get(key) if alpha == 1.0 else None
            if strip is None:
                strip = self._draw_row(row, cols, hits, span, alpha)
            if alpha == 1.0:
                used[key] = strip
            img.paste(strip, (self.text_left, self.text_top + r * ch))
        if len(cache) > 4 * screen.rows:
            cache.clear()
        cache.update(used)

        draw = ImageDraw.Draw(img)
        self._draw_chrome(img, self.width)
        self._draw_links(img, draw)
        self._draw_cursor(img, draw, view, now)
        self._draw_overlays(img, draw, now)
        self._show(img)
        if self._live and (self.width, self.height) == self._live:
            self._end_live()
        self._blink_on = self._blink_phase(now)
        self._last_state = self._state_key(now)
        self._dirty = False

    def _draw_live(self, w: int, h: int) -> None:
        """Paint the window at a size it is being dragged to. The text stays as
        it is; only the padding, border and header around it are drawn anew, on
        top of the last frame, which makes a step cheap."""
        self._live = (w, h)
        canvas, ch = self.canvas, self.cell_h
        screen = self.screen
        top = CHROME_H if self.chrome else CORNER + 2
        room = max(1, (h - self.text_top - 4) // ch)
        # getting shorter hides rows: keep the line with the cursor in sight
        shift = max(0, screen.cy + 1 - room) if room < screen.rows and not screen.offset else 0
        canvas.move("frame", 0, -shift * ch - self._live_dy)
        self._live_dy = -shift * ch
        right = self.text_left + screen.cols * self.cell_w
        bottom = self.text_top + min(room, screen.rows) * ch
        side, edge = CORNER + 2, 2 if self.agent else 1
        line = theme.ACCENT if self.agent else theme.BORDER
        canvas.delete("live")
        for box, fill in (((0, top, self.text_left, h), theme.TERM_BG),
                          ((right, top, w, h), theme.TERM_BG),
                          ((0, bottom, w, h), theme.TERM_BG),
                          ((0, top, w, self.text_top), theme.TERM_BG),
                          ((0, top, edge, h), line), ((w - edge, top, w, h), line),
                          ((0, h - edge, w, h), line)):
            if box[2] > box[0] and box[3] > box[1]:
                canvas.create_rectangle(*box, fill=fill, width=0, tags="live")
        card = self._background(w, h)
        head = card.crop((0, 0, w, top))
        self._draw_chrome(head, w)
        self._live_photos = []
        for x, y, img in ((0, 0, head), (0, h - side, card.crop((0, h - side, side, h))),
                          (w - side, h - side, card.crop((w - side, h - side, w, h)))):
            photo = ImageTk.PhotoImage(img, master=canvas)
            self._live_photos.append(photo)
            canvas.create_image(x, y, image=photo, anchor="nw", tags="live")

    def _end_live(self) -> None:
        if self._live is None:
            return
        self._live = None
        self.canvas.delete("live")
        self.canvas.move("frame", 0, -self._live_dy)
        self._live_dy = 0
        self._live_photos = []
        self._dirty = True

    def _show(self, img: Image.Image) -> None:
        """Hand a frame to Tk, only the bands that differ from the last one."""
        size, last, step = img.size, self._last_image, self.BAND_H
        self._last_image = img
        tops = range(0, size[1], step)
        if size != self._photo_size:
            keep = size[0] == self._photo_size[0]     # only the height changed
            if not keep:
                self.canvas.delete("frame")
                self._bands = []
            del self._bands[len(tops):]
            self.canvas.delete(*[f"band{i}" for i in range(len(tops), self._photo_size[1] // step + 2)])
            self._photo_size = size
            last = None
        if last is None and self._live:           # new images start at their usual place
            self.canvas.move("frame", 0, -self._live_dy)
            self._live_dy = 0
        diff = ImageChops.difference(img, last) if last is not None else None
        for i, top in enumerate(tops):
            box = (0, top, size[0], top + step)      # past the bottom edge: black, never visible
            if i >= len(self._bands):
                photo = ImageTk.PhotoImage(img.crop(box), master=self.canvas)
                self._bands.append(photo)
                self.canvas.create_image(0, top, image=photo, anchor="nw", tags=("frame", f"band{i}"))
            elif diff is None or diff.crop(box).getbbox():
                self._bands[i].paste(img.crop(box))

    def _blink_phase(self, now: float) -> bool:
        return not self.blink or ((now - self._blink_epoch) % BLINK) < BLINK * 0.6

    def _draw_cursor(self, img, draw, view, now: float) -> None:
        screen = self.screen
        # the cursor lives in the live buffer; never draw it in scrollback
        if not screen.cursor_visible or screen.offset or not self.session.alive:
            return
        cx = self.text_left + screen.cx * self.cell_w
        cy = self.text_top + screen.cy * self.cell_h
        cw, ch = self.cell_w, self.cell_h
        colour = _to_rgb(theme.TERM_CURSOR)
        if not self._focused:
            draw.rectangle((cx, cy, cx + cw - 1, cy + ch - 1), outline=colour)
            return
        if not self._blink_phase(now):
            return
        if self.cursor_style == "bar":
            draw.rectangle((cx, cy, cx + 1, cy + ch - 1), fill=colour)
        elif self.cursor_style == "underline":
            draw.rectangle((cx, cy + ch - 3, cx + cw - 1, cy + ch - 1), fill=colour)
        else:
            draw.rectangle((cx, cy, cx + cw - 1, cy + ch - 1), fill=colour)
            row = screen.buffer()[screen.cy] if screen.cy < len(screen.buffer()) else None
            if row is not None and screen.cx < len(row):
                cell = row[screen.cx]
                if cell[0] != " ":
                    font = self.font_bold if cell[3] & BOLD else self.font
                    draw.text((cx, cy + 1), cell[0], font=font,
                              fill=_to_rgb(theme.readable_on(theme.TERM_CURSOR)))

    def _draw_paste(self, img, draw) -> None:
        """The held paste, drawn where its text would appear."""
        self._paste_rect = None
        if self.pending_paste is None or self.screen.offset:
            return
        text, hint = pasting.label(self.pending_paste), "Enter to run  ·  Esc to discard  ·  click to show"
        tw, hw = int(self.font.getlength(text)), int(self.chrome_font.getlength(hint))
        w, h = tw + 12, self.cell_h
        limit = self.width - self.PAD_X
        x0 = max(4, min(self.text_left + self.screen.cx * self.cell_w, limit - w))
        y0 = self.text_top + self.screen.cy * self.cell_h
        pill = _aa_round(w, h, 5, theme.ACCENT_WASH, theme.ACCENT)
        img.paste(pill, (x0, y0), pill)
        draw.text((x0 + 6, y0 + 1), text, font=self.font, fill=_to_rgb(theme.FG))
        self._paste_rect = (x0, y0, x0 + w, y0 + h)
        # the hint goes beside the chip, or on a neighbouring line if it won't fit
        hx, hy = x0 + w + 12, y0 + h // 2
        if hx + hw > limit:
            below = self.screen.cy + 1 < self.screen.rows
            hx, hy = max(4, min(x0, limit - hw)), hy + (h if below else -h)
        draw.rectangle((hx - 4, hy - h // 2, hx + hw + 4, hy + h // 2 - 1), fill=_to_rgb(theme.TERM_BG))
        draw.text((hx, hy), hint, font=self.chrome_font, fill=_to_rgb(theme.TERM_MUTED), anchor="lm")

    def _draw_overlays(self, img, draw, now: float) -> None:
        screen = self.screen
        self._jump_rect = None
        f = self.chrome_font
        self._draw_paste(img, draw)
        # scroll position: thin thumb on the right edge
        total = screen.total_lines()
        if total > screen.rows and (screen.offset or now - self._scrolled_at < 1.2):
            track_top = self.text_top
            track_h = screen.rows * self.cell_h
            thumb_h = max(24, int(track_h * screen.rows / total))
            pos = 1.0 - (screen.offset / max(1, total - screen.rows))
            ty = track_top + int((track_h - thumb_h) * pos)
            thumb = _aa_round(5, thumb_h, 2, theme.BORDER_STRONG)
            img.paste(thumb, (self.width - 9, ty), thumb)
        if screen.offset:
            text = f"↓  {screen.offset} line{'s' if screen.offset != 1 else ''} below"
            tw = int(f.getlength(text))
            w, h = tw + 24, 26
            x0 = self.width - w - 18
            y0 = self.height - h - 12
            pill = _aa_round(w, h, h // 2, theme.CARD, theme.BORDER)
            img.paste(pill, (x0, y0), pill)
            draw.text((x0 + 12, y0 + h // 2), text, font=f, fill=_to_rgb(theme.FG_DIM), anchor="lm")
            self._jump_rect = (x0, y0, x0 + w, y0 + h)
        if self._toast and now < self._toast[1]:
            text = self._toast[0]
            tw = int(f.getlength(text))
            w, h = tw + 28, 28
            x0 = (self.width - w) // 2
            y0 = self.text_top + 6
            pill = _aa_round(w, h, 8, theme.CARD, theme.BORDER)
            img.paste(pill, (x0, y0), pill)
            draw.ellipse((x0 + 11, y0 + h // 2 - 3, x0 + 17, y0 + h // 2 + 3),
                         fill=_to_rgb(theme.SUCCESS))
            draw.text((x0 + 22, y0 + h // 2), text, font=f, fill=_to_rgb(theme.FG), anchor="lm")
        elif self._toast:
            self._toast = None

    def snapshot(self) -> Optional[Image.Image]:
        """Return the most recently rendered frame as a PIL image (for tests/screenshots)."""
        return self._last_image

    def start(self) -> None:
        self._tick()

    def _state_key(self, now: float):
        toast_on = bool(self._toast and now < self._toast[1])
        thumb_on = bool(self.screen.offset or now - self._scrolled_at < 1.2)
        return (self._blink_phase(now), toast_on, thumb_on, bool(self.session.alive),
                self.connecting)

    def _animating(self, now: float) -> bool:
        """True when the next frame would differ from the one already on screen."""
        if self._state_key(now) != self._last_state:
            return True
        if self.animations:
            return any(row.revealed and now - row.revealed < FADE for row in self.screen.view())
        return False

    def _tick(self) -> None:
        if not self._alive:
            return
        try:
            if not self.covered and (self._dirty or self._animating(time.monotonic())):
                self._redraw()
            self._after = self.canvas.after(self.FRAME_MS, self._tick)
        except tk.TclError:
            self._alive = False

    def stop(self) -> None:
        self._alive = False
        self._cancel_resize_job()
        after = getattr(self, "_after", None)
        if after:
            try:
                self.canvas.after_cancel(after)
            except Exception:
                pass
