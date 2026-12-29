"""A tiny SSH server (paramiko) used for end-to-end tests and demos.

Run it, then connect with the "Test SSH server" profile (demo / s3cret):

    python tools/ssh_test_server.py --port 2222
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import threading

import paramiko


HOST_KEY = os.path.join(os.path.dirname(__file__), "demo_host_key")
SFTP_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sftp_root")


class SandboxSFTP(paramiko.SFTPServerInterface):
    """Minimal SFTP server confined to SFTP_ROOT (the demo user's "home")."""

    def __init__(self, server, *args, **kwargs):
        super().__init__(server, *args, **kwargs)
        os.makedirs(SFTP_ROOT, exist_ok=True)

    def _real(self, path: str) -> str:
        path = (path or "/").replace("\\", "/")
        if path.startswith("~"):
            path = path[1:]
        full = os.path.realpath(os.path.join(SFTP_ROOT, path.lstrip("/")))
        root = os.path.realpath(SFTP_ROOT)
        if full != root and not full.startswith(root + os.sep):
            raise PermissionError(path)
        return full

    @staticmethod
    def _err(exc):
        return paramiko.SFTPServer.convert_errno(getattr(exc, "errno", None) or 13)

    def canonicalize(self, path):
        real = self._real(path)
        rel = os.path.relpath(real, os.path.realpath(SFTP_ROOT)).replace(os.sep, "/")
        return "/" if rel == "." else "/" + rel

    def list_folder(self, path):
        try:
            real = self._real(path)
            out = []
            for name in os.listdir(real):
                attr = paramiko.SFTPAttributes.from_stat(os.stat(os.path.join(real, name)))
                attr.filename = name
                out.append(attr)
            return out
        except OSError as exc:
            return self._err(exc)

    def stat(self, path):
        try:
            return paramiko.SFTPAttributes.from_stat(os.stat(self._real(path)))
        except OSError as exc:
            return self._err(exc)

    lstat = stat

    def open(self, path, flags, attr):
        try:
            real = self._real(path)
            fd = os.open(real, flags | getattr(os, "O_BINARY", 0), 0o644)
            mode = "ab" if flags & os.O_APPEND else ("r+b" if flags & (os.O_WRONLY | os.O_RDWR) else "rb")
            if flags & os.O_WRONLY and not flags & os.O_APPEND:
                mode = "wb"
            fobj = os.fdopen(fd, mode)
        except OSError as exc:
            return self._err(exc)
        handle = paramiko.SFTPHandle(flags)
        handle.filename = real
        handle.readfile = fobj
        handle.writefile = fobj
        return handle

    def remove(self, path):
        try:
            os.remove(self._real(path))
            return paramiko.SFTP_OK
        except OSError as exc:
            return self._err(exc)

    def rename(self, old, new):
        try:
            os.replace(self._real(old), self._real(new))
            return paramiko.SFTP_OK
        except OSError as exc:
            return self._err(exc)

    posix_rename = rename

    def mkdir(self, path, attr):
        try:
            os.mkdir(self._real(path))
            return paramiko.SFTP_OK
        except OSError as exc:
            return self._err(exc)

    def rmdir(self, path):
        try:
            os.rmdir(self._real(path))
            return paramiko.SFTP_OK
        except OSError as exc:
            return self._err(exc)

    def chattr(self, path, attr):
        return paramiko.SFTP_OK


def load_host_key() -> paramiko.RSAKey:
    if os.path.exists(HOST_KEY):
        return paramiko.RSAKey.from_private_key_file(HOST_KEY)
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(HOST_KEY)
    return key


class DemoServer(paramiko.ServerInterface):
    def __init__(self, user: str = "demo", password: str = "s3cret"):
        self.USER = user
        self.PASSWORD = password

    def get_allowed_auths(self, username: str) -> str:
        return "password"

    def check_auth_password(self, username: str, password: str) -> int:
        if username == self.USER and password == self.PASSWORD:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind: str, chanid: int) -> int:
        return paramiko.OPEN_SUCCEEDED

    def check_channel_pty_request(self, channel, *args) -> bool:
        return True

    def check_channel_shell_request(self, channel) -> bool:
        return True

    def check_channel_window_change_request(self, channel, width, height) -> bool:
        return True


def run_shell(channel) -> None:
    channel.sendall(b"\x1b[1;38;5;75mdemo ssh server\x1b[0m  (paramiko, no real OS shell)\r\n")
    channel.sendall("\x1b[38;5;120m› \x1b[0m".encode("utf-8"))
    line = ""
    while True:
        try:
            data = channel.recv(1024)
        except Exception:
            break
        if not data:
            break
        for ch in data.decode("utf-8", "replace"):
            if ch == "\r" or ch == "\n":
                cmd = line.strip()
                channel.sendall(b"\r\n")
                if cmd:
                    channel.sendall(handle_command(cmd).encode("utf-8"))
                line = ""
                channel.sendall("\x1b[38;5;120m› \x1b[0m".encode("utf-8"))
            elif ch == "\x7f":
                if line:
                    line = line[:-1]
                    channel.sendall(b"\x08 \x08")
            else:
                line += ch
                channel.sendall(ch.encode("utf-8"))
    channel.close()


def handle_command(cmd: str) -> str:
    parts = cmd.split()
    head = parts[0].lower()
    if head in ("id", "whoami"):
        return f"demo (uid=1000)  cwd={os.getcwd()}\r\n"
    if head in ("pwd",):
        return os.getcwd() + "\r\n"
    if head in ("ls", "dir"):
        return "\r\n".join(sorted(os.listdir("."))) + "\r\n"
    if head == "uname":
        return f"{'Linux-emulated' if '-a' in cmd else 'demo'}\r\n"
    if head == "uptime":
        return " 09:41:02 up 3 days, load average: 0.14, 0.08, 0.05\r\n"
    if head == "echo":
        return " ".join(parts[1:]) + "\r\n"
    if head in ("exit", "quit"):
        return "\x1b[38;5;203mbye\r\n"
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=10)
        return (proc.stdout or "") + (proc.stderr or "")
    except Exception as exc:
        return f"{exc}\r\n"


def handle_client(client, key, user: str, password: str) -> None:
    """One SSH connection per thread, so a test handshake never blocks a session."""
    srv = DemoServer(user, password)
    try:
        transport = paramiko.Transport(client)
        transport.add_server_key(key)
        transport.set_subsystem_handler("sftp", paramiko.SFTPServer, SandboxSFTP)
        transport.start_server(server=srv)
        channel = transport.accept(20)
        if channel is not None:
            run_shell(channel)
        transport.close()
    except Exception as exc:
        print(f"connection error: {exc}", file=sys.stderr)


def serve(port: int = 2222, user: str = "demo", password: str = "s3cret") -> None:
    key = load_host_key()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(8)
    print(f"demo SSH server listening on 127.0.0.1:{port} (user={user})")
    while True:
        client, addr = sock.accept()
        threading.Thread(target=handle_client,
                         args=(client, key, user, password), daemon=True).start()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=2222)
    parser.add_argument("--user", default="demo")
    parser.add_argument("--password", default="s3cret")
    parser.add_argument("--sftp-root", default=SFTP_ROOT,
                        help="folder served over SFTP as the user's home")
    args = parser.parse_args()
    SFTP_ROOT = os.path.abspath(args.sftp_root)
    try:
        serve(args.port, args.user, args.password)
    except KeyboardInterrupt:
        print("stopped")
