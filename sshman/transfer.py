"""Moving files and folders between this computer and an SSH host.

Large ones are compressed on the way: gzip for a file, tar + gzip for a folder,
streamed, so neither side needs room for an archive. Data that does not shrink,
and hosts without those programs, get plain SFTP.

Everything is written under a temporary name and renamed at the end, so nothing
half-finished ever has the real name.
"""
from __future__ import annotations

import os
import posixpath
import re
import shlex
import shutil
import stat
import tarfile
import threading
import time
import uuid
import zlib
from typing import Callable, List, NamedTuple, Optional, Tuple

import paramiko

CHUNK = 32768
LARGE = 8 * 1024 * 1024      # compress from this size on
MANY = 20                    # or a folder with this many files
SAMPLE = 256 * 1024
GZIP = 31                    # zlib: gzip format

# Prints the foreground program of this connection's terminal, a folder, whether
# that is the program's own folder (own) or that of the shell it was started from
# (outer), the host's name and the program's process number. The shell and this
# script are children of the same sshd process (Linux). A program of another user,
# such as sudo, hides its folder; then a list of all processes follows.
_WHERE = r"""P=$PPID
for i in 1 2 3; do
  T=$(cat /proc/[0-9]*/stat 2>/dev/null | sed 's/^\([0-9]*\) .*) /\1 /' | awk -v p="$P" '$3==p && $7>0 {print $7, $1; exit}')
  if [ -n "$T" ]; then
    K=own; F=${T%% *}
    for q in $T; do
      D=$(readlink "/proc/$q/cwd") && {
        cat "/proc/$F/comm"; printf '%s\n' "$D" $K; cat /proc/sys/kernel/hostname; echo "$F"
        [ $K = own ] || cat /proc/[0-9]*/stat 2>/dev/null | sed -n 's/^\([0-9]* (.*)\) . \([-0-9]* [-0-9]* [-0-9]* [-0-9]* [-0-9]*\) .*/\1 \2/p'
        exit
      }
      K=outer
    done
    exit
  fi
  P=$(sed 's/.*) //' "/proc/$P/stat" | awk '{print $2}')
done
"""
# these run a shell of their own, whose folder can't be seen from outside
_WRAPPERS = {"sudo", "su", "doas", "tmux: client", "tmux", "screen"}
# user@host:/folder# at the start of a line; also host-less, and (venv) in front
_PROMPT_DIR = re.compile(r"^(?:\([^)]*\)\s*)?\[?(?:([\w.-]+)@([\w.-]+)(?::\s?|\s))?"
                         r"(~[\w.-]*(?:/[^#$%>❯]*?)?|/[^#$%>❯]*?)\]?\s*[#$%>❯](?:\s|$)")
# with one of these in front, the prompt belongs to another machine
ELSEWHERE = {"ssh", "mosh-client", "telnet", "docker", "podman", "kubectl", "lxc", "nerdctl"}


class Cancelled(Exception):
    pass


def human(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit in ("B", "KB") else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def remote_name(path: str) -> str:
    """A name that is harmless when it is typed into a terminal."""
    name = os.path.basename(path.rstrip("\\/")) or "drive"
    return "".join(c if c.isprintable() else "_" for c in name)


def local_name(name: str) -> str:
    """One safe path component on this computer, whatever the host calls it."""
    name = "".join("_" if c in '<>:"/\\|?*' or not c.isprintable() else c for c in name)
    name = name.rstrip(". ") if os.name == "nt" else name
    if name in ("", ".", ".."):
        return "_"
    if re.match(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\.|$)", name):
        name = "_" + name
    return name


def _long(path: str) -> str:
    """Windows: allow paths over 260 characters."""
    path = os.path.abspath(path)
    if os.name != "nt" or path.startswith("\\\\"):
        return path
    return "\\\\?\\" + path


def prompt_folder(lines: List[str], login: str) -> Tuple[str, str]:
    """(folder, host) according to the last prompt on the screen, or "" each."""
    for line in reversed(lines):
        found = _PROMPT_DIR.match(line.replace("\0", ""))
        if not found:
            continue
        user, host, path = found.groups()
        if path.startswith("~"):
            name, _, rest = path[1:].partition("/")
            name = name or user or login
            path = posixpath.join("/root" if name == "root" else f"/home/{name}", rest) if name != login else path
        return path.rstrip().rstrip("/") or "/", host or ""
    return "", ""


class Place(NamedTuple):
    folder: str              # "" if unknown, "?" if surely not the home folder
    front: str               # the program in front
    admin: Optional["Admin"] = None      # set in a root shell opened with sudo


def _innermost(table: List[str], front: int) -> Tuple[int, str, bool]:
    """The program really in front when sudo or su is: they run a shell on a
    terminal of its own. Returns (process or 0, its name, was sudo involved)."""
    procs = {}
    for line in table:
        found = re.match(r"(\d+) \((.*)\) (-?\d+) -?\d+ -?\d+ -?\d+ (-?\d+)$", line)
        if found:
            procs[int(found.group(1))] = (found.group(2), int(found.group(3)), int(found.group(4)))
    pid, sudo = front, False
    for _ in range(20):
        name = procs.get(pid, ("",))[0]
        if name not in ("sudo", "su", "doas"):
            return (pid if name else 0), name, sudo
        sudo |= name == "sudo"
        children = [p for p, v in procs.items() if v[1] == pid]
        if not children:
            return 0, name, sudo             # still asking for the password
        pid = max(children)
        if procs[pid][0] not in ("sudo", "su", "doas"):
            pid = procs[pid][2] if procs[pid][2] in procs else pid
    return 0, "", sudo


def terminal_folder(client, lines: Optional[List[str]] = None, login: str = "",
                    admin: Optional["Admin"] = None) -> Place:
    """Where the terminal is. The system knows best; where it can't tell, the
    prompt in `lines` does. The folder may start with ~ (the login's home).
    `admin` is used if the terminal is in a root shell that was opened with sudo."""
    shown, host = prompt_folder(lines or [], login)
    try:
        stdin, stdout, _err = client.exec_command("sh -s", timeout=5)
        stdin.write(_WHERE)
        stdin.channel.shutdown_write()
        out = stdout.read(1 << 21).decode("utf-8", "replace").split("\n")
        stdout.channel.close()
    except Exception:
        out = []
    if len(out) < 5 or not out[1].startswith("/") or not out[1].isprintable():
        return Place(shown, "")
    front, folder, whose, here = out[:4]
    if front in ELSEWHERE or (whose == "own" and front not in _WRAPPERS):
        return Place(folder, front)
    pid, name, sudo = _innermost(out[5:], int(out[4]) if out[4].isdigit() else 0)
    if name in ELSEWHERE:
        return Place(folder, name)
    if pid and name not in _WRAPPERS and admin is not None and sudo:
        sftp = admin.sftp(client, pid)
        if sftp is not None:
            try:
                return Place(sftp.normalize(f"/proc/{pid}/cwd"), name, admin)
            except OSError:
                pass
    if host and host.split(".")[0].lower() != here.split(".")[0].lower():
        return Place(folder, "ssh")          # the prompt is another machine's
    return Place(shown or "?", front)


class Admin:
    """Root's file access for one session, through sudo on the host.

    Only used for what the user drags while their own terminal is in a root shell
    opened with sudo. The password is the one this connection was signed in with,
    so the host has seen it already; it is sent only when sudo asks, once, and
    never again after a refusal (hosts lock accounts after several)."""
    ASK, GO = "[ssh-studio-sudo]", b"SSH-STUDIO-GO\n"
    SERVER = ("for f in /usr/lib/openssh/sftp-server /usr/libexec/openssh/sftp-server /usr/lib/ssh/sftp-server "
              "/usr/libexec/sftp-server /usr/lib/sftp-server; do [ -x $f ] && exec $f; done; exit 9")

    def __init__(self, password: str = ""):
        self._password = password
        self._lock = threading.RLock()
        self._sftp = None
        self.refused = ""            # why it can't be used

    def run(self, client, script: str):
        """A channel with `script` running as root, or OSError."""
        with self._lock:
            if self.refused:
                raise PermissionError(self.refused)
            chan = client.get_transport().open_session(timeout=15)
            chan.settimeout(1)
            chan.exec_command(f"LC_ALL=C sudo -S -p {shlex.quote(self.ASK)} sh -c "
                              + shlex.quote("echo SSH-STUDIO-GO; " + script))
            said, got, sent = "", b"", False
            until = time.monotonic() + 15
            try:
                while got != self.GO:
                    if chan.recv_ready():
                        # byte by byte: what follows belongs to the program
                        got += chan.recv(1)
                        if not self.GO.startswith(got):
                            raise PermissionError("sudo gave an unexpected answer")
                        continue
                    if chan.recv_stderr_ready():
                        said += chan.recv_stderr(4000).decode("utf-8", "replace")
                        if said.count(self.ASK) > sent:
                            if sent or not self._password:
                                raise PermissionError("sudo did not accept the saved password" if sent
                                                      else "sudo needs a password, and this profile has none saved")
                            sent = True
                            chan.sendall((self._password + "\n").encode("utf-8"))
                        continue
                    if chan.exit_status_ready() or chan.closed or time.monotonic() > until:
                        text = said.replace(self.ASK, "").strip().split("\n")[-1]
                        raise PermissionError(text or "sudo did not answer")
                    time.sleep(0.01)
            except OSError as exc:
                chan.close()
                self.refused = str(exc) or "sudo failed"
                raise
            chan.settimeout(120)
            return chan

    def open_sftp(self, client):
        return paramiko.SFTPClient(self.run(client, self.SERVER))

    def sftp(self, client, pid: int):
        """The connection used for looking around, or None. `pid` is the
        program in front: only root's own shell may use this."""
        with self._lock:
            try:
                with client.open_sftp() as own:
                    if own.stat(f"/proc/{pid}").st_uid != 0:
                        return None
                if self._sftp is None or self._sftp.get_channel().closed:
                    self._sftp = self.open_sftp(client)
                    self._sftp.get_channel().settimeout(15)
                return self._sftp
            except Exception as exc:
                self.refused = self.refused or str(exc) or type(exc).__name__
                return None

    def close(self) -> None:
        sftp, self._sftp = self._sftp, None
        self.refused = self.refused or "the session was closed"
        if sftp is not None:
            threading.Thread(target=sftp.close, daemon=True).start()


class Transfer:
    """One or more files or folders in one direction, and how far it is.

    run() works through what add() queued; put() and get() move a single item.
    The fields are read by the progress card from the UI thread."""

    def __init__(self, client, kind: str, host: str = "", stopped: Optional[Callable[[], bool]] = None):
        self.client = client
        self.admin: Optional[Admin] = None       # set: everything is done as root
        self.kind = kind             # up | down
        self.host = host
        self.name = ""
        self.sent = self.total = 0   # uncompressed bytes
        self.wire = 0                # bytes that crossed the network
        self.compressed = False
        self.count = self.index = 0
        self.results: List[str] = []
        self.folder = ""             # where to: remote for up, local for down
        self.refused = ""            # where the files should have gone, but may not
        self.front = ""
        self.error = ""
        self.state = "working"       # working | done | failed | cancelled
        self.card = None
        self._stopped = stopped
        self._cancel = threading.Event()
        self._queue: List[str] = []
        self._lock = threading.Lock()
        self._sftp = None
        self._chan = None
        self._tools: Optional[bool] = None

    # ---- control
    @property
    def elsewhere(self) -> bool:
        return self.front in ELSEWHERE

    @property
    def cancelling(self) -> bool:
        return self._cancel.is_set()

    def cancel(self) -> None:
        self._cancel.set()
        chan = self._chan
        if chan is not None:         # it may be blocked on the network
            threading.Thread(target=chan.close, daemon=True).start()

    def _check(self) -> None:
        if self._cancel.is_set() or (self._stopped is not None and self._stopped()):
            raise Cancelled()

    def add(self, paths: List[str]) -> bool:
        """False once it has finished or been cancelled: start another one."""
        with self._lock:
            if self.state != "working" or self.cancelling:
                return False
            self._queue += paths
            self.count += len(paths)
            return True

    def start(self, on_done: Callable[["Transfer"], None], prepare: Optional[Callable[[], None]] = None) -> None:
        def run() -> None:
            self.run(prepare)
            on_done(self)
        threading.Thread(target=run, daemon=True, name=f"transfer-{self.kind}").start()

    def run(self, prepare: Optional[Callable[[], None]] = None) -> None:
        def everything() -> None:
            if prepare:
                prepare()
            while True:
                with self._lock:
                    if not self._queue:
                        self.state = "done"
                        return
                    path = self._queue.pop(0)
                self.index += 1
                self.results.append(self._drop_up(path) if self.kind == "up" else
                                    self.get(path, self.folder))
        self._finish(everything)

    def single(self, work: Callable[[], str]) -> str:
        """Run one put() or get() and return its result, or raise."""
        self.count = self.index = 1
        self._finish(lambda: self.results.append(work()), reraise=True)
        return self.results[0]

    def _finish(self, work: Callable[[], None], reraise: bool = False) -> None:
        state = "done"
        try:
            work()
        except BaseException as exc:
            state = "cancelled" if isinstance(exc, Cancelled) or self._cancel.is_set() else "failed"
            self.error = str(exc) or type(exc).__name__
            if reraise:
                if state == "cancelled":
                    raise Cancelled() from exc
                raise
        finally:
            self.close()
            with self._lock:
                self.state = state

    def close(self) -> None:
        sftp, self._sftp = self._sftp, None
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                pass

    @property
    def sftp(self):
        if self._sftp is None:
            self._sftp = self.admin.open_sftp(self.client) if self.admin else self.client.open_sftp()
        return self._sftp

    # ---- programs on the host
    def _start(self, script: str):
        if self.admin:
            return self.admin.run(self.client, script)
        chan = self.client.get_transport().open_session(timeout=15)
        chan.settimeout(120)
        chan.exec_command("sh -c " + shlex.quote(script))
        return chan

    def _exec(self, script: str):
        self._chan = self._start(script)
        return self._chan

    def _exit(self, chan, ok=(0,)) -> None:
        """Wait for the program; raise with what it said if it failed."""
        until = time.monotonic() + 300
        while not chan.exit_status_ready():
            self._check()
            if chan.closed or time.monotonic() > until:
                raise OSError("the connection was lost")
            time.sleep(0.02)
        code = chan.recv_exit_status()
        said = chan.recv_stderr(2000).decode("utf-8", "replace").strip() if chan.recv_stderr_ready() else ""
        self._release(chan)
        if code not in ok:
            raise OSError(said.split("\n")[0] or f"the host could not unpack or read it (exit {code})")

    def _release(self, chan) -> None:
        self._chan = None
        chan.close()

    def _can_compress(self) -> bool:
        if self._tools is None:
            chan = None
            try:
                chan = self._exec("command -v gzip >/dev/null && command -v tar >/dev/null && echo yes")
                chan.settimeout(8)
                self._tools = chan.recv(100).strip() == b"yes"
            except Exception:
                self._check()
                self._tools = False
            finally:
                if chan is not None:
                    self._release(chan)
        return self._tools

    @staticmethod
    def _shrinks(data: bytes) -> bool:
        return bool(data) and len(zlib.compress(data, 1)) < 0.9 * len(data)

    # ---- up
    def _drop_up(self, path: str) -> str:
        """To the terminal's folder, or the home folder if that can't be written.
        An existing file is never replaced."""
        home = self.sftp.normalize(".")
        if self.folder.startswith("~"):
            self.folder = home + self.folder[1:]
        elif self.folder == "?":
            self.folder = ""
        last: Optional[Exception] = None
        for folder in dict.fromkeys([self.folder or home, home]):
            before = self.sent, self.total
            try:
                return self.put(path, posixpath.join(folder, remote_name(path)))
            except (PermissionError, FileNotFoundError) as exc:
                if getattr(exc, "local", False) or exc.filename:      # it is the file here
                    raise
                last = exc
                if folder != home:
                    self.refused = folder
                self.sent, self.total = before
        raise last or OSError("upload failed")

    def put(self, src: str, dest: str, replace: bool = False) -> str:
        """Upload a file or folder as `dest`. When that exists it becomes
        name-1, or is replaced if asked (files only)."""
        self.name = remote_name(src)
        try:
            folders, files = self._scan(src)
        except OSError as exc:
            exc.local = True
            raise
        size = sum(f[2] for f in files)
        self.total += size
        parent, name = posixpath.split(dest)
        parent = self.sftp.normalize(parent or ".")
        dest = posixpath.join(parent, name)
        temp = posixpath.join(parent, f".{name[:80]}.{uuid.uuid4().hex[:8]}.part")
        made: List[Tuple[str, bool]] = []
        try:
            if folders:
                self.sftp.mkdir(temp)
                made.append((temp, True))
                if (size >= LARGE or len(files) >= MANY) and self._can_compress():
                    self._put_tar(folders, files, temp)
                else:
                    for rel in folders[1:]:
                        self.sftp.mkdir(posixpath.join(temp, rel))
                        made.append((posixpath.join(temp, rel), True))
                    for path, rel, _size in files:
                        self._put_file(path, posixpath.join(temp, rel), made)
            else:
                self._put_file(src, temp, made, size)
            return self._rename_remote(temp, dest, replace and not folders)
        except BaseException:
            self._clean_remote(temp, made)
            raise

    def _scan(self, path: str):
        if not os.path.isdir(path):
            with open(path, "rb"):
                pass                 # fail now if it can't be read
            return [], [(path, "", os.path.getsize(path))]
        folders, files = [""], []
        for base, dirs, names in os.walk(path):
            self._check()
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
            rel = os.path.relpath(base, path).replace(os.sep, "/")
            rel = "" if rel == "." else rel + "/"
            folders += [rel + d for d in dirs]
            for n in names:
                full = os.path.join(base, n)
                if not os.path.islink(full):
                    files.append((full, rel + n, os.path.getsize(full)))
        return folders, files

    def _put_file(self, src: str, dest: str, made: list, size: int = 0) -> None:
        done = 0
        with open(src, "rb") as local:
            squeeze = False
            if size >= LARGE:
                squeeze = self._shrinks(local.read(SAMPLE)) and self._can_compress()
                local.seek(0)
            remote = self.sftp.open(dest, "wb")
            made.append((dest, False))
            if squeeze:
                remote.close()
                self.compressed = True
                chan = self._exec(f"exec gzip -dc > {shlex.quote(dest)}")
                pack = zlib.compressobj(3, zlib.DEFLATED, GZIP)
                while True:
                    self._check()
                    data = local.read(4 * CHUNK)
                    if not data:
                        break
                    self._feed(chan, pack.compress(data))
                    done += len(data)
                    self.sent += len(data)
                self._feed(chan, pack.flush())
                chan.shutdown_write()
                self._exit(chan)
            else:
                try:
                    remote.set_pipelined(True)
                    while True:
                        self._check()
                        data = local.read(CHUNK)
                        if not data:
                            break
                        remote.write(data)
                        done += len(data)
                        self.sent += len(data)
                        self.wire += len(data)
                finally:
                    remote.close()
        arrived = self.sftp.stat(dest).st_size
        if arrived != done:
            raise OSError(f"only {human(arrived)} of {human(done)} arrived; is the disk full?")

    def _feed(self, chan, data: bytes) -> None:
        if data:
            chan.sendall(data)
            self.wire += len(data)

    def _put_tar(self, folders, files, temp: str) -> None:
        self.compressed = True
        chan = self._exec(f"exec tar -xzof - -C {shlex.quote(temp)}")
        with open(max(files, key=lambda f: f[2])[0], "rb") as fh:
            level = 3 if self._shrinks(fh.read(SAMPLE)) else 0
        pack = zlib.compressobj(level, zlib.DEFLATED, GZIP)
        job = self

        class Out:
            def write(self, data):
                job._check()
                job._feed(chan, pack.compress(data))
                return len(data)

        class Counted:
            def __init__(self, fh):
                self.fh = fh

            def read(self, n=-1):
                data = self.fh.read(n)
                job.sent += len(data)
                return data

        try:
            with tarfile.open(fileobj=Out(), mode="w|", format=tarfile.GNU_FORMAT, bufsize=4 * CHUNK) as tar:
                for rel in folders[1:]:
                    info = tarfile.TarInfo(rel)
                    info.type, info.mode = tarfile.DIRTYPE, 0o755
                    tar.addfile(info)
                for path, rel, _size in files:
                    with open(path, "rb") as fh:
                        st = os.fstat(fh.fileno())
                        info = tarfile.TarInfo(rel)
                        info.size, info.mtime = st.st_size, int(st.st_mtime)
                        info.mode = 0o644 if os.name == "nt" else st.st_mode & 0o777
                        tar.addfile(info, Counted(fh))
            self._feed(chan, pack.flush())
            chan.shutdown_write()
        except OSError:
            self._check()
            if chan.exit_status_ready():
                self._exit(chan)     # says why the host stopped listening
            raise
        self._exit(chan)

    def _rename_remote(self, temp: str, dest: str, replace: bool) -> str:
        if replace:
            try:
                dest = self.sftp.normalize(dest)     # keep a link, change its target
                old = self.sftp.stat(dest)
            except OSError:
                old = None
            if old is not None:
                for keep in (lambda: self.sftp.chmod(temp, stat.S_IMODE(old.st_mode)),
                             lambda: self.sftp.chown(temp, old.st_uid, old.st_gid)):
                    try:
                        keep()
                    except Exception:
                        pass
                try:
                    self.sftp.posix_rename(temp, dest)
                except OSError:
                    self.sftp.remove(dest)
                    self.sftp.rename(temp, dest)
                return dest
        stem, ext = posixpath.splitext(dest)
        for n in range(1000):
            final = f"{stem}-{n}{ext}" if n else dest
            try:
                self.sftp.lstat(final)
            except FileNotFoundError:
                self.sftp.rename(temp, final)
                return final
        raise OSError(f"too many files named {posixpath.basename(dest)}")

    def _clean_remote(self, temp: str, made: list) -> None:
        """Remove what this transfer created, and only that."""
        if not made:
            return
        if self.compressed:
            try:                     # tar's files are not in the list; the name is ours alone
                chan = self._start(f"rm -rf -- {shlex.quote(temp)}")
                chan.settimeout(30)
                chan.recv(1)
                chan.close()
                return
            except Exception:
                pass
        for path, is_dir in reversed(made):
            try:
                (self.sftp.rmdir if is_dir else self.sftp.remove)(path)
            except Exception:
                pass

    # ---- down
    def get(self, src: str, folder: str, name: str = "", replace: bool = False) -> str:
        """Download a file or folder into a local folder. When the name is taken
        it becomes "name (1)", or is replaced if asked (files only)."""
        self.name = remote_name(src)
        name = local_name(name or posixpath.basename(src.rstrip("/")) or "root")
        src = self.sftp.normalize(src)
        info = self.sftp.stat(src)
        is_dir = stat.S_ISDIR(info.st_mode)
        if not is_dir and not stat.S_ISREG(info.st_mode):
            raise OSError(f"{self.name} is not a regular file")
        os.makedirs(folder, exist_ok=True)
        temp = os.path.join(folder, f".{name[:80]}.{uuid.uuid4().hex[:8]}.part")
        try:
            if is_dir:
                os.mkdir(_long(temp))
                if self._can_compress():
                    self._get_tar(src, temp)
                else:
                    self._get_tree(src, temp)
            else:
                self.total += info.st_size
                self._get_file(src, temp, info.st_size)
            return self._rename_local(temp, os.path.join(folder, name), replace and not is_dir)
        except BaseException:
            if is_dir:
                shutil.rmtree(_long(temp), ignore_errors=True)
            elif os.path.exists(_long(temp)):
                os.remove(_long(temp))
            raise

    def _get_file(self, src: str, dest: str, size: int) -> None:
        done = 0
        with open(_long(dest), "xb") as local, self.sftp.open(src, "rb") as remote:
            if size >= LARGE and self._shrinks(remote.read(SAMPLE)) and self._can_compress():
                self.compressed = True
                chan = self._exec(f"exec gzip -1 -c < {shlex.quote(src)}")
                stream = _Unpacked(self, chan)
                while True:
                    data = stream.read(4 * CHUNK)
                    if not data:
                        break
                    local.write(data)
                    done += len(data)
                self._exit(chan)
            else:
                remote.seek(0)
                remote.prefetch(size, 64)
                while done < size:
                    self._check()
                    data = remote.read(min(CHUNK, size - done))
                    if not data:
                        break
                    local.write(data)
                    done += len(data)
                    self.sent += len(data)
                    self.wire += len(data)
        if done < size:              # more is fine: a log grows while it is read
            raise OSError(f"only {human(done)} of {human(size)} arrived")

    def _get_tree(self, src: str, dest: str) -> None:
        found, todo = [], [(src, dest)]
        while todo:
            remote, local = todo.pop()
            for item in self.sftp.listdir_attr(remote):
                self._check()
                path, target = posixpath.join(remote, item.filename), self._free(local, item.filename)
                if stat.S_ISDIR(item.st_mode or 0):
                    os.mkdir(_long(target))
                    todo.append((path, target))
                elif stat.S_ISREG(item.st_mode or 0):
                    open(_long(target), "xb").close()        # reserves the name
                    found.append((path, target, item.st_size))
        self.total += sum(f[2] for f in found)
        for path, target, size in found:
            os.remove(_long(target))
            self._get_file(path, target, size)

    @staticmethod
    def _free(folder: str, name: str) -> str:
        """Two names on the host can be the same one on Windows (a.txt, A.txt)."""
        name = local_name(name)
        stem, ext = os.path.splitext(name)
        n, path = 0, os.path.join(folder, name)
        while os.path.lexists(_long(path)):
            n += 1
            path = os.path.join(folder, f"{stem} ({n}){ext}")
        return path

    def _get_tar(self, src: str, dest: str) -> None:
        self.compressed = True
        chan = self._exec(f"du -sk {shlex.quote(src)} 2>/dev/null")
        try:
            self.total += int((chan.recv(200).split() or [b"0"])[0]) * 1024      # an estimate
        except ValueError:
            pass
        self._release(chan)
        chan = self._exec(f"cd {shlex.quote(src)} && tar -cf - . | gzip -1")
        dirs = {"": dest}
        # The archive comes from the host, so nothing in it is trusted: only
        # plain files and folders are created, and every name is made safe.
        stream = _Unpacked(self, chan)
        with tarfile.open(fileobj=stream, mode="r|", bufsize=4 * CHUNK) as tar:
            for item in tar:
                parts = [p for p in item.name.split("/") if p not in ("", ".")]
                if not parts or not (item.isdir() or item.isreg()):
                    continue
                parent = dest
                for i in range(1, len(parts) + item.isdir()):
                    key = "/".join(parts[:i])
                    if key not in dirs:
                        dirs[key] = self._free(parent, parts[i - 1])
                        os.mkdir(_long(dirs[key]))
                    parent = dirs[key]
                if item.isreg():
                    with open(_long(self._free(parent, parts[-1])), "xb") as local:
                        shutil.copyfileobj(tar.extractfile(item), local, 4 * CHUNK)
        while stream.read(4 * CHUNK):
            pass                     # padding after the archive
        said = chan.recv_stderr(2000).decode("utf-8", "replace").strip() if chan.recv_stderr_ready() else ""
        self._exit(chan)
        problems = [line for line in said.split("\n") if "ermission denied" in line or "annot open" in line]
        if problems:
            raise OSError(f"some files can't be read: {problems[0][:200]}")

    @staticmethod
    def _rename_local(temp: str, dest: str, replace: bool) -> str:
        if replace and os.path.isfile(_long(dest)):
            os.replace(_long(temp), _long(dest))
            return dest
        final = Transfer._free(*os.path.split(dest))
        os.rename(_long(temp), _long(final))
        return final


class _Unpacked:
    """Reads a gzip stream from a channel as the original bytes."""

    def __init__(self, job: Transfer, chan):
        self.job, self.chan = job, chan
        self.unpack = zlib.decompressobj(GZIP)
        self.buffer = b""
        self.ended = False

    def read(self, n: int) -> bytes:
        out = []
        need = n
        while need > 0:
            if self.buffer:
                piece, self.buffer = self.buffer[:need], self.buffer[need:]
                out.append(piece)
                need -= len(piece)
                continue
            if self.ended:
                break
            self.job._check()
            tail = self.unpack.unconsumed_tail
            if not tail:
                tail = self.chan.recv(CHUNK)
                self.job.wire += len(tail)
            if not tail:
                self.ended = True
                if not self.unpack.eof:
                    self.job._check()
                    self.job._exit(self.chan)        # says why, if the host said so
                    raise OSError("the connection ended early")
                break
            try:
                self.buffer = self.unpack.decompress(tail, 1 << 20)
            except zlib.error as exc:
                raise OSError(f"damaged data from the host: {exc}")
        data = b"".join(out)
        self.job.sent += len(data)
        return data
