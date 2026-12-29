"""Session backends.

`SSHSession` talks to a real SSH server through paramiko and drives an
interactive shell channel. `LocalSession` is a dependency-free local shell so
the terminal can be exercised (and demoed) without a network. Both expose the
same interface used by the UI:

    connect(password=None) -> (ok, message)
    send(text)             -> write to the shell
    drain()                -> bytes received since the last drain (never None)
    resize(rows, cols)
    close()
"""
from __future__ import annotations

import codecs
import locale
import os
import queue
import socket
import subprocess
import sys
import threading
import time
from typing import Optional, Tuple

try:
    import paramiko
except ImportError:  # pragma: no cover - the app needs it, tests report it
    paramiko = None

from . import theme


def build_ssh_command(profile) -> str:
    parts = ["ssh"]
    if profile.port and profile.port != 22:
        parts.append(f"-p {profile.port}")
    if profile.key_path:
        parts.append(f"-i {profile.key_path!r}")
    if profile.extra_args:
        parts.append(profile.extra_args)
    target = f"{profile.user}@{profile.host}" if profile.user else profile.host
    parts.append(target)
    return " ".join(parts)


class BaseSession:
    kind = "session"

    def __init__(self, profile, log_path: Optional[str] = None):
        self.profile = profile
        self.out: "queue.Queue[bytes]" = queue.Queue()
        self.alive = False
        self.error = ""
        self.latency_ms: Optional[int] = None
        self.connected_at: Optional[float] = None
        self.log_path = log_path
        self._log = None
        self._lock = threading.Lock()

    # ---------------------------------------------------------- transport api --
    def drain(self) -> bytes:
        chunks = []
        while True:
            try:
                chunks.append(self.out.get_nowait())
            except queue.Empty:
                break
        return b"".join(chunks)

    def _emit(self, text: str) -> None:
        self.out.put(text.encode("utf-8"))

    def _log_bytes(self, data: bytes) -> None:
        if self._log:
            try:
                self._log.write(data)
                self._log.flush()
            except Exception:
                pass

    def _open_log(self) -> None:
        if not self.log_path or self._log:
            return
        try:
            os.makedirs(os.path.dirname(self.log_path) or ".", exist_ok=True)
            self._log = open(self.log_path, "wb")
        except OSError:
            self._log = None

    def resize(self, rows: int, cols: int) -> None:
        pass

    def close(self) -> None:
        self.alive = False

    def uptime(self) -> str:
        if not self.connected_at:
            return "-"
        secs = int(time.time() - self.connected_at)
        if secs < 60:
            return f"{secs}s"
        if secs < 3600:
            return f"{secs // 60}m {secs % 60}s"
        return f"{secs // 3600}h {secs % 3600 // 60}m"


class SSHSession(BaseSession):
    kind = "ssh"

    def __init__(self, profile, log_path: Optional[str] = None, known_hosts: str = ""):
        super().__init__(profile, log_path)
        self.known_hosts = known_hosts
        self.client = None
        self.channel = None
        self.reader: Optional[threading.Thread] = None
        self.host_key = ""
        self._tx: "queue.Queue[Optional[bytes]]" = queue.Queue()

    def connect(self, password: Optional[str] = None) -> Tuple[bool, str]:
        if paramiko is None:
            return False, "paramiko is not installed (pip install paramiko)"
        if not self.profile.host:
            return False, "profile has no host"
        try:
            port = int(self.profile.port or 22)
        except (TypeError, ValueError):
            return False, f"invalid port {self.profile.port!r}"
        if not 1 <= port <= 65535:
            return False, f"port {port} out of range (1-65535)"
        host, user = self.profile.host, self.profile.user
        try:
            started = time.perf_counter()
            sock = socket.create_connection((host, port), timeout=10)
            self.latency_ms = int((time.perf_counter() - started) * 1000)
            sock.close()
        except OSError as exc:
            self.error = f"TCP connect failed: {exc}"
            return False, self.error

        client = paramiko.SSHClient()
        if self.known_hosts and os.path.exists(self.known_hosts):
            try:
                client.load_host_keys(self.known_hosts)
            except Exception:
                pass
        known = bool(self.known_hosts) and client.get_host_keys().lookup(host)
        client.set_missing_host_key_policy(
            paramiko.RejectPolicy() if known else paramiko.AutoAddPolicy()
        )

        kwargs = {"hostname": host, "port": port, "timeout": 12}
        if user:
            kwargs["username"] = user
        if self.profile.key_path:
            kwargs["key_filename"] = os.path.expanduser(self.profile.key_path)
        secret = password if password is not None else (self.profile.password or "")
        if secret:
            kwargs["password"] = secret
        if not user and not secret and not self.profile.key_path:
            kwargs["allow_agent"] = True
            kwargs["look_for_keys"] = True

        try:
            client.connect(**kwargs)
        except paramiko.BadHostKeyException:
            client.close()
            self.error = f"host key mismatch for {host}:{port} (possible MITM)"
            return False, self.error
        except paramiko.AuthenticationException as exc:
            client.close()
            self.error = f"authentication failed for {user or '(no user)'}@{host}: {exc}"
            return False, self.error
        except Exception as exc:
            client.close()
            self.error = f"{type(exc).__name__}: {exc}"
            return False, self.error

        self.client = client
        try:
            transport = client.get_transport()
            key = transport.get_remote_server_key() if transport else None
            if key is not None:
                self.host_key = key.get_base64()[:24]
            if transport:
                transport.set_keepalive(30)      # long quiet commands keep the link up
        except Exception:
            pass
        if self.known_hosts:
            try:
                os.makedirs(os.path.dirname(self.known_hosts) or ".", exist_ok=True)
                client.save_host_keys(self.known_hosts)
            except Exception:
                pass

        try:
            channel = client.invoke_shell(term="xterm-256color", width=100, height=30)
        except Exception as exc:
            self.close()
            self.error = f"shell open failed: {exc}"
            return False, self.error
        self.channel = channel
        self._open_log()
        self.alive = True
        self.connected_at = time.time()

        def reader() -> None:
            while True:
                try:
                    data = channel.recv(4096)
                except Exception:
                    break
                if not data:
                    break
                self._log_bytes(data)
                self.out.put(data)
            self.alive = False
            self.out.put(b"\x1b[0m\r\n\x1b[38;5;245m[session closed]\x1b[0m\r\n")

        self.reader = threading.Thread(target=reader, daemon=True, name=f"ssh-{self.profile.name}")
        self.reader.start()
        threading.Thread(target=self._writer, args=(channel,), daemon=True,
                         name=f"ssh-tx-{self.profile.name}").start()
        return True, f"connected to {host}:{port} in {self.latency_ms} ms"

    def send(self, text: str) -> None:
        """Queue text for the shell. A writer thread delivers it, so a large
        paste neither blocks the UI nor gets cut off."""
        if not (self.channel and self.alive):
            return
        data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
        if data == b"\x03":
            # Ctrl+C overtakes input that has not been sent yet
            try:
                while True:
                    self._tx.get_nowait()
            except queue.Empty:
                pass
        self._tx.put(data)

    def _writer(self, channel) -> None:
        while True:
            data = self._tx.get()
            if data is None:
                return
            view = memoryview(data)
            try:
                while view:
                    # Channel.send() takes at most one packet (about 32 KB) and
                    # returns how much it took; the rest has to be sent again
                    sent = channel.send(bytes(view[:16384]))
                    if not sent:
                        raise OSError("channel closed")
                    view = view[sent:]
            except Exception as exc:
                if self.alive:
                    self.error = f"send failed: {exc}"
                    self.alive = False
                return

    def resize(self, rows: int, cols: int) -> None:
        if self.channel and self.alive:
            try:
                self.channel.resize(cols, rows)
            except Exception:
                pass

    def close(self) -> None:
        self.alive = False
        self._tx.put(None)
        if self.channel:
            try:
                self.channel.close()
            except Exception:
                pass
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
        if self._log:
            try:
                self._log.close()
            except Exception:
                pass
            self._log = None


class LocalSession(BaseSession):
    """A small line-editing local shell: handy for demos and offline use.

    Keystrokes are echoed and collected into a line (Backspace, Ctrl+U and
    Ctrl+C edit it); Enter runs the line. Built-ins answer immediately; other
    commands run on a worker thread so a slow command never freezes the UI.
    """

    kind = "local"
    BUILTINS = {"cd", "pwd", "echo", "ls", "dir", "help", "exit", "clear", "whoami", "date", "env"}

    def __init__(self, profile, log_path: Optional[str] = None):
        super().__init__(profile, log_path)
        self.cwd = os.path.expanduser(profile.work_dir or os.getcwd())
        if not os.path.isdir(self.cwd):
            self.cwd = os.getcwd()
        self._line = ""
        self._busy = False
        self._esc = ""
        self._ahead = ""             # typed or pasted while a command runs
        self._proc: Optional[subprocess.Popen] = None
        self._io = threading.RLock()

    @property
    def busy(self) -> bool:
        with self._io:
            return self._busy or bool(self._ahead)

    def _emit(self, text: str) -> None:
        data = text.encode("utf-8")
        self._log_bytes(data)
        self.out.put(data)

    def connect(self, password: Optional[str] = None) -> Tuple[bool, str]:
        self._open_log()
        self.latency_ms = 0
        self.alive = True
        self.connected_at = time.time()
        self._emit(f"\x1b[1;38;5;75mlocal shell\x1b[0m  \x1b[38;5;245mcwd: {self.cwd}\x1b[0m\r\n")
        self._emit("\x1b[38;5;245mtype 'help' for built-ins; other commands run through the system shell\x1b[0m\r\n")
        self._prompt()
        return True, "local shell ready"

    def _prompt(self) -> None:
        self._emit(f"\x1b[38;5;75m{os.path.basename(self.cwd) or self.cwd}\x1b[0m\x1b[38;5;120m \u203a \x1b[0m")

    def send(self, text: str) -> None:
        with self._io:
            self._input(text)

    def _input(self, text: str) -> None:
        for ch in text:
            if not self.alive:
                return
            if self._esc:
                # swallow escape sequences (arrows, function keys, paste brackets)
                self._esc += ch
                if len(self._esc) > 2 and (ch.isalpha() or ch == "~"):
                    self._esc = ""
                elif len(self._esc) == 2 and ch not in "[O":
                    self._esc = ""
                continue
            if ch == "\x1b":
                self._esc = ch
                continue
            if self._busy:
                if ch == "\x03":
                    self._ahead = ""
                    self._emit("^C\r\n")
                    self._kill()
                else:
                    self._ahead += ch        # runs after the current command
                continue
            if ch in "\r\n":
                line, self._line = self._line, ""
                self._emit("\r\n")
                self._execute(line.strip())
            elif ch in ("\x7f", "\x08"):
                if self._line:
                    self._line = self._line[:-1]
                    self._emit("\b \b")
            elif ch == "\x03":
                self._line = ""
                self._emit("^C\r\n")
                self._prompt()
            elif ch == "\x15":                       # Ctrl+U
                self._emit("\b \b" * len(self._line))
                self._line = ""
            elif ch == "\x04":
                if not self._line:
                    self._emit("\r\n[session closed]\r\n")
                    self.alive = False
                    return
            elif ch == "\x0c":                       # Ctrl+L
                self._emit("\x1b[2J\x1b[H")
                self._prompt()
                self._emit(self._line)
            elif ch == "\t":
                continue
            elif ch >= " ":
                self._line += ch
                self._emit(ch)

    def _execute(self, line: str) -> None:
        if not line:
            self._prompt()
            return
        parts = line.split()
        cmd = parts[0].lower()
        if cmd in self.BUILTINS or cmd in ("quit", "logout"):
            self._run(line)
            if self.alive:
                self._prompt()
            return
        self._busy = True

        def worker() -> None:
            try:
                self._run(line)
            finally:
                with self._io:
                    self._busy = False
                    if self.alive:
                        self._prompt()
                        ahead, self._ahead = self._ahead, ""
                        self._input(ahead)

        threading.Thread(target=worker, daemon=True, name="local-cmd").start()

    def _run(self, line: str) -> None:
        parts = line.split()
        cmd = parts[0].lower() if parts else ""
        if cmd in ("exit", "quit", "logout"):
            self._emit("[session closed]\r\n")
            self.alive = False
            return
        if cmd == "cd":
            target = line.split(None, 1)[1].strip().strip('"') if len(parts) > 1 else os.path.expanduser("~")
            new = os.path.abspath(os.path.join(self.cwd, os.path.expanduser(target)))
            if os.path.isdir(new):
                self.cwd = new
            else:
                self._emit(f"\x1b[38;5;203mcd: no such directory: {target}\x1b[0m\r\n")
            return
        if cmd == "pwd":
            self._emit(self.cwd + "\r\n")
            return
        if cmd == "clear":
            self._emit("\x1b[2J\x1b[3J\x1b[H")
            return
        if cmd == "help":
            self._emit("built-ins: " + ", ".join(sorted(self.BUILTINS)) + "\r\n")
            return
        if cmd == "echo":
            self._emit(line[4:].strip() + "\r\n")
            return
        if cmd == "whoami":
            self._emit(os.environ.get("USERNAME") or os.environ.get("USER") or "user")
            self._emit("\r\n")
            return
        if cmd == "date":
            self._emit(time.strftime("%a %b %d %H:%M:%S %Y") + "\r\n")
            return
        if cmd == "env":
            for key in sorted(os.environ)[:60]:
                self._emit(f"{key}={os.environ[key]}\r\n")
            return
        if cmd in ("ls", "dir"):
            try:
                entries = sorted(os.listdir(self.cwd), key=str.lower)
            except OSError as exc:
                self._emit(f"{exc}\r\n")
                return
            for entry in entries:
                if os.path.isdir(os.path.join(self.cwd, entry)):
                    self._emit(f"\x1b[38;5;75m{entry}/\x1b[0m\r\n")
                else:
                    self._emit(entry + "\r\n")
            return
        extra = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                 else {"start_new_session": True})
        try:
            proc = subprocess.Popen(line, shell=True, cwd=self.cwd, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **extra)
        except Exception as exc:
            self._emit(f"\x1b[38;5;203m{exc}\x1b[0m\r\n")
            return
        self._proc = proc
        decoder = codecs.getincrementaldecoder(locale.getpreferredencoding(False))("replace")
        last = "\n"
        while True:
            chunk = proc.stdout.read1(8192)
            text = decoder.decode(chunk, final=not chunk)
            if text:
                last = text[-1]
                self._emit(text.replace("\r\n", "\n").replace("\n", "\r\n"))
            if not chunk:
                break
        proc.stdout.close()
        code = proc.wait()
        self._proc = None
        if last != "\n":
            self._emit("\r\n")
        if code:
            self._emit(f"\x1b[38;5;203mexit status {code}\x1b[0m\r\n")

    def _kill(self) -> None:
        """Stop the running command and everything it started."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.Popen(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                os.killpg(proc.pid, 2)
        except OSError:
            pass

    def close(self) -> None:
        self.alive = False
        self._kill()
        if self._log:
            try:
                self._log.close()
            except Exception:
                pass
            self._log = None


def make_session(profile, log_path: Optional[str] = None, known_hosts: str = "") -> BaseSession:
    if profile.type == "local":
        return LocalSession(profile, log_path)
    return SSHSession(profile, log_path, known_hosts)
