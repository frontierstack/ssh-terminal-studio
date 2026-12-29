"""Large pastes are shown as a short "[Pasted · 120 lines]" label, in the
terminal and in the assistant's message box. This decides what counts as large
and how the label reads."""
from __future__ import annotations

LINES = 8
CHARS = 1000


def normalize(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def line_count(text: str) -> int:
    return normalize(text).rstrip("\n").count("\n") + 1


def is_large(text: str) -> bool:
    return len(text) >= CHARS or line_count(text) >= LINES


def label(text: str, number: int = 0, verb: str = "Pasted") -> str:
    n = line_count(text)
    size = f"{n} lines" if n > 1 else f"{len(text):,} characters"
    return f"[{verb}{f' #{number}' if number else ''} · {size}]"
