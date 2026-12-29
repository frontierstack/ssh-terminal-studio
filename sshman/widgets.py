"""Modern UI components for Tkinter.

Tk's own widgets cannot draw rounded or anti-aliased shapes, so these
components render their backgrounds with PIL (supersampled, then scaled
down) and composite them on a canvas. Every component reads its colours from
`theme` when it paints and exposes `refresh()` so a theme switch can repaint
it in place.

    Button      primary / secondary / ghost / danger / success, sm / md / lg
    Segmented   segmented control (one of N)
    Switch      on/off toggle with a label (and optional description)
    TextField   rounded single-line input; placeholder, masked + show/hide, icon
    TextArea    rounded multi-line input
    Select      rounded dropdown that opens a PopupMenu
    Stepper     - value + for small integer ranges
    PopupMenu   flat context menu with shortcuts, separators, danger items
    ScrollFrame vertically scrolling container
"""
from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageTk

from . import theme, winshot

_SCALE = 3
_CACHE: Dict[tuple, ImageTk.PhotoImage] = {}


def clear_cache() -> None:
    _CACHE.clear()


def _rgba(colour, alpha: int = 255):
    if colour is None:
        return None
    if isinstance(colour, tuple):
        return colour[:3] + (alpha,)
    return tuple(int(colour[i:i + 2], 16) for i in (1, 3, 5)) + (alpha,)


def rounded_photo(widget, w: int, h: int, r: int, fill=None, outline=None,
                  width: int = 1) -> Optional[ImageTk.PhotoImage]:
    """Anti-aliased rounded rectangle as a Tk photo (transparent outside)."""
    w, h = int(w), int(h)
    if w < 2 or h < 2:
        return None
    key = (id(widget.tk), "rr", w, h, r, fill, outline, width)
    photo = _CACHE.get(key)
    if photo is not None:
        return photo
    s = _SCALE
    img = Image.new("RGBA", (w * s, h * s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    radius = max(0, min(r, w // 2, h // 2)) * s
    box = (0, 0, w * s - 1, h * s - 1)
    if fill is not None or outline is not None:
        draw.rounded_rectangle(box, radius=radius, fill=_rgba(fill),
                               outline=_rgba(outline), width=width * s if outline else 0)
    img = img.resize((w, h), Image.LANCZOS)
    if len(_CACHE) > 1500:
        _CACHE.clear()
    photo = ImageTk.PhotoImage(img, master=widget)
    _CACHE[key] = photo
    return photo


def shadow_photo(widget, w: int, h: int, r: int, blur: int, alpha: int) -> ImageTk.PhotoImage:
    """Soft drop shadow of a w x h rounded rectangle, with `2 * blur` px of
    margin on every side for the falloff."""
    key = (id(widget.tk), "shadow", w, h, r, blur, alpha)
    photo = _CACHE.get(key)
    if photo is not None:
        return photo
    pad = blur * 2
    mask = Image.new("L", (w + pad * 2, h + pad * 2), 0)
    ImageDraw.Draw(mask).rounded_rectangle((pad, pad, pad + w - 1, pad + h - 1),
                                           radius=r, fill=alpha)
    img = Image.new("RGBA", mask.size, (0, 0, 0, 0))
    img.putalpha(mask.filter(ImageFilter.GaussianBlur(blur)))
    photo = ImageTk.PhotoImage(img, master=widget)
    _CACHE[key] = photo
    return photo


def circle_photo(widget, d: int, fill, outline=None) -> Optional[ImageTk.PhotoImage]:
    return rounded_photo(widget, d, d, d // 2 + 1, fill, outline)


def parent_bg(widget, fallback: Optional[str] = None) -> str:
    try:
        return widget.cget("bg")
    except tk.TclError:
        return fallback or theme.BG


def make_font(widget, size: int = 10, bold: bool = False, family: Optional[str] = None) -> tkfont.Font:
    fam, sz, weight = theme.ui_font(size, bold, family)
    return tkfont.Font(widget, family=fam, size=sz, weight=weight)


def ellipsize(font: tkfont.Font, text: str, max_width: int) -> str:
    if max_width <= 0 or font.measure(text) <= max_width:
        return text
    while text and font.measure(text + "…") > max_width:
        text = text[:-1]
    return text + "…"


# ------------------------------------------------------------------ Button --
class Tooltip:
    """A small label that appears after resting the pointer on a widget."""

    def __init__(self, widget, text: str):
        self.widget, self.text = widget, text
        self._job = None
        self._top: Optional[tk.Toplevel] = None
        widget.bind("<Enter>", self._arm, add="+")
        for event in ("<Leave>", "<ButtonPress-1>", "<Destroy>"):
            widget.bind(event, self._hide, add="+")

    def _arm(self, _event=None) -> None:
        self._hide()
        self._job = self.widget.after(500, self._show)

    def _show(self) -> None:
        self._job = None
        w = self.widget
        self._top = top = tk.Toplevel(w, bg=theme.BORDER)
        top.withdraw()
        top.overrideredirect(True)
        tk.Label(top, text=self.text, bg=theme.CARD, fg=theme.FG, font=theme.ui_font(8), padx=8,
                 pady=4).pack(padx=1, pady=1)
        top.update_idletasks()
        x = w.winfo_rootx() + (w.winfo_width() - top.winfo_reqwidth()) // 2
        top.geometry(f"+{max(4, min(x, w.winfo_screenwidth() - top.winfo_reqwidth() - 4)) if x < w.winfo_screenwidth() else x}"
                     f"+{w.winfo_rooty() + w.winfo_height() + 4}")
        top.deiconify()
        top.lift()

    def _hide(self, _event=None) -> None:
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except tk.TclError:
                pass
            self._job = None
        if self._top is not None:
            try:
                self._top.destroy()
            except tk.TclError:
                pass
            self._top = None


def _icon_popout(c, x, y, ink) -> None:
    c.create_line(x, y - 4, x - 5, y - 4, x - 5, y + 6, x + 5, y + 6, x + 5, y + 1, fill=ink, width=1.4)
    c.create_line(x - 1, y + 2, x + 6, y - 5, fill=ink, width=1.4)
    c.create_line(x + 2, y - 6, x + 6, y - 6, x + 6, y - 1, fill=ink, width=1.4)


def _icon_dock(c, x, y, ink) -> None:
    c.create_rectangle(x - 7, y - 5, x + 6, y + 5, outline=ink, width=1.4)
    c.create_rectangle(x + 1, y - 5, x + 6, y + 5, outline=ink, fill=ink)


DRAWN_ICONS = {"popout": _icon_popout, "dock": _icon_dock}


class Button(tk.Canvas):
    HEIGHTS = {"sm": 26, "md": 32, "lg": 38}
    PADS = {"sm": 10, "md": 14, "lg": 18}

    def __init__(self, master, text: str = "", command: Optional[Callable] = None,
                 variant: str = "secondary", size: str = "md", icon: Optional[str] = None,
                 width: Optional[int] = None, bg: Optional[str] = None, bold: bool = True,
                 tooltip: Optional[str] = None):
        self._h = self.HEIGHTS.get(size, 32)
        self._bg_override = bg
        super().__init__(master, height=self._h, width=10, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=1, bg=bg or parent_bg(master))
        self.text = text
        self.command = command
        self.variant = variant
        self.size = size
        self.icon = icon
        self._fixed_w = width
        self._bold = bold
        self._hover = False
        self._pressed = False
        self._focus = False
        self.enabled = True
        self._font = make_font(self, 9 if size == "sm" else 10, bold)
        self._icon_font = make_font(self, 10 if size == "sm" else 11, False)
        self.bind("<Enter>", lambda _e: self._set(hover=True))
        self.bind("<Leave>", lambda _e: self._set(hover=False, pressed=False))
        self.bind("<ButtonPress-1>", lambda _e: self._set(pressed=True))
        self.bind("<ButtonRelease-1>", self._release)
        self.bind("<FocusIn>", lambda _e: self._set(focus=True))
        self.bind("<FocusOut>", lambda _e: self._set(focus=False))
        self.bind("<Return>", lambda _e: self.invoke())
        self.bind("<space>", lambda _e: self.invoke())
        if tooltip:
            Tooltip(self, tooltip)
        self._layout()

    # api
    def invoke(self) -> None:
        if self.enabled and self.command:
            self.command()

    def set_text(self, text: str) -> None:
        self.text = text
        self._layout()

    def set_variant(self, variant: str) -> None:
        self.variant = variant
        self._draw()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        self.configure(cursor="hand2" if enabled else "arrow")
        self._draw()

    def refresh(self) -> None:
        self.configure(bg=self._bg_override or parent_bg(self.master))
        self._font = make_font(self, 9 if self.size == "sm" else 10, self._bold)
        self._icon_font = make_font(self, 10 if self.size == "sm" else 11, False)
        self._layout()

    # internals
    def _release(self, event) -> None:
        inside = 0 <= event.x <= self.winfo_width() and 0 <= event.y <= self.winfo_height()
        was = self._pressed
        self._set(pressed=False)
        if was and inside:
            self.invoke()

    def _set(self, **state) -> None:
        for k, v in state.items():
            setattr(self, "_" + k, v)
        self._draw()

    def _layout(self) -> None:
        pad = self.PADS.get(self.size, 14)
        w = self._font.measure(self.text) if self.text else 0
        if self.icon:
            w += self._icon_font.measure(self.icon) + (6 if self.text else 0)
        total = self._fixed_w or (w + pad * 2 if self.text else self._h)
        self._wpx = max(self._h, total)
        self.configure(width=self._wpx)
        self._draw()

    def _palette(self) -> Tuple[Optional[str], Optional[str], str]:
        v, hov, prs = self.variant, self._hover and self.enabled, self._pressed and self.enabled
        t = theme
        if v == "primary":
            fill = t.ACCENT_HOVER if hov else t.ACCENT
            if prs:
                fill = theme.mix(t.ACCENT, "#000000", 0.15)
            return fill, None, t.ACCENT_FG
        if v == "success":
            fill = theme.mix(t.SUCCESS, "#ffffff", 0.1) if hov else t.SUCCESS
            return fill, None, theme.readable_on(t.SUCCESS)
        if v == "danger":
            fill = t.ERROR_WASH if hov else None
            if prs:
                fill = theme.mix(t.BG, t.ERROR, 0.24)
            return fill, theme.mix(t.BG, t.ERROR, 0.45), t.ERROR
        if v == "ghost":
            fill = t.CARD_HOVER if hov else None
            if prs:
                fill = t.BORDER_SOFT
            return fill, None, t.FG if hov else t.FG_DIM
        if v == "subtle":
            fill = t.CARD_HOVER if hov else t.CARD
            return fill, None, t.FG
        # secondary
        fill = t.CARD_HOVER if hov else t.CARD
        if prs:
            fill = t.BORDER_SOFT
        return fill, t.BORDER, t.FG

    def _draw(self) -> None:
        self.delete("all")
        fill, border, fg = self._palette()
        if not self.enabled:
            fg = theme.FAINT
        radius = 6 if self.size == "sm" else 7
        img = rounded_photo(self, self._wpx, self._h, radius, fill, border)
        if img:
            self.create_image(0, 0, image=img, anchor="nw")
        if self._focus:
            ring = rounded_photo(self, self._wpx, self._h, radius, None, theme.FOCUS, 2)
            if ring:
                self.create_image(0, 0, image=ring, anchor="nw")
        cy = self._h // 2
        if self.icon in DRAWN_ICONS:
            DRAWN_ICONS[self.icon](self, self._wpx // 2, cy, fg)
        elif self.icon and self.text:
            iw = self._icon_font.measure(self.icon)
            tw = self._font.measure(self.text)
            x = (self._wpx - (iw + 6 + tw)) // 2
            self.create_text(x, cy, text=self.icon, font=self._icon_font, fill=fg, anchor="w")
            self.create_text(x + iw + 6, cy, text=self.text, font=self._font, fill=fg, anchor="w")
        else:
            self.create_text(self._wpx // 2, cy, text=self.text or self.icon or "",
                             font=self._font if self.text else self._icon_font, fill=fg)


# --------------------------------------------------------------- Segmented --
class Segmented(tk.Canvas):
    def __init__(self, master, options: Sequence[Tuple[str, str]], value: str,
                 command: Optional[Callable[[str], None]] = None, bg: Optional[str] = None,
                 height: int = 32):
        super().__init__(master, height=height, width=10, highlightthickness=0, bd=0,
                         cursor="hand2", bg=bg or parent_bg(master))
        self.options = list(options)
        self.labels = dict(self.options)
        self.value = value
        self.command = command
        self._h = height
        self._bg_override = bg
        self._font = make_font(self, 9, True)
        self._hover: Optional[str] = None
        self.bind("<Button-1>", self._click)
        self.bind("<Motion>", self._motion)
        self.bind("<Leave>", lambda _e: self._set_hover(None))
        self._layout()

    def get(self) -> str:
        return self.value

    def select(self, value: str) -> None:
        if value not in self.labels:
            return
        self.value = value
        self._draw()
        if self.command:
            self.command(value)

    def refresh(self) -> None:
        self.configure(bg=self._bg_override or parent_bg(self.master))
        self._font = make_font(self, 9, True)
        self._layout()

    def _layout(self) -> None:
        self._segs: List[Tuple[int, int, str]] = []
        x = 3
        for value, label in self.options:
            w = self._font.measure(label) + 26
            self._segs.append((x, x + w, value))
            x += w
        self._wpx = x + 3
        self.configure(width=self._wpx)
        self._draw()

    def _at(self, x: int) -> Optional[str]:
        for x0, x1, value in self._segs:
            if x0 <= x < x1:
                return value
        return None

    def _click(self, event) -> None:
        value = self._at(event.x)
        if value:
            self.select(value)

    def _motion(self, event) -> None:
        self._set_hover(self._at(event.x))

    def _set_hover(self, value) -> None:
        if value != self._hover:
            self._hover = value
            self._draw()

    def _draw(self) -> None:
        self.delete("all")
        track = rounded_photo(self, self._wpx, self._h, 8, theme.INPUT_BG, theme.BORDER)
        if track:
            self.create_image(0, 0, image=track, anchor="nw")
        for x0, x1, value in self._segs:
            on = value == self.value
            if on or value == self._hover:
                thumb = rounded_photo(self, x1 - x0, self._h - 6, 6,
                                      theme.ACCENT if on else theme.CARD_HOVER)
                if thumb:
                    self.create_image(x0, 3, image=thumb, anchor="nw")
            self.create_text((x0 + x1) // 2, self._h // 2, text=self.labels[value],
                             font=self._font,
                             fill=theme.ACCENT_FG if on else theme.FG_DIM)


# ------------------------------------------------------------------ Switch --
class Switch(tk.Frame):
    W, H = 36, 20

    def __init__(self, master, text: str = "", variable: Optional[tk.BooleanVar] = None,
                 command: Optional[Callable[[bool], None]] = None,
                 description: str = "", bg: Optional[str] = None):
        super().__init__(master, bg=bg or parent_bg(master))
        self._bg_override = bg
        self.variable = variable or tk.BooleanVar(value=False)
        self._last = False
        self.command = command
        self.text = text
        self.canvas = tk.Canvas(self, width=self.W, height=self.H, highlightthickness=0,
                                bd=0, cursor="hand2", bg=self.cget("bg"), takefocus=1)
        self.canvas.grid(row=0, column=0, rowspan=2 if description else 1, sticky="n",
                         pady=(1, 0))
        self.label = tk.Label(self, text=text, bg=self.cget("bg"), fg=theme.FG,
                              font=theme.ui_font(10), cursor="hand2", anchor="w")
        self.label.grid(row=0, column=1, sticky="w", padx=(10, 0))
        self.desc = None
        if description:
            self.desc = tk.Label(self, text=description, bg=self.cget("bg"), fg=theme.MUTED,
                                 font=theme.ui_font(9), anchor="w", justify="left",
                                 wraplength=380)
            self.desc.grid(row=1, column=1, sticky="w", padx=(10, 0))
        for w in (self.canvas, self.label):
            w.bind("<Button-1>", lambda _e: self.toggle())
        self.canvas.bind("<space>", lambda _e: self.toggle())
        self.canvas.bind("<FocusIn>", lambda _e: self._draw())
        self.canvas.bind("<FocusOut>", lambda _e: self._draw())
        self._trace = self.variable.trace_add("write", lambda *_: self._draw())
        self.bind("<Destroy>", self._untrace, add="+")
        self._draw()

    def _untrace(self, event) -> None:
        if event.widget is self:
            try:
                self._last = bool(self.variable.get())
                self.variable.trace_remove("write", self._trace)
            except tk.TclError:
                pass
            # let go of it here: left to the garbage collector it could be freed
            # on a worker thread, where Tk may not be called
            self.variable = None

    def get(self) -> bool:
        return self._last if self.variable is None else bool(self.variable.get())

    def set(self, value: bool) -> None:
        self.variable.set(bool(value))

    def toggle(self) -> None:
        self.variable.set(not self.variable.get())
        if self.command:
            self.command(self.get())

    def refresh(self) -> None:
        bg = self._bg_override or parent_bg(self.master)
        self.configure(bg=bg)
        self.canvas.configure(bg=bg)
        self.label.configure(bg=bg, fg=theme.FG, font=theme.ui_font(10))
        if self.desc:
            self.desc.configure(bg=bg, fg=theme.MUTED, font=theme.ui_font(9))
        self._draw()

    def _draw(self) -> None:
        c = self.canvas
        c.delete("all")
        on = self.get()
        track_fill = theme.ACCENT if on else theme.BORDER_STRONG
        track = rounded_photo(c, self.W, self.H, self.H // 2, track_fill)
        if track:
            c.create_image(0, 0, image=track, anchor="nw")
        d = self.H - 6
        knob = circle_photo(c, d, "#ffffff" if on or theme.LIGHT else theme.FG_DIM)
        x = self.W - d - 3 if on else 3
        if knob:
            c.create_image(x, 3, image=knob, anchor="nw")
        try:
            focused = self.focus_get() is c
        except (KeyError, tk.TclError):
            focused = False
        if focused:
            ring = rounded_photo(c, self.W, self.H, self.H // 2, None, theme.FOCUS, 2)
            if ring:
                c.create_image(0, 0, image=ring, anchor="nw")


# --------------------------------------------------------------- TextField --
class TextField(tk.Canvas):
    def __init__(self, master, value: str = "", width: int = 260, height: int = 34,
                 placeholder: str = "", masked: bool = False, icon: Optional[str] = None,
                 bg: Optional[str] = None, mono: bool = False,
                 on_change: Optional[Callable[[str], None]] = None):
        super().__init__(master, width=width, height=height, highlightthickness=0, bd=0,
                         bg=bg or parent_bg(master))
        self._bg_override = bg
        self._h = height
        self.masked = masked
        self.icon = icon
        self.placeholder = placeholder
        self.on_change = on_change
        self._hover = False
        self._focus = False
        self._mono = mono
        self.entry = tk.Entry(self, relief="flat", bd=0, highlightthickness=0,
                              show="•" if masked else "")
        self._style_entry()
        self.entry.insert(0, value)
        self._left = 12 + (20 if icon else 0)
        self._win = self.create_window(self._left, height // 2, window=self.entry, anchor="w")
        self.toggle = None
        if masked:
            self.toggle = tk.Label(self, text="Show", cursor="hand2", padx=6,
                                   font=theme.ui_font(9, True))
            self.toggle.bind("<Button-1>", lambda _e: self.toggle_mask())
            self._toggle_win = self.create_window(width - 8, height // 2, window=self.toggle,
                                                  anchor="e")
            self._style_entry()
        self._ph = None
        for w in (self, self.entry):
            w.bind("<Enter>", lambda _e: self._set(hover=True), add="+")
            w.bind("<Leave>", lambda _e: self._set(hover=False), add="+")
        self.bind("<Button-1>", lambda _e: self.focus())
        self.entry.bind("<FocusIn>", lambda _e: self._set(focus=True), add="+")
        self.entry.bind("<FocusOut>", lambda _e: self._set(focus=False), add="+")
        self.entry.bind("<KeyRelease>", self._changed, add="+")
        self.entry.bind("<<Paste>>", lambda _e: self.after_idle(self._changed), add="+")
        self.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    # api
    def get(self) -> str:
        return self.entry.get()

    def set(self, value: str) -> None:
        self.entry.delete(0, "end")
        self.entry.insert(0, value)
        self._draw()

    def focus(self) -> None:
        # an empty field hides its entry behind the placeholder, and a hidden
        # entry cannot take keyboard focus: reveal it first
        self.itemconfigure(self._win, state="normal")
        self.delete("ph")
        self.entry.focus_set()

    def toggle_mask(self) -> None:
        shown = self.entry.cget("show") == ""
        self.entry.configure(show="•" if shown else "")
        if self.toggle:
            self.toggle.configure(text="Show" if shown else "Hide")

    def refresh(self) -> None:
        self.configure(bg=self._bg_override or parent_bg(self.master))
        self._style_entry()
        self._draw()

    # internals
    def _style_entry(self) -> None:
        font = ("Cascadia Mono", 10) if self._mono else theme.ui_font(10)
        self.entry.configure(bg=theme.INPUT_BG, fg=theme.FG, insertbackground=theme.FG,
                             selectbackground=theme.ACCENT, selectforeground=theme.ACCENT_FG,
                             disabledbackground=theme.INPUT_BG, font=font,
                             insertwidth=1)
        if getattr(self, "toggle", None):
            self.toggle.configure(bg=theme.INPUT_BG, fg=theme.ACCENT, font=theme.ui_font(9, True))

    def _changed(self, _event=None) -> None:
        self._draw()
        if self.on_change:
            self.on_change(self.get())

    def _set(self, **state) -> None:
        for k, v in state.items():
            setattr(self, "_" + k, v)
        self._draw()

    def _draw(self) -> None:
        w = max(20, self.winfo_width() if self.winfo_width() > 2 else int(self.cget("width")))
        h = self._h
        self.delete("bg")
        border = theme.ACCENT if self._focus else (theme.BORDER_STRONG if self._hover else theme.BORDER)
        img = rounded_photo(self, w, h, 7, theme.INPUT_BG, border)
        if img:
            self.create_image(0, 0, image=img, anchor="nw", tags="bg")
        if self._focus:
            ring = rounded_photo(self, w, h, 7, None, theme.ACCENT, 2)
            if ring:
                self.create_image(0, 0, image=ring, anchor="nw", tags="bg")
        if self.icon:
            self.create_text(13, h // 2, text=self.icon, fill=theme.MUTED,
                             font=theme.ui_font(11), anchor="w", tags="bg")
        right = 12
        if self.toggle is not None:
            self.coords(self._toggle_win, w - 6, h // 2)
            right = 8 + self.toggle.winfo_reqwidth() + 4
        self.itemconfigure(self._win, width=max(10, w - self._left - right), height=h - 10)
        self.coords(self._win, self._left, h // 2)
        self.tag_lower("bg")
        # placeholder: drawn on the canvas, so the entry is hidden while it shows
        self.delete("ph")
        if self.placeholder and not self.entry.get() and not self._focus:
            self.itemconfigure(self._win, state="hidden")
            self.create_text(self._left, h // 2, text=self.placeholder, fill=theme.FAINT,
                             font=theme.ui_font(10), anchor="w", tags="ph")
        else:
            self.itemconfigure(self._win, state="normal")

    def bind_entry(self, sequence: str, func) -> None:
        self.entry.bind(sequence, func, add="+")


class TextArea(tk.Canvas):
    def __init__(self, master, value: str = "", width: int = 260, lines: int = 3,
                 bg: Optional[str] = None, mono: bool = False):
        self._font_spec = ("Cascadia Mono", 10) if mono else theme.ui_font(10)
        probe = tkfont.Font(master, font=self._font_spec)
        height = lines * probe.metrics("linespace") + 18
        super().__init__(master, width=width, height=height, highlightthickness=0, bd=0,
                         bg=bg or parent_bg(master))
        self._bg_override = bg
        self._h = height
        self._focus = False
        self._hover = False
        self.text = tk.Text(self, relief="flat", bd=0, highlightthickness=0, wrap="word",
                            height=lines, undo=True)
        self._style()
        self.text.insert("1.0", value)
        self._win = self.create_window(12, 9, window=self.text, anchor="nw")
        self.text.bind("<FocusIn>", lambda _e: self._set(focus=True), add="+")
        self.text.bind("<FocusOut>", lambda _e: self._set(focus=False), add="+")
        for w in (self, self.text):
            w.bind("<Enter>", lambda _e: self._set(hover=True), add="+")
            w.bind("<Leave>", lambda _e: self._set(hover=False), add="+")
        self.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    def get(self) -> str:
        return self.text.get("1.0", "end-1c")

    def set(self, value: str) -> None:
        self.text.delete("1.0", "end")
        self.text.insert("1.0", value)

    def refresh(self) -> None:
        self.configure(bg=self._bg_override or parent_bg(self.master))
        self._style()
        self._draw()

    def _style(self) -> None:
        self.text.configure(bg=theme.INPUT_BG, fg=theme.FG, insertbackground=theme.FG,
                            selectbackground=theme.ACCENT, selectforeground=theme.ACCENT_FG,
                            font=self._font_spec, insertwidth=1, padx=0, pady=0)

    def _set(self, **state) -> None:
        for k, v in state.items():
            setattr(self, "_" + k, v)
        self._draw()

    def _draw(self) -> None:
        w = max(20, self.winfo_width() if self.winfo_width() > 2 else int(self.cget("width")))
        self.delete("bg")
        border = theme.ACCENT if self._focus else (theme.BORDER_STRONG if self._hover else theme.BORDER)
        img = rounded_photo(self, w, self._h, 7, theme.INPUT_BG, border)
        if img:
            self.create_image(0, 0, image=img, anchor="nw", tags="bg")
        if self._focus:
            ring = rounded_photo(self, w, self._h, 7, None, theme.ACCENT, 2)
            if ring:
                self.create_image(0, 0, image=ring, anchor="nw", tags="bg")
        self.itemconfigure(self._win, width=max(10, w - 24), height=self._h - 18)
        self.tag_lower("bg")


# ------------------------------------------------------------------ Select --
class Select(tk.Canvas):
    def __init__(self, master, values: Sequence[str], value: str,
                 command: Optional[Callable[[str], None]] = None, width: int = 220,
                 height: int = 34, bg: Optional[str] = None,
                 display: Optional[Callable[[str], str]] = None):
        super().__init__(master, width=width, height=height, highlightthickness=0, bd=0,
                         cursor="hand2", takefocus=1, bg=bg or parent_bg(master))
        self._bg_override = bg
        self.values = list(values)
        self.value = value
        self.command = command
        self.display = display or (lambda v: v)
        self._h = height
        self._hover = False
        self._open = False
        self._font = make_font(self, 10)
        self.bind("<Button-1>", lambda _e: self.open())
        self.bind("<space>", lambda _e: self.open())
        self.bind("<Return>", lambda _e: self.open())
        self.bind("<Enter>", lambda _e: self._set(hover=True))
        self.bind("<Leave>", lambda _e: self._set(hover=False))
        self.bind("<FocusIn>", lambda _e: self._draw())
        self.bind("<FocusOut>", lambda _e: self._draw())
        self.bind("<Configure>", lambda _e: self._draw())
        self._draw()

    def get(self) -> str:
        return self.value

    def set(self, value: str, notify: bool = True) -> None:
        self.value = value
        self._draw()
        if notify and self.command:
            self.command(value)

    def open(self) -> None:
        items = [(self.display(v), (lambda v=v: self.set(v)), {"checked": v == self.value})
                 for v in self.values]
        menu = PopupMenu(self, items, min_width=max(160, self.winfo_width()), max_height=320)
        self._open = True
        self._draw()
        menu.on_close = lambda: (setattr(self, "_open", False), self._draw()
                                 if self.winfo_exists() else None)
        menu.show(self.winfo_rootx(), self.winfo_rooty() + self._h + 4)

    def refresh(self) -> None:
        self.configure(bg=self._bg_override or parent_bg(self.master))
        self._font = make_font(self, 10)
        self._draw()

    def _set(self, **state) -> None:
        for k, v in state.items():
            setattr(self, "_" + k, v)
        self._draw()

    def _draw(self) -> None:
        if not self.winfo_exists():
            return
        w = max(40, self.winfo_width() if self.winfo_width() > 2 else int(self.cget("width")))
        h = self._h
        self.delete("all")
        try:
            focused = self.focus_get() is self
        except (KeyError, tk.TclError):
            focused = False
        active = self._open or focused
        border = theme.ACCENT if active else (theme.BORDER_STRONG if self._hover else theme.BORDER)
        img = rounded_photo(self, w, h, 7, theme.INPUT_BG, border)
        if img:
            self.create_image(0, 0, image=img, anchor="nw")
        label = ellipsize(self._font, self.display(self.value), w - 44)
        self.create_text(12, h // 2, text=label, font=self._font, fill=theme.FG, anchor="w")
        # chevron
        cx, cy = w - 16, h // 2
        self.create_line(cx - 4, cy - 2, cx, cy + 2, cx + 4, cy - 2, fill=theme.MUTED,
                         width=1.6, capstyle="round", joinstyle="round")


# ----------------------------------------------------------------- Stepper --
class Stepper(tk.Frame):
    def __init__(self, master, value: int, minimum: int, maximum: int,
                 command: Optional[Callable[[int], None]] = None, suffix: str = "",
                 bg: Optional[str] = None):
        super().__init__(master, bg=bg or parent_bg(master))
        self._bg_override = bg
        self.value = value
        self.minimum, self.maximum = minimum, maximum
        self.command = command
        self.suffix = suffix
        self.minus = Button(self, icon="−", variant="secondary", command=lambda: self.step(-1),
                            width=32)
        self.minus.pack(side="left")
        self.label = tk.Label(self, width=6, bg=self.cget("bg"), fg=theme.FG,
                              font=theme.ui_font(10, True))
        self.label.pack(side="left", padx=4)
        self.plus = Button(self, icon="+", variant="secondary", command=lambda: self.step(1),
                           width=32)
        self.plus.pack(side="left")
        self._paint()

    def get(self) -> int:
        return self.value

    def set(self, value: int, notify: bool = True) -> None:
        value = max(self.minimum, min(self.maximum, int(value)))
        changed = value != self.value
        self.value = value
        self._paint()
        if changed and notify and self.command:
            self.command(value)

    def step(self, delta: int) -> None:
        self.set(self.value + delta)

    def refresh(self) -> None:
        bg = self._bg_override or parent_bg(self.master)
        self.configure(bg=bg)
        self.minus.refresh()
        self.plus.refresh()
        self._paint()

    def _paint(self) -> None:
        self.label.configure(text=f"{self.value}{self.suffix}", bg=self.cget("bg"), fg=theme.FG)
        self.minus.set_enabled(self.value > self.minimum)
        self.plus.set_enabled(self.value < self.maximum)


# --------------------------------------------------------------- PopupMenu --
class PopupMenu:
    """Flat popup menu. items: (label, command, opts) tuples or None for a
    separator. opts keys: shortcut, enabled, danger, checked."""

    _current: Optional["PopupMenu"] = None

    def __init__(self, master, items: Sequence, min_width: int = 200, max_height: int = 0):
        self.master = master
        self.items = list(items)
        self.min_width = min_width
        self.max_height = max_height
        self.top: Optional[tk.Toplevel] = None
        self.on_close: Optional[Callable] = None

    def show(self, x: int, y: int) -> None:
        if PopupMenu._current is not None:
            PopupMenu._current.close()
        PopupMenu._current = self
        top = tk.Toplevel(self.master)
        self.top = top
        top.withdraw()
        top.overrideredirect(True)
        try:
            top.attributes("-topmost", True)
        except tk.TclError:
            pass
        top.configure(bg=theme.BORDER)
        body = tk.Frame(top, bg=theme.CARD, padx=4, pady=4)
        body.pack(padx=1, pady=1, fill="both", expand=True)
        holder = body
        if self.max_height and len(self.items) * 30 > self.max_height:
            sf = ScrollFrame(body, bg=theme.CARD, height=self.max_height)
            sf.pack(fill="both", expand=True)
            holder = sf.inner
        font = theme.ui_font(10)
        small = theme.ui_font(9)
        for item in self.items:
            if item is None:
                tk.Frame(holder, bg=theme.BORDER, height=1).pack(fill="x", pady=4, padx=8)
                continue
            label, command, opts = (list(item) + [{}])[:3]
            opts = opts or {}
            enabled = opts.get("enabled", True)
            fg = theme.ERROR if opts.get("danger") else theme.FG
            if not enabled:
                fg = theme.FAINT
            row = tk.Frame(holder, bg=theme.CARD, cursor="hand2" if enabled else "arrow")
            row.pack(fill="x")
            check = tk.Label(row, text="✓" if opts.get("checked") else "", width=2,
                             bg=theme.CARD, fg=theme.ACCENT, font=small, anchor="w")
            check.pack(side="left", padx=(6, 0), pady=5)
            text = tk.Label(row, text=label, bg=theme.CARD, fg=fg, font=font, anchor="w")
            text.pack(side="left", fill="x", expand=True, pady=5)
            parts = [row, check, text]
            if opts.get("shortcut"):
                sc = tk.Label(row, text=opts["shortcut"], bg=theme.CARD, fg=theme.FAINT,
                              font=small)
                sc.pack(side="right", padx=(18, 10))
                parts.append(sc)
            if enabled:
                def enter(_e, ps=parts):
                    for p in ps:
                        p.configure(bg=theme.CARD_HOVER)

                def leave(_e, ps=parts):
                    for p in ps:
                        p.configure(bg=theme.CARD)

                def click(_e, cmd=command):
                    self.close()
                    if cmd:
                        cmd()

                for p in parts:
                    p.bind("<Enter>", enter)
                    p.bind("<Leave>", leave)
                    p.bind("<ButtonRelease-1>", click)
        top.update_idletasks()
        w = max(self.min_width, top.winfo_reqwidth())
        h = top.winfo_reqheight()
        sw, sh = top.winfo_screenwidth(), top.winfo_screenheight()
        x = max(0, min(x, sw - w - 4))
        if y + h > sh - 40:
            y = max(0, y - h - 8)
        top.geometry(f"{w}x{h}+{x}+{y}")
        top.deiconify()
        top.lift()
        top.focus_force()
        top.bind("<Escape>", lambda _e: self.close())
        top.bind("<FocusOut>", self._focus_out)

    def _focus_out(self, _event) -> None:
        def check() -> None:
            if self.top is None:
                return
            try:
                focus = self.top.focus_get()
            except (KeyError, tk.TclError):
                focus = None
            if focus is None or focus.winfo_toplevel() is not self.top:
                self.close()
        if self.top is not None:
            self.top.after(10, check)

    def close(self) -> None:
        if self.top is not None:
            try:
                self.top.destroy()
            except tk.TclError:
                pass
            self.top = None
            if PopupMenu._current is self:
                PopupMenu._current = None
            if self.on_close:
                try:
                    self.on_close()
                except tk.TclError:
                    pass


# ------------------------------------------------------------- ScrollFrame --
class ScrollFrame(tk.Frame):
    def __init__(self, master, bg: Optional[str] = None, height: int = 400, **kw):
        super().__init__(master, bg=bg or parent_bg(master), **kw)
        self._bg_override = bg
        self.canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=self.cget("bg"),
                                height=height)
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview,
                                 style="Thin.Vertical.TScrollbar")
        self.inner = tk.Frame(self.canvas, bg=self.cget("bg"))
        self._win = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.inner.bind("<Configure>", self._sync)
        self.canvas.bind("<Configure>", self._sync)
        self.bind("<Enter>", lambda _e: self._wheel(True))
        self.bind("<Leave>", self._leave)
        self._bar_shown = False
        self._refits: dict = {}
        self._refit_job = None
        self._still: Optional[tuple] = None       # (canvas item, photo, spot, at the end?)
        self._thaw_job = None

    def refit(self, widget, fit: Callable[[], None]) -> None:
        """`widget` got a new width and has to work out its height again. All
        that ask are done together, without moving what the user looks at."""
        self._refits[widget] = fit
        if self._refit_job is not None:
            self.after_cancel(self._refit_job)
        self._refit_job = self.after(40, self._refit_all)

    def _spot(self) -> tuple:
        """What is in view: (at the end?, first visible item, where it is)"""
        top = self.canvas.winfo_rooty()
        items = self.inner.winfo_children()
        while len(items) == 1:            # a list inside a frame: look at its items
            items = items[0].winfo_children()
        anchor = next((w for w in items if w.winfo_rooty() + w.winfo_height() > top), None)
        return (self.canvas.yview()[1] >= 0.999, anchor,
                anchor.winfo_rooty() - top if anchor is not None else 0)

    def _refit_all(self, spot: Optional[tuple] = None) -> None:
        if self._refit_job is not None:
            self.after_cancel(self._refit_job)
            self._refit_job = None
        waiting, self._refits = self._refits, {}
        try:
            at_end, anchor, offset = spot or self._spot()
            for widget, fit in waiting.items():
                if widget.winfo_exists():
                    fit()
            self.update_idletasks()
            total = max(1, self.inner.winfo_reqheight())
            self.canvas.configure(scrollregion=(0, 0, self.canvas.winfo_width(), total))
            if at_end:
                self.canvas.yview_moveto(1.0)
            elif anchor is not None and anchor.winfo_exists():
                self.canvas.yview_moveto(max(0, anchor.winfo_rooty() - self.inner.winfo_rooty() - offset)
                                         / total)
        except tk.TclError:
            pass

    # While a window edge is dragged, laying out and painting a long list of
    # widgets on every step is what makes it stutter. A still picture stands in
    # for them until the drag pauses.
    def freeze(self) -> None:
        if self._still is None:
            try:
                image = winshot.grab(self.canvas)
                if image is None:
                    return
                spot = self._spot()
                photo = ImageTk.PhotoImage(image, master=self.canvas)
            except (OSError, tk.TclError):
                return
            at_end = spot[0] and self._bar_shown
            item = self.canvas.create_image(0, 0, image=photo, anchor="sw" if at_end else "nw")
            self._still = (item, photo, spot, at_end)
            self.canvas.itemconfigure(self._win, state="hidden")
            self._place_still()
        if self._thaw_job is not None:
            self.after_cancel(self._thaw_job)
        self._thaw_job = self.after(140, self.thaw)

    def _place_still(self) -> None:
        item, _photo, _spot, at_end = self._still
        self.canvas.coords(item, 0, self.canvas.canvasy(self.canvas.winfo_height() if at_end else 0))

    def thaw(self) -> None:
        """Back to the real thing, laid out for the size it has now."""
        if self._thaw_job is not None:
            self.after_cancel(self._thaw_job)
            self._thaw_job = None
        if self._still is None:
            return
        (item, _photo, spot, _end), self._still = self._still, None
        try:
            self.canvas.itemconfigure(self._win, state="normal", width=self.canvas.winfo_width())
            self.canvas.delete(item)
            self.update_idletasks()
            self._refit_all(spot)
        except tk.TclError:
            pass

    def _leave(self, event) -> None:
        # <Leave> also fires when the pointer moves onto a child widget
        try:
            w = self.winfo_containing(event.x_root, event.y_root)
        except (KeyError, tk.TclError):
            w = None
        while w is not None:
            if w is self:
                return
            w = w.master
        self._wheel(False)

    def _on_scroll(self, first, last) -> None:
        self.bar.set(first, last)
        need = float(first) > 0.0 or float(last) < 1.0
        if need and not self._bar_shown:
            self.bar.pack(side="right", fill="y", before=self.canvas)
            self._bar_shown = True
        elif not need and self._bar_shown:
            self.bar.pack_forget()
            self._bar_shown = False

    def _sync(self, _event=None) -> None:
        if self._still is not None:
            self._place_still()
            return
        self.canvas.itemconfigure(self._win, width=self.canvas.winfo_width())
        self.canvas.configure(scrollregion=(0, 0, self.canvas.winfo_width(),
                                            max(self.inner.winfo_reqheight(),
                                                self.inner.winfo_height() if _event is None else 0)))

    def request_sync(self) -> None:
        """Content changed size: re-measure on the next idle. Re-applying the
        item height makes Tk re-read the frame's requested size — it does not
        always shrink a canvas window by itself (seen in new toplevels)."""
        if getattr(self, "_sync_pending", False):
            return
        self._sync_pending = True

        def run():
            self._sync_pending = False
            if self._still is not None:
                return                    # thaw() measures everything again
            try:
                self.canvas.itemconfigure(self._win, height=self.inner.winfo_reqheight())
                self.canvas.itemconfigure(self._win, height=0)
                self.canvas.update_idletasks()
                self.canvas.itemconfigure(self._win, width=self.canvas.winfo_width())
                self.canvas.configure(scrollregion=(0, 0, self.canvas.winfo_width(),
                                                    self.inner.winfo_reqheight()))
            except tk.TclError:
                pass
        self.after_idle(run)

    def _wheel(self, on: bool) -> None:
        if on:
            self.bind_all("<MouseWheel>", self._on_wheel)
        else:
            self.unbind_all("<MouseWheel>")

    def _on_wheel(self, event) -> None:
        if not self._bar_shown:
            return
        widget = event.widget
        # let editable multi-line boxes scroll themselves (read-only text
        # blocks, like chat messages, scroll the page instead)
        if isinstance(widget, tk.Text) and str(widget.cget("state")) == "normal":
            return
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def scroll_to_top(self) -> None:
        self.canvas.yview_moveto(0)


def section_header(master, title: str, subtitle: str = "", bg: Optional[str] = None) -> tk.Frame:
    bg = bg or parent_bg(master)
    box = tk.Frame(master, bg=bg)
    tk.Label(box, text=title, bg=bg, fg=theme.FG, font=theme.ui_font(11, True),
             anchor="w").pack(anchor="w")
    if subtitle:
        tk.Label(box, text=subtitle, bg=bg, fg=theme.MUTED, font=theme.ui_font(9),
                 anchor="w", justify="left", wraplength=520).pack(anchor="w", pady=(1, 0))
    return box


def field_label(master, text: str, hint: str = "", bg: Optional[str] = None) -> tk.Frame:
    bg = bg or parent_bg(master)
    box = tk.Frame(master, bg=bg)
    tk.Label(box, text=text, bg=bg, fg=theme.FG_DIM, font=theme.ui_font(9, True),
             anchor="w").pack(side="left")
    if hint:
        tk.Label(box, text=hint, bg=bg, fg=theme.FAINT, font=theme.ui_font(9),
                 anchor="w").pack(side="left", padx=(6, 0))
    return box


def divider(master, bg: Optional[str] = None) -> tk.Frame:
    return tk.Frame(master, bg=bg or theme.BORDER_SOFT, height=1)
