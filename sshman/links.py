"""Names of files in a terminal's text that can be clicked and dragged.

While the pointer is over an SSH terminal, its text is compared with what is
really in the folder the terminal is in (and in the folders given to `ls`).
Only names that exist on the host become links.
"""
from __future__ import annotations

import posixpath
import re
import stat
import threading
import time
from typing import Dict, List, NamedTuple, Optional, Tuple

from . import transfer

MAX_LINES = 400              # text above the screen that is read for `cd` and `ls`
MAX_ENTRIES = 5000
MAX_PATHS = 40               # full paths looked up per scan
MAX_FOLDERS = 5
SLOW = 0.5                   # seconds; only a listing that takes longer is kept
KEEP = 4.0                   # and for how long. New files must show up at once

_PROMPT = re.compile(r"^(.*?[$#%>›❯»➜λ])\s+(\S.*)$")
_MOVES = re.compile(r"(?:^|[;&|]\s*)(?:cd|pushd|popd|z|exit|su|sudo\s+(?:-i|-s|su))\b")
_LISTS = re.compile(r"^(?:sudo\s+)?(?:ls|ll|la|l|dir|vdir|exa|eza|lsd)(?:\s+(.*))?$")
_LONG = re.compile(r"^[-dlbcps][-rwxsStT]{9}[.+@]?\s+(?:\S+\s+){7}")
_TOKEN = re.compile(r"'[^']+'|\"[^\"]+\"|\S+")


class Link(NamedTuple):
    line: int                # absolute line in the terminal
    start: int               # first and last column
    end: int
    text: str                # what the screen says there
    path: str
    is_dir: bool


class Spot(NamedTuple):
    line: int
    start: int
    end: int
    text: str
    base: Optional[str]      # folder a relative name belongs to; None: unknown
    names: Tuple[str, ...]


def spots(lines: List[Tuple[int, str]], folder: str, home: str) -> List[Spot]:
    """Every piece of text that might be a name. `lines` are (number, text)."""
    found: List[Spot] = []
    base: Optional[str] = folder
    several = False
    for number, text in lines:
        offset = 0
        prompt = _PROMPT.match(text)
        if prompt:
            command = prompt.group(2).strip()
            base, several, offset = folder, False, prompt.start(2)
            if _MOVES.search(command):
                # names above belong to the folder the terminal was in before
                found = [s._replace(base=None) if s.base is not None else s for s in found]
            # only the last command's output is right above the next prompt
            listed = _LISTS.match(re.split(r"\s*(?:;|&&)\s*", command)[-1])
            if listed:
                words = [w.strip("'\"") for w in _TOKEN.findall(listed.group(1) or "") if not w.startswith("-")]
                if words and not re.search(r"[|;&<>*?$`]", listed.group(1)):
                    dirs = [absolute(w, folder, home) for w in words]
                    several = len(dirs) > 1
                    # given several, ls names plain files first, then "folder:" per folder
                    base = folder if several else dirs[0]
        elif several or (text.endswith(":") and text.startswith((".", "/"))):
            header = re.match(r"^(\S.*):$", text)
            if header:                       # "sub/dir:" above each part of ls -R or ls a b
                base = absolute(header.group(1).strip("'\""), folder, home)
        long = _LONG.match(text)
        if long:
            name = text[long.end():].rstrip()
            pieces = [(long.end(), name)]
            if " -> " in name:
                pieces = [(long.end(), name.split(" -> ")[0])]
        else:
            pieces = [(m.start() + offset, m.group()) for m in _TOKEN.finditer(text[offset:])]
        for start, piece in pieces:
            names = []
            for option in (piece, piece.rstrip("*/=|@"), piece.strip("'\"`,:;()[]<>*/=|@"),
                           piece.lstrip("'\"`([<").rstrip("'\"`,:;)]>")):
                if option and option not in names and option.strip("./") and "://" not in option:
                    names.append(option)
            if names:
                found.append(Spot(number, start, start + len(piece) - 1, piece, base, tuple(names)))
    return found


def absolute(name: str, folder: str, home: str) -> str:
    if name == "~" or name.startswith("~/"):
        name = home + name[1:]
    return posixpath.normpath(posixpath.join(folder, name))


def spaced(lines, folder_names: Dict[str, bool], folder: str, found: List[Spot]) -> List[Link]:
    """Names with spaces that a program printed without quotes."""
    names = [n for n in folder_names if " " in n]
    first = next((s.line for s in found if s.base == folder), None)
    out = []
    for number, text in lines if names and first is not None else []:
        if number < first:
            continue
        for name in names:
            at = text.find(name)
            if at >= 0:
                out.append(Link(number, at, at + len(name) - 1, name, posixpath.join(folder, name), folder_names[name]))
    return out


class LinkFinder:
    """Looks things up for one session, on its own thread."""

    def __init__(self, session):
        self.session = session
        self.front = ""
        self.admin = None            # transfer.Admin while the terminal is in a sudo shell
        self._was_admin = False
        self.files = None            # the SFTP connection in use: the login's or root's
        self.denied = ""             # the terminal's folder, if this login can't read it
        self.home = ""
        self._sftp = None
        self._busy = threading.Lock()
        self._listings: Dict[str, Tuple[float, Optional[Dict[str, bool]]]] = {}
        self._paths: Dict[str, Tuple[float, Optional[bool]]] = {}
        self.broken = False

    def scan(self, lines: List[Tuple[int, str]], first: int, done) -> bool:
        """Start a scan; done(links) is called on the worker thread. Links are
        made for lines from `first` on. False if one is running already."""
        if self.broken or not self._busy.acquire(blocking=False):
            return False

        def work() -> None:
            links: List[Link] = []
            try:
                links = self._find(lines, first)
            except Exception:
                self.broken = not self.session.alive or self._sftp is None
            finally:
                self._busy.release()
            done(links)
        threading.Thread(target=work, daemon=True, name="links").start()
        return True

    def _find(self, lines, first) -> List[Link]:
        client = self.session.client
        if self._sftp is None:
            self._sftp = client.open_sftp()
            self._sftp.get_channel().settimeout(10)
            self.home = self._sftp.normalize(".")
        folder, self.front, self.admin = transfer.terminal_folder(
            client, [text for _n, text in lines], self.session.profile.user, self.session.admin)
        self.files = self.admin.sftp(client, 1) if self.admin else self._sftp
        if bool(self.admin) != self._was_admin:      # they do not see the same
            self._was_admin = bool(self.admin)
            self._listings.clear()
            self._paths.clear()
        self.denied = ""
        if self.front in transfer.ELSEWHERE:
            return []
        folder = self.home + folder[1:] if folder.startswith("~") else folder or self.home
        # "?" is no folder: then only full paths can be linked, never a file of
        # the same name from somewhere else
        home = "/root" if self.admin else self.home
        found = spots(lines, folder, home)
        folders: Dict[str, Dict[str, bool]] = {}
        real: Dict[str, str] = {}
        for base in dict.fromkeys([folder] + [s.base for s in reversed(found) if s.base and s.line >= first]):
            if len(folders) >= MAX_FOLDERS:
                break
            names = self._list(base)
            # "ls notes.txt": that is no folder, so the name belongs to this one
            folders[base] = names if names is not None else {} if base == folder else folders[folder]
            if names is None:
                real[base] = folder
                if base == folder and folder != "?":
                    self.denied = folder
        links: List[Link] = []
        lookups = 0
        for spot in found:
            if spot.line < first:
                continue
            for name in spot.names:
                inside = folders.get(spot.base or "", {})
                if name in inside:
                    links.append(Link(*spot[:4], posixpath.join(real.get(spot.base, spot.base), name), inside[name]))
                    break
                if name.startswith(("/", "~/")) or ("/" in name and spot.base):
                    base = spot.base or folder
                    path = absolute(name, real.get(base, base), home)
                    if path not in self._paths:
                        lookups += 1
                        if lookups > MAX_PATHS:
                            continue
                    is_dir = self._look_up(path)
                    if is_dir is not None:
                        links.append(Link(*spot[:4], path, is_dir))
                        break
        wide = spaced([item for item in lines if item[0] >= first], folders[folder], folder, found)
        return wide + [k for k in links if not any(
            w.line == k.line and w.start <= k.end and k.start <= w.end for w in wide)]

    def _list(self, folder: str) -> Optional[Dict[str, bool]]:
        """Names in a folder, or None if it is not one that can be read."""
        now = time.monotonic()
        kept = self._listings.get(folder)
        if kept and now - kept[0] < KEEP:
            return kept[1]
        names: Optional[Dict[str, bool]] = {}
        try:
            for item in self.files.listdir_iter(folder):
                names[item.filename] = stat.S_ISDIR(item.st_mode or 0)
                if len(names) >= MAX_ENTRIES:
                    break
        except OSError:
            if not self.session.alive:
                raise
            names = None
        if len(self._listings) > 50:
            self._listings.clear()
        if time.monotonic() - now > SLOW:
            self._listings[folder] = (time.monotonic(), names)
        return names

    def _look_up(self, path: str) -> Optional[bool]:
        now = time.monotonic()
        kept = self._paths.get(path)
        if kept and now - kept[0] < 15:
            return kept[1]
        try:
            is_dir: Optional[bool] = stat.S_ISDIR(self.files.stat(path).st_mode or 0)
        except (FileNotFoundError, PermissionError):
            is_dir = None
        if len(self._paths) > 1000:
            self._paths.clear()
        if is_dir is not None:       # what is missing now may exist a moment later
            self._paths[path] = (now, is_dir)
        return is_dir

    def close(self) -> None:
        self.broken = True
        sftp, self._sftp = self._sftp, None
        if sftp is not None:
            threading.Thread(target=sftp.close, daemon=True).start()
