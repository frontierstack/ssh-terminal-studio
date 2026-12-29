"""Drag-and-drop reordering of the sidebar's profile cards, with animation.

A press on a card only *arms* a drag; it becomes one after DRAG_THRESHOLD pixels,
so a plain click still works (it fires on release). While dragging, the card lifts
(shadow, slight growth) and follows the pointer, the others glide out of the way
and an outlined gap shows where it will land. Releasing drops it there; Esc puts
it back.

Frames move the existing canvas items instead of redrawing the sidebar. If the app
does redraw meanwhile (a session connects, the window resizes), `_draw_sidebar`
asks `arrange()` for the order and `paint()` for the cards, so the drag survives.
"""
from __future__ import annotations

import math
import time
import tkinter as tk
from typing import Dict, List, Optional, Tuple

DRAG_THRESHOLD = 5        # px of travel before a press turns into a drag
FRAME_MS = 10
GLIDE_TAU = 0.065         # s; time constant of cards making room
FOLLOW_TAU = 0.016        # s; the held card trails the pointer very slightly
LIFT_TAU = 0.05
LIFT_LEVELS = 5           # lift is drawn in steps so the images can be cached
EDGE = 48                 # px from the top/bottom where the list auto-scrolls
EDGE_SPEED = 620.0        # px/s at the very edge
OVERSHOOT = 10            # px the card may be pulled past the first/last slot


class CardDrag:
    def __init__(self, app):
        self.app = app
        self.phase: Optional[str] = None     # None | armed | drag | settle
        self.pid: Optional[str] = None
        self.action: Optional[str] = None    # what a plain click would have done
        self.order: List[str] = []
        self.start_order: List[str] = []
        self.tops: List[int] = []            # y of each slot, top to bottom
        self.pos: Dict[str, float] = {}      # animated y per card
        self.drawn: Dict[str, int] = {}      # y the canvas items are at now
        self.lift = 0.0
        self._level = 0
        self._gap = 0.0
        self._gap_drawn = 0
        self._grab = 0.0
        self._press = (0, 0)
        self._pointer_y = 0
        self._scroll_rest = 0.0
        self._last = 0.0
        self._job = None
        self._focus = None
        self._rail = False

    @property
    def active(self) -> bool:
        return self.phase in ("drag", "settle")

    # -------------------------------------------------------------- pointer ---
    def arm(self, pid: str, action: str, event) -> None:
        self.phase, self.pid, self.action = "armed", pid, action
        self._press = (event.x, event.y)

    def motion(self, event) -> None:
        self._pointer_y = event.y
        if self.phase == "armed" and math.hypot(event.x - self._press[0],
                                                event.y - self._press[1]) >= DRAG_THRESHOLD:
            self._begin()

    def release(self) -> Optional[Tuple[str, str]]:
        """Returns (action, pid) when the press was a plain click."""
        if self.phase == "armed":
            click = (self.action, self.pid)
            self.phase = None
            return click
        if self.phase == "drag":
            self._update_order()
            if self.order != self.start_order:
                self.app.commit_profile_order(self.pid, self.order)
            self._settle()
        return None

    def cancel(self) -> None:
        """Esc: everything glides back to where it was."""
        if self.phase == "drag":
            self.order = list(self.start_order)
            self._settle()

    def finish(self) -> None:
        """End now, skipping whatever is left of the animation."""
        if self.active:
            self.abort()
            self.app._draw_sidebar()
        self.phase = None

    def abort(self) -> None:
        """Drop the drag state without saving or redrawing."""
        if self._job is not None:
            self.app.root.after_cancel(self._job)
            self._job = None
        self._restore_focus()
        self.phase = None

    # ------------------------------------------------------------ lifecycle ---
    def _begin(self) -> None:
        app, side = self.app, self.app.side
        slots = app._slots
        if len(slots) < 2 or self.pid not in [pid for pid, _ in slots]:
            return                           # nothing to reorder: stays a click
        self.phase = "drag"
        self._rail = app.sidebar_collapsed
        self.order = [pid for pid, _ in slots]
        self.start_order = list(self.order)
        self.pos = {pid: float(top) for pid, top in slots}
        self._gap = self.pos[self.pid]
        self._grab = side.canvasy(self._press[1]) - self._gap
        self.lift, self._level = 0.0, 0
        self._scroll_rest = 0.0
        app._hover = app._hover_btn = None
        side.configure(cursor="fleur")
        # keys (Esc) must reach the sidebar, not the remote shell
        try:
            self._focus = app.root.focus_get()
        except (KeyError, tk.TclError):
            self._focus = None
        side.focus_set()
        app._draw_sidebar()
        self._last = time.perf_counter()
        self._job = app.root.after(FRAME_MS, self._tick)

    def _settle(self) -> None:
        self.phase = "settle"
        self.app.side.configure(cursor="")
        self._restore_focus()

    def _restore_focus(self) -> None:
        widget, self._focus = self._focus, None
        try:
            if widget is not None and widget.winfo_exists():
                widget.focus_set()
        except tk.TclError:
            pass

    # -------------------------------------------------------------- drawing ---
    def arrange(self, profiles: list) -> list:
        """The order to lay `profiles` out in. Ends the drag when the list itself
        changed under it (search, filter, a profile added or deleted)."""
        if not self.active:
            return profiles
        by_id = {p.id: p for p in profiles}
        if set(by_id) != set(self.order):
            self.abort()
            return profiles
        return [by_id[pid] for pid in self.order]

    def paint(self) -> None:
        """Draw gap and cards at their animated positions, the held one on top."""
        app = self.app
        self.tops = [top for _, top in app._slots]
        self._gap_drawn = round(self._gap)
        self._tagged("drop-gap", lambda: app._draw_drop_gap(self._gap_drawn))
        for pid in self.order:
            if pid != self.pid:
                self._paint_card(pid)
        self._paint_card(self.pid)

    def _paint_card(self, pid: str) -> None:
        app = self.app
        profile = app.store.get(pid)
        y = self.drawn[pid] = round(self.pos[pid])
        lift = self._level / LIFT_LEVELS if pid == self.pid else 0.0
        draw = app._draw_rail_tile if self._rail else app._draw_card
        regions = len(app._hit_regions)
        self._tagged("card-" + pid, lambda: draw(profile, y, app._side_width, lift))
        del app._hit_regions[regions:]       # nothing is clickable mid-flight

    def _tagged(self, tag: str, draw) -> None:
        side = self.app.side
        before = len(side.find_all())
        draw()
        for item in side.find_all()[before:]:
            side.addtag_withtag(tag, item)

    # ------------------------------------------------------------ animation ---
    def _tick(self) -> None:
        self._job = None
        if not self.active:
            return
        try:
            self._step()
        except tk.TclError:
            self.phase = None                # window destroyed
            return
        if self.active:
            self._job = self.app.root.after(FRAME_MS, self._tick)

    def _step(self) -> None:
        now = time.perf_counter()
        dt = min(now - self._last, 0.05)     # a stall must not turn into a jump
        self._last = now
        dragging = self.phase == "drag"
        if dragging:
            self._auto_scroll(dt)
            self._update_order()
        glide = 1.0 - math.exp(-dt / GLIDE_TAU)
        follow = 1.0 - math.exp(-dt / FOLLOW_TAU)
        moving = False
        for pid, top in zip(self.order, self.tops):
            held = dragging and pid == self.pid
            target = self._held_y() if held else float(top)
            gap = target - self.pos[pid]
            if abs(gap) < 0.5:
                self.pos[pid] = target
            else:
                self.pos[pid] += gap * (follow if held else glide)
                moving = True
            self._move("card-" + pid, self.drawn, pid, round(self.pos[pid]))
            if pid == self.pid:
                self._gap += (top - self._gap) * glide
        y = round(self._gap)
        if y != self._gap_drawn:
            self.app.side.move("drop-gap", 0, y - self._gap_drawn)
            self._gap_drawn = y
        self.lift += ((1.0 if dragging else 0.0) - self.lift) * (1.0 - math.exp(-dt / LIFT_TAU))
        level = round(self.lift * LIFT_LEVELS)
        if level != self._level:
            self._level = level
            self.app.side.delete("card-" + self.pid)
            self._paint_card(self.pid)
        if not dragging and not moving and level == 0:
            self.finish()

    def _move(self, tag: str, drawn: dict, key: str, y: int) -> None:
        if y != drawn[key]:
            self.app.side.move(tag, 0, y - drawn[key])
            drawn[key] = y

    def _held_y(self) -> float:
        y = self.app.side.canvasy(self._pointer_y) - self._grab
        return max(self.tops[0] - OVERSHOOT, min(self.tops[-1] + OVERSHOOT, y))

    def _update_order(self) -> None:
        """Move the held card to the slot nearest to it."""
        y = self._held_y()
        index = min(range(len(self.tops)), key=lambda i: abs(self.tops[i] - y))
        if self.order[index] != self.pid:
            self.order.remove(self.pid)
            self.order.insert(index, self.pid)

    def _auto_scroll(self, dt: float) -> None:
        side = self.app.side
        height = self.app.side_frame.winfo_height()
        if self._pointer_y < EDGE:
            push = -(EDGE - self._pointer_y) / EDGE
        elif self._pointer_y > height - EDGE:
            push = (self._pointer_y - (height - EDGE)) / EDGE
        else:
            self._scroll_rest = 0.0
            return
        first, last = side.yview()
        if (push < 0 and first <= 0.0) or (push > 0 and last >= 1.0):
            return
        self._scroll_rest += max(-1.5, min(1.5, push)) * EDGE_SPEED * dt
        whole = int(self._scroll_rest)
        if whole:
            self._scroll_rest -= whole
            side.yview_scroll(whole, "units")      # 1 unit = 1 px
