"""Main window: profile sidebar, session tabs, terminal area, status bar, dialogs.

Tkinter + PIL only. Sidebar and tab bar are canvas art with hit regions
(`(x0, y0, x1, y1, action, value)`), rebuilt on every redraw; buttons, fields
and dialogs use the components in `widgets.py`; terminal pixels come from the
PIL renderer in `terminal.py`.
"""
from __future__ import annotations

import datetime
import gc
import os
import queue
import re
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog
from tkinter import font as tkfont
from typing import Callable, Dict, List, Optional, Tuple

from . import mcp_ui, theme, widgets
from .config import DEFAULT_SETTINGS, Profile, ProfileStore
from .mcp_server import McpServer
from .drop import FileDrops
from .reorder import CardDrag
from .ssh import build_ssh_command, make_session
from .terminal import CHROME_H, TerminalWidget
from .ai import PROVIDERS, provider_for
from .chat import APPROVALS, ChatPanel
from .widgets import (Button, PopupMenu, ScrollFrame, Segmented, Select, Stepper, Switch,
                      TextArea, TextField, divider, field_label, section_header)

HEADER_H = 56
SIDEBAR_W = 300
SIDEBAR_MIN = 68
TABBAR_H = 44
FOOTER_H = 34
CARD_H = 88
CARD_GAP = 8
RAIL_D = 38            # avatar diameter in the collapsed rail
WHEEL_PX = 24
COLLAPSE_STEPS = 20
COLLAPSE_MS = 12

_CTRL, _SHIFT = 0x0004, 0x0001


def _canvas_width(canvas, default: int) -> int:
    """winfo_width() returns 1 before the widget is mapped; fall back then."""
    w = canvas.winfo_width()
    return w if w > 2 else default


def _ellipsis(font: tkfont.Font, text: str, max_width: int) -> str:
    """Shorten `text` so it fits in max_width pixels, with an ellipsis."""
    return widgets.ellipsize(font, text, max_width)


def _initials(name: str) -> str:
    words = [w for w in re.split(r"[\s_\-.]+", name or "") if w]
    if not words:
        return "?"
    if len(words) == 1:
        return words[0][:2].upper()
    return (words[0][0] + words[1][0]).upper()


def _safe_filename(name: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", name or "session").strip("._") or "session"


class _PreviewSession:
    """Stand-in session for the settings preview terminal."""
    kind = "preview"
    alive = True

    def __init__(self):
        self.profile = Profile(name="Preview", type="local", work_dir="~/projects")

    def send(self, _text):
        pass

    def resize(self, _rows, _cols):
        pass

    def close(self):
        pass


# short lines, so the preview fits the dialog at every font size
_PREVIEW_ROWS = 6
_PREVIEW_TEXT = (
    "\x1b[38;5;75m~/app\x1b[0m \x1b[38;5;120m›\x1b[0m ls\r\n"
    "\x1b[1;34msrc\x1b[0m  \x1b[32mbuild.sh\x1b[0m  \x1b[33mapp.yml\x1b[0m\r\n"
    "\x1b[38;5;75m~/app\x1b[0m \x1b[38;5;120m›\x1b[0m git status -s\r\n"
    " \x1b[31mM\x1b[0m main.py  \x1b[35m??\x1b[0m notes.txt\r\n"
    "\x1b[38;5;75m~/app\x1b[0m \x1b[38;5;120m›\x1b[0m "
)


class App:
    def __init__(self, store: ProfileStore, root: Optional[tk.Tk] = None,
                 known_hosts: str = ""):
        self.store = store
        self.root = root or tk.Tk()
        self.root.title("SSH Terminal Studio")
        if root is None:
            self.root.geometry("1280x820")
        self.root.minsize(860, 540)
        self._icon = None
        try:
            icon_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "app.png")
            self._icon = tk.PhotoImage(master=self.root, file=icon_path)
            self.root.iconphoto(True, self._icon)    # also used by dialogs
        except (tk.TclError, OSError):
            pass
        self.known_hosts = known_hosts
        widgets.clear_cache()
        widgets.wheel_on_x11(self.root)

        self.sessions: Dict[str, object] = {}
        self.terminals: Dict[str, TerminalWidget] = {}
        self.tabs: List[dict] = []
        self.active: Optional[str] = None
        self.selected: Optional[str] = None
        self.query = ""
        self.filter_fav = False
        self.filter_tag: Optional[str] = None
        self.status_text = "ready"
        self.status_state = "idle"      # idle | connecting | connected | error
        self.settings = dict(DEFAULT_SETTINGS)
        self.settings.update(getattr(store, "settings", {}))
        self.sort = "manual" if self.settings.get("profile_sort") == "manual" else "name"
        theme.set_theme(self.settings.get("theme", "midnight"))
        theme.set_ui_font(self.settings.get("ui_font", theme.UI_FAMILY))
        self.root.configure(bg=theme.BG)
        theme.apply_styles(self.root)
        self.sidebar_collapsed = bool(self.settings.get("sidebar_collapsed", False))
        self._side_width = SIDEBAR_MIN if self.sidebar_collapsed else SIDEBAR_W
        self._animating = False
        self._anim_mode = "cards"
        self._hit_regions: List[tuple] = []
        self._slots: List[tuple] = []        # (profile id, top) of every card drawn
        self.drag = CardDrag(self)
        self._tab_regions: List[tuple] = []
        self._hover: Optional[str] = None
        self._hover_btn: Optional[tuple] = None
        self._tab_hover: Optional[tuple] = None
        self._footer_key: Optional[str] = None
        self._footer_text = ""
        self._tab_sig = None
        self._status_sig = None
        self._ui_queue: queue.Queue = queue.Queue()
        self._tab_seq = 0
        self._settings_dlg: Optional[tk.Toplevel] = None
        self.chat: Optional[ChatPanel] = None
        # where each running agent works: agent id -> {"tab", "who", "doing"}
        self.agent_spots: Dict[int, dict] = {}
        self._typed_at = 0.0                 # last key sent to a terminal
        self._side_drawn: Optional[Tuple[int, int]] = None   # (width, content height)
        self._side_job = None
        self._window_sizes: Dict[str, tuple] = {}
        self._output_at = 0.0                # last output from any session
        self._upkeep_at = 0.0
        # A collection may delete Tk fonts and images, and it runs on whichever
        # thread happens to trigger it. Off the Tk thread that call never
        # returns, so automatic collection is off and _poll does it instead.
        gc.disable()
        self._gc_full_at = time.monotonic()

        self._font_cache: Dict[tuple, tkfont.Font] = {}
        self._theme_widgets: List[tuple] = []
        self._custom_widgets: List[object] = []
        self._make_fonts()

        self._build_shell()
        self.root.bind("<Key>", self._on_key)
        self.root.bind("<Configure>", self._on_window_size, add="+")
        self.root.protocol("WM_DELETE_WINDOW", self.quit)
        self.root.after(40, self._poll)
        if self.sidebar_collapsed:
            self._apply_side_width(self._side_width)
        self._draw_sidebar()
        self._show_welcome()
        self._refresh_subtitle()
        self.drops = FileDrops(self, self.root)
        self.mcp = McpServer(self, lambda *a: mcp_ui.ask(self, *a))
        if self.settings.get("mcp_enabled") and not self.mcp.start():
            self._set_status("MCP server: " + self.mcp.error, "error")

    # ------------------------------------------------------------------ fonts --
    def _ui_font(self, size: int, bold: bool = False) -> tkfont.Font:
        """Cached Tkinter font object: canvas create_text is about twice as
        cheap with a real font object as with a (family, size, style) tuple."""
        key = (theme.UI_FAMILY, size, bold)
        font = self._font_cache.get(key)
        if font is None:
            family, sz, weight = theme.ui_font(size, bold)
            font = tkfont.Font(self.root, family=family, size=sz, weight=weight)
            self._font_cache[key] = font
        return font

    def _make_fonts(self) -> None:
        self._status_font = self._ui_font(9)
        self._tab_font = self._ui_font(10)
        self._name_font = self._ui_font(10)
        self._chip_font = self._ui_font(8)
        self._btn_font = self._ui_font(9, True)

    # ------------------------------------------------------------------ theme --
    def _apply_theme(self) -> None:
        """Re-render every already-built surface with the active palette and
        interface font (theme/font changes take effect without a restart)."""
        theme.set_theme(self.settings.get("theme", "midnight"))
        theme.set_ui_font(self.settings.get("ui_font", theme.UI_FAMILY))
        theme.apply_styles(self.root)
        self.root.configure(bg=theme.BG)
        self._font_cache.clear()
        self._make_fonts()
        for widget, bg, fg, size, bold in self._theme_widgets:
            try:
                if bg:
                    widget.configure(bg=getattr(theme, bg))
                if fg:
                    widget.configure(fg=getattr(theme, fg))
                if size is not None:
                    widget.configure(font=theme.ui_font(size, bold))
            except tk.TclError:
                pass
        for widget in self._custom_widgets:
            try:
                widget.refresh()
            except tk.TclError:
                pass
        self._draw_logo()
        for term in self.terminals.values():
            term.apply_theme()
        self._footer_key = None
        self._footer_text = ""
        self._status_sig = None
        self._draw_status()
        self._draw_sidebar()
        self._draw_tabbar()
        self._refresh_subtitle()
        self._refresh_footer()
        self._show_welcome()

    def _themed(self, widget, bg: str = "BG", fg: Optional[str] = None,
                size: Optional[int] = None, bold: bool = False):
        """Register a shell widget so a theme or interface-font change can
        re-style it in place instead of only affecting widgets built later."""
        self._theme_widgets.append((widget, bg, fg, size, bold))
        if bg:
            widget.configure(bg=getattr(theme, bg))
        if fg:
            widget.configure(fg=getattr(theme, fg))
        if size is not None:
            widget.configure(font=theme.ui_font(size, bold))
        return widget

    def _custom(self, widget):
        self._custom_widgets.append(widget)
        return widget

    # ------------------------------------------------------------ construction --
    def _build_shell(self) -> None:
        # ---- header
        header = self._themed(tk.Frame(self.root, height=HEADER_H), "BG_SOFT")
        header.pack(fill="x")
        header.pack_propagate(False)
        self._themed(tk.Frame(self.root, height=1), "BORDER_SOFT").pack(fill="x")

        brand = self._themed(tk.Frame(header), "BG_SOFT")
        brand.pack(side="left", padx=(16, 0))
        self.logo = self._themed(tk.Canvas(brand, width=32, height=32, highlightthickness=0),
                                 "BG_SOFT")
        self.logo.pack(side="left")
        self._draw_logo()
        title = self._themed(tk.Frame(brand), "BG_SOFT")
        title.pack(side="left", padx=(10, 0))
        self._themed(tk.Label(title, text="SSH Terminal Studio", anchor="w"),
                     "BG_SOFT", "FG", 11, True).pack(anchor="w")
        self.subtitle = self._themed(tk.Label(title, text="", anchor="w"), "BG_SOFT", "MUTED", 8)
        self.subtitle.pack(anchor="w")

        actions = self._themed(tk.Frame(header), "BG_SOFT")
        actions.pack(side="right", padx=(0, 14))
        self.btn_settings = self._custom(Button(actions, icon="⚙", variant="ghost",
                                                command=self.open_settings, width=34))
        self.btn_settings.pack(side="right", padx=(6, 0))
        self.btn_ai = self._custom(Button(actions, text="Assistant", variant="secondary",
                                          command=self.toggle_assistant))
        self.btn_ai.pack(side="right", padx=(6, 0))
        self.btn_export = self._custom(Button(actions, text="Export", variant="secondary",
                                              command=self.export_profiles, bold=False))
        self.btn_export.pack(side="right", padx=(6, 0))
        self.btn_import = self._custom(Button(actions, text="Import", variant="secondary",
                                              command=self._import_menu, bold=False))
        self.btn_import.pack(side="right", padx=(6, 0))
        self.btn_new = self._custom(Button(actions, text="New profile", icon="+",
                                           variant="primary", command=self.new_profile))
        self.btn_new.pack(side="right", padx=(6, 0))
        self._header_buttons = [self.btn_new, self.btn_import, self.btn_export, self.btn_settings]

        search_wrap = self._themed(tk.Frame(header), "BG_SOFT")
        search_wrap.pack(side="left", padx=(28, 10))
        self.search = self._custom(TextField(search_wrap, width=250, height=32, icon="⌕",
                                             placeholder="Search profiles   Ctrl+Shift+F",
                                             on_change=self._on_search))
        self.search.pack(side="left")
        self.search.bind_entry("<Escape>", lambda _e: (self.search.set(""),
                                                       self._on_search(""),
                                                       self._focus_terminal()))
        self.search.bind_entry("<Return>", lambda _e: self._connect_first_match())

        # ---- body
        body = self._themed(tk.Frame(self.root))
        body.pack(fill="both", expand=True)

        self.side_frame = self._themed(tk.Frame(body, width=self._side_width), "BG_SOFT")
        self.side_frame.pack(side="left", fill="y")
        self.side_frame.pack_propagate(False)
        self.side = self._themed(tk.Canvas(self.side_frame, width=self._side_width, height=600,
                                           highlightthickness=0, yscrollincrement=1), "BG_SOFT")
        # The canvas is taller than its frame and never changes height with the
        # window: Tk repaints all of a canvas that is resized, on every step of
        # a drag, and this one is the most expensive to paint.
        self.side.place(x=0, y=0, relwidth=1, height=600)
        self.side.bind("<Button-1>", self._on_side_press)
        self.side.bind("<B1-Motion>", self._on_side_drag)
        self.side.bind("<ButtonRelease-1>", self._on_side_release)
        self.side.bind("<Escape>", self._on_side_escape)
        self.side.bind("<Motion>", self._on_side_motion)
        self.side.bind("<Leave>", lambda _e: self._clear_side_hover())
        self.side.bind("<Button-3>", self._on_side_right)
        self.side.bind("<MouseWheel>", self._on_side_wheel)
        self.side_frame.bind("<Configure>", self._on_side_configure)
        self._themed(tk.Frame(body, width=1), "BORDER_SOFT").pack(side="left", fill="y")

        main = self._themed(tk.Frame(body))
        main.pack(side="left", fill="both", expand=True)
        self._main_area = main

        self.tabbar = self._themed(tk.Canvas(main, height=TABBAR_H, highlightthickness=0))
        self.tabbar.pack(fill="x")
        self.tabbar.bind("<Button-1>", self._on_tab_click)
        self.tabbar.bind("<Button-2>", self._on_tab_middle)
        self.tabbar.bind("<Motion>", self._on_tab_motion)
        self.tabbar.bind("<Leave>", lambda _e: self._set_tab_hover(None))
        self.tabbar.bind("<Configure>", lambda e: self._draw_tabbar())

        self.term_frame = self._themed(tk.Frame(main))
        self.term_frame.pack(fill="both", expand=True, padx=14, pady=(4, 14))
        self.term_frame.grid_rowconfigure(0, weight=1)
        self.term_frame.grid_columnconfigure(0, weight=1)
        self.welcome: Optional[tk.Frame] = None

        # ---- status bar
        self._themed(tk.Frame(self.root, height=1), "BORDER_SOFT").pack(fill="x")
        footer = self._themed(tk.Frame(self.root, height=FOOTER_H), "BG_SOFT")
        footer.pack(fill="x")
        footer.pack_propagate(False)
        self.status = self._themed(tk.Canvas(footer, width=250, height=FOOTER_H,
                                             highlightthickness=0), "BG_SOFT")
        self.status.pack(side="left", padx=(8, 0))
        self.status.bind("<Configure>", lambda _e: self._draw_status(force=True))
        self.footer_info = self._themed(tk.Label(footer, text="", anchor="w"),
                                        "BG_SOFT", "MUTED", 9)
        self.footer_info.pack(side="left", padx=(6, 8))
        self.chip_frame = self._themed(tk.Frame(footer), "BG_SOFT")
        self.chip_frame.pack(side="left", padx=4)
        self.footer_hint = self._themed(tk.Label(
            footer, text="Ctrl+Shift+C copy  ·  Ctrl+Shift+V paste  ·  Ctrl+, settings"),
            "BG_SOFT", "FAINT", 8)
        self.footer_hint.pack(side="right", padx=14)
        self._draw_status(force=True)
        if self.settings.get("ai_panel"):
            self.root.after(10, self.toggle_assistant)

    def _draw_logo(self) -> None:
        c = self.logo
        c.delete("all")
        img = widgets.rounded_photo(c, 32, 32, 8, theme.ACCENT)
        if img:
            c.create_image(0, 0, image=img, anchor="nw")
        c.create_text(16, 16, text=">_", fill=theme.ACCENT_FG,
                      font=("Cascadia Mono", 11, "bold"))

    # ---------------------------------------------------------------- welcome --
    def _show_welcome(self) -> None:
        """Empty state shown in the terminal area while no tab is open."""
        if self.welcome is not None:
            try:
                self.welcome.destroy()
            except tk.TclError:
                pass
            self.welcome = None
        if self.tabs:
            return
        bg = theme.BG
        wrap = tk.Frame(self.term_frame, bg=bg)
        wrap.grid(row=0, column=0, sticky="nsew")
        self.welcome = wrap
        box = tk.Frame(wrap, bg=bg)
        box.place(relx=0.5, rely=0.45, anchor="center")
        mark = tk.Canvas(box, width=56, height=56, bg=bg, highlightthickness=0)
        mark.pack()
        img = widgets.rounded_photo(mark, 56, 56, 14, theme.ACCENT_WASH, theme.ACCENT_DIM)
        if img:
            mark.create_image(0, 0, image=img, anchor="nw")
        mark.create_text(28, 28, text=">_", fill=theme.ACCENT, font=("Cascadia Mono", 16, "bold"))
        tk.Label(box, text="No open sessions", bg=bg, fg=theme.FG,
                 font=theme.ui_font(15, True)).pack(pady=(16, 4))
        tk.Label(box, text="Pick a profile in the sidebar, or create one to get started.",
                 bg=bg, fg=theme.MUTED, font=theme.ui_font(10)).pack()
        row = tk.Frame(box, bg=bg)
        row.pack(pady=(18, 22))
        Button(row, text="New profile", icon="+", variant="primary",
               command=self.new_profile).pack(side="left", padx=4)
        Button(row, text="Open local shell", variant="secondary",
               command=self.open_local_shell).pack(side="left", padx=4)
        Button(row, text="Import ssh config", variant="ghost",
               command=self.import_ssh_config, bold=False).pack(side="left", padx=4)
        keys = tk.Frame(box, bg=bg)
        keys.pack()
        for combo, what in (("Ctrl+Shift+T", "connect selected profile"),
                            ("Ctrl+Shift+C / V", "copy / paste in the terminal"),
                            ("Ctrl+Shift+W", "close tab"),
                            ("Ctrl+Tab", "next tab"),
                            ("Ctrl+,", "settings")):
            line = tk.Frame(keys, bg=bg)
            line.pack(anchor="w", pady=1)
            tk.Label(line, text=combo, bg=bg, fg=theme.FG_DIM, width=16, anchor="e",
                     font=theme.ui_font(9, True)).pack(side="left")
            tk.Label(line, text=what, bg=bg, fg=theme.MUTED, anchor="w",
                     font=theme.ui_font(9)).pack(side="left", padx=(10, 0))
        wrap.tkraise()

    # -------------------------------------------------------------- sidebar ----
    def _apply_side_width(self, width: int) -> None:
        self._side_width = width
        self.side_frame.configure(width=width)
        self.side.configure(width=width)

    def toggle_sidebar(self) -> None:
        if self._animating:
            return
        self.drag.finish()
        self.sidebar_collapsed = not self.sidebar_collapsed
        self.settings["sidebar_collapsed"] = self.sidebar_collapsed
        self._save_settings()
        target = SIDEBAR_MIN if self.sidebar_collapsed else SIDEBAR_W
        start = self._side_width
        if start == target:
            self._apply_side_width(target)
            self._draw_sidebar()
            return
        self._animating = True
        # The terminal would reflow on every animation frame; freeze it and
        # relayout once when the sidebar settles.
        for term in self.terminals.values():
            term.pause_resize()
        self._anim_mode = "rail" if start < 150 else "cards"
        self._animate_side(start, target, 0)

    def _animate_side(self, start: int, target: int, step: int) -> None:
        """Ease the sidebar width over COLLAPSE_STEPS frames with a smoothstep
        curve: no big first jump, no hard stop at the end."""
        if step >= COLLAPSE_STEPS:
            self._animating = False
            self._apply_side_width(target)
            self._draw_sidebar()
            for term in self.terminals.values():
                term.resume_resize()
            return
        t = (step + 1) / COLLAPSE_STEPS
        ease = t * t * (3.0 - 2.0 * t)          # smoothstep
        width = int(round(start + (target - start) * ease))
        self._apply_side_width(width)
        # Only the geometry changes per frame: the canvas clips the layout drawn
        # for the wider sidebar. The rail is cheap, so it re-flows every frame;
        # the card layout is drawn once, when the sidebar first gets wide enough.
        if width < 150:
            self._draw_sidebar(width)
        elif self._anim_mode != "cards":
            self._draw_sidebar(target)
        self._anim_mode = "rail" if width < 150 else "cards"
        self.root.after(COLLAPSE_MS, lambda: self._animate_side(start, target, step + 1))

    def _img(self, canvas, x, y, w, h, r, fill, outline=None, width=1) -> None:
        photo = widgets.rounded_photo(canvas, int(w), int(h), r, fill, outline, width)
        if photo:
            canvas.create_image(int(x), int(y), image=photo, anchor="nw")

    def _pill_button(self, canvas, x1, y0, h, text, kind, hovered) -> tuple:
        """Small rounded button drawn on a canvas, right-aligned at x1."""
        w = self._btn_font.measure(text) + 22
        x0 = x1 - w
        if kind == "primary":
            fill = theme.ACCENT_HOVER if hovered else theme.ACCENT
            self._img(canvas, x0, y0, w, h, 6, fill)
            ink = theme.ACCENT_FG
        elif kind == "success":
            self._img(canvas, x0, y0, w, h, 6, theme.SUCCESS_WASH, theme.mix(theme.BG, theme.SUCCESS, 0.5))
            ink = theme.SUCCESS
        else:   # danger ghost
            if hovered:
                self._img(canvas, x0, y0, w, h, 6, theme.ERROR_WASH, theme.mix(theme.BG, theme.ERROR, 0.4))
            ink = theme.ERROR if hovered else theme.MUTED
        canvas.create_text((x0 + x1) // 2, y0 + h // 2, text=text, font=self._btn_font, fill=ink)
        return x0, y0, x1, y0 + h

    def _on_window_size(self, event) -> None:
        """A window edge is being dragged (this arrives before anything inside
        is laid out again): stand in a picture for the assistant's messages."""
        window = event.widget
        if not isinstance(window, (tk.Tk, tk.Toplevel)):
            return
        size, before = (event.width, event.height), self._window_sizes.get(str(window))
        self._window_sizes[str(window)] = size
        chat = self.chat
        if before and before != size and chat is not None and chat.winfo_exists() \
                and chat.winfo_toplevel() is window:
            chat.scroll.freeze()

    def _on_side_configure(self, event) -> None:
        if event.height > int(self.side.place_info()["height"]):
            self.side.place_configure(height=(event.height // 300 + 1) * 300)
        if self._animating:
            return
        if not self._side_drawn or self._side_drawn[0] != self._side_width:
            self._draw_sidebar()
            return
        # only the height changed: the scroll range follows once the drag pauses
        if self._side_job is not None:
            self.root.after_cancel(self._side_job)

        def settle():
            self._side_job = None
            self._set_side_scroll(*self._side_drawn)
        self._side_job = self.root.after(100, settle)

    def _draw_sidebar(self, layout_width: Optional[int] = None) -> None:
        side = self.side
        side.delete("all")
        # Use the intended width, not winfo_width(): during the animation the
        # canvas geometry lags the frame and the cards would snap a frame late.
        width = layout_width if layout_width is not None else self._side_width
        collapsed = width < 150
        self._hit_regions = []
        profiles = self.store.filtered(self.query, self.filter_fav,
                                       self.filter_tag or "", self.sort)
        profiles = self.drag.arrange(profiles)
        self._slots = []

        # header: collapse chevron, title, count
        hov = self._hover_btn == ("toggle", None)
        if hov:
            self._img(side, 12, 12, 28, 28, 7, theme.CARD_HOVER)
        cx, cy = 26, 26
        if collapsed:
            side.create_line(cx - 2, cy - 5, cx + 3, cy, cx - 2, cy + 5, fill=theme.FG_DIM,
                             width=1.8, capstyle="round", joinstyle="round")
        else:
            side.create_line(cx + 2, cy - 5, cx - 3, cy, cx + 2, cy + 5, fill=theme.FG_DIM,
                             width=1.8, capstyle="round", joinstyle="round")
        self._hit_regions.append((12, 12, 40, 40, "toggle", None))
        if collapsed:
            self._draw_rail(width, profiles)
            return
        side.create_text(48, 26, text="Profiles", font=self._ui_font(11, True),
                         fill=theme.FG, anchor="w")
        count = str(len(profiles))
        cw = self._chip_font.measure(count) + 14
        self._img(side, width - 16 - cw, 17, cw, 18, 9, theme.CARD, theme.BORDER_SOFT)
        side.create_text(width - 16 - cw // 2, 26, text=count, font=self._ui_font(8, True),
                         fill=theme.MUTED)

        # filter chips
        y = 52
        x = 12
        chips = [("All", "all"), ("★ Favorites", "fav")]
        for label, key in chips:
            w = self._chip_font.measure(label) + 22
            on = (key == "all" and not self.filter_fav) or (key == "fav" and self.filter_fav)
            self._img(side, x, y, w, 24, 12, theme.ACCENT_WASH if on else None,
                      theme.ACCENT_DIM if on else theme.BORDER)
            side.create_text(x + w // 2, y + 12, text=label, font=self._ui_font(8, on),
                             fill=theme.FG if on else theme.MUTED)
            self._hit_regions.append((x, y, x + w, y + 24, "filter", key))
            x += w + 6
        for tag in self.store.all_tags()[:10]:
            label = "#" + tag
            w = self._chip_font.measure(label) + 20
            if x + w > width - 12:
                y += 30
                x = 12
            on = tag == self.filter_tag
            self._img(side, x, y, w, 24, 12, theme.ACCENT_WASH if on else None,
                      theme.ACCENT_DIM if on else theme.BORDER_SOFT)
            side.create_text(x + w // 2, y + 12, text=label, font=self._ui_font(8),
                             fill=theme.ACCENT_SOFT if on else theme.MUTED)
            self._hit_regions.append((x, y, x + w, y + 24, "tag", tag))
            x += w + 6
        y += 38

        if not profiles:
            msg = "No profiles match your search" if (self.query or self.filter_fav
                                                      or self.filter_tag) else "No profiles yet"
            side.create_text(width // 2, y + 30, text=msg, font=self._ui_font(10),
                             fill=theme.MUTED)
            if not self.store.profiles:
                side.create_text(width // 2, y + 52, text="Click “New profile” to add one",
                                 font=self._ui_font(9), fill=theme.FAINT)
            self._set_side_scroll(width, y + 80)
            return

        for p in profiles:
            self._slots.append((p.id, y))
            y += CARD_H + CARD_GAP
        self._draw_slots(profiles, width, self._draw_card)
        self._set_side_scroll(width, y + 8)

    def _draw_slots(self, profiles: List[Profile], width: int, draw: Callable) -> None:
        if self.drag.active:
            self.drag.paint()
            return
        for p, (_pid, top) in zip(profiles, self._slots):
            draw(p, top, width)

    def _shadow(self, x: int, y: int, w: int, h: int, r: int, lift: float) -> None:
        blur = 8
        photo = widgets.shadow_photo(self.side, w, h, r, blur, round(150 * lift))
        self.side.create_image(x - 2 * blur, y - 2 * blur + round(6 * lift), image=photo,
                               anchor="nw")

    def _draw_drop_gap(self, top: int) -> None:
        """Outline of the slot a dragged card will land in."""
        width = self._side_width
        fill = theme.mix(theme.BG_SOFT, theme.ACCENT, 0.08)
        line = theme.mix(theme.BG_SOFT, theme.ACCENT, 0.45)
        if self.sidebar_collapsed:
            self._img(self.side, (width - RAIL_D) // 2, top, RAIL_D, RAIL_D, RAIL_D // 2, fill, line)
        else:
            self._img(self.side, 10, top, width - 20, CARD_H, 10, fill, line)

    def _draw_card(self, p: Profile, top: int, width: int, lift: float = 0.0) -> None:
        """One profile card. `lift` (0..1) is how far it is raised by a drag."""
        side = self.side
        show_buttons = width >= 210
        bottom = top + CARD_H
        hovered = self._hover == p.id
        active_session = any(t["profile_id"] == p.id and t["session"].alive
                             for t in self.tabs)
        selected = self.selected == p.id
        fill = theme.CARD_HOVER if hovered else theme.CARD
        outline = theme.ACCENT if selected else (theme.BORDER_STRONG if hovered
                                                 else theme.BORDER_SOFT)
        if lift:
            fill = theme.CARD_HOVER
            outline = theme.ACCENT
        grow = round(3 * lift)
        card = (10 - grow, top - grow, width - 20 + 2 * grow, CARD_H + 2 * grow)
        if lift:
            self._shadow(*card, 10, lift)
        self._img(side, *card, 10, fill, outline)
        if hovered and len(self._slots) > 1:      # grip: this card can be dragged
            for gx in (14, 18):
                for gy in (-5, 0, 5):
                    cy = top + CARD_H // 2 + gy
                    side.create_rectangle(gx, cy, gx + 2, cy + 2, width=0, fill=theme.FAINT)
        # avatar
        ax, ay, ad = 22, top + 12, 34
        self._img(side, ax, ay, ad, ad, ad // 2, p.accent)
        side.create_text(ax + ad // 2, ay + ad // 2, text=_initials(p.name),
                         font=self._ui_font(9, True), fill=theme.readable_on(p.accent))
        if active_session:
            self._img(side, ax + ad - 10, ay + ad - 10, 12, 12, 6, theme.SUCCESS, fill, 2)
        # name + host
        text_x = ax + ad + 12
        name_room = width - text_x - 40
        side.create_text(text_x, top + 21,
                         text=_ellipsis(self._ui_font(10, True), p.name or "Untitled", name_room),
                         font=self._ui_font(10, True), fill=theme.FG, anchor="w")
        host = p.display_host()
        if p.type == "local":
            host = "Local shell · " + host
        elif p.user:
            host = f"{p.user}@{host}"
        side.create_text(text_x, top + 39, text=_ellipsis(self._ui_font(9), host, name_room + 24),
                         font=self._ui_font(9), fill=theme.MUTED, anchor="w")
        # favourite star (a real button)
        star_hover = self._hover_btn == ("fav", p.id)
        side.create_text(width - 26, top + 20, text="★" if p.favorite else "☆",
                         font=self._ui_font(12),
                         fill=theme.WARNING if p.favorite else (theme.FG_DIM if star_hover
                                                                else theme.FAINT))
        self._hit_regions.append((width - 40, top + 6, width - 12, top + 34, "fav", p.id))

        # bottom row: tags on the left, buttons on the right
        row_y = bottom - 30
        buttons_left = width - 20
        if show_buttons:
            bx = width - 20
            label = "Connected" if active_session else "Connect"
            rect = self._pill_button(side, bx, row_y, 24, label,
                                     "success" if active_session else "primary",
                                     self._hover_btn == ("connect", p.id))
            self._hit_regions.append(rect + ("connect", p.id))
            bx = rect[0] - 4
            rect = self._pill_button(side, bx, row_y, 24, "Delete", "danger",
                                     self._hover_btn == ("delete", p.id))
            self._hit_regions.append(rect + ("delete", p.id))
            buttons_left = rect[0] - 6
        tx = text_x
        for tag in p.tags[:3]:
            w = self._chip_font.measure(tag) + 14
            if tx + w > buttons_left:
                break
            self._img(side, tx, row_y + 3, w, 18, 9, theme.BG_SOFT, theme.BORDER_SOFT)
            side.create_text(tx + w // 2, row_y + 12, text=tag, font=self._ui_font(8),
                             fill=theme.MUTED)
            self._hit_regions.append((tx, row_y + 3, tx + w, row_y + 21, "tag", tag))
            tx += w + 4
        # the card body itself opens the editor (host, port, user, password...)
        self._hit_regions.append((12, top + 2, width - 12, bottom - 2, "edit", p.id))

    def _set_side_scroll(self, width: int, content_h: int) -> None:
        self._side_drawn = (width, content_h)
        overflow = max(0, content_h - self.side_frame.winfo_height())
        region = f"0 0 {width} {int(self.side.place_info()['height']) + overflow}"
        if str(self.side.cget("scrollregion")) != region:      # setting it repaints everything
            self.side.configure(scrollregion=region)
        if not overflow:
            self.side.yview_moveto(0)

    def _draw_rail(self, width: int, profiles: List[Profile]) -> None:
        """Compact icon rail shown while the sidebar is collapsed."""
        side = self.side
        y = 50
        on = self.filter_fav
        self._img(side, 10, y, width - 20, 28, 8, theme.ACCENT_WASH if on else None,
                  theme.ACCENT_DIM if on else theme.BORDER)
        side.create_text(width // 2, y + 14, text="★" if on else "☆", font=self._ui_font(11),
                         fill=theme.WARNING if on else theme.MUTED)
        self._hit_regions.append((10, y, width - 10, y + 28, "filter", "fav"))
        y += 40
        if not profiles:
            side.create_text(width // 2, y + 18, text="none", font=self._ui_font(8),
                             fill=theme.FAINT)
            self._set_side_scroll(width, y + 40)
            return
        for p in profiles:
            self._slots.append((p.id, y))
            y += RAIL_D + 14
        self._draw_slots(profiles, width, self._draw_rail_tile)
        self._set_side_scroll(width, y + 8)

    def _draw_rail_tile(self, p: Profile, top: int, width: int, lift: float = 0.0) -> None:
        """One avatar in the collapsed rail."""
        side = self.side
        d = RAIL_D
        x0 = (width - d) // 2
        hovered = self._hover == p.id
        active = any(t["profile_id"] == p.id and t["session"].alive for t in self.tabs)
        if lift:
            self._shadow(x0, top, d, d, d // 2, lift)
        if self.selected == p.id or hovered or lift:
            self._img(side, x0 - 4, top - 4, d + 8, d + 8, (d + 8) // 2, None,
                      theme.ACCENT if self.selected == p.id or lift else theme.BORDER_STRONG, 2)
        self._img(side, x0, top, d, d, d // 2, p.accent)
        side.create_text(x0 + d // 2, top + d // 2, text=_initials(p.name),
                         font=self._ui_font(9, True), fill=theme.readable_on(p.accent))
        if active:
            self._img(side, x0 + d - 10, top - 1, 12, 12, 6, theme.SUCCESS, theme.BG_SOFT, 2)
        side.create_text(x0 + d + 3, top + d - 3, text="★" if p.favorite else "☆",
                         font=self._ui_font(8),
                         fill=theme.WARNING if p.favorite else theme.FAINT)
        # the star is registered before the tile region, so it wins the click
        self._hit_regions.append((x0 + d - 8, top + d - 12, x0 + d + 10, top + d + 4,
                                  "fav", p.id))
        self._hit_regions.append((x0 - 4, top - 4, x0 + d + 4, top + d + 4, "connect", p.id))

    def _side_hit(self, event):
        x = self.side.canvasx(event.x)
        y = self.side.canvasy(event.y)
        for region in self._hit_regions:
            x0, y0, x1, y1, action, value = region
            if x0 <= x <= x1 and y0 <= y <= y1:
                return action, value
        return None, None

    def _on_side_press(self, event) -> None:
        """Card bodies wait for the release, since the press may start a drag;
        buttons, chips and stars act straight away."""
        self.drag.finish()           # a drop still settling must not eat the click
        action, value = self._side_hit(event)
        card = action == "edit" or (action == "connect" and self.sidebar_collapsed)
        if card and not self._animating:
            self.drag.arm(value, action, event)
        else:
            self._side_action(action, value)

    def _on_side_drag(self, event) -> None:
        if self.drag.phase is None:
            self._on_side_motion(event)
        else:
            self.drag.motion(event)

    def _on_side_release(self, _event) -> None:
        click = self.drag.release()
        if click:
            self._side_action(*click)

    def _on_side_escape(self, _event):
        if self.drag.active:
            self.drag.cancel()
            return "break"
        return None

    def commit_profile_order(self, pid: str, order: List[str]) -> None:
        """Save a drop. `order` holds the visible profiles only, so the moved one
        is placed next to its new neighbour. From here on the order is manual."""
        i = order.index(pid)
        shown_as, self.sort = self.sort, "manual"
        self.settings["profile_sort"] = "manual"
        self.store.settings = dict(self.settings)
        if i + 1 < len(order):
            self.store.move(pid, before=order[i + 1], sort=shown_as)
        else:
            self.store.move(pid, after=order[i - 1], sort=shown_as)

    def _on_side_click(self, event) -> None:
        self._side_action(*self._side_hit(event))

    def _side_action(self, action: Optional[str], value) -> None:
        if action is None:
            return
        if action == "toggle":
            self.toggle_sidebar()
        elif action == "filter":
            if self.sidebar_collapsed and value == "fav":
                self.filter_fav = not self.filter_fav
            else:
                self.filter_fav = (value == "fav")
            self._draw_sidebar()
        elif action == "tag":
            self.filter_tag = None if self.filter_tag == value else value
            self._draw_sidebar()
        elif action == "edit":
            self.selected = value
            self.edit_profile(value)
        elif action == "fav":
            profile = self.store.get(value)
            if profile:
                profile.favorite = not profile.favorite
                self.store.update(profile)
                self._draw_sidebar()
        elif action == "delete":
            self.delete_profile(value)
        elif action == "connect":
            self.selected = value
            existing = next((t for t in self.tabs if t["profile_id"] == value
                             and t["session"].alive), None)
            if existing and not self.sidebar_collapsed:
                self.activate_tab(existing["id"])
            else:
                self.connect(value)

    def _on_side_motion(self, event) -> None:
        if self._animating or self.drag.active:
            return
        x = self.side.canvasx(event.x)
        y = self.side.canvasy(event.y)
        pid = None
        btn = None
        for x0, y0, x1, y1, action, value in self._hit_regions:
            if x0 <= x <= x1 and y0 <= y <= y1:
                if btn is None and action in ("toggle", "fav", "connect", "delete", "filter", "tag"):
                    btn = (action, value)
                if action in ("edit", "connect"):
                    pid = value
                    break
        self.side.configure(cursor="hand2" if (btn or pid) else "")
        if pid != self._hover or btn != self._hover_btn:
            self._hover = pid
            self._hover_btn = btn
            self._draw_sidebar()

    def _clear_side_hover(self) -> None:
        if self._hover or self._hover_btn:
            self._hover = None
            self._hover_btn = None
            if not self._animating:
                self._draw_sidebar()

    def _on_side_wheel(self, event) -> None:
        first, last = self.side.yview()
        if first <= 0.0 and last >= 1.0:
            return
        self.side.yview_scroll(-WHEEL_PX if event.delta > 0 else WHEEL_PX, "units")

    def _on_side_right(self, event) -> None:
        if self.drag.phase == "drag":
            return
        self.drag.finish()
        action, pid = self._side_hit(event)
        if action not in ("edit", "connect", "fav", "delete", "tag") or not pid:
            return
        p = self.store.get(pid)
        if not p:
            return
        items = [
            ("Connect", lambda: self.connect(pid), {"shortcut": "Enter"}),
            ("Edit…", lambda: self.edit_profile(pid), {}),
            ("Duplicate", lambda: (self.store.duplicate(pid), self._draw_sidebar(),
                                   self._refresh_subtitle()), {}),
            ("Add to favorites" if not p.favorite else "Remove from favorites",
             lambda: self._toggle_fav(pid), {}),
        ]
        if p.type == "ssh":
            items.append(("Copy ssh command", lambda: self._copy(build_ssh_command(p)), {}))
        items += [None, ("Delete", lambda: self.delete_profile(pid), {"danger": True})]
        PopupMenu(self.side, items, min_width=210).show(event.x_root, event.y_root)

    def _toggle_fav(self, pid: str) -> None:
        p = self.store.get(pid)
        if p:
            p.favorite = not p.favorite
            self.store.update(p)
            self._draw_sidebar()

    def _on_search(self, value: str) -> None:
        self.query = value.strip()
        self._draw_sidebar()
        self._refresh_subtitle()

    def _connect_first_match(self) -> None:
        profiles = self.store.filtered(self.query, self.filter_fav, self.filter_tag or "", self.sort)
        if profiles:
            self.selected = profiles[0].id
            self.connect(profiles[0].id)

    # --------------------------------------------------------------- tab bar ----
    def _tab_state(self, tab) -> str:
        if tab.get("state") == "connecting":
            return "connecting"
        if tab["session"].alive:
            return "connected"
        return "failed" if tab.get("state") == "failed" else "closed"

    def _draw_tabbar(self) -> None:
        bar = self.tabbar
        bar.delete("all")
        self._tab_regions = []
        width = _canvas_width(bar, 900)
        tabs = self.tabs
        top, h = 8, 30
        if not tabs:
            return
        new_w = 30
        overhead = 58                        # padding + dot + gap + close + padding
        gap = 4
        avail = width - 16 - new_w - 8 - gap * (len(tabs) - 1)
        per = max(56, avail // len(tabs))
        x = 8
        for tab in tabs:
            name = tab["name"] or "session"
            worked = any(s["tab"] == tab["id"] for s in self.agent_spots.values())
            extra = 28 if worked and per >= 110 else 0        # room for the "AI" badge
            desired = min(220, self._tab_font.measure(name) + overhead + extra)
            w = min(desired, per)
            active = tab["id"] == self.active
            hovered = self._tab_hover is not None and self._tab_hover[1] == tab["id"]
            if active:
                self._img(bar, x, top, w, h, 8, theme.CARD, theme.ACCENT if worked else theme.BORDER)
                bar.create_line(x + 10, top + h - 1, x + w - 10, top + h - 1,
                                fill=tab["accent"], width=2)
            elif worked:
                self._img(bar, x, top, w, h, 8, theme.ACCENT_WASH, theme.ACCENT)
            elif hovered:
                self._img(bar, x, top, w, h, 8, theme.CARD_HOVER)
            state = self._tab_state(tab)
            dot = {"connected": theme.SUCCESS, "connecting": theme.WARNING,
                   "failed": theme.ERROR}.get(state, theme.FAINT)
            cy = top + h // 2
            bar.create_oval(x + 12, cy - 4, x + 20, cy + 4, fill=dot, outline="")
            if extra:
                bx = x + w - 28 - extra
                self._img(bar, bx + 2, cy - 8, 24, 16, 5, theme.ACCENT)
                bar.create_text(bx + 14, cy, text="AI", font=self._ui_font(8, True),
                                fill=theme.ACCENT_FG)
            label = _ellipsis(self._ui_font(10, active), name, w - overhead - extra + 4)
            bar.create_text(x + 28, cy, text=label, font=self._ui_font(10, active),
                            fill=theme.FG if active else theme.MUTED, anchor="w")
            # close button
            cx = x + w - 16
            close_hover = self._tab_hover == ("close", tab["id"])
            if close_hover:
                self._img(bar, cx - 9, cy - 9, 18, 18, 5, theme.BORDER)
            ink = theme.FG if (active or close_hover) else (theme.MUTED if hovered else theme.FAINT)
            bar.create_line(cx - 3.5, cy - 3.5, cx + 3.5, cy + 3.5, fill=ink, width=1.4)
            bar.create_line(cx - 3.5, cy + 3.5, cx + 3.5, cy - 3.5, fill=ink, width=1.4)
            self._tab_regions.append((x + 2, top, x + w - 26, top + h, "tab", tab["id"]))
            self._tab_regions.append((x + w - 26, top, x + w, top + h, "close", tab["id"]))
            x += w + gap
        # "+" opens a quick-connect menu
        nx = min(x + 2, width - new_w - 8)
        hovered = self._tab_hover == ("new", None)
        if hovered:
            self._img(bar, nx, top, new_w, h, 8, theme.CARD_HOVER)
        cx, cy = nx + new_w // 2, top + h // 2
        ink = theme.FG if hovered else theme.MUTED
        bar.create_line(cx - 5, cy, cx + 5, cy, fill=ink, width=1.5)
        bar.create_line(cx, cy - 5, cx, cy + 5, fill=ink, width=1.5)
        self._tab_regions.append((nx, top, nx + new_w, top + h, "new", None))

    def _tab_hit(self, event):
        for x0, y0, x1, y1, action, value in self._tab_regions:
            if x0 <= event.x <= x1 and y0 <= event.y <= y1:
                return action, value
        return None

    def _set_tab_hover(self, hit) -> None:
        if hit != self._tab_hover:
            self._tab_hover = hit
            self._draw_tabbar()

    def _on_tab_motion(self, event) -> None:
        hit = self._tab_hit(event)
        self.tabbar.configure(cursor="hand2" if hit else "")
        self._set_tab_hover(hit)

    def _on_tab_click(self, event) -> None:
        hit = self._tab_hit(event)
        if not hit:
            return
        action, value = hit
        if action == "tab":
            self.activate_tab(value)
        elif action == "close":
            self.close_tab(value)
        elif action == "new":
            self._quick_connect_menu(event)

    def _on_tab_middle(self, event) -> None:
        hit = self._tab_hit(event)
        if hit and hit[0] in ("tab", "close"):
            self.close_tab(hit[1])

    def _quick_connect_menu(self, event) -> None:
        items = [(p.name, (lambda pid=p.id: self.connect(pid)),
                  {"shortcut": p.display_host() if p.type == "ssh" else "local"})
                 for p in self.store.filtered(sort="recent")[:12]]
        if items:
            items.append(None)
        items.append(("New profile…", self.new_profile, {}))
        PopupMenu(self.tabbar, items, min_width=240).show(event.x_root, event.y_root + 12)

    def activate_tab(self, tab_id: str, focus: bool = True) -> None:
        if tab_id not in self.terminals:
            return
        self.active = tab_id
        widget = self.terminals[tab_id]
        container = getattr(widget, "container", None)
        if container:
            container.tkraise()
        self._cover_terminals()
        if focus:
            widget.focus()
        self._draw_tabbar()
        self._refresh_footer()
        if self.chat is not None:
            self.chat.refresh_status()

    def _cover_terminals(self) -> None:
        """Terminals behind the active tab keep reading but don't paint."""
        for tab_id, term in self.terminals.items():
            was, term.covered = term.covered, tab_id != self.active
            if was and not term.covered:
                term._redraw()

    # -------------------------------------------------- where the agents work --
    def agent_at(self, agent_id: int, who: str, tab_id: str, doing: str = "",
                 follow: bool = False) -> bool:
        """An agent works in this session now: mark its tab and terminal, and
        with `follow` bring it to the front. True if the tab is in front."""
        self.agent_spots[agent_id] = {"tab": tab_id, "who": who, "doing": doing}
        if follow:
            self._follow_agent(tab_id)
        self._show_agent_spots()
        return self.active == tab_id

    def agent_left(self, agent_id: int) -> None:
        if self.agent_spots.pop(agent_id, None) is not None:
            self._show_agent_spots()

    def _follow_agent(self, tab_id: str) -> None:
        if tab_id == self.active or tab_id not in self.terminals:
            return
        # never swap the terminal under someone's fingers: what they type next
        # would go to another server
        front = self.terminals.get(self.active)
        if time.monotonic() - self._typed_at < 4 or (front is not None and front.pending_paste):
            return
        self.activate_tab(tab_id, focus=self._terminal_focused())

    def _terminal_focused(self) -> bool:
        try:
            widget = self.root.focus_get()
        except (KeyError, tk.TclError):
            return False
        return any(widget is t.canvas for t in self.terminals.values())

    def _show_agent_spots(self) -> None:
        marks = {}
        for spot in self.agent_spots.values():
            if spot["tab"] not in marks or spot["doing"]:
                marks[spot["tab"]] = (spot["who"], spot["doing"])
        for tab_id, term in self.terminals.items():
            term.set_agent(marks.get(tab_id))
        self._draw_tabbar()
        if self.chat is not None and self.chat.winfo_exists():
            self.chat.refresh_context()

    def set_approval(self, mode: str) -> None:
        """ask | auto | dangerous. Choosing one also ends any "Allow all"."""
        self.settings["ai_approval"] = mode
        self._save_settings()
        if self.chat is not None:
            for agent in self.chat.agents:
                agent.allow_all = False
            self.chat.refresh_status()

    def cycle_tab(self, step: int) -> None:
        if not self.tabs:
            return
        ids = [t["id"] for t in self.tabs]
        idx = ids.index(self.active) if self.active in ids else 0
        self.activate_tab(ids[(idx + step) % len(ids)])

    # ------------------------------------------------------------- connections --
    def _logs_dir(self) -> str:
        base = os.path.dirname(os.path.abspath(getattr(self.store, "path", "profiles.json")))
        return os.path.join(base, "logs")

    def connect(self, profile_id: str, activate: bool = True, by_agent: bool = False) -> Optional[str]:
        """Open a tab for a profile; returns the new session (tab) id. An agent
        opening one leaves the keyboard focus where the user has it."""
        profile = self.store.get(profile_id)
        if not profile:
            return None
        if profile.type == "ssh" and not profile.host:
            self._set_status("profile has no host", "error")
            return None
        password = None
        if profile.type == "ssh" and profile.auth == "password" and not profile.password:
            password = self._ask_password(profile)
            if password is None:
                return None
        else:
            password = profile.password or None

        self._tab_seq += 1
        tab_id = f"{profile.id}-{self._tab_seq}"
        log_path = os.path.join(self._logs_dir(), f"{_safe_filename(profile.name)}-"
                                f"{datetime.datetime.now():%Y%m%d-%H%M%S}.log")
        session = make_session(profile, log_path, self.known_hosts)
        self.sessions[tab_id] = session
        container = tk.Frame(self.term_frame, bg=theme.BG)
        container.grid(row=0, column=0, sticky="nsew")
        widget = TerminalWidget(container, session, accent=profile.accent,
                                font_size=int(self.settings.get("font_size", 12)),
                                font_name=self.settings.get("font", "auto"),
                                chrome=bool(self.settings.get("chrome", True)),
                                cursor_style=self.settings.get("cursor_style", "block"),
                                copy_on_select=bool(self.settings.get("copy_on_select", True)),
                                animations=bool(self.settings.get("animations", False)))
        widget.paste_chip = bool(self.settings.get("paste_chip", True))
        widget.on_font_change = self._note_font_change
        widget.on_disconnect = lambda tid=tab_id: self.disconnect_tab(tid)
        widget.on_reconnect = lambda tid=tab_id: self.reconnect_tab(tid)
        widget.container = container
        self.drops.attach(widget)
        widget.start()
        self.terminals[tab_id] = widget
        self.tabs.append({"id": tab_id, "name": profile.name, "profile_id": profile.id,
                          "accent": profile.accent, "session": session, "state": "connecting"})
        take_focus = not by_agent or self._terminal_focused()
        front = self.terminals.get(self.active)
        if by_agent and front is not None and (not activate or front.pending_paste
                                               or time.monotonic() - self._typed_at < 4):
            front.container.tkraise()            # stay on the user's tab
        else:
            self.active = tab_id
            container.tkraise()
            if take_focus:
                widget.focus()
        self._cover_terminals()
        self.store.touch(profile.id)
        self._show_welcome()
        self._start_session(tab_id, session, password)
        self._draw_tabbar()
        self._draw_sidebar()
        self._refresh_footer()
        self._refresh_subtitle()
        return tab_id

    def _start_session(self, tab_id: str, session, password: Optional[str]) -> None:
        widget = self.terminals[tab_id]
        widget.connecting = True
        widget._session_size = None
        tab = next((t for t in self.tabs if t["id"] == tab_id), None)
        if tab:
            tab["state"] = "connecting"
        profile = session.profile
        self._set_status(f"connecting to {profile.display_host()}…", "connecting")

        def worker() -> None:
            try:
                ok, message = session.connect(password)
            except Exception as exc:          # never leave the tab spinning
                ok, message = False, f"{type(exc).__name__}: {exc}"

            def apply() -> None:
                # the tab may have been closed (or reconnected) while we waited
                if self.sessions.get(tab_id) is not session:
                    session.close()
                    return
                tab = next((t for t in self.tabs if t["id"] == tab_id), None)
                if tab:
                    tab["state"] = "connected" if ok else "failed"
                term = self.terminals.get(tab_id)
                if term:
                    term.connecting = False
                    term._dirty = True
                    if ok:
                        term._session_size = (term.screen.rows, term.screen.cols)
                        session.resize(term.screen.rows, term.screen.cols)
                    else:
                        term.feed(f"\x1b[0m\r\n\x1b[38;5;203m✕ Connection failed\x1b[0m  "
                                  f"{message}\r\n\x1b[38;5;245mUse Reconnect in the bar above "
                                  f"to try again.\x1b[0m\r\n".encode())
                self._set_status(message, "connected" if ok else "error")
                self._draw_tabbar()
                self._draw_sidebar()

            self._post(apply)

        threading.Thread(target=worker, daemon=True).start()

    def reconnect_tab(self, tab_id: str) -> None:
        tab = next((t for t in self.tabs if t["id"] == tab_id), None)
        term = self.terminals.get(tab_id)
        if not tab or not term:
            return
        profile = self.store.get(tab["profile_id"])
        if not profile:
            self._set_status("profile no longer exists", "error")
            return
        if profile.type == "ssh" and profile.auth == "password" and not profile.password:
            password = self._ask_password(profile)
            if password is None:
                return
        else:
            password = profile.password or None
        old = self.sessions.get(tab_id)
        if old:
            old.close()
        log_path = os.path.join(self._logs_dir(), f"{_safe_filename(profile.name)}-"
                                f"{datetime.datetime.now():%Y%m%d-%H%M%S}.log")
        session = make_session(profile, log_path, self.known_hosts)
        self.sessions[tab_id] = session
        tab["session"] = session
        tab["name"] = profile.name
        term.session = session
        term.pending_paste = None
        term.feed(b"\x1b[?2004l\x1b[?25h\x1b[0m\r\n\x1b[38;5;245m\xe2\x80\x94 reconnecting \xe2\x80\x94\x1b[0m\r\n")
        self._start_session(tab_id, session, password)
        self._draw_tabbar()

    def disconnect_tab(self, tab_id: str) -> None:
        """Close the session but keep the tab, so scrollback stays readable."""
        session = self.sessions.get(tab_id)
        if session:
            session.close()
        tab = next((t for t in self.tabs if t["id"] == tab_id), None)
        if tab:
            tab["state"] = "closed"
        term = self.terminals.get(tab_id)
        if term:
            term.connecting = False
            term._dirty = True
        self._set_status("session closed", "idle")
        self._draw_tabbar()
        self._draw_sidebar()
        self._refresh_footer()

    def close_tab(self, tab_id: str, focus: bool = True) -> None:
        self.agent_spots = {k: s for k, s in self.agent_spots.items() if s["tab"] != tab_id}
        term = self.terminals.pop(tab_id, None)
        session = self.sessions.pop(tab_id, None)
        if term:
            term.stop()
            container = getattr(term, "container", None)
            if container:
                container.destroy()
            else:
                term.canvas.destroy()
        if session:
            session.close()
        self.tabs = [t for t in self.tabs if t["id"] != tab_id]
        if self.active == tab_id:
            self.active = self.tabs[-1]["id"] if self.tabs else None
            if self.active:
                self.activate_tab(self.active, focus)
        self._tab_hover = None
        self._show_welcome()
        self._draw_tabbar()
        self._draw_sidebar()
        self._refresh_footer()
        self._refresh_subtitle()

    def open_local_shell(self) -> None:
        local = next((p for p in self.store.profiles if p.type == "local"), None)
        if local is None:
            local = self.store.add(Profile(name="Local shell", type="local",
                                           work_dir=os.path.expanduser("~"),
                                           accent=theme.SUCCESS, tags=["local"]))
            self._draw_sidebar()
        self.connect(local.id)

    def test_credentials(self, profile: Profile, password: Optional[str] = None,
                         on_result: Optional[Callable[[bool, str], None]] = None) -> None:
        """Full SSH handshake (TCP + auth) so a password can be checked without
        opening a tab."""
        def report(ok: bool, msg: str, state: str) -> None:
            self._set_status(msg, state)
            if on_result:
                on_result(ok, msg)

        if profile.type == "local":
            report(True, "local profiles have nothing to authenticate against", "idle")
            return
        if not profile.host:
            report(False, "profile has no host", "error")
            return
        self._set_status(f"testing {profile.display_host()}…", "connecting")
        secret = password if password is not None else (profile.password or None)

        def worker() -> None:
            session = make_session(profile, None, self.known_hosts)
            try:
                ok, msg = session.connect(secret)
            except Exception as exc:
                ok, msg = False, f"{type(exc).__name__}: {exc}"
            finally:
                try:
                    session.close()
                except Exception:
                    pass
            if ok:
                msg = f"authenticated to {profile.display_host()} ({session.latency_ms} ms)"
            self._post(lambda: report(ok, msg, "connected" if ok else "error"))

        threading.Thread(target=worker, daemon=True).start()

    # ---------------------------------------------------------------- dialogs ---
    def _dialog(self, title: str, width: int, height: Optional[int] = None,
                resizable: bool = False) -> tk.Toplevel:
        dlg = tk.Toplevel(self.root)
        dlg.withdraw()
        dlg.title(title)
        dlg.configure(bg=theme.BG_SOFT)
        dlg.transient(self.root)
        dlg.resizable(resizable, resizable)
        self.root.update_idletasks()
        sh = dlg.winfo_screenheight()
        height = min(height or 400, sh - 100)
        rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
        rw, rh = self.root.winfo_width(), self.root.winfo_height()
        x = max(0, rx + (rw - width) // 2)
        y = max(0, ry + max(0, (rh - height) // 2) - 10)
        dlg.geometry(f"{width}x{height}+{x}+{y}")
        dlg.deiconify()
        return dlg

    def _dialog_header(self, dlg, title: str, subtitle: str = "", accent: Optional[str] = None,
                       initials: Optional[str] = None) -> tuple:
        bg = theme.BG_SOFT
        head = tk.Frame(dlg, bg=bg)
        head.pack(fill="x", padx=24, pady=(20, 16))
        avatar = None
        if accent:
            avatar = tk.Canvas(head, width=44, height=44, bg=bg, highlightthickness=0)
            avatar.pack(side="left", padx=(0, 14))
        text = tk.Frame(head, bg=bg)
        text.pack(side="left", fill="x", expand=True)
        title_l = tk.Label(text, text=title, bg=bg, fg=theme.FG, font=theme.ui_font(14, True),
                           anchor="w")
        title_l.pack(anchor="w")
        sub_l = tk.Label(text, text=subtitle, bg=bg, fg=theme.MUTED, font=theme.ui_font(9),
                         anchor="w")
        sub_l.pack(anchor="w")

        def paint_avatar(colour: str, label: str) -> None:
            if avatar is None:
                return
            avatar.delete("all")
            img = widgets.rounded_photo(avatar, 44, 44, 23, colour)
            if img:
                avatar.create_image(0, 0, image=img, anchor="nw")
            avatar.create_text(22, 22, text=label, fill=theme.readable_on(colour),
                               font=theme.ui_font(12, True))

        if accent:
            paint_avatar(accent, initials or "?")
        divider(dlg).pack(fill="x")
        return title_l, sub_l, paint_avatar

    def _ask_password(self, profile: Profile) -> Optional[str]:
        dlg = self._dialog("Password required", 440, 290)
        bg = theme.BG_SOFT
        self._dialog_header(dlg, "Password required", f"Sign in to {profile.target()}"
                            f"{':' + str(profile.port) if profile.port != 22 else ''}",
                            profile.accent, _initials(profile.name))
        body = tk.Frame(dlg, bg=bg)
        body.pack(fill="both", expand=True, padx=24, pady=16)
        field_label(body, "Password").pack(anchor="w", pady=(0, 6))
        entry = TextField(body, width=390, masked=True)
        entry.pack(fill="x")
        remember = tk.BooleanVar(value=False)
        Switch(body, text="Remember password for this profile", variable=remember).pack(
            anchor="w", pady=(14, 0))
        result = {"value": None}
        done = tk.IntVar(dlg, value=0)

        def finish(value) -> None:
            if done.get():
                return
            if value and remember.get():
                profile.password = value
                profile.remember_password = True
                profile.auth = "password"
                self.store.update(profile)
                self._draw_sidebar()
            result["value"] = value
            done.set(1)
            try:
                dlg.grab_release()
                dlg.destroy()
            except tk.TclError:
                pass

        divider(dlg).pack(fill="x")
        foot = tk.Frame(dlg, bg=bg)
        foot.pack(fill="x", padx=24, pady=14)
        Button(foot, text="Connect", variant="primary",
               command=lambda: finish(entry.get())).pack(side="right")
        Button(foot, text="Cancel", variant="ghost",
               command=lambda: finish(None)).pack(side="right", padx=(0, 8))
        entry.bind_entry("<Return>", lambda _e: finish(entry.get()))
        dlg.bind("<Escape>", lambda _e: finish(None))
        # closing with the title-bar X must end the wait too (it used to hang)
        dlg.protocol("WM_DELETE_WINDOW", lambda: finish(None))
        dlg.after(30, entry.focus)
        try:
            dlg.grab_set()
        except tk.TclError:
            pass
        self.root.wait_variable(done)
        self._focus_terminal()
        return result["value"]

    # --------------------------------------------------------------- profile ops --
    def new_profile(self) -> None:
        self.edit_profile(None)

    def edit_profile(self, profile_id: Optional[str]) -> None:
        """Profile editor: grouped sections, segmented type/auth, a masked
        password field, inline validation and an in-dialog connection test."""
        existing = self.store.get(profile_id) if profile_id else None
        if profile_id and existing is None:
            return
        if existing is None:
            n = len(self.store.profiles)
            profile = Profile(name="", auth="password", accent=theme.ACCENTS[n % len(theme.ACCENTS)])
        else:
            profile = existing
        state = {"id": profile_id, "accent": profile.accent}
        is_new = profile_id is None

        dlg = self._dialog("New profile" if is_new else "Edit profile", 640, 780, resizable=True)
        dlg.minsize(560, 480)
        bg = theme.BG_SOFT
        title_l, sub_l, paint_avatar = self._dialog_header(
            dlg, "New profile" if is_new else (profile.name or "Untitled"),
            "Connection details are saved to profiles.json" if is_new else profile.display_host(),
            profile.accent, _initials(profile.name or "New"))

        # footer first so it stays visible while the body scrolls
        foot_wrap = tk.Frame(dlg, bg=bg)
        foot_wrap.pack(fill="x", side="bottom")
        divider(foot_wrap).pack(fill="x")
        foot = tk.Frame(foot_wrap, bg=bg)
        foot.pack(fill="x", padx=24, pady=14)

        scroll = ScrollFrame(dlg, bg=bg, height=500)
        scroll.pack(fill="both", expand=True)
        form = tk.Frame(scroll.inner, bg=bg)
        form.pack(fill="x", padx=24, pady=(14, 20))
        form.grid_columnconfigure(0, weight=1)
        fields: Dict[str, object] = {}
        rows: Dict[str, tk.Frame] = {}
        errors: Dict[str, tk.Label] = {}
        grid_row = [0]

        def place(widget, pady=(0, 0), name: Optional[str] = None) -> tk.Frame:
            widget.grid(row=grid_row[0], column=0, sticky="ew", pady=pady)
            grid_row[0] += 1
            if name:
                rows[name] = widget
            return widget

        def section(title: str, subtitle: str, name: Optional[str] = None) -> tk.Frame:
            box = tk.Frame(form, bg=bg)
            if grid_row[0]:
                divider(box).pack(fill="x", pady=(6, 18))
            section_header(box, title, subtitle).pack(anchor="w")
            return place(box, (0, 12), name)

        def labelled(label: str, widget_factory, hint: str = "", name: Optional[str] = None,
                     error_key: Optional[str] = None) -> object:
            box = tk.Frame(form, bg=bg)
            field_label(box, label, hint).pack(anchor="w", pady=(0, 6))
            widget = widget_factory(box)
            widget.pack(fill="x")
            if error_key:
                err = tk.Label(box, text="", bg=bg, fg=theme.ERROR, font=theme.ui_font(8), anchor="w")
                errors[error_key] = err
            place(box, (0, 14), name)
            return widget

        # --- connection
        section("Connection", "Where this profile connects to")
        fields["name"] = labelled("Name", lambda m: TextField(m, profile.name, width=560,
                                                              placeholder="e.g. Production web 01"))
        type_box = tk.Frame(form, bg=bg)
        field_label(type_box, "Type").pack(anchor="w", pady=(0, 6))
        type_seg = Segmented(type_box, (("ssh", "SSH"), ("local", "Local shell")),
                             profile.type if profile.type in ("ssh", "local") else "ssh")
        type_seg.pack(anchor="w")
        place(type_box, (0, 14))

        host_row = tk.Frame(form, bg=bg)
        host_row.grid_columnconfigure(0, weight=1)
        hb = tk.Frame(host_row, bg=bg)
        hb.grid(row=0, column=0, sticky="ew", padx=(0, 12))
        field_label(hb, "Host / IP").pack(anchor="w", pady=(0, 6))
        fields["host"] = TextField(hb, profile.host, width=400, placeholder="server.example.com")
        fields["host"].pack(fill="x")
        errors["host"] = tk.Label(hb, text="", bg=bg, fg=theme.ERROR, font=theme.ui_font(8), anchor="w")
        pb = tk.Frame(host_row, bg=bg)
        pb.grid(row=0, column=1, sticky="ew")
        field_label(pb, "Port").pack(anchor="w", pady=(0, 6))
        fields["port"] = TextField(pb, str(profile.port), width=110)
        fields["port"].pack(fill="x")
        errors["port"] = tk.Label(pb, text="", bg=bg, fg=theme.ERROR, font=theme.ui_font(8), anchor="w")
        place(host_row, (0, 14), "host")

        # --- authentication
        auth_section = section("Authentication", "How to sign in", "auth_section")
        fields["user"] = labelled("Username", lambda m: TextField(m, profile.user, width=560,
                                                                  placeholder="root"),
                                  name="user")
        auth_box = tk.Frame(form, bg=bg)
        field_label(auth_box, "Method").pack(anchor="w", pady=(0, 6))
        auth_seg = Segmented(auth_box, (("agent", "SSH agent"), ("password", "Password"),
                                        ("key", "Key file")),
                             profile.auth if profile.auth in ("agent", "password", "key") else "agent")
        auth_seg.pack(anchor="w")
        place(auth_box, (0, 14), "auth")

        pw_box = tk.Frame(form, bg=bg)
        field_label(pw_box, "Password").pack(anchor="w", pady=(0, 6))
        fields["password"] = TextField(pw_box, profile.password, width=560, masked=True)
        fields["password"].pack(fill="x")
        remember = tk.BooleanVar(value=profile.remember_password or profile.auth == "password")
        remember_touched = {"set": False}
        remember_sw = Switch(pw_box, text="Remember password", variable=remember,
                             command=lambda _v: remember_touched.update({"set": True}),
                             description="Saved encrypted, readable only by your user account on "
                                         "this computer. When off you are asked on every connect.")
        remember_sw.pack(anchor="w", pady=(12, 0))
        place(pw_box, (0, 14), "password")

        key_box = tk.Frame(form, bg=bg)
        field_label(key_box, "Private key").pack(anchor="w", pady=(0, 6))
        key_line = tk.Frame(key_box, bg=bg)
        key_line.pack(fill="x")
        fields["key"] = TextField(key_line, profile.key_path, width=440,
                                  placeholder=os.path.join("~", ".ssh", "id_ed25519"))
        fields["key"].pack(side="left", fill="x", expand=True)

        def browse_key() -> None:
            start = os.path.join(os.path.expanduser("~"), ".ssh")
            path = filedialog.askopenfilename(parent=dlg, title="Choose a private key",
                                              initialdir=start if os.path.isdir(start) else None)
            if path:
                fields["key"].set(path)

        Button(key_line, text="Browse…", variant="secondary", command=browse_key,
               bold=False).pack(side="left", padx=(8, 0))
        place(key_box, (0, 14), "key")

        agent_box = tk.Frame(form, bg=bg)
        tk.Label(agent_box, text="Uses keys from your SSH agent or the default files in ~/.ssh. "
                                 "No secret is stored.", bg=bg, fg=theme.MUTED,
                 font=theme.ui_font(9), anchor="w", justify="left", wraplength=560).pack(anchor="w")
        place(agent_box, (0, 14), "agent")

        # --- organisation
        section("Organization", "How the profile looks in the sidebar")
        fields["tags"] = labelled("Tags", lambda m: TextField(m, ", ".join(profile.tags), width=560,
                                                              placeholder="prod, web, eu-west"),
                                  hint="comma separated")
        colour_box = tk.Frame(form, bg=bg)
        field_label(colour_box, "Color").pack(anchor="w", pady=(0, 6))
        swatch_row = tk.Frame(colour_box, bg=bg)
        swatch_row.pack(anchor="w")
        palette = list(dict.fromkeys(theme.ACCENTS + ["#e86fa8", "#8a94a6"]))
        if profile.accent not in palette:
            palette.insert(0, profile.accent)
        swatches: List[tuple] = []

        def paint_swatches() -> None:
            for colour, canvas in swatches:
                canvas.delete("all")
                if colour == state["accent"]:
                    ring = widgets.rounded_photo(canvas, 30, 30, 15, None, theme.FG, 2)
                    canvas.create_image(0, 0, image=ring, anchor="nw")
                dot = widgets.rounded_photo(canvas, 22, 22, 11, colour)
                canvas.create_image(4, 4, image=dot, anchor="nw")

        def pick_colour(colour: str) -> None:
            state["accent"] = colour
            paint_swatches()
            paint_avatar(colour, _initials(fields["name"].get() or "New"))

        for colour in palette:
            c = tk.Canvas(swatch_row, width=30, height=30, bg=bg, highlightthickness=0,
                          cursor="hand2")
            c.pack(side="left", padx=(0, 6))
            c.bind("<Button-1>", lambda _e, col=colour: pick_colour(col))
            swatches.append((colour, c))
        paint_swatches()
        place(colour_box, (0, 14))
        fav = tk.BooleanVar(value=profile.favorite)
        place(Switch(form, text="Favorite", variable=fav,
                     description="Pin to the Favorites filter"), (0, 8))

        # --- advanced
        section("Advanced", "Optional settings")
        fields["work_dir"] = labelled("Working directory",
                                      lambda m: TextField(m, profile.work_dir, width=560,
                                                          placeholder="Start folder for local shells"))
        fields["extra"] = labelled("Extra ssh arguments",
                                   lambda m: TextField(m, profile.extra_args, width=560, mono=True,
                                                       placeholder="-o ServerAliveInterval=30"),
                                   name="extra")
        fields["quick"] = labelled("Quick commands", lambda m: TextArea(
            m, "\n".join(profile.quick_commands), width=560, lines=3, mono=True),
            hint="one per line, shown in the status bar")
        fields["notes"] = labelled("Notes", lambda m: TextArea(m, profile.notes, width=560, lines=3))

        # --- reveal logic
        def show(name: str, on: bool) -> None:
            w = rows.get(name)
            if w is not None:
                (w.grid if on else w.grid_remove)()

        def update_visibility(*_args) -> None:
            ssh = type_seg.get() == "ssh"
            auth = auth_seg.get()
            for name in ("host", "auth_section", "user", "auth", "extra"):
                show(name, ssh)
            show("password", ssh and auth == "password")
            show("key", ssh and auth == "key")
            show("agent", ssh and auth == "agent")

        def on_auth(value: str) -> None:
            # picking Password turns "Remember password" on (unless the user
            # already chose), otherwise a typed secret would be silently dropped
            if value == "password" and not remember_touched["set"]:
                remember.set(True)
            update_visibility()

        type_seg.command = lambda _v: update_visibility()
        auth_seg.command = on_auth
        update_visibility()

        fields["name"].on_change = lambda v: (title_l.configure(text=v or ("New profile" if is_new else "Untitled")),
                                              paint_avatar(state["accent"], _initials(v or "New")))

        # --- collect / validate / save
        def show_error(key: str, text: str) -> None:
            label = errors.get(key)
            if label is None:
                return
            if text:
                label.configure(text=text)
                label.pack(anchor="w", pady=(4, 0))
            else:
                label.pack_forget()

        def collect(validate: bool = True) -> Optional[Profile]:
            ok = True
            port_text = fields["port"].get().strip() or "22"
            try:
                port = int(port_text)
                if not 1 <= port <= 65535:
                    raise ValueError
                show_error("port", "")
            except ValueError:
                port = profile.port if isinstance(profile.port, int) else 22
                show_error("port", "1–65535")
                ok = False
            host = fields["host"].get().strip()
            if type_seg.get() == "ssh" and not host:
                show_error("host", "Host is required")
                ok = False
            else:
                show_error("host", "")
            if validate and not ok:
                status.configure(text="Fix the highlighted fields", fg=theme.ERROR)
                return None
            data = profile.to_dict()
            data.update(
                name=fields["name"].get().strip() or "Untitled",
                type=type_seg.get(), host=host, port=port,
                user=fields["user"].get().strip(), auth=auth_seg.get(),
                key_path=fields["key"].get().strip(), work_dir=fields["work_dir"].get().strip(),
                tags=[t.strip() for t in fields["tags"].get().split(",") if t.strip()],
                extra_args=fields["extra"].get().strip(),
                quick_commands=[c.strip() for c in fields["quick"].get().splitlines() if c.strip()],
                notes=fields["notes"].get().strip(), favorite=fav.get(),
                remember_password=remember.get(), accent=state["accent"],
                # the password only lives in the file when the user opts in;
                # otherwise it is asked for on each connect
                password=(fields["password"].get() if auth_seg.get() == "password"
                          and remember.get() else ""),
            )
            return Profile.from_dict(data)

        def save(close: bool = True) -> None:
            updated = collect()
            if updated is None:
                return
            if state["id"]:
                self.store.update(updated)
            else:
                self.store.add(updated)
                state["id"] = updated.id
            # keep open tabs' labels in step with a rename
            for tab in self.tabs:
                if tab["profile_id"] == updated.id:
                    tab["name"] = updated.name
                    tab["accent"] = updated.accent
            self.selected = updated.id
            self._draw_sidebar()
            self._draw_tabbar()
            self._refresh_subtitle()
            if close:
                dlg.destroy()
                self._focus_terminal()

        def test_now() -> None:
            candidate = collect()
            if candidate is None:
                return
            status.configure(text="Testing…", fg=theme.MUTED)
            typed = fields["password"].get() if auth_seg.get() == "password" else None

            def done(ok: bool, msg: str) -> None:
                if status.winfo_exists():
                    status.configure(text=("✓ " if ok else "✕ ") + msg,
                                     fg=theme.SUCCESS if ok else theme.ERROR)

            self.test_credentials(candidate, password=typed or None, on_result=done)

        def cancel() -> None:
            dlg.destroy()
            self._focus_terminal()

        btn_save = Button(foot, text="Create profile" if is_new else "Save", variant="primary",
                          command=save)
        btn_save.pack(side="right")
        btn_cancel = Button(foot, text="Cancel", variant="ghost", command=cancel)
        btn_cancel.pack(side="right", padx=(0, 8))
        btn_test = Button(foot, text="Test connection", variant="secondary", command=test_now)
        btn_test.pack(side="left")
        status = tk.Label(foot, text="", bg=bg, fg=theme.MUTED, font=theme.ui_font(9),
                          anchor="w", wraplength=230, justify="left")
        status.pack(side="left", padx=(12, 0), fill="x", expand=True)

        dlg.bind("<Escape>", lambda _e: cancel())
        dlg.bind("<Control-Return>", lambda _e: save())
        dlg.bind("<Control-s>", lambda _e: save())
        if is_new:
            dlg.after(40, fields["name"].focus)
        # handles for tests and automation
        dlg.fields = fields
        dlg.segments = {"type": type_seg, "auth": auth_seg}
        dlg.switches = {"remember": remember_sw}
        dlg.buttons = {"save": btn_save, "cancel": btn_cancel, "test": btn_test}
        dlg.status = status

    def delete_profile(self, profile_id: str) -> None:
        """Delete without any confirmation step or status message."""
        if self.store.delete(profile_id):
            if self.selected == profile_id:
                self.selected = None
            if self._hover == profile_id:
                self._hover = None
            self._hover_btn = None
            self._draw_sidebar()
            self._refresh_subtitle()

    def _import_menu(self) -> None:
        b = self.btn_import
        PopupMenu(b, [
            ("From ~/.ssh/config", self.import_ssh_config, {}),
            ("From JSON file…", self.import_json, {}),
        ], min_width=200).show(b.winfo_rootx(), b.winfo_rooty() + b.winfo_height() + 4)

    def import_ssh_config(self) -> None:
        made = self.store.import_ssh_config()
        self._draw_sidebar()
        self._refresh_subtitle()
        path = self.store.ssh_config_path()
        if made:
            self._set_status(f"imported {len(made)} profile(s) from ~/.ssh/config", "connected")
        elif os.path.exists(path):
            self._set_status("~/.ssh/config has no new hosts", "idle")
        else:
            self._set_status("no ~/.ssh/config found", "idle")

    def import_json(self) -> None:
        path = filedialog.askopenfilename(parent=self.root, title="Import profiles",
                                          filetypes=[("JSON", "*.json"), ("All files", "*.*")])
        if not path:
            return
        try:
            n = self.store.import_json(path)
        except Exception as exc:
            self._set_status(f"import failed: {exc}", "error")
            return
        self._draw_sidebar()
        self._refresh_subtitle()
        self._set_status(f"imported {n} profile(s)", "connected")

    def export_profiles(self) -> None:
        path = filedialog.asksaveasfilename(parent=self.root, title="Export profiles",
                                            defaultextension=".json",
                                            initialfile="profiles_export.json",
                                            filetypes=[("JSON", "*.json")])
        if not path:
            return
        try:
            n = self.store.export(path)
        except OSError as exc:
            self._set_status(f"export failed: {exc}", "error")
            return
        has_secrets = any(p.password for p in self.store.profiles)
        self._set_status(f"exported {n} profiles to {os.path.basename(path)}"
                         + (" (saved passwords are not exported)" if has_secrets else ""), "idle")

    def _save_settings(self) -> None:
        self.store.settings = dict(self.settings)
        self.store.save()

    def _note_font_change(self, size: int) -> None:
        self.settings["font_size"] = size
        self._save_settings()

    def open_settings(self, page_name: Optional[str] = None) -> None:
        """Appearance, terminal and assistant settings, applied live to every
        open session and persisted."""
        if self._settings_dlg is not None and self._settings_dlg.winfo_exists():
            self._settings_dlg.lift()
            self._settings_dlg.focus_force()
            if page_name and hasattr(self._settings_dlg, "show_page"):
                self._settings_dlg.show_page(page_name)
            return
        dlg = self._dialog("Settings", 780, 700)
        dlg.minsize(700, 560)
        self._settings_dlg = dlg
        page = {"name": page_name or "appearance"}
        preview: Dict[str, Optional[TerminalWidget]] = {"term": None}

        def stop_preview() -> None:
            if preview["term"] is not None:
                preview["term"].stop()
                preview["term"] = None

        def apply(rebuild: bool = False) -> None:
            self.settings["font_size"] = max(8, min(20, int(self.settings.get("font_size", 12))))
            self._save_settings()
            self._apply_theme()
            for term in self.terminals.values():
                term.chrome = bool(self.settings.get("chrome", True))
                term.cursor_style = self.settings.get("cursor_style", "block")
                term.copy_on_select = bool(self.settings.get("copy_on_select", True))
                term.animations = bool(self.settings.get("animations", False))
                term.paste_chip = bool(self.settings.get("paste_chip", True))
                term.set_font_size(self.settings["font_size"], self.settings.get("font", "auto"))
            p = preview["term"]
            if p is not None:
                p.apply_theme()
                p.chrome = bool(self.settings.get("chrome", True))
                p.cursor_style = self.settings.get("cursor_style", "block")
                p.accent = TerminalWidget._rgb(theme.ACCENT, (79, 156, 255))
                p.set_font_size(self.settings["font_size"], self.settings.get("font", "auto"))
                fit_preview()
            if rebuild:
                dlg.after_idle(build)

        def fit_preview() -> None:
            """Make the preview tall enough for its whole text at this font size."""
            term = preview["term"]
            if term is None:
                return
            chrome = CHROME_H if term.chrome else 0
            term.canvas.master.configure(height=chrome + 2 * term.PAD_Y + _PREVIEW_ROWS * term.cell_h + 2)

        def setter(key: str, rebuild: bool = False):
            def set_value(value) -> None:
                if self.settings.get(key) == value:
                    return
                self.settings[key] = value
                apply(rebuild)
            return set_value

        def build() -> None:
            if not dlg.winfo_exists():
                return
            stop_preview()
            for child in dlg.winfo_children():
                child.destroy()
            dlg.configure(bg=theme.BG_SOFT)
            controls: Dict[str, object] = {}
            dlg.controls = controls
            bg = theme.BG_SOFT

            nav = tk.Frame(dlg, bg=theme.BG, width=180)
            nav.pack(side="left", fill="y")
            nav.pack_propagate(False)
            tk.Frame(dlg, bg=theme.BORDER_SOFT, width=1).pack(side="left", fill="y")
            tk.Label(nav, text="Settings", bg=theme.BG, fg=theme.FG,
                     font=theme.ui_font(13, True), anchor="w").pack(anchor="w", padx=18, pady=(20, 14))
            for key, label in (("appearance", "Appearance"), ("terminal", "Terminal"),
                               ("assistant", "AI assistant"), ("connect", "Connect AI apps"),
                               ("shortcuts", "Keyboard shortcuts")):
                on = page["name"] == key
                item = tk.Label(nav, text=label, anchor="w", padx=12, pady=7, cursor="hand2",
                                bg=theme.ACCENT_WASH if on else theme.BG,
                                fg=theme.FG if on else theme.MUTED,
                                font=theme.ui_font(10, on))
                item.pack(fill="x", padx=10, pady=1)
                item.bind("<Button-1>", lambda _e, k=key: (page.update(name=k), build()))
                if not on:
                    item.bind("<Enter>", lambda _e, w=item: w.configure(bg=theme.CARD_HOVER, fg=theme.FG))
                    item.bind("<Leave>", lambda _e, w=item: w.configure(bg=theme.BG, fg=theme.MUTED))

            right = tk.Frame(dlg, bg=bg)
            right.pack(side="left", fill="both", expand=True)
            foot = tk.Frame(right, bg=bg)
            foot.pack(side="bottom", fill="x", padx=24, pady=14)
            divider(right).pack(side="bottom", fill="x")
            done_btn = Button(foot, text="Done", variant="primary", command=close)
            done_btn.pack(side="right")
            controls["close"] = done_btn
            Button(foot, text="Reset to defaults", variant="ghost", command=reset,
                   bold=False).pack(side="left")

            content = ScrollFrame(right, bg=bg, height=480)
            content.pack(fill="both", expand=True)
            body = tk.Frame(content.inner, bg=bg)
            body.pack(fill="both", expand=True, padx=26, pady=22)

            if page["name"] == "appearance":
                section_header(body, "Theme", "Colors for the whole app and the terminal").pack(anchor="w")
                grid = tk.Frame(body, bg=bg)
                grid.pack(anchor="w", pady=(12, 22))
                controls["themes"] = {}
                for i, name in enumerate(theme.THEMES):
                    card = self._theme_swatch(grid, name, name == self.settings.get("theme"),
                                              lambda n=name: setter("theme", True)(n))
                    card.grid(row=i // 4, column=i % 4, padx=(0, 10), pady=(0, 10))
                    controls["themes"][name] = card
                section_header(body, "Interface font", "Used for menus, sidebar and dialogs").pack(anchor="w")
                ui_fonts = sorted({name for name, _ in theme.available_ui_fonts()} | {theme.UI_FAMILY})
                current_ui = theme.UI_FAMILY
                if current_ui not in ui_fonts:
                    ui_fonts.append(current_ui)
                sel = Select(body, ui_fonts, current_ui, command=setter("ui_font", True), width=260)
                sel.pack(anchor="w", pady=(10, 0))
                controls["ui_font"] = sel
            elif page["name"] == "terminal":
                section_header(body, "Font", "Monospace fonts installed on this computer").pack(anchor="w")
                row = tk.Frame(body, bg=bg)
                row.pack(anchor="w", pady=(10, 20), fill="x")
                fonts = ["auto"] + [n for n, _ in theme.available_mono_fonts()]
                cur = self.settings.get("font", "auto")
                if cur not in fonts:
                    fonts.append(cur)
                sel = Select(row, fonts, cur, command=setter("font"), width=260,
                             display=lambda v: ("Automatic (Cascadia Mono / Consolas)" if os.name == "nt" else "Automatic") if v == "auto" else v)
                sel.pack(side="left")
                controls["font"] = sel
                step = Stepper(row, int(self.settings.get("font_size", 12)), 8, 20,
                               command=setter("font_size"), suffix=" px")
                step.pack(side="left", padx=(16, 0))
                controls["size"] = step

                section_header(body, "Cursor").pack(anchor="w")
                seg = Segmented(body, (("block", "Block"), ("bar", "Bar"), ("underline", "Underline")),
                                self.settings.get("cursor_style", "block"),
                                command=setter("cursor_style"))
                seg.pack(anchor="w", pady=(10, 12))
                controls["cursor"] = seg

                # right below what it shows, so it is in view while choosing
                holder = tk.Frame(body, bg=bg)
                holder.pack(fill="x", pady=(0, 24))
                holder.pack_propagate(False)
                term = TerminalWidget(holder, _PreviewSession(), accent=theme.ACCENT,
                                      font_size=int(self.settings.get("font_size", 12)),
                                      font_name=self.settings.get("font", "auto"),
                                      chrome=bool(self.settings.get("chrome", True)),
                                      cursor_style=self.settings.get("cursor_style", "block"))
                term.canvas.configure(bg=bg)
                preview["term"] = term
                fit_preview()
                term.feed(_PREVIEW_TEXT.encode())
                term._focused = True
                term.blink = False               # always there to be looked at
                term.start()

                section_header(body, "Behavior").pack(anchor="w", pady=(0, 10))
                for key, text, desc in (
                        ("copy_on_select", "Copy on select",
                         "Copy text to the clipboard as soon as you finish a mouse selection"),
                        ("paste_chip", "Shorten large pastes",
                         "Show them as [Pasted · 120 lines], in the terminal and in the assistant. "
                         "At a prompt, Enter runs the paste and Esc discards it"),
                        ("chrome", "Session header",
                         "Show the session name, size and Disconnect button above the terminal"),
                        ("animations", "Animate new output", "Fade newly printed lines in")):
                    var = tk.BooleanVar(value=bool(self.settings.get(key)))
                    sw = Switch(body, text=text, variable=var, description=desc,
                                command=lambda v, k=key: setter(k)(bool(v)))
                    sw.pack(anchor="w", pady=(0, 12))
                    controls[key] = sw
            elif page["name"] == "assistant":
                self._assistant_settings(body, controls)
            elif page["name"] == "connect":
                mcp_ui.settings_page(self, body, controls)
            else:
                section_header(body, "Keyboard shortcuts",
                               "Terminal keys go to the remote shell; app shortcuts use Ctrl+Shift").pack(anchor="w")
                table = tk.Frame(body, bg=bg)
                table.pack(anchor="w", pady=(14, 0), fill="x")
                for i, (combo, what) in enumerate((
                        ("Ctrl+Shift+C  ·  Ctrl+Insert", "Copy selection"),
                        ("Ctrl+C (with a selection)", "Copy selection"),
                        ("Ctrl+V  ·  Ctrl+Shift+V  ·  Shift+Insert", "Paste"),
                        ("Right-click", "Terminal menu"),
                        ("Double / triple click", "Select word / line"),
                        ("Esc (with a selection)", "Clear selection"),
                        ("Shift+PgUp / PgDn", "Scroll back / forward"),
                        ("Ctrl+wheel  ·  Ctrl + / −  ·  Ctrl+0", "Zoom terminal font"),
                        ("Ctrl+Shift+T  ·  Ctrl+Enter", "Connect selected profile"),
                        ("Ctrl+Shift+N", "New profile"),
                        ("Ctrl+Shift+F", "Search profiles"),
                        ("Ctrl+Shift+W", "Close tab"),
                        ("Ctrl+Tab  ·  Ctrl+Shift+Tab", "Next / previous tab"),
                        ("Ctrl+Shift+B", "Toggle sidebar"),
                        ("Ctrl+Shift+K", "Clear terminal"),
                        ("Ctrl+Shift+I", "Assistant panel"),
                        ("Ctrl+,", "Settings"),
                        ("Ctrl+Shift+Q", "Quit"))):
                    tk.Label(table, text=what, bg=bg, fg=theme.FG, font=theme.ui_font(10),
                             anchor="w").grid(row=i, column=0, sticky="w", pady=4)
                    tk.Label(table, text=combo, bg=bg, fg=theme.MUTED,
                             font=theme.ui_font(9, True), anchor="e").grid(row=i, column=1,
                                                                            sticky="e", padx=(40, 0))
                table.grid_columnconfigure(1, weight=1)

        def reset() -> None:
            for key in ("theme", "ui_font", "font", "font_size", "chrome", "cursor_style",
                        "copy_on_select", "paste_chip", "animations"):
                self.settings[key] = DEFAULT_SETTINGS[key]
            apply(rebuild=True)
            self._set_status("settings reset to defaults", "idle")

        def close() -> None:
            stop_preview()
            self._settings_dlg = None
            dlg.destroy()
            self._focus_terminal()

        dlg.protocol("WM_DELETE_WINDOW", close)
        dlg.bind("<Escape>", lambda _e: close())
        dlg.rebuild = build
        dlg.show_page = lambda name: (page.update(name=name), build())
        build()

    def _theme_swatch(self, master, name: str, selected: bool, command) -> tk.Canvas:
        """Mini window preview for a theme, drawn with that theme's colours."""
        pal = theme.palette(name)
        w, h = 112, 92
        bg = theme.BG_SOFT
        c = tk.Canvas(master, width=w, height=h, bg=bg, highlightthickness=0, cursor="hand2")
        c.theme_name = name
        c.invoke = command

        def draw(hover: bool = False) -> None:
            c.delete("all")
            ring = theme.ACCENT if selected else (theme.BORDER_STRONG if hover else theme.BORDER)
            frame = widgets.rounded_photo(c, w, 66, 9, pal["BG"], ring, 2 if selected else 1)
            c.create_image(0, 0, image=frame, anchor="nw")
            side = widgets.rounded_photo(c, 26, 52, 5, pal["BG_SOFT"])
            c.create_image(7, 7, image=side, anchor="nw")
            for i in range(3):
                dot = widgets.rounded_photo(c, 14, 5, 2, pal["ACCENTS"][i] if i == 0 else pal["BORDER"])
                c.create_image(13, 15 + i * 10, image=dot, anchor="nw")
            term = widgets.rounded_photo(c, 66, 52, 5, pal["TERM_BG"], pal["BORDER_SOFT"])
            c.create_image(39, 7, image=term, anchor="nw")
            ansi = pal["ANSI"]
            for i, col in enumerate((ansi[2], ansi[4], ansi[3], pal["TERM_FG"])):
                bar = widgets.rounded_photo(c, 18 + (i * 7) % 24, 4, 2, theme._hex(col)
                                            if isinstance(col, tuple) else col)
                c.create_image(46, 16 + i * 9, image=bar, anchor="nw")
            accent = widgets.rounded_photo(c, 7, 9, 1, pal["ACCENT"])
            c.create_image(46, 46, image=accent, anchor="nw")
            label = PALETTE_LABELS.get(name, name.title())
            c.create_text(2, 80, text=label, anchor="w", fill=theme.FG if selected else theme.FG_DIM,
                          font=theme.ui_font(9, selected))
            if selected:
                c.create_text(w - 4, 80, text="✓", anchor="e", fill=theme.ACCENT,
                              font=theme.ui_font(10, True))

        c.bind("<Button-1>", lambda _e: command())
        c.bind("<Enter>", lambda _e: draw(True))
        c.bind("<Leave>", lambda _e: draw(False))
        draw()
        return c

    def _copy(self, text: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self._set_status("copied: " + text, "idle")
        except Exception:
            pass

    def _focus_terminal(self) -> None:
        term = self.terminals.get(self.active) if self.active else None
        if term:
            term.focus()

    # ------------------------------------------------------------ status/loop ---
    def _set_status(self, text: str, state: str = "idle") -> None:
        self.status_text = text
        self.status_state = state
        self._draw_status(force=True)

    def _draw_status(self, force: bool = False) -> None:
        """Status chip: rounded pill, state dot (pulsing while connecting)."""
        canvas = self.status
        t = time.monotonic()
        phase = (t % 1.2) / 1.2
        sig = (self.status_text, self.status_state, canvas.winfo_width(),
               round(phase * 10) if self.status_state == "connecting" else 0)
        if not force and sig == self._status_sig:
            return
        self._status_sig = sig
        canvas.delete("all")
        width = _canvas_width(canvas, 250)
        colors = {"idle": theme.MUTED, "connecting": theme.WARNING,
                  "connected": theme.SUCCESS, "error": theme.ERROR}
        base = colors.get(self.status_state, theme.MUTED)
        text = self.status_text or "ready"
        h = 22
        y0 = (FOOTER_H - h) // 2
        dot = 4
        fixed = 12 + dot * 2 + 8
        label = _ellipsis(self._status_font, text, max(10, width - fixed - 14))
        pill_w = min(width - 2, fixed + self._status_font.measure(label) + 12)
        x0 = 1
        cy = y0 + h // 2
        self._img(canvas, x0, y0, pill_w, h, h // 2, theme.CARD, theme.BORDER_SOFT)
        dx = x0 + 13
        if self.status_state == "connecting":
            ring = dot + 1 + 4 * phase
            canvas.create_oval(dx - ring, cy - ring, dx + ring, cy + ring, outline=base)
        canvas.create_oval(dx - dot, cy - dot, dx + dot, cy + dot, fill=base, outline="")
        canvas.create_text(dx + dot + 7, cy, text=label, font=self._status_font,
                           fill=theme.FG_DIM, anchor="w")

    def _post(self, fn, *args) -> None:
        """Queue a main-thread UI update (safe to call from worker threads)."""
        self._ui_queue.put((fn, args))

    def _poll(self) -> None:
        try:
            for _ in range(16):
                try:
                    fn, args = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn(*args)
                except tk.TclError:
                    pass
            for tab_id, term in list(self.terminals.items()):
                data = term.session.drain()
                if data:
                    term.feed(data)
                    self._output_at = time.monotonic()
            now = time.monotonic()
            # look often while there is output or typing, so it shows at once
            busy = now - max(self._output_at, self._typed_at) < 1.0
            self.root.after(15 if busy else 40, self._poll)
            if now - self._upkeep_at < 0.06:
                return
            self._upkeep_at = now
            self._collect_garbage(now)
            # a remote "exit" ends the session without any click: notice it
            sig = tuple((t["id"], self._tab_state(t)) for t in self.tabs)
            if sig != self._tab_sig:
                for t in self.tabs:
                    if t.get("state") == "connected" and not t["session"].alive:
                        t["state"] = "closed"
                self._tab_sig = sig
                self._draw_tabbar()
                self._draw_sidebar()
                if self.chat is not None:
                    self.chat.refresh_status()
            self._draw_status()
            self._refresh_footer()
        except tk.TclError:
            pass          # window destroyed

    def _refresh_subtitle(self) -> None:
        n = len(self.store.profiles)
        active = sum(1 for t in self.tabs if t["session"].alive)
        self.subtitle.configure(text=f"{n} profile{'s' if n != 1 else ''}  ·  "
                                     f"{active} active session{'s' if active != 1 else ''}")

    def _refresh_footer(self) -> None:
        tab = next((t for t in self.tabs if t["id"] == self.active), None) if self.active else None
        if tab is None:
            if self._footer_text != "no session":
                self.footer_info.configure(text="")
                self._footer_text = "no session"
            if self._footer_key is not None:
                for child in self.chip_frame.winfo_children():
                    child.destroy()
                self._footer_key = None
            return
        session = tab["session"]
        parts = [session.kind.upper(), session.profile.display_host()]
        if getattr(session, "latency_ms", None) is not None and session.kind == "ssh":
            parts.append(f"{session.latency_ms} ms")
        if session.alive:
            parts.append(f"up {session.uptime()}")
        term = self.terminals.get(self.active)
        if term:
            parts.append(f"{term.screen.cols}×{term.screen.rows}")
        info = "  ·  ".join(parts)
        if info != self._footer_text:
            self.footer_info.configure(text=info)
            self._footer_text = info
        key = (self.active, id(session))
        if self._footer_key != key:
            self._footer_key = key
            for child in self.chip_frame.winfo_children():
                child.destroy()
            for cmd in session.profile.quick_commands[:6]:
                chip = Button(self.chip_frame, text=cmd, variant="subtle", size="sm", bold=False,
                              command=lambda c=cmd, s=session: (s.send(c + "\r"),
                                                                self._focus_terminal()))
                chip.pack(side="left", padx=3)

    def _on_key(self, event):
        widget = event.widget
        ctrl = bool(event.state & _CTRL)
        shift = bool(event.state & _SHIFT)
        key = event.keysym.lower()
        typing = isinstance(widget, (tk.Entry, tk.Text, tk.Spinbox, Button, Select, Segmented)) \
            or isinstance(getattr(widget, "master", None), Switch)
        if ctrl and key == "comma":
            self.open_settings()
            return "break"
        if typing:
            return None
        term = self.terminals.get(self.active) if self.active else None
        in_terminal = term is not None and (widget is term.canvas or widget is self.root)
        # always-on app shortcuts
        if ctrl and key in ("tab", "iso_left_tab"):
            self.cycle_tab(-1 if shift or key == "iso_left_tab" else 1)
            return "break"
        if ctrl and key in ("plus", "equal", "kp_add", "minus", "underscore", "kp_subtract", "0"):
            if term:
                size = 12 if key == "0" else term.font_size + (1 if key in ("plus", "equal", "kp_add") else -1)
                term.set_font_size(size)
                self._note_font_change(term.font_size)
            return "break"
        if ctrl and key == "return":
            if self.selected:
                self.connect(self.selected)
            return "break"
        app_keys = {
            "t": lambda: self.connect(self.selected) if self.selected else None,
            "n": self.new_profile,
            "f": lambda: self.search.focus(),
            "w": lambda: self.close_tab(self.active) if self.active else None,
            "b": self.toggle_sidebar,
            "q": self.quit,
        }
        if ctrl and shift and key in app_keys:
            app_keys[key]()
            return "break"
        if ctrl and shift and key == "i":
            self.toggle_assistant()
            return "break"
        if ctrl and shift and key == "k" and term:
            term.clear()
            return "break"
        # outside the terminal the familiar Ctrl+letter shortcuts work too; inside
        # it they belong to the shell (Ctrl+W deletes a word, Ctrl+R searches...)
        if ctrl and not shift and not in_terminal and key in app_keys:
            app_keys[key]()
            return "break"
        if term is not None and term.handle_key(event):
            self._typed_at = time.monotonic()
            return "break"
        return None

    # ------------------------------------------------------------- assistant --
    def _collect_garbage(self, now: float) -> None:
        young, middle, _old = gc.get_count()
        limits = gc.get_threshold()
        if now - self._gc_full_at > 60:
            self._gc_full_at = now
            gc.collect()
        elif middle > limits[1]:
            gc.collect(1)
        elif young > limits[0]:
            gc.collect(0)

    def call_main(self, fn, timeout: float = 30.0):
        """Run fn on the Tk thread and return its result (for worker threads)."""
        if threading.current_thread() is threading.main_thread():
            return fn()
        done = threading.Event()
        box: dict = {}

        def run() -> None:
            try:
                box["value"] = fn()
            except BaseException as exc:      # handed back to the caller
                box["error"] = exc
            finally:
                done.set()

        self._post(run)
        if not done.wait(timeout):
            raise TimeoutError("the UI did not respond in time")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _replace_chat(self, panel: ChatPanel) -> None:
        old = self.chat
        if old is not None:
            if old in self._custom_widgets:
                self._custom_widgets.remove(old)
            old.destroy()
        self.chat = panel
        self._custom_widgets.append(panel)

    def _chat_window_open(self) -> bool:
        win = getattr(self, "_chat_window", None)
        return win is not None and bool(win.winfo_exists())

    def detach_assistant(self) -> None:
        """Move the assistant into its own window."""
        if self._chat_window_open():
            self._chat_window.lift()
            return
        state = self.chat.state() if self.chat is not None else None
        win = tk.Toplevel(self.root, bg=theme.BG_SOFT)
        win.title("Assistant — SSH Terminal Studio")
        win.minsize(340, 420)
        geom = self.settings.get("ai_window_geom") or ""
        if geom:
            win.geometry(geom)
        else:
            x = self.root.winfo_rootx() + self.root.winfo_width() - 460
            win.geometry(f"440x{max(520, self.root.winfo_height() - 80)}+{max(0, x)}+{self.root.winfo_rooty() + 40}")
        try:
            if self._icon is not None:
                win.iconphoto(False, self._icon)
        except tk.TclError:
            pass
        self._chat_window = win
        self._replace_chat(ChatPanel(win, self, state=state, detached=True))
        self.chat.pack(fill="both", expand=True)
        win.protocol("WM_DELETE_WINDOW", self.toggle_assistant)
        win.bind("<Configure>", lambda e=None: self._remember_chat_geom()
                 if e is None or getattr(e, "widget", None) is win else None)
        win.bind("<Configure>", self._on_window_size, add="+")
        self.settings["ai_detached"] = True
        self.settings["ai_panel"] = True
        self.btn_ai.set_variant("primary")
        self._save_settings()
        self.chat.focus_input()

    def _remember_chat_geom(self) -> None:
        if self._chat_window_open():
            self.settings["ai_window_geom"] = self._chat_window.geometry()

    def dock_assistant(self) -> None:
        """Put the assistant back beside the terminals."""
        state = self.chat.state() if self.chat is not None else None
        self.settings["ai_detached"] = False
        self._replace_chat(ChatPanel(self._main_area.master, self, state=state))
        if self._chat_window_open():
            self._remember_chat_geom()
            self._chat_window.destroy()
        self._chat_window = None
        self.chat.pack(side="right", fill="y", before=self._main_area)
        self.settings["ai_panel"] = True
        self.btn_ai.set_variant("primary")
        self._save_settings()
        self.chat.refresh_status()
        self.chat.focus_input()

    def toggle_assistant(self) -> None:
        if self.settings.get("ai_detached"):
            if self._chat_window_open():
                self._remember_chat_geom()
                state = self.chat.state()
                self._chat_window.destroy()
                self._chat_window = None
                # keep the conversation in a hidden docked panel for next time
                self._replace_chat(ChatPanel(self._main_area.master, self, state=state))
                self.settings["ai_panel"] = False
                self.btn_ai.set_variant("secondary")
                self._save_settings()
                self._focus_terminal()
            else:
                self.detach_assistant()
            return
        if self.chat is None:
            self.chat = ChatPanel(self._main_area.master, self)
            self._custom_widgets.append(self.chat)
        if self.chat.winfo_ismapped():
            self.chat.pack_forget()
            self.settings["ai_panel"] = False
            self.btn_ai.set_variant("secondary")
            self._focus_terminal()
        else:
            self.chat.pack(side="right", fill="y", before=self._main_area)
            self.settings["ai_panel"] = True
            self.btn_ai.set_variant("primary")
            self.chat.refresh_status()
            self.chat.focus_input()
        self._save_settings()

    def _assistant_settings(self, body, controls) -> None:
        bg = theme.BG_SOFT
        section_header(body, "AI provider",
                       "Any OpenAI-compatible Chat Completions API (OpenAI, OpenRouter, "
                       "LiteLLM, vLLM, LM Studio, Ollama /v1…)").pack(anchor="w")

        def store_value(key):
            def save(value):
                self.settings[key] = value.strip()
                self._save_settings()
                if self.chat is not None:
                    self.chat.refresh_status()
            return save

        def field(label, key, hint="", masked=False, placeholder=""):
            box = tk.Frame(body, bg=bg)
            box.pack(fill="x", pady=(14, 0))
            field_label(box, label, hint).pack(anchor="w", pady=(0, 6))
            f = TextField(box, self.settings.get(key, ""), width=480, masked=masked,
                          placeholder=placeholder, on_change=store_value(key))
            f.pack(fill="x")
            controls[key] = f
            return box, f

        detect_job = {"id": None, "gen": 0}

        def schedule_detect(_value=None):
            if detect_job["id"]:
                body.after_cancel(detect_job["id"])
            detect_job["id"] = body.after(800, lambda: detect(quiet=True))

        def on_url_or_key(key):
            save = store_value(key)
            return lambda v: (save(v), schedule_detect())

        def field(label, key, hint="", masked=False, placeholder="", on_change=None):
            box = tk.Frame(body, bg=bg)
            box.pack(fill="x", pady=(14, 0))
            field_label(box, label, hint).pack(anchor="w", pady=(0, 6))
            f = TextField(box, self.settings.get(key, ""), width=480, masked=masked,
                          placeholder=placeholder, on_change=on_change or store_value(key))
            f.pack(fill="x")
            controls[key] = f
            return box, f

        provider = provider_for(self.settings.get("ai_base_url", ""))
        box = tk.Frame(body, bg=bg)
        box.pack(fill="x", pady=(14, 0))
        field_label(box, "Provider").pack(anchor="w", pady=(0, 6))
        pick_row = tk.Frame(box, bg=bg)
        pick_row.pack(anchor="w")

        def set_provider(name):
            """Fill in the address. The key goes with the old provider: sending
            it to another company would leak it."""
            if name == provider_for(self.settings.get("ai_base_url", "")):
                return
            self.settings.update(ai_base_url=PROVIDERS[name][0], ai_api_key="", ai_model="",
                                 ai_verify_ssl=True)
            self._save_settings()
            if self.chat is not None:
                self.chat.refresh_status()
            self._settings_dlg.after_idle(self._settings_dlg.rebuild)

        controls["ai_provider"] = Select(pick_row, list(PROVIDERS), provider, command=set_provider, width=260)
        controls["ai_provider"].pack(side="left")
        key_page = PROVIDERS[provider][1]
        if key_page:
            Button(pick_row, text="Get an API key", variant="secondary", bold=False,
                   command=lambda: webbrowser.open(key_page)).pack(side="left", padx=(8, 0))
            tk.Label(box, text="API usage is billed by the provider; a ChatGPT or Claude subscription is "
                               "separate. To use a subscription, see Connect AI apps.",
                     bg=bg, fg=theme.FAINT, font=theme.ui_font(8), justify="left",
                     wraplength=480).pack(anchor="w", pady=(6, 0))

        field("API base URL", "ai_base_url", "…/v1", placeholder="https://api.openai.com/v1  or  http://localhost:11434/v1",
              on_change=on_url_or_key("ai_base_url"))
        field("API key", "ai_api_key", "sent as a Bearer token", masked=True,
              placeholder="leave empty if the server needs none", on_change=on_url_or_key("ai_api_key"))
        _box, model = field("Model", "ai_model", "leave empty to detect it from the server",
                            placeholder="auto-detected from the server")
        verify_var = tk.BooleanVar(value=bool(self.settings.get("ai_verify_ssl", True)))

        def set_verify(v):
            self.settings["ai_verify_ssl"] = bool(v)
            self._save_settings()
            schedule_detect()

        verify = Switch(body, text="Verify TLS certificate", variable=verify_var, command=set_verify,
                        description="Turn off for servers with a self-signed certificate "
                                    "(e.g. https://10.0.0.x). Only do this on a network you trust.")
        verify.pack(anchor="w", pady=(14, 0))
        controls["ai_verify_ssl"] = verify
        status_row = tk.Frame(body, bg=bg)
        status = tk.Label(status_row, text="", bg=bg, fg=theme.MUTED, font=theme.ui_font(9),
                          anchor="w", justify="left", wraplength=480)
        status.pack(anchor="w", fill="x")
        trust = Button(status_row, text="Trust this server (skip certificate check)",
                       variant="secondary", size="sm", bold=False)
        controls["ai_status"] = status
        controls["ai_trust"] = trust

        def client():
            from .ai import AIClient
            return AIClient.from_settings(self.settings)

        def report(text, ok, ssl_failure=False):
            if not status.winfo_exists():
                return
            status.configure(text=text, fg=theme.SUCCESS if ok else theme.ERROR)
            if ssl_failure and self.settings.get("ai_verify_ssl", True):
                trust.pack(anchor="w", pady=(8, 0))
            else:
                trust.pack_forget()

        def do_trust():
            verify_var.set(False)
            set_verify(False)
            trust.pack_forget()
            detect()

        trust.command = do_trust

        def fetch(then):
            detect_job["gen"] += 1
            gen = detect_job["gen"]

            def work():
                from .ai import AIError
                try:
                    names = client().list_models()
                except AIError as exc:
                    if gen == detect_job["gen"]:
                        self._post(report, f"✕ {exc}", False, exc.ssl_failure)
                    return
                if gen == detect_job["gen"]:
                    self._post(then, names)
            threading.Thread(target=work, daemon=True).start()

        def detect(quiet=False):
            detect_job["id"] = None
            if not self.settings.get("ai_base_url"):
                report("", True)
                return
            if not quiet or not status.cget("text"):
                status.configure(text="Contacting the server…", fg=theme.MUTED)

            def got(names):
                from .ai import pick_model
                if not names:
                    report("Connected, but the server lists no models — type the model name.", False)
                    return
                current = self.settings.get("ai_model", "")
                if not current or current not in names:
                    chosen = pick_model(names)
                    model.set(chosen)
                    store_value("ai_model")(chosen)
                    current = chosen
                report(f"✓ Connected — using {current}  ({len(names)} model"
                       f"{'s' if len(names) != 1 else ''} available)", True)
            fetch(got)

        def load_models():
            status.configure(text="Loading models…", fg=theme.MUTED)

            def show(names):
                if not names:
                    report("The server returned no models — type the name instead.", False)
                    return
                report(f"{len(names)} models available", True)
                items = [(n, (lambda n=n: (model.set(n), store_value("ai_model")(n))),
                          {"checked": n == self.settings.get("ai_model")}) for n in names[:200]]
                PopupMenu(model, items, min_width=model.winfo_width(), max_height=360).show(
                    model.winfo_rootx(), model.winfo_rooty() + model.winfo_height() + 4)
            fetch(show)

        def test():
            status.configure(text="Sending a test message…", fg=theme.MUTED)

            def work():
                from .ai import AIError
                try:
                    c = client()
                    reply = c.chat([{"role": "user", "content": "Reply with the single word: ok"}])
                    text = (reply.get("content") or "").strip()[:80]

                    def done():
                        if not self.settings.get("ai_model"):
                            model.set(c.model)
                            store_value("ai_model")(c.model)
                        report(f"✓ Connected to {c.model} — it replied: {text or '(empty reply)'}", True)
                    self._post(done)
                except AIError as exc:
                    self._post(report, f"✕ {exc}", False, exc.ssl_failure)
            threading.Thread(target=work, daemon=True).start()

        row = tk.Frame(body, bg=bg)
        row.pack(anchor="w", pady=(16, 0))
        Button(row, text="Test connection", variant="secondary", command=test).pack(side="left")
        Button(row, text="Browse models", variant="ghost", bold=False,
               command=load_models).pack(side="left", padx=(8, 0))
        Button(row, text="Detect model", variant="ghost", bold=False,
               command=lambda: (model.set(""), store_value("ai_model")(""), detect())).pack(side="left", padx=(4, 0))
        status_row.pack(anchor="w", fill="x", pady=(10, 0))
        if self.settings.get("ai_base_url") and not self.settings.get("ai_model"):
            body.after(100, detect)

        section_header(body, "Permissions",
                       "The assistant can open sessions, read terminals, type and run commands.").pack(
            anchor="w", pady=(26, 10))
        notes = {
            "ask": "Every command, keystroke, file change or new session waits for your approval.",
            "auto": "Actions run straight away. Commands that look destructive (deleting files, "
                    "stopping services, changing firewalls) still ask first. This check knows the "
                    "usual commands; it can't catch everything.",
            "dangerous": "Nothing asks, and the assistant is told never to stop and check, even before "
                         "destructive commands. Use only on machines where that is acceptable."}
        note = tk.Label(body, bg=bg, font=theme.ui_font(9), justify="left", anchor="w", wraplength=480)

        def show_note(mode):
            note.configure(text=notes[mode], fg=theme.ERROR if mode == "dangerous" else theme.MUTED)

        def set_mode(mode):
            self.set_approval(mode)
            show_note(mode)

        mode = self.settings.get("ai_approval", "ask")
        seg = Segmented(body, APPROVALS, mode, command=set_mode)
        seg.pack(anchor="w")
        note.pack(anchor="w", fill="x", pady=(8, 0))
        show_note(mode)
        controls["ai_approval"] = seg

        section_header(body, "Behavior").pack(anchor="w", pady=(26, 10))

        def switch(key, text, description):
            def save(v):
                self.settings[key] = bool(v)
                self._save_settings()
                if self.chat is not None:
                    self.chat.refresh_status()
            sw = Switch(body, text=text, variable=tk.BooleanVar(value=bool(self.settings.get(key, True))),
                        command=save, description=description)
            sw.pack(anchor="w", pady=(0, 12))
            controls[key] = sw

        switch("ai_thinking", "Thinking",
               "Let the model reason before it answers. Off is faster. Servers differ in how this is "
               "turned off, so the app tries the known ways; a model that can't stop reasoning keeps "
               "doing it.")
        switch("ai_follow", "Follow the assistant",
               "Switch to the session the assistant is working in. Waits while you are typing in a "
               "terminal.")
        row = tk.Frame(body, bg=bg)
        row.pack(anchor="w", fill="x")
        field_label(row, "Step limit", "one step is one reply from the model with its actions").pack(
            anchor="w", pady=(0, 6))
        steps = str(self.settings.get("ai_max_steps") or 0)
        choices = ["0", "25", "50", "100", "250", "500"]

        def set_steps(value):
            self.settings["ai_max_steps"] = int(value)
            self._save_settings()

        limit = Select(row, choices if steps in choices else choices + [steps], steps, command=set_steps,
                       width=200, display=lambda v: "No limit" if v == "0" else f"Pause after {v} steps")
        limit.pack(anchor="w")
        controls["ai_max_steps"] = limit
        tk.Label(body, text="The API key is saved encrypted, readable only by your user account on "
                            "this computer. Terminal content the assistant reads is sent to the "
                            "provider above.",
                 bg=bg, fg=theme.FAINT, font=theme.ui_font(8), justify="left",
                 wraplength=480).pack(anchor="w", pady=(18, 0))

    def quit(self) -> None:
        self.mcp.stop()
        self.drops.stop()
        if self.chat is not None:
            for agent in self.chat.agents:
                agent.stop()
        self._remember_chat_geom()
        for term in list(self.terminals.values()):
            term.stop()
        for session in list(self.sessions.values()):
            try:
                session.close()
            except Exception:
                pass
        try:
            self._save_settings()
        except OSError:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def run(self) -> None:
        self._refresh_subtitle()
        self._draw_tabbar()
        self._focus_terminal()
        self.root.mainloop()


PALETTE_LABELS = {name: str(pal.get("LABEL", name.title())) for name, pal in theme.PALETTES.items()}
