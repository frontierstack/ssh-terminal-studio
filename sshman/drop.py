"""Dragging files between Explorer and a terminal, and the progress card.

Into the window: files are uploaded to the folder the SSH terminal is in. With a
local terminal in front, their path is typed at its prompt instead. Out of an SSH
terminal: names that exist on the host are underlined; one dragged with Ctrl held
to the desktop or a folder window is downloaded there.
"""
from __future__ import annotations

import os
import posixpath
import re
import shlex
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog
from tkinter import font as tkfont
from typing import Callable, List, Optional

from PIL import Image, ImageChops, ImageDraw, ImageTk

from . import links, theme, widgets
from .transfer import Transfer, human, terminal_folder


def duration(seconds: float) -> str:
    seconds = max(1, int(seconds + 0.5))
    if seconds < 60:
        return f"{seconds} s"
    if seconds < 3600:
        return f"{seconds // 60} min {seconds % 60} s"
    return f"{seconds // 3600} h {seconds % 3600 // 60} min"


def local_quote(path: str) -> str:
    if os.name != "nt":
        return shlex.quote(path)
    return path if re.fullmatch(r"[\w\\/:.\-]+", path) else f'"{path}"'


# ------------------------------------------------------------- Windows drop --
def accept_files(widget: tk.Misc, on_drop: Callable[[List[str]], None]) -> Optional[Callable[[], None]]:
    """Call on_drop(paths) when files are dropped on the widget or its children.
    It runs inside a window message, so it must only queue work. Returns a
    function that undoes this, or None where it is not supported."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes as wt
    WM_DROPFILES = 0x0233
    shell, comctl = ctypes.WinDLL("shell32"), ctypes.WinDLL("comctl32")
    lresult = ctypes.c_ssize_t
    proc_type = ctypes.WINFUNCTYPE(lresult, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, ctypes.c_size_t, ctypes.c_size_t)
    for fn, result, args in (
            (shell.DragAcceptFiles, None, [wt.HWND, wt.BOOL]),
            (shell.DragQueryFileW, wt.UINT, [ctypes.c_void_p, wt.UINT, wt.LPWSTR, wt.UINT]),
            (shell.DragFinish, None, [ctypes.c_void_p]),
            (comctl.SetWindowSubclass, wt.BOOL, [wt.HWND, proc_type, ctypes.c_size_t, ctypes.c_size_t]),
            (comctl.RemoveWindowSubclass, wt.BOOL, [wt.HWND, proc_type, ctypes.c_size_t]),
            (comctl.DefSubclassProc, lresult, [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM])):
        fn.restype, fn.argtypes = result, args

    def proc(hwnd, message, wparam, lparam, _id, _data):
        if message != WM_DROPFILES:
            return comctl.DefSubclassProc(hwnd, message, wparam, lparam)
        try:
            paths = []
            for i in range(shell.DragQueryFileW(wparam, 0xFFFFFFFF, None, 0)):
                size = shell.DragQueryFileW(wparam, i, None, 0) + 1
                name = ctypes.create_unicode_buffer(size)
                shell.DragQueryFileW(wparam, i, name, size)
                paths.append(name.value)
            on_drop(paths)
        except Exception:
            pass                     # nothing may escape into the window procedure
        finally:
            shell.DragFinish(wparam)
        return 0

    callback = proc_type(proc)
    widget.update_idletasks()
    hwnd = widget.winfo_id()
    if not comctl.SetWindowSubclass(hwnd, callback, 1, 0):
        return None
    shell.DragAcceptFiles(hwnd, True)

    def undo() -> None:              # also keeps the callback alive
        shell.DragAcceptFiles(hwnd, False)
        comctl.RemoveWindowSubclass(hwnd, callback, 1)
    return undo


# -------------------------------------------------------------------- card --
class TransferCard(tk.Canvas):
    """Animated progress in the corner of the terminal, for both directions."""
    W, H, BAR, RING = 392, 92, 8, 52
    LEAST = 1.1                  # seconds the bar takes at least, so that a small file is seen too
    SLIDE = 0.28

    def __init__(self, master, job: Transfer):
        super().__init__(master, width=self.W, height=self.H, highlightthickness=0, bd=0, bg=theme.TERM_BG)
        self.job = job
        self.slot = 0
        self._born = time.monotonic()
        self._ended = 0.0            # when the finished state was first drawn
        self._leaving = 0.0
        self._shown = 0.0
        self._samples = [(self._born, job.sent)]
        self._photos = {}
        card = widgets.rounded_photo(self, self.W, self.H, 14, theme.CARD, theme.BORDER_SOFT)
        self.create_image(0, 0, image=card, anchor="nw")
        self._icon = self.create_image(14, (self.H - self.RING) // 2, anchor="nw")
        self._title = self.create_text(80, 24, anchor="w", fill=theme.FG, font=theme.ui_font(10, True))
        self._detail = self.create_text(80, 44, anchor="w", fill=theme.MUTED, font=theme.ui_font(9))
        self._percent = self.create_text(self.W - 40, 24, anchor="e", fill=theme.ACCENT, font=theme.ui_font(10, True))
        self._bar = self.create_image(80, self.H - 26, anchor="nw")
        self._x = self.create_text(self.W - 21, 24, text="×", fill=theme.MUTED, font=theme.ui_font(13), tags="x")
        self.tag_bind("x", "<Enter>", lambda _e: (self.itemconfigure(self._x, fill=theme.FG), self.configure(cursor="hand2")))
        self.tag_bind("x", "<Leave>", lambda _e: (self.itemconfigure(self._x, fill=theme.MUTED), self.configure(cursor="")))
        self.tag_bind("x", "<Button-1>", lambda _e: self.close())
        self.place(relx=1.0, x=self.W, y=48, anchor="ne")
        tk.Misc.lift(self)           # Canvas.lift is about its items
        self._tick()

    def close(self) -> None:
        """The ×: cancels while it is working, closes the card afterwards."""
        if self.job.state == "working":
            self.job.cancel()
            self.itemconfigure(self._detail, text="Cancelling…")
        elif not self._leaving:
            self._leaving = time.monotonic()

    def _fit(self, text: str, width: int, bold: bool = True) -> str:
        font = tkfont.Font(root=self, font=theme.ui_font(10 if bold else 9, bold))
        if font.measure(text) <= width:
            return text
        while text and font.measure(text + "…") > width:
            text = text[:-1]
        return text + "…"

    # ---- pictures, drawn three times as large and scaled down
    def _put(self, item: int, img: Image.Image, size: tuple) -> None:
        self._photos[item] = ImageTk.PhotoImage(img.resize(size, Image.LANCZOS), master=self)
        self.itemconfigure(item, image=self._photos[item])

    def _draw_ring(self, part: float, now: float, colour: str) -> None:
        """A ring that fills up around an arrow that keeps travelling."""
        s, n = 3, self.RING * 3
        img = Image.new("RGB", (n, n), theme.CARD)
        draw = ImageDraw.Draw(img)
        edge = 2 * s
        draw.ellipse((edge, edge, n - edge, n - edge), fill=theme.ACCENT_WASH if not self._ended else theme.CARD,
                     outline=theme.BORDER_SOFT, width=4 * s)
        if part > 0:
            draw.arc((edge, edge, n - edge, n - edge), -90, -90 + 360 * min(1.0, part), fill=colour, width=4 * s)
        mid = n / 2
        if self._ended:
            grown = min(1.0, (now - self._ended) / 0.3)
            if self.job.state == "done":
                points = [(mid - 10 * s, mid + 1 * s), (mid - 3 * s, mid + 8 * s), (mid + 11 * s, mid - 7 * s)]
                first = min(1.0, grown / 0.35)
                line = [points[0], tuple(a + (b - a) * first for a, b in zip(points[0], points[1]))]
                if grown > 0.35:
                    rest = (grown - 0.35) / 0.65
                    line.append(tuple(a + (b - a) * rest for a, b in zip(points[1], points[2])))
                draw.line(line, fill=colour, width=4 * s, joint="curve")
            else:
                draw.line((mid, mid - 10 * s, mid, mid + 3 * s), fill=colour, width=4 * s)
                draw.ellipse((mid - 2.5 * s, mid + 7 * s, mid + 2.5 * s, mid + 12 * s), fill=colour)
        else:
            glyph = Image.new("L", (n, n), 0)
            pen = ImageDraw.Draw(glyph)
            way = 1 if self.job.kind == "up" else -1
            travel = 34 * s
            for k in (0, 1):         # one leaves while the next one arrives
                y = mid + way * (0.5 - ((now * 0.9 + k * 0.5) % 1.0)) * 2 * travel
                pen.line((mid, y + way * 9 * s, mid, y - way * 7 * s), fill=255, width=3 * s)
                pen.line((mid - 7 * s, y - way * 1 * s, mid, y - way * 8 * s, mid + 7 * s, y - way * 1 * s),
                         fill=255, width=3 * s, joint="curve")
            window = Image.new("L", (n, n), 0)
            ImageDraw.Draw(window).ellipse((8 * s, 8 * s, n - 8 * s, n - 8 * s), fill=255)
            img.paste(Image.new("RGB", (n, n), colour), (0, 0), ImageChops.multiply(glyph, window))
        self._put(self._icon, img, (self.RING, self.RING))

    def _draw_bar(self, part: float, now: float, colour: str) -> None:
        """A bar with a light that runs along it while data moves."""
        s, w = 3, self.W - 80 - 18
        size = (w * s, self.BAR * s)
        r = self.BAR * s // 2
        img = Image.new("RGB", size, theme.CARD)
        ImageDraw.Draw(img).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), r, fill=theme.BORDER_SOFT)
        if part > 0:
            end = max(self.BAR * s, int(w * s * min(1.0, part)))
            mask = Image.new("L", size, 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, end - 1, size[1] - 1), r, fill=255)
            fill = Image.new("RGB", size, colour)
            if not self._ended:
                reach = 60 * s
                glow = Image.new("L", (2 * reach, 1))
                glow.putdata([int(150 * (1 - abs(i - reach) / reach) ** 2) for i in range(2 * reach)])
                glow = glow.resize((2 * reach, size[1]))
                at = int((now * 0.75 % 1.0) * (end + 2 * reach)) - 2 * reach
                fill.paste(Image.new("RGB", glow.size, "#ffffff"), (at, 0), glow)
            img.paste(fill, (0, 0), mask)
        self._put(self._bar, img, (w, self.BAR))

    # ---- each frame
    def speed(self) -> float:
        now = time.monotonic()
        if now - self._samples[-1][0] >= 0.25:
            self._samples.append((now, self.job.sent))
            self._samples = [s for s in self._samples if now - s[0] <= 4] or self._samples[-1:]
        (t0, b0), (t1, b1) = self._samples[0], self._samples[-1]
        return max(0.0, (b1 - b0) / (t1 - t0)) if t1 > t0 else 0.0

    def _tick(self) -> None:
        job, now = self.job, time.monotonic()
        if job.state == "cancelled" and not self._leaving:
            self._leaving = now
        # slides in from the right and out again
        rest = 1 - min(1.0, (now - self._born) / self.SLIDE)
        if self._leaving:
            rest = min(1.0, (now - self._leaving) / self.SLIDE)
            if rest >= 1:
                self.destroy()
                return
        self.place_configure(x=int(-28 + (self.W + 28) * rest ** 3), y=48 + self.slot * (self.H + 10))
        if not self._ended:
            self._working(job, now)
        age = now - self._ended if self._ended else 0.0
        if age < 0.4:
            colour = theme.ACCENT if not self._ended else theme.SUCCESS if job.state == "done" else theme.ERROR
            self._draw_ring(self._shown, now, colour)
            self._draw_bar(self._shown, now, colour)
        if self._ended and job.state == "done" and age > 6 and not self._leaving:
            self._leaving = now
        self.after(33 if age < 0.4 or self._leaving else 100, self._tick)

    def _working(self, job: Transfer, now: float) -> None:
        part = 1.0 if job.state == "done" else min(0.99, job.sent / job.total) if job.total else 0.0
        part = min(part, (now - self._born) / self.LEAST)
        self._shown = part if part < self._shown else self._shown + (part - self._shown) * 0.3
        if job.state == "failed" or (job.state == "done" and self._shown > 0.985):
            self._finish(now)
            return
        verb = "Uploading" if job.kind == "up" else "Downloading"
        title = f"{verb} {job.name}" if job.name else verb
        if job.count > 1:
            title = f"{max(1, job.index)} of {job.count}  ·  {title}"
        speed = self.speed()
        if job.total:
            detail = f"{human(min(job.total, self._shown * job.total))} of {human(job.total)}"
        else:
            detail = "Preparing…" if job.state == "working" else "Finishing…"
        if speed > 0 and job.total and job.state == "working":
            detail += f"  ·  {human(speed)}/s  ·  {duration(max(0, job.total - job.sent) / speed)} left"
        if job.compressed:
            detail += "  ·  compressed"
        self.itemconfigure(self._title, text=self._fit(title, 222))
        if not job.cancelling:
            self.itemconfigure(self._detail, text=self._fit(detail, 294, False))
        self.itemconfigure(self._percent, text=f"{min(99, int(self._shown * 100))}%")

    def _finish(self, now: float) -> None:
        job = self.job
        self._ended = now
        ok = job.state == "done"
        if ok:
            self._shown = 1.0
        self.itemconfigure(self._percent, text="")
        self.itemconfigure(self._title, text=self._fit(
            done_text(job) if ok else ("Upload failed" if job.kind == "up" else "Download failed"), 262))
        self.itemconfigure(self._detail, text=self._fit(where_text(job) if ok else job.error, 294, False))
        if ok and job.kind == "down" and sys.platform == "win32":
            self.itemconfigure(self._detail, fill=theme.ACCENT, tags="show")
            self.tag_bind("show", "<Enter>", lambda _e: self.configure(cursor="hand2"))
            self.tag_bind("show", "<Leave>", lambda _e: self.configure(cursor=""))
            self.tag_bind("show", "<Button-1>", lambda _e: subprocess.Popen(
                f'explorer /select,"{job.results[-1]}"'))


def done_text(job: Transfer) -> str:
    what = job.name if job.count == 1 else f"{job.count} items"
    return ("Uploaded " if job.kind == "up" else "Downloaded ") + what


def where_text(job: Transfer) -> str:
    split = posixpath.dirname if job.kind == "up" else os.path.dirname
    text = f"To {split(job.results[-1]) if job.results else ''}"
    if job.kind == "up" and job.elsewhere:
        text += f" on {job.host}"
    if job.admin:
        text += "  ·  as root"
    if job.kind == "up" and job.refused:
        text += f"  ·  no permission to write to {job.refused}"
    if job.compressed and job.wire < job.sent:
        text += f"  ·  sent as {human(job.wire)}"
    return text


# ----------------------------------------------------- where it was let go --
def known_folder(name: str) -> str:
    """Desktop or Downloads, wherever Windows keeps them for this user."""
    fallback = os.path.join(os.path.expanduser("~"), name)
    if sys.platform != "win32":
        try:                         # the folder may have a translated name
            with open(os.path.expanduser("~/.config/user-dirs.dirs"), encoding="utf-8") as fh:
                found = re.search(rf'^XDG_{name[:8].upper()}_DIR="(.+)"$', fh.read(), re.M)
            if found:
                fallback = found.group(1).replace("$HOME", os.path.expanduser("~"))
        except OSError:
            pass
        return fallback if os.path.isdir(fallback) else os.path.expanduser("~")
    import ctypes
    import uuid
    guid = {"Desktop": "B4BFCC3A-DB2C-424C-B029-7FE99A87C641",
            "Downloads": "374DE290-123F-4565-9164-39C4925E467B"}[name]
    found = ctypes.c_wchar_p()
    raw = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(guid).bytes_le)
    shell, ole = ctypes.WinDLL("shell32"), ctypes.WinDLL("ole32")
    shell.SHGetKnownFolderPath.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
    try:
        if shell.SHGetKnownFolderPath(raw, 0, None, ctypes.byref(found)) == 0 and found.value:
            return found.value
        return fallback
    finally:
        ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole.CoTaskMemFree(ctypes.cast(found, ctypes.c_void_p))


def window_at(x: int, y: int) -> tuple:
    """(kind, handle, title) of the window at a point: desktop | explorer | other."""
    if sys.platform != "win32":
        return "other", 0, ""
    import ctypes
    from ctypes import wintypes as wt
    user = ctypes.WinDLL("user32")
    user.WindowFromPoint.argtypes, user.WindowFromPoint.restype = [wt.POINT], wt.HWND
    user.GetAncestor.argtypes, user.GetAncestor.restype = [wt.HWND, wt.UINT], wt.HWND
    user.GetClassNameW.argtypes = user.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    top = user.GetAncestor(user.WindowFromPoint(wt.POINT(x, y)), 2)
    text = ctypes.create_unicode_buffer(260)
    user.GetClassNameW(top, text, 260)
    cls = text.value
    user.GetWindowTextW(top, text, 260)
    kind = "desktop" if cls in ("Progman", "WorkerW") else "explorer" if cls == "CabinetWClass" else "other"
    return kind, top or 0, text.value


def explorer_folder(handle: int, title: str) -> str:
    """The folder a window of Explorer shows, or "". Takes a moment."""
    script = ("$ErrorActionPreference='SilentlyContinue';[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
              "foreach($w in (New-Object -ComObject Shell.Application).Windows())"
              "{\"$($w.HWND)`t$($w.LocationName)`t$($w.Document.Folder.Self.Path)\"}")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, stdin=subprocess.DEVNULL, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    rows = [line.split("\t") for line in out.decode("utf-8", "replace").splitlines()]
    rows = [w for w in rows if len(w) == 3 and w[0] == str(handle)]
    # Windows 11 has several tabs in one window; the title names the one in front
    rows.sort(key=lambda w: not (w[1] and title.startswith(w[1])))
    return rows[0][2] if rows and os.path.isdir(rows[0][2]) else ""


class Ghost(tk.Toplevel):
    """The label that follows the pointer while a name is dragged."""

    def __init__(self, master, what: str):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        try:
            self.attributes("-alpha", 0.94)
        except tk.TclError:
            pass
        self.configure(bg=theme.ACCENT)
        box = tk.Frame(self, bg=theme.CARD, padx=12, pady=8)
        box.pack(padx=1, pady=1)
        tk.Label(box, text=f"↓  {what}", bg=theme.CARD, fg=theme.FG, font=theme.ui_font(10, True)).pack(anchor="w")
        self.hint = tk.Label(box, text="", bg=theme.CARD, fg=theme.MUTED, font=theme.ui_font(9))
        self.hint.pack(anchor="w")

    def move(self, x: int, y: int, hint: str) -> None:
        self.hint.configure(text=hint)
        self.geometry(f"+{x + 16}+{y + 18}")         # beside the pointer, never under it


# --------------------------------------------------------------- controller --
class FileDrops:
    """Everything that moves files by hand, for all tabs."""

    def __init__(self, app, area: tk.Misc):
        self.app = app
        self.jobs = {}               # (session, kind) -> Transfer
        self.finders = {}            # session -> LinkFinder
        self._scans = {}             # terminal -> what was on screen at the last scan
        self._drag: Optional[tuple] = None       # (terminal, links, Ghost)
        self._undo = accept_files(area, lambda paths: app._post(self.dropped, paths))
        app.root.after(200, self._watch)

    def stop(self) -> None:
        for job in list(self.jobs.values()):
            job.cancel()
        for finder in self.finders.values():
            finder.close()
        if self._undo:
            self._undo()
            self._undo = None

    # ---- transfers
    def _begin(self, term, kind: str, paths: List[str], folder: str = "",
               prepare: Optional[Callable] = None) -> None:
        session = term.session
        key = (session, kind, folder, term.links_admin if kind == "down" else None)
        job = self.jobs.get(key)
        if job is not None and job.add(paths):
            return
        job = Transfer(session.client, kind, session.profile.host)
        job.folder = folder
        job.add(paths)
        self.jobs[key] = job
        job.start(lambda j: self.app._post(self._done, key, j),
                  prepare and (lambda: prepare(job)))
        self.watch(term, job)

    @staticmethod
    def watch(term, job: Transfer) -> None:
        """Show how a transfer is going."""
        if not term.canvas.winfo_exists():
            return
        used = {w.slot for w in term.canvas.master.winfo_children() if isinstance(w, TransferCard)}
        job.card = TransferCard(term.canvas.master, job)
        job.card.slot = next(n for n in range(100) if n not in used)

    def _done(self, key, job: Transfer) -> None:
        if self.jobs.get(key) is job:
            del self.jobs[key]

    # ---- in
    def choose(self, term) -> None:
        """Pick files to upload to the terminal's folder."""
        paths = filedialog.askopenfilenames(parent=self.app.root, title="Upload files")
        if paths and self.app.terminals.get(self.app.active) is term:
            self.dropped([os.path.normpath(p) for p in paths])

    def dropped(self, paths: List[str]) -> None:
        app = self.app
        term = app.terminals.get(app.active)
        paths = [p for p in paths if p]
        if not paths:
            return
        if term is None or not term.session.alive:
            text = "Connect a session first, then drop the file"
            if term is not None:
                term.show_toast(text)
            app._set_status(text, "error")
            return
        term.focus()
        if term.session.kind != "ssh":
            self._type(term, [local_quote(p) for p in paths])
            return

        screen = term.screen
        prompt = [screen.cursor_line()] if screen.offset else self._text(screen)

        def prepare(job: Transfer) -> None:
            job.folder, job.front, job.admin = terminal_folder(
                job.client, prompt, term.session.profile.user, term.session.admin)
        self._begin(term, "up", paths, prepare=prepare)

    @staticmethod
    def _type(term, words: List[str]) -> bool:
        """Put paths at the prompt. Not while a command is running or a password
        is being asked for: they would end up in the wrong place."""
        if term.pending_paste is not None or term.shell_state() == "busy" \
                or re.search(r"(?i)pass(word|phrase|code)", term.screen.cursor_line()[-60:]):
            term.show_toast("The terminal is busy, so the path was not typed")
            return False
        if term.screen.offset:
            term.screen.scroll(-term.screen.offset)
        term.insert_text(" ".join(words) + " ")
        return True

    # ---- out
    def attach(self, term) -> None:
        term.link_items = lambda found: self._items(term, found)
        term.on_upload = lambda: self.choose(term)
        term.on_link_drag = lambda found, event, step: self._dragging(term, found, event, step)

    def _watch(self) -> None:
        """Look for names on the SSH terminal in front, whenever its text has changed."""
        app = self.app
        try:
            app.root.after(200, self._watch)
        except tk.TclError:
            return
        live = {t.session for t in app.terminals.values()}
        for session in [s for s in self.finders if s not in live or not s.alive]:
            self.finders.pop(session).close()
        term = app.terminals.get(app.active)
        if term is None or term.dragging or term.session.kind != "ssh" \
                or not term.session.alive or term.screen.in_alt() or term.selection and term.sel_anchor:
            return
        screen = term.screen
        now = time.monotonic()
        first = screen.view_start_abs()
        key = (term.session, screen.last_write, first, screen.rows, screen.cols)
        last = self._scans.get(term)
        if now - screen.last_write < 0.25 or (last and last[0] == key and (
                term.links or not term.over or now - last[1] < 3)):
            return
        if last and now - last[1] < 0.6:
            return
        lines = self._lines(screen, first)
        finder = self.finders.get(term.session)
        if finder is not None and finder.broken:
            return
        if finder is None:
            finder = self.finders[term.session] = links.LinkFinder(term.session)

        def show(found) -> None:
            if term.canvas.winfo_exists() and not term.dragging:
                term.links = found
                term.no_access = finder.denied
                if finder.denied and term.session.admin.refused:
                    term.no_access += f" (sudo: {term.session.admin.refused})"
                term.links_admin = finder.admin
                term._dirty = True
        if finder.scan(lines, first, lambda found: app._post(show, found)):
            self._scans = {t: v for t, v in self._scans.items() if t in app.terminals.values()}
            self._scans[term] = (key, now)

    @staticmethod
    def _lines(screen, first: int) -> List[tuple]:
        """(number, text) of what is on screen and some lines above it."""
        lines = []
        for number in range(max(screen.line_base, first - links.MAX_LINES), first + screen.rows):
            row = screen.line_abs(number)
            if row is not None:
                # one character per column, so that positions are columns
                lines.append((number, "".join(c[0][:1] or "\0" for c in row).rstrip()))
        return lines

    def _text(self, screen) -> List[str]:
        return [text for _n, text in self._lines(screen, screen.view_start_abs())]

    def _items(self, term, found) -> list:
        """What the right-click menu offers for names on the host."""
        paths = [k.path for k in found]
        what = (posixpath.basename(paths[0]) or "/") if len(paths) == 1 else f"{len(paths)} items"
        what = what if len(what) <= 30 else what[:29] + "…"
        words = " ".join(shlex.quote(p) for p in paths)

        def ask() -> None:
            folder = filedialog.askdirectory(parent=self.app.root, title=f"Download {what} to")
            if folder:
                self.download(term, paths, os.path.normpath(folder))
        return [
            (f"Download {what}", lambda: self.download(term, paths, known_folder("Downloads"))),
            ("Download to…", ask),
            ("Copy path", lambda: self.app._copy("\n".join(paths))),
            ("Type path at the prompt", lambda: self._type(term, [words])),
        ]

    def download(self, term, paths: List[str], folder: str) -> None:
        if not term.session.alive:
            term.show_toast("The session is not connected")
            return
        admin = term.links_admin

        def prepare(job: Transfer) -> None:
            job.admin = admin
        self._begin(term, "down", paths, folder, prepare)

    def _dragging(self, term, found, event, step: str) -> None:
        if step == "start":
            what = posixpath.basename(found[0].path) or "/" if len(found) == 1 else f"{len(found)} items"
            self._drag = (term, found, Ghost(self.app.root, what[:60]))
        if self._drag is None:
            return
        term, found, ghost = self._drag
        if step == "cancel":
            ghost.destroy()
            self._drag = None
            return
        x, y = event.x_root, event.y_root
        inside = self._ours(x, y)
        kind, handle, title = ("ours", 0, "") if inside else window_at(x, y)
        if step != "drop":
            ghost.move(x, y, {"ours": "Drag to the desktop or a folder" if sys.platform == "win32" else "Let go outside this window", "desktop": "Save to the desktop",
                              "explorer": f"Save to {title[:50]}"}.get(kind, "Save to Downloads"))
            return
        ghost.destroy()
        self._drag = None
        if kind == "ours":
            return
        paths = [k.path for k in found]
        if kind == "desktop":
            self.download(term, paths, known_folder("Desktop"))
        elif kind == "explorer":
            def find() -> None:
                folder = explorer_folder(handle, title) or known_folder("Downloads")
                self.app._post(self.download, term, paths, folder)
            threading.Thread(target=find, daemon=True).start()
        else:
            self.download(term, paths, known_folder("Downloads"))

    def _ours(self, x: int, y: int) -> bool:
        """Over one of the app's own windows, and not one that covers it."""
        try:
            return self.app.root.winfo_containing(x, y) is not None
        except (KeyError, tk.TclError):
            return True
