"""Assistant chat panel docked on the right of the main window."""
from __future__ import annotations

import json
import re
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from typing import Dict, List, Optional, Tuple

from . import paste as pasting
from . import theme, widgets
from .ai import Agent, describe_call, full_text
from .widgets import Button, ScrollFrame, Select, TextArea, divider

PANEL_W = 400
PANEL_MIN = 300
GRIP_W = 5

_FENCE = re.compile(r"```[^\n]*\n(.*?)(?:```|$)", re.S)
_INLINE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*)")
_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*$")
_TABLE_RULE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+(?:\s*:?-+:?\s*)?$")

APPROVALS = (("ask", "Ask first"), ("auto", "Auto"), ("dangerous", "Dangerous"))


def _cells(line: str) -> List[str]:
    """Cells of one table line. Escaped pipes and pipes in `code` don't split."""
    line = line.strip()
    line = line[1:] if line.startswith("|") else line
    line = line[:-1] if line.endswith("|") and not line.endswith("\\|") else line
    cells, cur, code, i = [], "", False, 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and line[i + 1:i + 2] == "|":
            cur += "|"
            i += 1
        elif ch == "|" and not code:
            cells.append(cur.strip())
            cur = ""
        else:
            code ^= ch == "`"
            cur += ch
        i += 1
    return cells + [cur.strip()]


def split_blocks(text: str) -> List[Tuple[str, object]]:
    """Split a message into ("text", str) and ("table", rows) blocks. The first
    row of a table is its header. Tables inside code fences stay text."""
    blocks: List[Tuple[str, object]] = []
    plain: List[str] = []
    lines = text.split("\n")
    fenced, i = False, 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if not fenced and "|" in line and i + 1 < len(lines) and _TABLE_RULE.match(lines[i + 1]):
            rows = [_cells(line)]
            i += 2
            while i < len(lines) and "|" in lines[i]:
                rows.append(_cells(lines[i]))
                i += 1
            width = len(rows[0])
            rows = [(r + [""] * width)[:width] for r in rows]
            if "\n".join(plain).strip():
                blocks.append(("text", "\n".join(plain).strip("\n")))
            plain = []
            blocks.append(("table", rows))
            continue
        plain.append(line)
        i += 1
    if "\n".join(plain).strip() or not blocks:
        blocks.append(("text", "\n".join(plain).strip("\n") if blocks else text))
    return blocks


def column_widths(natural: List[int], words: List[int], room: int) -> List[int]:
    """Share `room` pixels between table columns: narrow columns keep their
    natural width, wide ones split what is left and wrap."""
    if sum(natural) <= room:
        return list(natural)
    widths = [0] * len(natural)
    left, todo = room, sorted(range(len(natural)), key=lambda c: natural[c])
    while todo:
        col = todo.pop(0)
        share = left // (len(todo) + 1)
        widths[col] = natural[col] if natural[col] <= share else max(share, min(words[col], 90))
        left = max(0, left - widths[col])
    # still too wide (a very narrow panel): break words rather than run off it
    while sum(widths) > room and max(widths) > 30:
        widths[widths.index(max(widths))] -= 1
    return widths


def page_of(widget) -> Optional[ScrollFrame]:
    """The scrolling page a widget is on."""
    while widget is not None and not isinstance(widget, ScrollFrame):
        widget = widget.master
    return widget


class TableView(tk.Canvas):
    """A markdown table: columns sized to the panel, long cells wrapped. Drawn
    as one widget, which is much lighter to move and resize than one per cell."""
    PAD, VPAD = 7, 4

    def __init__(self, master, rows: List[List[str]], bg: str, copy_text: str = ""):
        super().__init__(master, bg=bg, highlightthickness=0, bd=0, width=10, height=10)
        self.rows = [[re.sub(r"`([^`]+)`|\*\*([^*]+)\*\*", lambda m: m.group(1) or m.group(2), cell)
                      for cell in row] for row in rows]
        self.copy_text = copy_text
        self._fonts = (tkfont.Font(self, font=theme.ui_font(9)),
                       tkfont.Font(self, font=theme.ui_font(9, True)))
        fonts, extra = self._fonts, 2 * self.PAD + 2
        columns = list(zip(*self.rows))
        self._natural = [max(fonts[r == 0].measure(cell) for r, cell in enumerate(col)) + extra
                         for col in columns]
        self._words = [max((fonts[r == 0].measure(w) for r, cell in enumerate(col) for w in cell.split()),
                           default=0) + extra for col in columns]
        self._seen = 0
        self.bind("<Configure>", self._on_configure)
        self.bind("<Button-3>", self._menu)

    def _on_configure(self, event) -> None:
        if event.width == self._seen or event.width <= 40:
            return
        first, self._seen = self._seen == 0, event.width
        page = page_of(self)
        if first or page is None:
            self._layout()
        else:
            page.refit(self, self._layout)

    def _layout(self) -> None:
        self.delete("all")
        widths = column_widths(self._natural, self._words, self._seen - 1 - len(self._natural))
        right = sum(widths) + len(widths)
        y = 0
        for r, row in enumerate(self.rows):
            x, tall, cells = 1, 0, []
            for cell, width in zip(row, widths):
                item = self.create_text(x + self.PAD, y + 1 + self.VPAD, text=cell, anchor="nw",
                                        width=max(20, width - 2 * self.PAD), font=self._fonts[r == 0],
                                        fill=theme.FG if r == 0 else theme.FG_DIM)
                box = self.bbox(item) or (0, 0, 0, 0)
                tall = max(tall, box[3] - box[1], self._fonts[r == 0].metrics("linespace"))
                cells.append((x, width))
                x += width + 1
            bottom = y + 1 + tall + 2 * self.VPAD
            for left, width in cells:
                self.create_rectangle(left - 1, y, left + width, bottom, outline=theme.BORDER, tags="cell",
                                      fill=theme.CARD_HOVER if r == 0 else theme.CARD)
            y = bottom
        self.tag_lower("cell")
        self.table_size = (right, y)
        if int(self.cget("height")) != y + 1:
            self.configure(height=y + 1)
            page = page_of(self)
            if page is not None:
                page.request_sync()

    def _menu(self, event) -> None:
        def copy(text):
            self.clipboard_clear()
            self.clipboard_append(text)
        items = [("Copy table", lambda: copy("\n".join("\t".join(r) for r in self.rows)), {}),
                 ("Copy message", lambda: copy(self.copy_text), {})]
        widgets.PopupMenu(self, items, min_width=170).show(event.x_root, event.y_root)


class MessageView(tk.Text):
    """Read-only, auto-height text block with light markdown (code fences,
    `inline code`, **bold**). Text stays selectable for copying."""

    def __init__(self, master, bg: str, fg: Optional[str] = None):
        super().__init__(master, wrap="word", relief="flat", bd=0, highlightthickness=0,
                         height=1, width=10, bg=bg, fg=fg or theme.FG, padx=0, pady=0,
                         font=theme.ui_font(10), cursor="arrow", insertwidth=0,
                         selectbackground=theme.ACCENT, selectforeground=theme.ACCENT_FG,
                         spacing1=1, spacing3=3)
        mono = ("Cascadia Mono", 9)
        self.tag_configure("code", font=mono, background=theme.TERM_BG,
                           foreground=theme.TERM_FG, lmargin1=10, lmargin2=10, rmargin=6,
                           spacing1=0, spacing3=0)
        self.tag_configure("inline", font=mono, background=theme.CARD_HOVER)
        self.tag_configure("bold", font=theme.ui_font(10, True))
        self.raw = ""
        self.copy_text = ""               # what "Copy message" copies, if not raw
        self.configure(state="disabled")
        self._width_seen = 0
        self.bind("<Configure>", self._on_configure)
        self.bind("<Button-3>", self._menu)

    def append(self, text: str) -> None:
        self.raw += text
        self.configure(state="normal")
        self.insert("end", text)
        self.configure(state="disabled")
        self._fit()

    def set_markdown(self, text: str) -> None:
        self.raw = text
        self.configure(state="normal")
        self.delete("1.0", "end")
        pos = 0
        for m in _FENCE.finditer(text):
            self._inline(text[pos:m.start()])
            code = m.group(1).rstrip("\n")
            if self.index("end-1c") != "1.0" and not self.get("end-2c", "end-1c") == "\n":
                self.insert("end", "\n")
            self.insert("end", code + "\n", "code")
            pos = m.end()
        self._inline(text[pos:])
        # drop a trailing newline
        if self.get("end-2c", "end-1c") == "\n":
            self.delete("end-2c", "end-1c")
        self.configure(state="disabled")
        self._fit()

    def _inline(self, text: str) -> None:
        # headings are drawn bold, without their # marks
        chunk = ""
        for line in text.splitlines(keepends=True):
            m = _HEADING.match(line.rstrip("\n"))
            if not m:
                chunk += line
                continue
            self._spans(chunk)
            chunk = ""
            self.insert("end", m.group(1).replace("**", "").replace("`", ""), "bold")
            if line.endswith("\n"):
                self.insert("end", "\n")
        self._spans(chunk)

    def _spans(self, text: str) -> None:
        for part in _INLINE.split(text):
            if not part:
                continue
            if part.startswith("`") and part.endswith("`") and len(part) > 2:
                self.insert("end", part[1:-1], "inline")
            elif part.startswith("**") and part.endswith("**") and len(part) > 4:
                self.insert("end", part[2:-2], "bold")
            else:
                self.insert("end", part)

    def _on_configure(self, event) -> None:
        if event.width == self._width_seen:
            return
        first, self._width_seen = self._width_seen <= 1, event.width
        page = page_of(self)
        if first or page is None:
            self._fit()
        else:
            page.refit(self, self._fit)

    def _fit(self) -> None:
        try:
            # "update" makes Tk re-wrap the text to the current width before
            # counting; without it a freshly created window measures stale
            # lines and every message comes out far too tall
            lines = self.count("1.0", "end-1c", "update", "displaylines")
            n = (lines[0] if isinstance(lines, tuple) else lines) or 0
            height = max(1, int(n) + 1 if self.get("end-2c", "end-1c") != "\n" else int(n))
            if int(self.cget("height")) != height:
                self.configure(height=height)
                page = page_of(self)
                if page is not None:
                    page.request_sync()
        except tk.TclError:
            pass

    def _menu(self, event) -> None:
        try:
            has = bool(self.tag_ranges("sel"))
        except tk.TclError:
            has = False

        def copy_sel():
            self.clipboard_clear()
            self.clipboard_append(self.get("sel.first", "sel.last") if has
                                  else self.copy_text or self.raw)

        widgets.PopupMenu(self, [("Copy selection" if has else "Copy message", copy_sel, {})],
                          min_width=170).show(event.x_root, event.y_root)


class MessageBody(tk.Frame):
    """One message: text blocks, with tables laid out as real tables."""

    def __init__(self, master, bg: str):
        super().__init__(master, bg=bg)
        self._bg = bg
        self.raw = ""
        self.view: Optional[MessageView] = None

    def _text(self) -> MessageView:
        view = MessageView(self, self._bg)
        view.pack(fill="x")
        return view

    def append(self, text: str) -> None:
        self.raw += text
        if self.view is None:
            self.view = self._text()
        self.view.append(text)

    def set_markdown(self, text: str) -> None:
        self.raw = text
        blocks = split_blocks(text)
        if len(blocks) == 1 and blocks[0][0] == "text":
            if self.view is None:
                self.view = self._text()
            self.view.set_markdown(text)
            return
        for child in self.winfo_children():
            child.destroy()
        self.view = None
        for kind, value in blocks:
            if kind == "table":
                TableView(self, value, self._bg, text).pack(fill="x", pady=6)
            else:
                view = self._text()
                view.copy_text = text
                view.set_markdown(value)


class Composer(TextArea):
    """The message box. A large paste becomes a "[Pasted #1 · 120 lines]" chip
    that counts as one character: Backspace removes it, a click expands it."""

    def __init__(self, master, app, **kw):
        super().__init__(master, **kw)
        self.app = app
        self.chips: Dict[str, tk.Label] = {}
        self._count = 0
        self.text.bind("<<Paste>>", self._on_paste)

    def _on_paste(self, _event):
        try:
            text = self.text.clipboard_get()
        except tk.TclError:
            return None
        if not self.app.settings.get("paste_chip", True) or not pasting.is_large(text):
            return None
        if self.text.tag_ranges("sel"):
            self.text.delete("sel.first", "sel.last")
        self.add_chip(pasting.normalize(text))
        return "break"

    def add_chip(self, content: str) -> None:
        self._count += 1
        chip = tk.Label(self.text, text=pasting.label(content, self._count), bg=theme.ACCENT_WASH,
                        fg=theme.FG, font=theme.ui_font(9, True), padx=6, pady=0, cursor="hand2")
        chip.content = content
        self.chips[str(chip)] = chip
        self.text.window_create("insert", window=chip, padx=2)
        chip.bind("<Button-1>", lambda _e: self._expand(chip))
        self.text.see("insert")

    def _expand(self, chip) -> None:
        at = self.text.index(str(chip))
        content = chip.content
        self.text.delete(at)
        self.text.insert(at, content)
        self.text.focus_set()

    def compose(self) -> Tuple[str, str]:
        """(what the model gets, how the chat shows it)"""
        full = shown = ""
        for kind, value, _index in self.text.dump("1.0", "end-1c", text=True, window=True):
            chip = self.chips.get(value) if kind == "window" else None
            if chip is None:
                if kind == "text":
                    if full and not full[-1].isspace() and shown.endswith("]") and value[:1].strip():
                        full += "\n"
                    full += value
                    shown += value
                continue
            full += ("\n" if full and not full.endswith("\n") else "") + chip.content
            shown += chip.cget("text")
        return full.strip(), shown.strip()

    def get(self) -> str:
        return self.compose()[0]

    def set(self, value: str) -> None:
        super().set(value)
        self.chips.clear()
        self._count = 0


class ChatPanel(tk.Frame):
    """The assistant UI. Docked beside the terminals (resizable from its left
    edge) or detached in its own window. Moving it between the two builds a
    new panel around the same Agent, so the conversation carries over."""

    MAX_CHATS = 8

    def __init__(self, master, app, state: Optional[tuple] = None, detached: bool = False):
        self.detached = detached
        self.width = max(PANEL_MIN, int(app.settings.get("ai_panel_w", PANEL_W) or PANEL_W))
        super().__init__(master, bg=theme.BG_SOFT, width=self.width)
        self.app = app
        if not detached:
            self.pack_propagate(False)
        self._tools: Dict[str, dict] = {}
        self._current: Optional[MessageBody] = None
        self._approvals: Dict[str, dict] = {}
        if state:
            self.agents, self.agent = list(state[0]), state[1]
        else:
            self.agents = []
            self.agent = self._new_agent()
        self.build()

    def state(self) -> tuple:
        """Conversations to hand to a replacement panel (dock/undock)."""
        return (self.agents, self.agent)

    # --------------------------------------------------------- conversations --
    def _new_agent(self) -> Agent:
        agent = Agent(self.app, {})
        agent.hooks = self._hooks_for(agent)
        self.agents.append(agent)
        return agent

    def _hooks_for(self, agent: Agent) -> dict:
        """Callbacks for one conversation. Each runs on the Tk thread and goes
        to whichever panel is current; a conversation that is not on screen
        just keeps its state and lights up its tab."""
        app = self.app

        def deliver(method, *args):
            panel = app.chat
            if panel is None or not panel.winfo_exists():
                return
            if panel.agent is agent:
                getattr(panel, method)(*args)
            else:
                panel._draw_tabs()

        def hook(method, before=None):
            def run(*args):
                if before:
                    before(*args)
                deliver(method, *args)
            return lambda *args: app._post(run, *args)

        def add_partial(delta):
            agent.partial += delta

        def clear_partial(_msg):
            agent.partial = ""

        def ask(call_id, name, args):
            done = threading.Event()
            box = {"answer": "deny"}
            agent.pending[call_id] = (name, args, done, box)

            def show():
                panel = app.chat
                if panel is None or not panel.winfo_exists():
                    return
                if panel.agent is agent:
                    panel._show_approval(call_id, name, args, done, box)
                else:
                    panel._draw_tabs()
            app._post(show)
            try:
                while not done.wait(0.2):
                    if agent.cancel.is_set():
                        return "deny"
                if box["answer"] == "always":
                    # "Allow all" also releases the other cards waiting now
                    # (parallel helper agents ask at the same time)
                    for other_id, (_n, other, other_done, other_box) in list(agent.pending.items()):
                        if other_id != call_id and not other_done.is_set() and not other.get("_risky"):
                            other_box["answer"] = "allow"
                            other_done.set()
                return box["answer"]
            finally:
                agent.pending.pop(call_id, None)
                app._post(lambda: app.chat._draw_tabs() if app.chat is not None
                          and app.chat.winfo_exists() else None)

        return {
            "on_text": hook("_on_text", add_partial),
            "on_message_done": hook("_on_message_done", clear_partial),
            "on_tool_start": hook("_on_tool_start"),
            "on_tool_end": hook("_on_tool_end"),
            "ask_approval": ask,
            "on_thinking": hook("_on_thinking"),
            "on_error": hook("_on_error", lambda t: agent.notices.append(t)),
            "on_note": hook("_notice"),
            "on_paused": hook("_on_paused", lambda n: setattr(agent, "paused", n)),
            "on_finished": hook("_on_finished"),
            "on_model": lambda m: app._post(self.app.chat._on_model, m),
        }

    def new_conversation(self) -> None:
        if len(self.agents) >= self.MAX_CHATS:
            # reuse the oldest idle conversation
            idle = [a for a in self.agents if not a.running and a is not self.agent]
            if not idle:
                return
            self.agents.remove(idle[0])
        self.agent = self._new_agent()
        self._show_agent()

    def switch_to(self, agent: Agent) -> None:
        if agent is self.agent or agent not in self.agents:
            return
        self.agent = agent
        self._show_agent()

    def close_conversation(self, agent: Agent) -> None:
        agent.stop()
        if agent in self.agents:
            idx = self.agents.index(agent)
            self.agents.remove(agent)
        else:
            idx = 0
        if not self.agents:
            self.agents = []
            self.agent = self._new_agent()
        elif agent is self.agent:
            self.agent = self.agents[max(0, idx - 1)]
        self._show_agent()

    def _show_agent(self) -> None:
        for child in self.log.winfo_children():
            child.destroy()
        self._drop_thinking()
        self._render_history()
        self._restore_live_state()
        if not self.agent.running:
            self.send_btn.set_text("Send")
            self.send_btn.set_variant("primary")
        self._draw_tabs()
        self.focus_input()

    def _draw_tabs(self) -> None:
        bar = getattr(self, "tabbar", None)
        if bar is None or not bar.winfo_exists():
            return
        for child in bar.winfo_children():
            child.destroy()
        bg = theme.BG_SOFT
        if len(self.agents) <= 1:
            bar.pack_forget()
            return
        if not bar.winfo_ismapped():
            bar.pack(fill="x", padx=10, pady=(0, 8), after=self._head)
        for i, agent in enumerate(self.agents, 1):
            active = agent is self.agent
            tab_bg = theme.CARD_ACTIVE if active else bg
            tab = tk.Frame(bar, bg=tab_bg, padx=6, pady=3, cursor="hand2")
            tab.pack(side="left", padx=(0, 4))
            if agent.pending:
                colour = theme.WARNING
            elif agent.running:
                colour = theme.ACCENT
            else:
                colour = None
            if colour:
                dot = tk.Canvas(tab, width=7, height=7, bg=tab_bg, highlightthickness=0)
                dot.create_oval(0, 0, 7, 7, fill=colour, outline="")
                dot.pack(side="left", padx=(0, 5))
            title = agent.title or f"Chat {i}"
            if len(title) > 16:
                title = title[:15] + "…"
            lab = tk.Label(tab, text=title, bg=tab_bg, fg=theme.FG if active else theme.MUTED,
                           font=theme.ui_font(9, active))
            lab.pack(side="left")
            close = tk.Label(tab, text="×", bg=tab_bg, fg=theme.FAINT, font=theme.ui_font(9),
                             padx=3, cursor="hand2")
            close.pack(side="left", padx=(4, 0))
            for w in (tab, lab) + ((dot,) if colour else ()):
                w.bind("<Button-1>", lambda _e, a=agent: self.switch_to(a))
            close.bind("<Button-1>", lambda _e, a=agent: self.close_conversation(a))
            tab.agent = agent
        plus = tk.Label(bar, text="+", bg=bg, fg=theme.MUTED, font=theme.ui_font(11),
                        padx=6, cursor="hand2")
        plus.pack(side="left")
        plus.bind("<Button-1>", lambda _e: self.new_conversation())

    def wrap(self, inset: int = 50) -> int:
        w = self.winfo_width() if self.detached and self.winfo_width() > 50 else self.width
        return max(150, w - inset)

    # ---------------------------------------------------------------- resizing --
    def _grip_press(self, event) -> None:
        self._drag = (event.x_root, self.width)

    def _grip_drag(self, event) -> None:
        start_x, start_w = getattr(self, "_drag", (event.x_root, self.width))
        limit = max(PANEL_MIN, int(self.app.root.winfo_width() * 0.7))
        width = max(PANEL_MIN, min(limit, start_w + (start_x - event.x_root)))
        if width != self.width:
            self.scroll.freeze()
            self.width = width
            self.configure(width=width)

    def _grip_release(self, _event=None) -> None:
        self.app.settings["ai_panel_w"] = self.width
        self.app._save_settings()
        self._rewrap()
        self.scroll.thaw()

    def _rewrap(self) -> None:
        """Re-flow fixed-width labels after the panel width changed."""
        def walk(w):
            for c in w.winfo_children():
                inset = getattr(c, "_wrap_inset", None)
                if inset is not None:
                    c.configure(wraplength=self.wrap(inset))
                walk(c)
        try:
            walk(self.log)
        except tk.TclError:
            pass

    def _label(self, parent, inset: int = 50, **kw) -> tk.Label:
        lab = tk.Label(parent, wraplength=self.wrap(inset), **kw)
        lab._wrap_inset = inset
        return lab

    # ------------------------------------------------------------------ layout --
    def build(self) -> None:
        for child in self.winfo_children():
            child.destroy()
        bg = theme.BG_SOFT
        self.configure(bg=bg)
        if not self.detached:
            grip = tk.Frame(self, bg=bg, width=GRIP_W, cursor="sb_h_double_arrow")
            grip.pack(side="left", fill="y")
            line = tk.Frame(grip, bg=theme.BORDER_SOFT, width=1)
            line.place(relx=1.0, x=-1, rely=0, relheight=1)
            for w in (grip, line):
                w.bind("<ButtonPress-1>", self._grip_press)
                w.bind("<B1-Motion>", self._grip_drag)
                w.bind("<ButtonRelease-1>", self._grip_release)
                w.bind("<Enter>", lambda _e: line.configure(bg=theme.ACCENT), add="+")
                w.bind("<Leave>", lambda _e: line.configure(bg=theme.BORDER_SOFT), add="+")
            self._grip = grip
        body = tk.Frame(self, bg=bg)
        body.pack(side="left", fill="both", expand=True)

        head = tk.Frame(body, bg=bg)
        head.pack(fill="x", padx=(14, 10), pady=(12, 10))
        self._head = head
        # buttons first: a long model name gives way to them, not the reverse
        titles = tk.Frame(head, bg=bg)
        tk.Label(titles, text="Assistant", bg=bg, fg=theme.FG,
                 font=theme.ui_font(11, True)).pack(anchor="w")
        self.model_label = tk.Label(titles, text="", bg=bg, fg=theme.MUTED, font=theme.ui_font(8))
        self.model_label.pack(anchor="w")
        Button(head, icon="×", variant="ghost", width=30, size="sm",
               command=self.app.toggle_assistant).pack(side="right")
        self.dock_btn = Button(head, icon="dock" if self.detached else "popout", variant="ghost",
                               width=30, size="sm",
                               tooltip="Dock beside the terminals" if self.detached
                               else "Open in its own window",
                               command=self.app.dock_assistant if self.detached
                               else self.app.detach_assistant)
        self.dock_btn.pack(side="right", padx=(0, 2))
        Button(head, text="New chat", variant="ghost", size="sm", bold=False,
               command=self.new_conversation).pack(side="right", padx=(0, 2))
        Button(head, icon="⚙", variant="ghost", width=30, size="sm",
               command=lambda: self.app.open_settings("assistant")).pack(side="right")
        titles.pack(side="left", fill="x", expand=True)
        self.tabbar = tk.Frame(body, bg=bg)
        divider(body).pack(fill="x")

        composer = tk.Frame(body, bg=bg)
        composer.pack(side="bottom", fill="x", padx=14, pady=(8, 12))
        divider(body).pack(side="bottom", fill="x")
        self.danger = tk.Label(composer, text="⚠  Dangerous mode — the assistant acts with no "
                                              "confirmation of any kind",
                               bg=theme.ERROR_WASH, fg=theme.ERROR, font=theme.ui_font(8, True),
                               anchor="w", padx=8, pady=5, cursor="hand2")
        self.danger.bind("<Button-1>", lambda _e: self.app.open_settings("assistant"))
        # which session the assistant works in; click to go there
        self.context = tk.Label(composer, text="", bg=bg, fg=theme.FAINT, font=theme.ui_font(8),
                                anchor="w")
        self.context.pack(fill="x", pady=(0, 6))
        self.context.bind("<Button-1>", lambda _e: self._go_to_agent())
        self.input = Composer(composer, self.app, width=PANEL_W - 30, lines=3)
        self.input.pack(fill="x")
        self.input.text.bind("<Return>", self._on_return)
        self.input.text.bind("<KP_Enter>", self._on_return)
        row = tk.Frame(composer, bg=bg)
        row.pack(fill="x", pady=(8, 0))
        self.approval = Select(row, [k for k, _ in APPROVALS], self.app.settings.get("ai_approval", "ask"),
                               command=self.app.set_approval, width=112, height=26,
                               display=dict(APPROVALS).get)
        self.approval.pack(side="left")
        self.thinking = widgets.Switch(row, text="Thinking",
                                       variable=tk.BooleanVar(value=bool(self.app.settings.get("ai_thinking", True))),
                                       command=self._toggle_thinking)
        self.thinking.label.configure(font=theme.ui_font(9), fg=theme.MUTED)
        self.thinking.label.grid_configure(padx=(6, 0))
        self.thinking.pack(side="left", padx=(8, 0))
        self.send_btn = Button(row, text="Send", variant="primary", size="sm", command=self.send)
        self.send_btn.pack(side="right")

        self.scroll = ScrollFrame(body, bg=bg, height=300)
        self.scroll.pack(fill="both", expand=True)
        self.log = tk.Frame(self.scroll.inner, bg=bg)
        self.log.pack(fill="both", expand=True, padx=14, pady=10)
        self._render_history()
        self._restore_live_state()
        self.refresh_status()
        self._draw_tabs()

    def _restore_live_state(self) -> None:
        """After a rebuild (theme change, dock/undock) bring back what was
        happening: the streaming reply, pending approvals, the busy state."""
        agent = self.agent
        for text in getattr(agent, "notices", [])[-3:]:
            self._on_error(text)
        if getattr(agent, "paused", 0) and not agent.running:
            self._on_paused(agent.paused)
        if agent.running and agent.partial:
            self._on_text(agent.partial)
        for call_id, (name, args, done, box) in list(agent.pending.items()):
            if not done.is_set():
                if call_id not in self._tools:
                    self._on_tool_start(call_id, name, args)
                self._show_approval(call_id, name, args, done, box)
        if agent.running:
            self.send_btn.set_text("Stop")
            self.send_btn.set_variant("danger")
            if not agent.pending and self._current is None:
                self._set_running(True)

    def refresh(self) -> None:
        """Theme change: rebuild with the new colours, keeping the conversation."""
        self.build()

    def refresh_status(self) -> None:
        s = self.app.settings
        model = s.get("ai_model") or "model: auto-detect"
        host = (s.get("ai_base_url") or "").split("//")[-1].split("/")[0]
        self.model_label.configure(text=f"{model}" + (f"  ·  {host}" if host else ""))
        self.refresh_context()
        dangerous = s.get("ai_approval") == "dangerous"
        if dangerous and not self.danger.winfo_ismapped():
            self.danger.pack(fill="x", pady=(0, 6), before=self.context)
        elif not dangerous and self.danger.winfo_ismapped():
            self.danger.pack_forget()
        self.approval.set(s.get("ai_approval", "ask"), notify=False)
        self.thinking.set(bool(s.get("ai_thinking", True)))

    def refresh_context(self) -> None:
        """The line above the message box: where the assistant is working."""
        app, bg = self.app, theme.BG_SOFT
        spot = app.agent_spots.get(self.agent.id)
        name = next((t["name"] for t in app.tabs if spot and t["id"] == spot["tab"]), None)
        if name and self.agent.running:
            doing = f"  ·  {spot['doing']}" if spot["doing"] else ""
            self.context.configure(text=f"●  Working in {name}{doing}", bg=theme.ACCENT_WASH, fg=theme.FG,
                                   font=theme.ui_font(9, True), padx=8, pady=5, cursor="hand2")
            return
        tab = next((t for t in app.tabs if t["id"] == app.active), None)
        n = len(app.tabs)
        if tab is None:
            text = "No session open — the assistant can open one for you"
        else:
            text = f"Will work in: {tab['name']}  ·  {n} session{'s' if n != 1 else ''} open"
            if self.agent.allow_all and app.settings.get("ai_approval", "ask") == "ask":
                text += "  ·  all actions allowed in this chat"
        self.context.configure(text=text, bg=bg, fg=theme.MUTED, font=theme.ui_font(8), padx=0, pady=0,
                               cursor="")

    def _go_to_agent(self) -> None:
        spot = self.app.agent_spots.get(self.agent.id)
        if spot and self.agent.running:
            self.app.activate_tab(spot["tab"])

    def configured(self) -> bool:
        s = self.app.settings
        return bool(s.get("ai_base_url"))

    # ---------------------------------------------------------------- history --
    def _render_history(self) -> None:
        self._tools.clear()
        self._approvals.clear()
        self._current = None
        msgs = self.agent.messages
        if not msgs:
            self._empty_state()
            return
        results = {m.get("tool_call_id"): m for m in msgs if m.get("role") == "tool"}
        for m in msgs:
            if m["role"] == "user":
                self._bubble("You", m["content"], m.get("_display"))
            elif m["role"] == "assistant":
                if m.get("content"):
                    self._bubble("Assistant", m["content"])
                for call in m.get("tool_calls") or []:
                    try:
                        args = json.loads(call["function"]["arguments"] or "{}")
                    except ValueError:
                        args = {}
                    if call["id"] in self.agent.targets and isinstance(args, dict):
                        args["_tab"], args["_session"] = self.agent.targets[call["id"]]
                    self._on_tool_start(call["id"], call["function"]["name"], args)
                    res = results.get(call["id"])
                    if res:
                        try:
                            data = json.loads(res["content"])
                        except ValueError:
                            data = res["content"]
                        self._on_tool_end(call["id"], call["function"]["name"], data,
                                          not (isinstance(data, dict) and "error" in data))
        self._scroll_bottom()

    def _empty_state(self) -> None:
        bg = theme.BG_SOFT
        box = tk.Frame(self.log, bg=bg)
        box.pack(fill="x", pady=(30, 0))
        self._empty = box
        if not self.configured():
            tk.Label(box, text="Connect an AI provider", bg=bg, fg=theme.FG,
                     font=theme.ui_font(12, True)).pack(anchor="w")
            self._label(box, text="Works with any OpenAI-compatible API, including local "
                               "servers. Add the base URL (and API key, if it needs one) "
                               "in Settings; the model is detected automatically.", bg=bg, fg=theme.MUTED,
                     font=theme.ui_font(9), justify="left").pack(anchor="w", pady=(4, 12))
            Button(box, text="Open AI settings", variant="primary",
                   command=lambda: self.app.open_settings("assistant")).pack(anchor="w")
            return
        tk.Label(box, text="How can I help?", bg=bg, fg=theme.FG,
                 font=theme.ui_font(12, True)).pack(anchor="w")
        self._label(box, text="I can open sessions, run commands, read output and drive "
                           "interactive programs in your terminals.", bg=bg, fg=theme.MUTED,
                 font=theme.ui_font(9), justify="left").pack(anchor="w", pady=(4, 14))
        first = next((p.name for p in self.app.store.profiles if p.type == "ssh"), None)
        ideas = ["What is running in my active session?",
                 "Check disk and memory usage on every open session"]
        if first:
            ideas.append(f"Open a session to {first} and show uptime")
        ideas.append("Explain the last error on screen")
        for idea in ideas:
            b = Button(box, text=idea, variant="secondary", size="sm", bold=False,
                       command=lambda t=idea: (self.input.set(t), self.send()))
            b.pack(anchor="w", pady=3)

    def _clear_empty(self) -> None:
        empty = getattr(self, "_empty", None)
        if empty is not None:
            try:
                empty.destroy()
            except tk.TclError:
                pass
            self._empty = None

    def _role(self, who: str) -> tk.Frame:
        bg = theme.BG_SOFT
        row = tk.Frame(self.log, bg=bg)
        row.pack(fill="x", pady=(10, 2))
        colour = theme.ACCENT if who == "Assistant" else theme.FAINT
        tk.Label(row, text="  " + who, image=widgets.circle_photo(row, 8, colour), compound="left",
                 bg=bg, fg=theme.FG_DIM, font=theme.ui_font(9, True)).pack(side="left")
        return row

    def _bubble(self, who: str, text: str, short: Optional[str] = None) -> MessageBody:
        """`short` is the version with large pastes folded; a link shows the rest."""
        self._clear_empty()
        self._role(who)
        if who == "You":
            frame = tk.Frame(self.log, bg=theme.CARD, padx=10, pady=8)
            frame.pack(fill="x")
            view = MessageBody(frame, theme.CARD)
        else:
            frame = tk.Frame(self.log, bg=theme.BG_SOFT)
            frame.pack(fill="x")
            view = MessageBody(frame, theme.BG_SOFT)
        view.pack(fill="x")
        view.set_markdown(short or text)
        if short:
            link = tk.Label(frame, text="Show pasted text", bg=theme.CARD, fg=theme.ACCENT,
                            font=theme.ui_font(8, True), cursor="hand2")
            link.pack(anchor="w", pady=(4, 0))

            def toggle(_e=None):
                opened = link.cget("text") == "Show pasted text"
                view.set_markdown(text if opened else short)
                link.configure(text="Hide pasted text" if opened else "Show pasted text")
                self.scroll.request_sync()
            link.bind("<Button-1>", toggle)
        return view

    def _scroll_bottom(self) -> None:
        self.scroll.request_sync()

        def go():
            try:
                self.scroll.canvas.update_idletasks()
                self.scroll._sync()
                self.scroll.canvas.yview_moveto(1.0)
                self.after(60, lambda: self.scroll.canvas.yview_moveto(1.0))
            except tk.TclError:
                pass
        self.after_idle(go)

    # ------------------------------------------------------------------ input --
    def _on_return(self, event):
        if event.state & 0x0001:            # Shift+Enter: newline
            return None
        self.send()
        return "break"

    def _toggle_thinking(self, value: bool) -> None:
        self.app.settings["ai_thinking"] = bool(value)
        self.app._save_settings()

    def focus_input(self) -> None:
        self.input.text.focus_set()

    def send(self) -> None:
        if self.agent.running:
            self.agent.stop()
            return
        text, shown = self.input.compose()
        if not text:
            return
        if not self.configured():
            self._clear_empty()
            self._notice("Set the API URL in Settings → AI assistant first.", error=True)
            return
        self.input.set("")
        self._bubble("You", text, shown if shown != text else None)
        self._current = None
        self.agent.paused = 0
        self.agent.send(text, shown)
        self._set_running(True)
        self._draw_tabs()
        self._scroll_bottom()

    def new_chat(self) -> None:
        """Clear the current conversation."""
        self.agent.reset()
        for child in self.log.winfo_children():
            child.destroy()
        self._tools.clear()
        self._current = None
        self._empty_state()
        self.focus_input()

    def _set_running(self, on: bool) -> None:
        self.send_btn.set_text("Stop" if on else "Send")
        self.send_btn.set_variant("danger" if on else "primary")
        if on:
            self._drop_thinking()
            self._thinking = tk.Label(self.log, text="Working…", bg=theme.BG_SOFT,
                                      fg=theme.MUTED, font=theme.ui_font(9))
            self._thinking_since = 0.0
            self._thinking.pack(anchor="w", pady=(8, 0))
        else:
            self._drop_thinking()

    def _drop_thinking(self) -> None:
        t = getattr(self, "_thinking", None)
        if t is not None:
            try:
                t.destroy()
            except tk.TclError:
                pass
            self._thinking = None

    # ------------------------------------------------------------ agent hooks --
    def _on_thinking(self, _delta: str) -> None:
        """Reasoning isn't shown, only how long it has been going on."""
        label = getattr(self, "_thinking", None)
        if label is None:
            return
        now = time.monotonic()
        self._thinking_since = self._thinking_since or now
        secs = int(now - self._thinking_since)
        text = f"Thinking… {secs} s" if secs else "Thinking…"
        if label.cget("text") != text:
            label.configure(text=text)

    def _on_paused(self, steps: int) -> None:
        self._drop_thinking()
        row = tk.Frame(self.log, bg=theme.BG_SOFT)
        row.pack(fill="x", pady=(10, 0))
        self._label(row, 150, text=f"Paused after {steps} steps (the limit in Settings).",
                    bg=theme.BG_SOFT, fg=theme.MUTED, font=theme.ui_font(9), justify="left",
                    anchor="w").pack(side="left")

        def resume():
            row.destroy()
            self.agent.paused = 0
            self.agent.start()
            self._set_running(True)
        Button(row, text="Continue", variant="primary", size="sm", command=resume).pack(side="right")
        self._scroll_bottom()

    def _on_text(self, delta: str) -> None:
        self._drop_thinking()
        if self._current is None:
            self._clear_empty()
            self._role("Assistant")
            frame = tk.Frame(self.log, bg=theme.BG_SOFT)
            frame.pack(fill="x")
            self._current = MessageBody(frame, theme.BG_SOFT)
            self._current.pack(fill="x")
        self._current.append(delta)
        self._scroll_bottom()

    def _on_message_done(self, msg: dict) -> None:
        if self._current is not None:
            self._current.set_markdown(msg.get("content") or self._current.raw)
        self._current = None
        self._scroll_bottom()

    def _on_tool_start(self, call_id: str, name: str, args: dict) -> None:
        self._drop_thinking()
        bg = theme.BG_SOFT
        row = tk.Frame(self.log, bg=theme.CARD, padx=10, pady=6)
        row.pack(fill="x", pady=(6, 0))
        top = tk.Frame(row, bg=theme.CARD, cursor="hand2")
        top.pack(fill="x")
        icon = tk.Label(top, text="◌", bg=theme.CARD, fg=theme.WARNING, font=theme.ui_font(10, True))
        icon.pack(side="left", anchor="n")
        if args.get("_session"):
            # the session this ran in; click to go there
            chip = tk.Label(top, text=args["_session"], bg=theme.ACCENT_WASH, fg=theme.FG,
                            font=theme.ui_font(8, True), padx=6, cursor="hand2")
            chip.pack(side="left", padx=(6, 0), anchor="n")
            chip.bind("<Button-1>", lambda _e: self.app.activate_tab(args["_tab"]))
        label = self._label(top, 170 if args.get("_session") else 90, text=describe_call(name, args), bg=theme.CARD, fg=theme.FG_DIM,
                            font=("Cascadia Mono", 9), anchor="w", justify="left")
        label.pack(side="left", padx=(6, 0), fill="x", expand=True)
        chevron = tk.Label(top, text="▸", bg=theme.CARD, fg=theme.FAINT, font=theme.ui_font(9))
        chevron.pack(side="right")
        detail = tk.Frame(row, bg=theme.CARD)
        entry = {"row": row, "icon": icon, "label": label, "detail": detail, "chevron": chevron,
                 "open": False, "args": args, "result": None, "name": name}
        self._tools[call_id] = entry

        def toggle(_e=None):
            entry["open"] = not entry["open"]
            chevron.configure(text="▾" if entry["open"] else "▸")
            if entry["open"]:
                self._fill_detail(entry)
                detail.pack(fill="x", pady=(6, 0))
            else:
                detail.pack_forget()
            self.scroll.request_sync()

        for w in (top, icon, label, chevron):
            w.bind("<Button-1>", toggle)
        self._scroll_bottom()

    def _fill_detail(self, entry: dict) -> None:
        detail = entry["detail"]
        for child in detail.winfo_children():
            child.destroy()
        result = entry["result"]
        if isinstance(result, dict):
            text = result.get("output") or result.get("text") or result.get("screen") \
                or result.get("error") or json.dumps(result, indent=1, ensure_ascii=False)
        elif result is None:
            text = json.dumps(entry["args"], indent=1, ensure_ascii=False)
        else:
            text = str(result)
        typed = full_text(entry["name"], entry["args"])
        if len(typed.split("\n")) > 1 or len(typed) > 220:
            text = f"{typed[:4000]}\n{'─' * 24}\n{text}" if result is not None else typed[:4000]
        view = MessageView(detail, theme.TERM_BG, theme.TERM_FG)
        view.configure(font=("Cascadia Mono", 9), padx=8, pady=6)
        view.pack(fill="x")
        view.append(text[-9000:] if text else "(no output)")

    def _on_tool_end(self, call_id: str, name: str, result, ok: bool) -> None:
        entry = self._tools.get(call_id)
        if entry is None:
            return
        entry["result"] = result
        entry["icon"].configure(text="✓" if ok else "✕", fg=theme.SUCCESS if ok else theme.ERROR)
        if not ok and isinstance(result, dict):
            entry["label"].configure(text=describe_call(name, entry["args"]) + "\n" + str(result.get("error")))
        if entry["open"]:
            self._fill_detail(entry)
        approval = self._approvals.pop(call_id, None)
        if approval:
            try:
                approval["card"].destroy()
            except tk.TclError:
                pass
        if self.agent.running:
            self._set_running(True)
        self._scroll_bottom()

    def _show_approval(self, call_id, name, args, done, box) -> None:
        if done.is_set() or call_id in self._approvals:
            return
        entry = self._tools.get(call_id)
        parent = entry["row"] if entry else self.log
        card = tk.Frame(parent, bg=theme.CARD, pady=4)
        card.pack(fill="x", pady=(6, 0))
        risky = bool(args.get("_risky"))
        tk.Label(card, text="This looks destructive. Allow it?" if risky else "Allow this action?",
                 bg=theme.CARD, fg=theme.ERROR if risky else theme.FG,
                 font=theme.ui_font(9, True)).pack(anchor="w")
        tab = next((t for t in self.app.tabs if t["id"] == args.get("_tab")), None)
        if tab is not None:
            p = tab["session"].profile
            where = p.target() if p.type == "ssh" else "this computer"
            tk.Label(card, text=f"In {tab['name']}  ({where})", bg=theme.CARD, fg=theme.MUTED,
                     font=theme.ui_font(8)).pack(anchor="w")
        typed = full_text(name, args)
        if len(typed.split("\n")) > 1 or len(typed) > 220:
            # never approve something that isn't on screen in full
            self._code_preview(card, typed)
        buttons = tk.Frame(card, bg=theme.CARD)
        buttons.pack(anchor="w", pady=(6, 0))

        def answer(value: str) -> None:
            box["answer"] = value
            done.set()
            for child in buttons.winfo_children():
                child.destroy()
            text = {"allow": "Allowed", "always": "All actions allowed in this chat",
                    "deny": "Denied"}[value]
            tk.Label(buttons, text=text, bg=theme.CARD,
                     fg=theme.ERROR if value == "deny" else theme.SUCCESS,
                     font=theme.ui_font(8, True)).pack(side="left")

        Button(buttons, text="Allow", variant="primary", size="sm",
               command=lambda: answer("allow")).pack(side="left")
        if not risky:
            Button(buttons, text="Allow all", variant="secondary", size="sm", bold=False,
                   command=lambda: answer("always")).pack(side="left", padx=(6, 0))
        Button(buttons, text="Deny", variant="ghost", size="sm", bold=False,
               command=lambda: answer("deny")).pack(side="left", padx=(6, 0))
        self._approvals[call_id] = {"card": card}
        self._drop_thinking()
        self._scroll_bottom()

    def _code_preview(self, parent, text: str, lines: int = 10) -> None:
        """A script in a box, the first lines with a link to show all of it."""
        total = text.split("\n")
        long = len(total) > lines or len(text) > 1500
        view = MessageView(parent, theme.TERM_BG, theme.TERM_FG)
        view.configure(font=("Cascadia Mono", 9), padx=8, pady=6)
        view.pack(fill="x", pady=(6, 0))
        view.append("\n".join(total[:lines])[:1500] + ("\n…" if long else ""))
        if long:
            link = tk.Label(parent, text=f"Show all {len(total)} lines", bg=theme.CARD, fg=theme.ACCENT,
                            font=theme.ui_font(8, True), cursor="hand2")
            link.pack(anchor="w", pady=(4, 0))

            def show(_e=None):
                link.destroy()
                view.configure(state="normal")
                view.delete("1.0", "end")
                view.raw = ""
                view.append(text)
            link.bind("<Button-1>", show)

    def _notice(self, text: str, error: bool = False) -> None:
        self._label(self.log, text=text, bg=theme.BG_SOFT, fg=theme.ERROR if error else theme.MUTED,
                    font=theme.ui_font(9), justify="left",
                    anchor="w").pack(fill="x", pady=(8, 0))
        self._scroll_bottom()

    def _on_error(self, text: str) -> None:
        self._drop_thinking()
        self._current = None
        self._notice(("⚠ " if text != "Stopped." else "") + text, error=text != "Stopped.")

    def _on_model(self, model: str) -> None:
        self.app.settings["ai_model"] = model
        self.app._save_settings()
        self.refresh_status()

    def _on_finished(self) -> None:
        self._set_running(False)
        self.refresh_status()
        self._draw_tabs()
        self._scroll_bottom()
