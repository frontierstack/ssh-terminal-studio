"""Profile storage: JSON file + ~/.ssh/config import + export."""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import List, Optional

from . import theme
from .vault import Vault, is_encrypted

SECRET_SETTINGS = ("ai_api_key", "mcp_token")


def _now() -> float:
    return time.time()


@dataclass
class Profile:
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    name: str = ""
    host: str = ""
    port: int = 22
    user: str = ""
    type: str = "ssh"            # ssh | local
    auth: str = "agent"         # agent | key | password
    key_path: str = ""
    password: str = ""          # stored only when remember_password is set
    remember_password: bool = False
    extra_args: str = ""
    work_dir: str = ""
    tags: List[str] = field(default_factory=list)
    notes: str = ""
    favorite: bool = False
    accent: str = theme.ACCENT
    quick_commands: List[str] = field(default_factory=list)
    created: float = field(default_factory=_now)
    updated: float = field(default_factory=_now)
    last_used: float = 0.0
    uses: int = 0

    def display_host(self) -> str:
        if self.type == "local":
            return self.work_dir or os.getcwd()
        host = self.host or "unset"
        return f"{host}:{self.port}" if self.port and self.port != 22 else host

    def target(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    def to_dict(self) -> dict:
        return asdict(self)

    _FIELDS = {"id", "name", "host", "port", "user", "type", "auth", "key_path",
               "password", "remember_password", "extra_args", "work_dir", "tags",
               "notes", "favorite", "accent", "quick_commands", "created",
               "updated", "last_used", "uses"}

    @staticmethod
    def from_dict(data: dict) -> "Profile":
        known = {k: v for k, v in data.items() if k in Profile._FIELDS}
        p = Profile(**known)
        try:
            p.port = int(p.port)
        except (TypeError, ValueError):
            p.port = 22              # a bad port in the file must not wipe the store
        p.tags = [t.strip() for t in p.tags if isinstance(t, str) and t.strip()]
        p.quick_commands = [c for c in p.quick_commands if isinstance(c, str) and c.strip()]
        return p


DEFAULT_PROFILES = [
    Profile(name="Local shell", type="local", work_dir=os.getcwd(),
            tags=["demo"], notes="Offline shell - no SSH needed.", accent=theme.SUCCESS,
            quick_commands=["ls", "help", "date"]),
    Profile(name="Test SSH server", host="127.0.0.1", port=2222, user="demo",
            auth="password", tags=["test"],
            notes="Local SSH server from tools/ssh_test_server.py.",
            accent=theme.VIOLET, quick_commands=["id", "uptime"]),
]


DEFAULT_SETTINGS = {
    "font": "auto",          # mono family name, or "auto" to probe
    "font_size": 12,
    "theme": "midnight",     # one of theme.PALETTES
    "ui_font": "Segoe UI",   # interface (non-terminal) font
    "sidebar_collapsed": False,
    "profile_sort": "name",  # name | manual (set once a card has been dragged)
    "chrome": True,          # terminal header chrome
    "cursor_style": "block",  # block | bar | underline
    "copy_on_select": True,  # copy a mouse selection as soon as it is made
    "paste_chip": True,      # show large pastes as "[Pasted · N lines]"
    "animations": False,     # fade newly printed lines in
    "ai_base_url": "",       # OpenAI-compatible API, e.g. https://api.openai.com/v1
    "ai_api_key": "",
    "ai_model": "",          # empty: detected from the server's /models list
    "ai_verify_ssl": True,   # off: accept self-signed certificates (LAN servers)
    "ai_approval": "ask",    # ask | auto (asks only before risky actions) | dangerous
    "ai_thinking": True,     # off: ask the model to answer without a reasoning phase
    "ai_max_steps": 0,       # model/tool rounds per message; 0 = no limit
    "ai_follow": True,       # show the session the assistant is working in
    "ai_panel": False,       # assistant panel open
    "ai_panel_w": 400,       # docked panel width
    "ai_detached": False,    # assistant in its own window
    "ai_window_geom": "",    # that window's size/position
    "mcp_enabled": False,    # let other AI apps on this computer connect (MCP)
    "mcp_port": 8765,        # always on 127.0.0.1
    "mcp_token": "",         # made when the server is first turned on
    "mcp_mode": "ask",       # read | ask | auto
    "mcp_disabled": None,    # actions turned off; None: mcp_server.DEFAULT_DISABLED
}


class ProfileStore:
    def __init__(self, path: str):
        self.path = path
        self.profiles: List[Profile] = []
        self.settings: dict = dict(DEFAULT_SETTINGS)
        self.vault = Vault(os.path.dirname(os.path.abspath(path)))
        self.load()

    def load(self) -> None:
        if not os.path.exists(self.path):
            self.profiles = [Profile.from_dict(p.to_dict()) for p in DEFAULT_PROFILES]
            self.save()
            return
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                self.settings.update(self._migrate(data.get("settings") or {}))
                items = data.get("profiles", data)
            else:
                items = data
            self.profiles = [Profile.from_dict(item) for item in items]
            # secrets are encrypted on disk; keep plain text only in memory
            legacy = False
            for p in self.profiles:
                legacy |= bool(p.password) and not is_encrypted(p.password)
                p.password = self.vault.decrypt(p.password)
            for key in SECRET_SETTINGS:
                value = self.settings.get(key) or ""
                legacy |= bool(value) and not is_encrypted(value)
                self.settings[key] = self.vault.decrypt(value)
        except Exception:
            try:
                os.replace(self.path, self.path + ".corrupt")
            except OSError:
                pass
            self.profiles = [Profile.from_dict(p.to_dict()) for p in DEFAULT_PROFILES]
            self.save()
            return
        if legacy:
            self.save()              # migrate plain-text secrets to encrypted

    @staticmethod
    def _migrate(saved: dict) -> dict:
        """Approval used to be two switches, and auto-run could stay on unnoticed
        after dangerous mode was turned off. Anything but dangerous now asks."""
        saved = dict(saved)
        dangerous = saved.pop("ai_dangerous", None)
        autorun = saved.pop("ai_autorun", None)
        if "ai_approval" not in saved and (dangerous is not None or autorun is not None):
            saved["ai_approval"] = "dangerous" if dangerous else "ask"
        return saved

    def save(self) -> None:
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 2,
                       "settings": self._settings_for_disk(),
                       "profiles": [self._profile_for_disk(p) for p in self.profiles]},
                      fh, indent=2)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _profile_for_disk(self, p: Profile) -> dict:
        data = p.to_dict()
        data["password"] = self.vault.encrypt(p.password) if p.password else ""
        return data

    def _settings_for_disk(self) -> dict:
        data = dict(self.settings)
        for key in SECRET_SETTINGS:
            if data.get(key):
                data[key] = self.vault.encrypt(data[key])
        return data

    # ---------------------------------------------------------------- CRUD ---
    def get(self, pid: str) -> Optional[Profile]:
        return next((p for p in self.profiles if p.id == pid), None)

    def add(self, profile: Profile) -> Profile:
        profile.updated = _now()
        self.profiles.append(profile)
        self.save()
        return profile

    def update(self, profile: Profile) -> Profile:
        profile.updated = _now()
        self.profiles = [profile if p.id == profile.id else p for p in self.profiles]
        self.save()
        return profile

    def delete(self, pid: str) -> bool:
        before = len(self.profiles)
        self.profiles = [p for p in self.profiles if p.id != pid]
        self.save()
        return len(self.profiles) < before

    def move(self, pid: str, before: Optional[str] = None, after: Optional[str] = None,
             sort: str = "manual") -> bool:
        """Put a profile right before (or after) another one and save. `sort` is the
        order the list was shown in: it becomes the stored order first, so every
        other profile, including ones hidden by a filter, stays where it was."""
        anchor = before or after
        ordered = self.filtered(sort=sort)
        moving = next((p for p in ordered if p.id == pid), None)
        if moving is None or anchor == pid or not any(p.id == anchor for p in ordered):
            return False
        ordered.remove(moving)
        index = next(i for i, p in enumerate(ordered) if p.id == anchor)
        ordered.insert(index if before else index + 1, moving)
        self.profiles = ordered
        self.save()
        return True

    def touch(self, pid: str) -> None:
        p = self.get(pid)
        if p:
            p.last_used = _now()
            p.uses += 1
            self.save()

    def duplicate(self, pid: str) -> Optional[Profile]:
        p = self.get(pid)
        if not p:
            return None
        clone = Profile.from_dict(p.to_dict())
        clone.id = uuid.uuid4().hex[:12]
        clone.name = p.name + " (copy)"
        clone.created = _now()
        return self.add(clone)

    # --------------------------------------------------------------- querying --
    def filtered(self, query: str = "", fav: bool = False, tag: str = "",
                 sort: str = "name") -> List[Profile]:
        q = (query or "").strip().lower()
        out: List[Profile] = []
        for p in self.profiles:
            if fav and not p.favorite:
                continue
            if tag and tag.lower() not in [t.lower() for t in p.tags]:
                continue
            if q:
                haystack = " ".join([p.name, p.host, p.user, p.display_host(),
                                     " ".join(p.tags), p.notes]).lower()
                if q not in haystack:
                    continue
            out.append(p)
        if sort == "manual":
            return out               # the stored order is the user's own
        key = {"name": lambda p: p.name.lower(),
               "recent": lambda p: -(p.last_used or 0),
               "host": lambda p: (p.host, p.port),
               "uses": lambda p: -p.uses}.get(sort, lambda p: p.name.lower())
        out.sort(key=key)
        return out

    def all_tags(self) -> List[str]:
        tags: List[str] = []
        for p in self.profiles:
            for t in p.tags:
                if t not in tags:
                    tags.append(t)
        return sorted(tags, key=str.lower)

    def export(self, path: str) -> int:
        """Export profiles for sharing/backup. Saved passwords are left out:
        an export is a file that travels, and the encrypted form only opens
        for this Windows user on this PC anyway."""
        items = []
        for p in self.profiles:
            data = p.to_dict()
            data["password"] = ""
            items.append(data)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"version": 2, "profiles": items}, fh, indent=2)
        return len(self.profiles)

    def import_json(self, path: str) -> int:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        items = data.get("profiles", data) if isinstance(data, dict) else data
        added = 0
        for item in items:
            p = Profile.from_dict(item)
            p.password = self.vault.decrypt(p.password)
            self.profiles.append(p)
            added += 1
        self.save()
        return added

    # --------------------------------------------------- ~/.ssh/config import --
    @staticmethod
    def ssh_config_path() -> str:
        return os.path.join(os.environ.get("USERPROFILE", os.path.expanduser("~")),
                            ".ssh", "config")

    def import_ssh_config(self, path: Optional[str] = None) -> List[Profile]:
        path = path or self.ssh_config_path()
        if not os.path.exists(path):
            return []
        made: List[Profile] = []
        current: Optional[dict] = None

        def flush() -> None:
            nonlocal current
            if not current:
                return
            host = current.get("host", "")
            if not host or any(ch in host for ch in "*?!"):
                current = None
                return
            try:
                port = int(current.get("port", 22))
            except (TypeError, ValueError):
                port = 22
            user = current.get("user", "")
            # re-importing must not duplicate profiles that already exist
            if any(p.host == host and p.port == port and p.user == user
                   for p in self.profiles + made):
                current = None
                return
            made.append(Profile(
                name=current.get("name") or host,
                host=host,
                port=port,
                user=user,
                key_path=current.get("identityfile", ""),
                auth="key" if current.get("identityfile") else "agent",
                tags=["ssh-config"],
                notes="Imported from ~/.ssh/config",
            ))
            current = None

        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                m = re.match(r"(?i)^host\s+(.+)$", line)
                if m:
                    flush()
                    hosts = m.group(1).split()
                    current = {"host": hosts[0], "name": hosts[0]}
                    continue
                m = re.match(r"(?i)^(user|username|port|identityfile|hostname)\s+(.+)$", line)
                if m and current:
                    key = m.group(1).lower()
                    value = m.group(2).strip()
                    if key in ("user", "username"):
                        current["user"] = value
                    elif key == "port":
                        current["port"] = value
                    elif key == "identityfile":
                        current["identityfile"] = value
                    elif key == "hostname":
                        current["host"] = value
        flush()
        for p in made:
            self.profiles.append(p)
        if made:
            self.save()
        return made
