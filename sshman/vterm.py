"""A small VT100 / xterm screen model.

Nothing here knows about Tkinter or the transport: it consumes bytes and
maintains a character grid, cursor state, SGR attributes, a scroll region,
an alternate buffer and a scrollback ring. The renderer reads `view()`.

Cell format: (char, fg, bg, attrs) where fg/bg are RGB tuples or None
(None = terminal default) and attrs are the BOLD/ITALIC/... bit flags.

The parser is incremental: an escape sequence or a UTF-8 character split
across two network reads is held back and completed by the next `feed()`.
"""
from __future__ import annotations

import codecs
import time
from typing import List, Optional, Sequence, Tuple

BOLD, ITALIC, UNDERLINE, REVERSE, DIM = 1, 2, 4, 8, 16

BLANK: Tuple[str, Optional[Tuple[int, int, int]], Optional[Tuple[int, int, int]], int] = (" ", None, None, 0)

# The canonical 16-colour table. Cells keep these exact tuples; the renderer
# maps them onto the active theme's ANSI palette (theme.ansi_map()).
_ANSI16 = [
    (10, 14, 20), (224, 72, 82), (61, 214, 140), (240, 176, 64),
    (79, 156, 255), (176, 122, 255), (63, 201, 214), (203, 211, 219),
    (90, 100, 112), (255, 118, 128), (102, 232, 172), (255, 210, 120),
    (122, 185, 255), (206, 160, 255), (103, 221, 235), (245, 251, 255),
]
ANSI16 = _ANSI16


def _palette256() -> List[Tuple[int, int, int]]:
    pal = list(_ANSI16)
    levels = (0, 95, 135, 175, 215, 255)
    for i in range(216):
        r, g, b = i // 36, (i // 6) % 6, i % 6
        pal.append((levels[r], levels[g], levels[b]))
    for i in range(24):
        v = 8 + 10 * i
        pal.append((v, v, v))
    return pal


PAL256 = _palette256()


class Row(list):
    """A screen row that remembers when it first gained content, and the cells a
    narrower window hides (`tail`) so that widening it brings them back."""
    __slots__ = ("revealed", "dirty", "tail")

    def __init__(self, cells: Sequence[tuple]):
        list.__init__(self, cells)
        self.revealed = 0.0
        self.dirty = False
        self.tail: Sequence[tuple] = ()


def blank_row(cols: int) -> Row:
    return Row([BLANK] * cols)


def looks_like_prompt(line: str) -> bool:
    """Does the text before the cursor end like a shell prompt ("$ ", "# ", "> ")?"""
    text = line.rstrip()
    if not text or len(text) > 200 or len(line) - len(text) > 2:
        return False
    if text[-1] == "%":
        return not text[-2:-1].isdigit()        # "50%" is progress, not zsh
    return text[-1] in "$#>›❯»➜λ"


def _row_blank(row: Row) -> bool:
    return not row.tail and all(cell[0] == " " and cell[2] is None for cell in row)


class Screen:
    def __init__(self, rows: int = 30, cols: int = 100, scrollback_limit: int = 8000):
        self.rows = max(1, rows)
        self.cols = max(1, cols)
        self.main: List[Row] = [blank_row(self.cols) for _ in range(self.rows)]
        self.alt: Optional[List[Row]] = None
        self.scrollback: List[Row] = []
        self.scrollback_limit = scrollback_limit
        self.line_base = 0              # lines evicted from scrollback so far
        self.offset = 0
        self.cx = 0
        self.cy = 0
        self.wrapped = False
        self.fg: Optional[Tuple[int, int, int]] = None
        self.bg: Optional[Tuple[int, int, int]] = None
        self.attrs = 0
        self.saved: Optional[Tuple[int, int]] = None
        self._alt_saved: Optional[Tuple[int, int, object, object, int]] = None
        self.top = 0
        self.bottom = self.rows - 1
        self.cursor_visible = True
        self.wrap_enabled = True
        self.app_cursor = False          # DECCKM: arrows send ESC O x
        self.bracketed_paste = False     # mode 2004
        # Shells switch mode 2004 on with every prompt and off when they accept
        # a line, which tells a finished command from a silent one.
        self.prompt_count = 0            # prompts shown
        self.accept_count = 0            # lines accepted
        self.app_drawing = False         # cursor hidden since the last prompt: a TUI
        self._fold: Optional[tuple] = None
        self.title = ""
        self.bell = 0
        self.last_char = " "
        self.last_scroll = 0.0
        self.last_write = 0.0
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._pending = ""

    # ---------------------------------------------------------------- state --
    def buffer(self) -> List[Row]:
        return self.alt if self.alt is not None else self.main

    def in_alt(self) -> bool:
        return self.alt is not None

    def total_lines(self) -> int:
        return len(self.scrollback) + len(self.buffer())

    def _view_start(self) -> int:
        """Index (in scrollback + buffer) of the line at the top of the
        visible block. Used to keep the view anchored across resizing."""
        total = self.total_lines()
        off = min(self.offset, max(0, total - self.rows))
        return max(0, total - self.rows - off)

    def view_start_abs(self) -> int:
        """Absolute (eviction-proof) line number of the top visible row."""
        return self.line_base + self._view_start()

    def line_abs(self, absolute: int) -> Optional[Row]:
        """Row for an absolute line number, or None once it has scrolled away."""
        idx = absolute - self.line_base
        if idx < 0:
            return None
        if idx < len(self.scrollback):
            return self.scrollback[idx]
        idx -= len(self.scrollback)
        buf = self.buffer()
        return buf[idx] if idx < len(buf) else None

    def cursor_abs(self) -> int:
        """Absolute line number of the cursor."""
        return self.line_base + len(self.scrollback) + self.cy

    def cursor_line(self) -> str:
        """Text to the left of the cursor on its line."""
        buf = self.buffer()
        if not 0 <= self.cy < len(buf):
            return ""
        return "".join(cell[0] for cell in buf[self.cy][:self.cx + (1 if self.wrapped else 0)])

    def fold_on_accept(self, label: str, max_rows: int) -> None:
        """Replace the echo of the text about to be sent with `label` once the
        shell accepts the line. max_rows is the most the echo can take up."""
        self._fold = (self.cursor_abs(), self.cx, label, max_rows, time.monotonic())

    def _apply_fold(self) -> None:
        fold, self._fold = self._fold, None
        if fold is None or self.alt is not None or self.app_drawing:
            return
        start, keep, label, max_rows, armed = fold
        # bash accepts the line from the row below the echo, zsh from its last row
        below = self.cx == 0 and _row_blank(self.main[self.cy])
        last = self.cursor_abs() - (1 if below else 0)
        drop = last - start
        if start < self.line_base or not 0 <= drop <= max_rows or time.monotonic() - armed > 20:
            return
        row = self.line_abs(start)
        cells = (list(row[:keep]) + [(ch, None, None, DIM) for ch in label])[:self.cols]
        row[:] = cells + [BLANK] * (self.cols - len(cells))
        first = start + 1 - self.line_base            # index in scrollback + screen
        history = len(self.scrollback)
        from_history = max(0, min(history, first + drop) - first)
        del self.scrollback[first:first + from_history]
        on_screen = drop - from_history
        at = max(0, first - history)
        del self.main[at:at + on_screen]
        self.cy -= on_screen
        while len(self.main) < self.rows:
            if self.scrollback:
                self.main.insert(0, self.scrollback.pop())
                self.cy += 1
            else:
                self.main.append(blank_row(self.cols))
        if not below:
            self.cx = min(len(cells), self.cols - 1)
        self.wrapped = False
        self.offset = min(self.offset, len(self.scrollback))

    def resize(self, rows: int, cols: int) -> None:
        """Change the grid size without moving the line the cursor is on.

        Shrinking first drops blank rows below the cursor; only when the
        cursor would fall off the bottom are rows pushed into scrollback (and
        the cursor moves up with its line). Growing pulls lines back out of
        scrollback, so the prompt stays where the user last saw it."""
        rows = max(1, rows)
        cols = max(1, cols)
        if (rows, cols) == (self.rows, self.cols):
            return
        start = self._view_start()
        was_scrolled = self.offset > 0
        for buf in (self.main, self.alt, self.scrollback):
            if buf is None:
                continue
            for row in buf:
                if len(row) < cols:
                    if row.tail:
                        need = cols - len(row)
                        row.extend(row.tail[:need])
                        row.tail = row.tail[need:]
                    row.extend([BLANK] * (cols - len(row)))
                elif len(row) > cols:
                    if row.tail or any(cell != BLANK for cell in row[cols:]):
                        row.tail = row[cols:] + list(row.tail)
                    del row[cols:]

        def fit(buf: List[Row], keep_history: bool) -> None:
            # shrink
            while len(buf) > rows:
                if len(buf) - 1 > self.cy and _row_blank(buf[-1]):
                    buf.pop()
                    continue
                removed = buf.pop(0)
                if keep_history:
                    self._push_scrollback(removed)
                self.cy = max(0, self.cy - 1)
                if self.saved:
                    self.saved = (max(0, self.saved[0] - 1), self.saved[1])
            # grow: pull history back down so the cursor line stays put, unless
            # the user is reading scrollback (then keep that view anchored)
            while len(buf) < rows:
                if keep_history and self.scrollback and not was_scrolled:
                    buf.insert(0, self.scrollback.pop())
                    self.cy += 1
                    if self.saved:
                        self.saved = (self.saved[0] + 1, self.saved[1])
                    if self.offset:
                        self.offset = max(0, self.offset - 1)
                else:
                    buf.append(blank_row(cols))

        if self.alt is not None:
            # full-screen programs redraw on SIGWINCH; just keep the cursor sane
            while len(self.alt) > rows:
                self.alt.pop()
            while len(self.alt) < rows:
                self.alt.append(blank_row(cols))
            while len(self.main) > rows:
                self._push_scrollback(self.main.pop(0))
            while len(self.main) < rows:
                self.main.append(blank_row(cols))
        else:
            fit(self.main, True)
        self.rows, self.cols = rows, cols
        self.top, self.bottom = 0, rows - 1
        self.cx = min(self.cx, cols - 1)
        self.cy = max(0, min(self.cy, rows - 1))
        self.wrapped = False
        if was_scrolled:
            # parked in scrollback: keep the same first line on screen
            total = self.total_lines()
            self.offset = max(0, min(max(0, total - rows), total - rows - start))
        else:
            # following live output: stay pinned to the bottom (the cursor)
            self.offset = 0

    def clear(self, keep_cursor_line: bool = False) -> None:
        """Wipe screen and scrollback. With keep_cursor_line the line holding
        the cursor (normally the prompt) moves to the top instead of vanishing,
        so typing continues where it was."""
        keep = None
        if keep_cursor_line and 0 <= self.cy < len(self.buffer()):
            keep = Row(list(self.buffer()[self.cy]))
        self.main = [blank_row(self.cols) for _ in range(self.rows)]
        self.alt = None
        self.line_base += len(self.scrollback)
        self.scrollback.clear()
        self.offset = 0
        self.top, self.bottom = 0, self.rows - 1
        if keep is not None:
            self.main[0] = keep
            self.cy = 0
        else:
            self.cx = self.cy = 0
        self.wrapped = False

    def scroll(self, delta: int) -> int:
        """Page through scrollback. Returns the new offset."""
        limit = max(0, min(len(self.scrollback), self.scrollback_limit))
        self.offset = max(0, min(limit, self.offset + delta))
        return self.offset

    def view(self) -> List[Row]:
        total = self.scrollback + self.buffer()
        n = len(total)
        off = min(self.offset, max(0, n - self.rows))
        start = max(0, n - self.rows - off)
        block = total[start:start + self.rows]
        if len(block) < self.rows:
            block = [blank_row(self.cols) for _ in range(self.rows - len(block))] + block
        return block

    # ---------------------------------------------------------------- input --
    def feed(self, data: bytes) -> None:
        if not data:
            return
        text = self._pending + self._decoder.decode(data)
        self._pending = ""
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\x1b":
                consumed = self._escape(text, i)
                if consumed is None:          # incomplete: wait for more bytes
                    self._pending = text[i:]
                    if len(self._pending) > 4096:   # garbage, not a sequence
                        self._pending = ""
                    break
                i = consumed
                continue
            if ch == "\x9b":                  # 8-bit CSI
                consumed = self._csi_at(text, i, 1)
                if consumed is None:
                    self._pending = text[i:]
                    break
                i = consumed
                continue
            if ch == "\n" or ch == "\x0b" or ch == "\x0c":
                self._newline_keep_col()
            elif ch == "\r":
                self.cx = 0
                self.wrapped = False
            elif ch == "\t":
                self._move_col(self.cx + 8 - (self.cx % 8))
            elif ch == "\b":
                self.cx = max(0, self.cx - 1)
                self.wrapped = False
            elif ch == "\x7f":
                pass                           # DEL is ignored by real terminals
            elif ch == "\x07":
                self.bell += 1
            elif ord(ch) >= 32:
                self._put_char(ch)
            i += 1
        self.last_write = time.monotonic()

    def _escape(self, text: str, i: int) -> Optional[int]:
        """Handle ESC at text[i]; return the index after it, or None if the
        sequence is not complete yet."""
        n = len(text)
        if i + 1 >= n:
            return None
        nxt = text[i + 1]
        if nxt == "[":
            return self._csi_at(text, i, 2)
        if nxt in "]PX^_":
            # OSC / DCS / SOS / PM / APC: string terminated by BEL or ESC \
            j = i + 2
            while j < n:
                if text[j] == "\x07":
                    end = j + 1
                    break
                if text[j] == "\x1b":
                    if j + 1 >= n:
                        return None
                    if text[j + 1] == "\\":
                        end = j + 2
                        break
                j += 1
            else:
                return None
            if nxt == "]":
                payload = text[i + 2:j]
                code, _, value = payload.partition(";")
                if code in ("0", "1", "2") and value.strip():
                    self.title = value.strip()
            return end
        if nxt in "()*+-./#%":
            # charset designators and DEC line attributes take one more byte
            if i + 2 >= n:
                return None
            return i + 3
        if nxt == "7":
            self.saved = (self.cy, self.cx)
        elif nxt == "8":
            if self.saved:
                self.cy, self.cx = self.saved
                self.wrapped = False
        elif nxt == "M":
            self._reverse_index()
        elif nxt == "D":
            self._index()
        elif nxt == "E":
            self._newline()
        elif nxt == "c":
            self._reset()
        # ESC = / ESC > (keypad modes) and anything unknown: two bytes, ignored
        return i + 2

    def _csi_at(self, text: str, start: int, intro: int) -> Optional[int]:
        n = len(text)
        j = start + intro
        prefix = ""
        if j < n and text[j] in "<=>?":
            prefix = text[j]
            j += 1
        params: List[int] = []
        num = ""
        while j < n and ("0" <= text[j] <= "9" or text[j] in ";:"):
            if text[j] in ";:":
                params.append(int(num) if num else 0)
                num = ""
            else:
                num += text[j]
            j += 1
        if num:
            params.append(min(int(num), 99999))
        intermediates = ""
        while j < n and "\x20" <= text[j] <= "\x2f":
            intermediates += text[j]
            j += 1
        if j >= n:
            return None
        final = text[j]
        if "\x40" <= final <= "\x7e":
            if not intermediates:
                self._csi(final, params, prefix == "?", prefix)
            return j + 1
        # malformed sequence (e.g. a control char inside): drop the CSI and
        # let the main loop handle the offending character normally
        return j

    def _arg(self, params: List[int], idx: int, default: int) -> int:
        if idx < len(params) and params[idx] != 0:
            return params[idx]
        return default

    def _csi(self, final: str, params: List[int], private: bool, prefix: str = "") -> None:
        buf = self.buffer()
        if prefix in ("<", "=", ">"):
            return                              # device attribute queries etc.
        if final == "m":
            self._sgr(params or [0])
        elif final in "Hf":
            self.cy = min(max(self._arg(params, 0, 1) - 1, 0), self.rows - 1)
            self.cx = min(max(self._arg(params, 1, 1) - 1, 0), self.cols - 1)
            self.wrapped = False
        elif final == "A":
            self.cy = max(self.top if self.cy >= self.top else 0, self.cy - self._arg(params, 0, 1))
            self.wrapped = False
        elif final == "B":
            limit = self.bottom if self.cy <= self.bottom else self.rows - 1
            self.cy = min(limit, self.cy + self._arg(params, 0, 1))
            self.wrapped = False
        elif final in "Ca":
            self.cx = min(self.cols - 1, self.cx + self._arg(params, 0, 1))
            self.wrapped = False
        elif final == "D":
            self.cx = max(0, self.cx - self._arg(params, 0, 1))
            self.wrapped = False
        elif final == "E":
            self.cy = min(self.rows - 1, self.cy + self._arg(params, 0, 1))
            self.cx = 0
            self.wrapped = False
        elif final == "F":
            self.cy = max(0, self.cy - self._arg(params, 0, 1))
            self.cx = 0
            self.wrapped = False
        elif final in "G`":
            self.cx = min(self.cols - 1, max(0, self._arg(params, 0, 1) - 1))
            self.wrapped = False
        elif final == "d":
            self.cy = min(self.rows - 1, max(0, self._arg(params, 0, 1) - 1))
            self.wrapped = False
        elif final == "e":
            self.cy = min(self.rows - 1, self.cy + self._arg(params, 0, 1))
            self.wrapped = False
        elif final == "J":
            mode = params[0] if params else 0
            if mode == 0:
                self._fill(self.cy, self.cx, self.cols - 1)
                for r in range(self.cy + 1, self.rows):
                    self._fill(r, 0, self.cols - 1)
            elif mode == 1:
                for r in range(self.cy):
                    self._fill(r, 0, self.cols - 1)
                self._fill(self.cy, 0, self.cx)
            elif mode == 2:
                for r in range(self.rows):
                    self._fill(r, 0, self.cols - 1)
                self.cy = self.cx = 0
                self.wrapped = False
            elif mode == 3:
                self.line_base += len(self.scrollback)
                self.scrollback.clear()
                self.offset = 0
        elif final == "K":
            mode = params[0] if params else 0
            if mode == 0:
                self._fill(self.cy, self.cx, self.cols - 1)
            elif mode == 1:
                self._fill(self.cy, 0, self.cx)
            else:
                self._fill(self.cy, 0, self.cols - 1)
        elif final == "X":
            count = self._arg(params, 0, 1)
            self._fill(self.cy, self.cx, min(self.cols - 1, self.cx + count - 1))
        elif final == "P":
            count = min(self._arg(params, 0, 1), self.cols - self.cx)
            row = buf[self.cy]
            del row[self.cx:self.cx + count]
            row.extend([self._erase_cell()] * count)
        elif final == "@":
            count = min(self._arg(params, 0, 1), self.cols - self.cx)
            row = buf[self.cy]
            row[self.cx:self.cx] = [self._erase_cell()] * count
            del row[self.cols:]
        elif final == "L":
            if self.top <= self.cy <= self.bottom:
                for _ in range(min(self._arg(params, 0, 1), self.bottom - self.cy + 1)):
                    buf.pop(self.bottom)
                    buf.insert(self.cy, blank_row(self.cols))
                self.cx = 0
        elif final == "M":
            if self.top <= self.cy <= self.bottom:
                for _ in range(min(self._arg(params, 0, 1), self.bottom - self.cy + 1)):
                    buf.pop(self.cy)
                    buf.insert(self.bottom, blank_row(self.cols))
                self.cx = 0
        elif final == "S":
            for _ in range(self._arg(params, 0, 1)):
                self._scroll()
        elif final == "T":
            for _ in range(self._arg(params, 0, 1)):
                self._scroll_down()
        elif final == "r":
            top = self._arg(params, 0, 1) - 1
            bottom = self._arg(params, 1, self.rows) - 1
            self.top = min(max(top, 0), self.rows - 1)
            self.bottom = min(max(bottom, 0), self.rows - 1)
            if self.top >= self.bottom:
                self.top, self.bottom = 0, self.rows - 1
            self.cx = self.cy = 0
            self.wrapped = False
        elif final == "s" and not private:
            self.saved = (self.cy, self.cx)
        elif final == "u" and not private:
            if self.saved:
                self.cy, self.cx = self.saved
                self.wrapped = False
        elif final == "b":
            for _ in range(min(self._arg(params, 0, 1), self.cols * self.rows)):
                self._put_char(self.last_char or " ")
        elif final in "hl" and private:
            on = final == "h"
            for mode in params:
                if mode == 25:
                    self.cursor_visible = on
                    if not on:
                        self.app_drawing = True
                elif mode == 7:
                    self.wrap_enabled = on
                elif mode == 1:
                    self.app_cursor = on
                elif mode == 2004:
                    self.bracketed_paste = on
                    if on:
                        self.prompt_count += 1
                        self.app_drawing = False
                    else:
                        self.accept_count += 1
                        self._apply_fold()
                elif mode in (47, 1047, 1049):
                    if on:
                        self._to_alt(save_cursor=(mode == 1049))
                    else:
                        self._to_main(restore_cursor=(mode == 1049))
        # unhandled finals (Z, i, t, c, n, q, ...) are ignored deliberately

    def _sgr(self, params: List[int]) -> None:
        i = 0
        while i < len(params):
            p = params[i]
            if p == 0:
                self.fg = self.bg = None
                self.attrs = 0
            elif p == 1:
                self.attrs |= BOLD
            elif p == 2:
                self.attrs |= DIM
            elif p == 3:
                self.attrs |= ITALIC
            elif p == 4:
                self.attrs |= UNDERLINE
            elif p == 7:
                self.attrs |= REVERSE
            elif p == 21 or p == 22:
                self.attrs &= ~BOLD & ~DIM
            elif p == 23:
                self.attrs &= ~ITALIC
            elif p == 24:
                self.attrs &= ~UNDERLINE
            elif p == 27:
                self.attrs &= ~REVERSE
            elif 30 <= p <= 37:
                self.fg = _ANSI16[p - 30]
            elif p == 39:
                self.fg = None
            elif 40 <= p <= 47:
                self.bg = _ANSI16[p - 40]
            elif p == 49:
                self.bg = None
            elif 90 <= p <= 97:
                self.fg = _ANSI16[p - 90 + 8]
            elif 100 <= p <= 107:
                self.bg = _ANSI16[p - 100 + 8]
            elif p in (38, 48) and i + 1 < len(params):
                if params[i + 1] == 5 and i + 2 < len(params):
                    colour = PAL256[params[i + 2] % 256]
                    step = 2
                elif params[i + 1] == 2 and i + 4 < len(params):
                    colour = (params[i + 2] % 256, params[i + 3] % 256, params[i + 4] % 256)
                    step = 4
                else:
                    colour, step = None, 1
                if colour is not None:
                    if p == 38:
                        self.fg = colour
                    else:
                        self.bg = colour
                i += step
            i += 1

    # -------------------------------------------------------------- mutation --
    def _effective(self, cell: tuple) -> tuple:
        """Return (fg, bg) for a cell after reverse-video is applied."""
        fg, bg = cell[1], cell[2]
        if cell[3] & REVERSE:
            fg, bg = bg, fg
        return fg, bg

    def _erase_cell(self) -> tuple:
        return (" ", None, self.bg, 0) if self.bg is not None else BLANK

    def _fill(self, row: int, c0: int, c1: int) -> None:
        if row < 0 or row >= len(self.buffer()):
            return
        r = self.buffer()[row]
        r.tail = ()
        cell = self._erase_cell()
        changed = False
        for c in range(max(0, c0), min(c1, self.cols - 1) + 1):
            if r[c][0] != " ":
                changed = True
            r[c] = cell
        if changed and not any(cell[0] != " " for cell in r):
            r.dirty = False
            r.revealed = 0.0

    def _put_char(self, ch: str) -> None:
        buf = self.buffer()
        if self.wrapped:
            self.wrapped = False
            if self.cy == self.bottom:
                self._scroll()
            elif self.cy < self.rows - 1:
                self.cy += 1
            self.cx = 0
        row = buf[self.cy]
        row[self.cx] = (ch, self.fg, self.bg, self.attrs)
        if row.tail:
            row.tail = ()             # rewritten since: the hidden part is stale
        if ch != " " and not row.dirty:
            row.dirty = True
            row.revealed = time.monotonic()
        self.last_char = ch
        if self.cx == self.cols - 1:
            if self.wrap_enabled:
                self.wrapped = True
        else:
            self.cx += 1

    def _move_col(self, col: int) -> None:
        self.cx = min(self.cols - 1, max(0, col))
        self.wrapped = False

    def _newline(self) -> None:
        self._index()
        self.cx = 0
        self.wrapped = False

    def _newline_keep_col(self) -> None:
        # Full-screen programs (alternate buffer) use a bare LF as "cursor
        # down" and expect the column to stay put. On the main screen a bare
        # LF is treated as CR LF so cooked output never staircases.
        self._index()
        if self.alt is None:
            self.cx = 0
        self.wrapped = False

    def _index(self) -> None:
        if self.cy == self.bottom:
            self._scroll()
        elif self.cy < self.rows - 1:
            self.cy += 1

    def _reverse_index(self) -> None:
        if self.cy == self.top:
            self._scroll_down()
        elif self.cy > 0:
            self.cy -= 1

    def _scroll(self) -> None:
        buf = self.buffer()
        if self.top >= self.bottom:
            return
        removed = buf.pop(self.top)
        if self.alt is None and self.top == 0:
            self._push_scrollback(removed)
        buf.insert(self.bottom, blank_row(self.cols))
        self.last_scroll = time.monotonic()

    def _scroll_down(self) -> None:
        buf = self.buffer()
        if self.top >= self.bottom:
            return
        buf.pop(self.bottom)
        buf.insert(self.top, blank_row(self.cols))

    def _push_scrollback(self, row: Row) -> None:
        before = len(self.scrollback)
        self.scrollback.append(row)
        if len(self.scrollback) > self.scrollback_limit:
            self.scrollback.pop(0)
            self.line_base += 1
        # While parked in scrollback, new output must not slide the visible
        # block down: keep the same first line on screen.
        if self.offset and len(self.scrollback) > before:
            self.offset += 1

    def _to_alt(self, save_cursor: bool = False) -> None:
        if self.alt is None:
            self._alt_saved = (self.cy, self.cx, self.fg, self.bg, self.attrs) if save_cursor else None
        self.alt = [blank_row(self.cols) for _ in range(self.rows)]
        self.offset = 0
        if save_cursor:
            self.cx = self.cy = 0
        self.wrapped = False

    def _to_main(self, restore_cursor: bool = False) -> None:
        if self.alt is None:
            return
        self.alt = None
        saved = self._alt_saved
        self._alt_saved = None
        if saved:
            self.cy, self.cx, self.fg, self.bg, self.attrs = saved
            self.cy = min(self.cy, self.rows - 1)
            self.cx = min(self.cx, self.cols - 1)
        self.top, self.bottom = 0, self.rows - 1
        self.wrapped = False

    def _reset(self) -> None:
        self.fg = self.bg = None
        self.attrs = 0
        self.alt = None
        self.main = [blank_row(self.cols) for _ in range(self.rows)]
        self.cx = self.cy = 0
        self.top, self.bottom = 0, self.rows - 1
        self.cursor_visible = True
        self.wrap_enabled = True
        self.app_cursor = False
        self.bracketed_paste = False
        self.wrapped = False

    # ------------------------------------------------------------ searching --
    def find(self, needle: str, rows_view: List[Row]) -> List[Tuple[int, int, int]]:
        if not needle:
            return []
        needle = needle.lower()
        hits: List[Tuple[int, int, int]] = []
        for r, row in enumerate(rows_view):
            text = "".join(cell[0] for cell in row).lower()
            start = text.find(needle)
            while start != -1:
                hits.append((r, start, start + len(needle)))
                start = text.find(needle, start + 1)
        return hits
