"""Windows for the MCP server: the approval dialog and its Settings page."""
from __future__ import annotations

import threading
import time
import tkinter as tk
from typing import Optional

from . import mcp_server as mcp
from . import theme
from .ai import is_risky
from .widgets import Button, Segmented, Switch, TextField, divider, field_label, section_header

_one_at_a_time = threading.Lock()


def visible(text: str) -> str:
    """Nothing in a request may hide: control and bidi characters are spelled out."""
    return "".join(c if c.isprintable() or c == "\n" else f"\\u{ord(c):04x}" for c in str(text))


def ask(app, name: str, args: dict, tab: Optional[dict], client: str, cancel: threading.Event) -> bool:
    """Show the approval dialog and wait (request thread). True only for a
    click on Allow; no answer, a closed dialog or a cancelled call mean no."""
    deadline = time.monotonic() + mcp.APPROVAL_TIMEOUT
    while not _one_at_a_time.acquire(timeout=0.1):
        if cancel.is_set() or time.monotonic() > deadline:
            return False
    box = {"dlg": None, "allow": False}
    done = threading.Event()
    try:
        app._post(_show, app, name, args, tab, client, box, done)
        while not done.wait(0.1):
            if cancel.is_set() or time.monotonic() > deadline:
                break
        answered = done.is_set()
        done.set()                       # a dialog still queued must not appear
        return answered and box["allow"]
    finally:
        app._post(_dismiss, box)
        _one_at_a_time.release()


def _dismiss(box: dict) -> None:
    if box["dlg"] is not None and box["dlg"].winfo_exists():
        box["dlg"].destroy()


def _show(app, name, args, tab, client, box, done) -> None:
    if done.is_set():
        return
    typing = app._terminal_focused()
    dlg = box["dlg"] = app._dialog("Approve action", 560, 440)
    bg = theme.BG_SOFT
    risky = is_risky(name, args)
    app._dialog_header(dlg, f"Allow \"{mcp.LABELS[name]}\"?", f"Requested over MCP by {visible(client)}")
    foot = tk.Frame(dlg, bg=bg)
    foot.pack(side="bottom", fill="x", padx=24, pady=14)
    divider(dlg).pack(side="bottom", fill="x")
    body = tk.Frame(dlg, bg=bg)
    body.pack(fill="both", expand=True, padx=24, pady=14)
    if tab is not None:
        p = tab["session"].profile
        where = p.target() if p.type == "ssh" else "this computer"
        tk.Label(body, text=f"In {tab['name']}  ({where})", bg=bg, fg=theme.FG,
                 font=theme.ui_font(10, True), anchor="w").pack(anchor="w")
    if risky:
        tk.Label(body, text="This looks destructive.", bg=bg, fg=theme.ERROR,
                 font=theme.ui_font(9, True), anchor="w").pack(anchor="w", pady=(4, 0))
    shown = tk.Text(body, height=8, bg=theme.TERM_BG, fg=theme.TERM_FG, relief="flat", wrap="char",
                    padx=10, pady=8, font=(theme.mono_family(), 10), highlightthickness=0)
    bar = tk.Scrollbar(body, command=shown.yview)
    shown.configure(yscrollcommand=bar.set)
    bar.pack(side="right", fill="y", pady=(10, 0))
    shown.pack(fill="both", expand=True, pady=(10, 0))
    # everything the call contains, never shortened
    for key, value in args.items():
        if key != "session_id":
            value = "  ".join(map(str, value)) if isinstance(value, list) else str(value)
            shown.insert("end", f"{key}:\n{visible(value)}\n\n")
    shown.configure(state="disabled")
    opened = time.monotonic()

    def answer(allow: bool) -> None:
        if done.is_set() or (allow and time.monotonic() - opened < 0.6):
            return                       # a click meant for something else
        box["allow"] = allow
        done.set()
        _dismiss(box)

    allow_btn = Button(foot, text="Allow once", variant="primary", command=lambda: answer(True))
    allow_btn.pack(side="right")
    deny_btn = Button(foot, text="Deny", variant="ghost", command=lambda: answer(False))
    deny_btn.pack(side="right", padx=(0, 8))
    dlg.controls = {"allow": allow_btn, "deny": deny_btn, "text": shown}
    dlg.bind("<Escape>", lambda _e: answer(False))
    dlg.protocol("WM_DELETE_WINDOW", lambda: answer(False))
    if typing:
        app._focus_terminal()


def settings_page(app, body, controls) -> None:
    bg, settings, server = theme.BG_SOFT, app.settings, app.mcp
    path = app.store.path

    def save() -> None:
        app._save_settings()

    def note(parent, text, colour=None, size=9):
        label = tk.Label(parent, text=text, bg=bg, fg=colour or theme.MUTED, font=theme.ui_font(size),
                         justify="left", anchor="w", wraplength=480)
        return label

    section_header(body, "Connect AI apps",
                   "Let Claude, ChatGPT or Codex use your sessions through MCP").pack(anchor="w")
    note(body, "Have an API key? The built-in assistant is the simpler way: add the key under "
               "AI assistant. This page is for apps you already use.").pack(anchor="w", pady=(8, 14))
    status = note(body, "")

    def show_status() -> None:
        if server.running:
            status.configure(text=f"● Running at {server.url} (this computer only)", fg=theme.SUCCESS)
        else:
            status.configure(text=server.error or "Off. Nothing can connect.",
                             fg=theme.ERROR if server.error else theme.MUTED)

    def set_enabled(on: bool) -> None:
        if on:
            on = server.start()
        else:
            server.stop()
        settings["mcp_enabled"] = on
        toggle.variable.set(on)
        save()
        show_status()

    toggle = Switch(body, text="Allow AI apps to connect",
                    variable=tk.BooleanVar(value=bool(settings.get("mcp_enabled"))), command=set_enabled,
                    description="Off by default. Only programs on this computer that have the token can connect.")
    toggle.pack(anchor="w")
    status.pack(anchor="w", fill="x", pady=(8, 0))
    show_status()
    controls["mcp_enabled"], controls["mcp_status"] = toggle, status

    # ---- connect
    section_header(body, "Easy connect", "Then restart the other app").pack(anchor="w", pady=(24, 10))
    result = note(body, "")

    def connect(fn, app_name):
        def go() -> None:
            try:
                where = fn(path)
            except Exception as exc:
                result.configure(text=f"Could not change the {app_name} settings: {exc}. Nothing was changed.",
                                 fg=theme.ERROR)
                return
            if not server.running:
                set_enabled(True)
            result.configure(text=f"Added to {app_name}. Restart it to finish.\n{where}", fg=theme.SUCCESS)
        return go

    def copy(make, what):
        def go() -> None:
            app._copy(make())
            result.configure(text=f"{what} copied.", fg=theme.SUCCESS)
        return go

    row = tk.Frame(body, bg=bg)
    row.pack(anchor="w")
    for key, text, command in (
            ("mcp_claude", "Connect Claude Desktop", connect(mcp.connect_claude, "Claude Desktop")),
            ("mcp_chatgpt", "Connect ChatGPT / Codex", connect(mcp.connect_codex, "ChatGPT desktop and Codex"))):
        controls[key] = Button(row, text=text, variant="primary", command=command)
        controls[key].pack(side="left", padx=(0, 8))
    row = tk.Frame(body, bg=bg)
    row.pack(anchor="w", pady=(8, 0))
    for text, command in (
            ("Copy Claude Code command", copy(lambda: mcp.claude_code_command(path), "Command")),
            ("Copy JSON for other apps", copy(lambda: mcp.json_config(path), "Configuration"))):
        Button(row, text=text, variant="secondary", size="sm", bold=False, command=command).pack(
            side="left", padx=(0, 8))
    result.pack(anchor="w", fill="x", pady=(8, 0))
    note(body, "The buttons add one entry to the other app's configuration and keep a .bak copy. The "
               "token is not written there. The ChatGPT website cannot reach a server on your "
               "computer; use the desktop app or Codex.", theme.FAINT, 8).pack(anchor="w", pady=(6, 0))
    controls["mcp_result"] = result

    # ---- access
    section_header(body, "Access").pack(anchor="w", pady=(24, 10))
    notes = {"read": "Can see servers, tabs and terminal text. Cannot type, run or open anything.",
             "ask": "Every action except looking waits for your click on Allow.",
             "auto": "Ordinary commands on servers run straight away. Destructive-looking commands, file "
                     "writes and anything on this computer still ask. The check can't catch everything."}
    mode = settings.get("mcp_mode")
    mode = mode if mode in notes else "read"
    mode_note = note(body, notes[mode])

    def set_mode(value: str) -> None:
        settings["mcp_mode"] = value
        save()
        mode_note.configure(text=notes[value])

    controls["mcp_mode"] = Segmented(body, mcp.MODES, mode, command=set_mode)
    controls["mcp_mode"].pack(anchor="w")
    mode_note.pack(anchor="w", fill="x", pady=(8, 0))

    # ---- actions
    section_header(body, "Actions", "What a connected app may use").pack(anchor="w", pady=(24, 0))
    disabled = settings.get("mcp_disabled")
    disabled = set(disabled if isinstance(disabled, list) else mcp.DEFAULT_DISABLED)

    def set_action(name: str, on: bool) -> None:
        (disabled.discard if on else disabled.add)(name)
        settings["mcp_disabled"] = sorted(disabled)
        save()

    for group, group_note, tools in mcp.ACTIONS:
        field_label(body, group, group_note).pack(anchor="w", pady=(16, 8))
        for name, label, what in tools:
            sw = Switch(body, text=label, variable=tk.BooleanVar(value=name not in disabled),
                        command=lambda on, n=name: set_action(n, on), description=what)
            sw.pack(anchor="w", pady=(0, 8))
            controls[f"mcp_tool_{name}"] = sw

    # ---- advanced
    section_header(body, "Advanced").pack(anchor="w", pady=(20, 10))
    field_label(body, "Port", "1024 to 65535; applies when you switch the server off and on").pack(
        anchor="w", pady=(0, 6))

    def set_port(value: str) -> None:
        if value.strip().isdigit() and 1024 <= int(value) <= 65535:
            settings["mcp_port"] = int(value)
            save()

    port = TextField(body, str(settings.get("mcp_port", 8765)), width=120, on_change=set_port)
    port.pack(anchor="w")

    def rotate() -> None:
        settings["mcp_token"] = mcp.new_token()
        save()
        result.configure(text="")
        advanced.configure(text="New token in use. Apps connected with the old one are locked out; "
                                "apps added with the buttons above pick it up by themselves.")

    row = tk.Frame(body, bg=bg)
    row.pack(anchor="w", pady=(12, 0))
    controls["mcp_rotate"] = Button(row, text="Replace token", variant="secondary", size="sm", bold=False,
                                    command=rotate)
    controls["mcp_rotate"].pack(side="left")
    advanced = note(body, "Every call is recorded in logs/mcp-audit.log.", theme.FAINT, 8)
    advanced.pack(anchor="w", fill="x", pady=(8, 0))
