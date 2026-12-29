"""AI assistant: OpenAI-compatible client, terminal tools and the agent loop.

Works with any server that implements the OpenAI Chat Completions API
(`POST {base_url}/chat/completions` with `tools`), e.g. OpenAI, Azure-style
gateways, OpenRouter, LiteLLM, vLLM, LM Studio or Ollama's /v1 endpoint.
Standard library only: urllib + json, streamed over server-sent events.

The agent runs on a worker thread. Every tool touches Tk state through
`app.call_main()`, which executes on the UI thread and hands the result back.
"""
from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import re
import shutil
import ssl
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Callable, Dict, List, Optional, Tuple

from . import paste as pasting
from .transfer import Cancelled as TransferCancelled
from .transfer import Transfer
from .vterm import looks_like_prompt

MAX_TOOL_CHARS = 14000


class AIError(Exception):
    def __init__(self, message: str, ssl_failure: bool = False, overflow: bool = False):
        super().__init__(message)
        self.ssl_failure = ssl_failure
        self.overflow = overflow          # the conversation no longer fits the model


class StepLimit(AIError):
    pass


_NOT_CHAT = ("embed", "whisper", "tts", "dall-e", "rerank", "moderation", "transcribe")


def pick_model(names: List[str]) -> Optional[str]:
    """Best guess at a chat model from a /models list."""
    chat = [n for n in names if not any(k in n.lower() for k in _NOT_CHAT)]
    # hosted providers list everything they have: take the newest general model
    for family in (r"claude-opus-(\d+)(?:-(\d{1,2}))?$", r"gpt-(\d+)(?:\.(\d+))?$"):
        found = [(int(m[1]), int(m[2] or 0), n) for n in chat for m in [re.match(family, n)] if m]
        if found:
            return max(found)[2]
    return (chat or names or [None])[0]


def _unreachable(exc: urllib.error.URLError) -> AIError:
    reason = exc.reason
    if isinstance(reason, ssl.SSLCertVerificationError) or "CERTIFICATE_VERIFY_FAILED" in str(reason):
        return AIError("The server's TLS certificate is not trusted (self-signed?). If you trust "
                       "this server, turn off \"Verify TLS certificate\" in Settings → AI "
                       "assistant.", ssl_failure=True)
    return AIError(f"Cannot reach the API: {reason}")


class Cancelled(Exception):
    pass


_OVERFLOW = re.compile(r"context.{0,20}(length|window|size|limit)|n_ctx|too many tokens|"
                       r"maximum.{0,30}(tokens|length)|(prompt|input|request).{0,20}too (long|large)|"
                       r"exceed.{0,40}(context|tokens)", re.I)

# Ways to ask for an answer without a reasoning phase. There is no standard
# parameter, so each server gets the variants it may know, first one accepted
# wins. The empty one is the last resort: reasoning is then only hidden.
_KWARGS = {"chat_template_kwargs": {"enable_thinking": False, "thinking": False}}
_NO_THINKING = {
    "api.anthropic.com": [{"thinking": {"type": "disabled"}}, {}],
    "openai.com": [{"reasoning_effort": "none"}, {"reasoning_effort": "minimal"}, {}],
    "openrouter.ai": [{"reasoning": {"enabled": False}}, {}],
    "": [{**_KWARGS, "reasoning_effort": "none"}, _KWARGS, {"reasoning_effort": "none"},
         {"thinking": {"type": "disabled"}}, {}],
}
_no_thinking_choice: Dict[Tuple[str, str], int] = {}


class ThinkSplitter:
    """Separates a leading <think>…</think> block from the visible reply while
    it streams. Tags later in the text are left alone (they may be quoted)."""

    def __init__(self):
        self.state = "start"            # start | inside | text
        self.buf = ""

    def feed(self, text: str, final: bool = False) -> Tuple[str, str]:
        """Returns (visible, reasoning) for this piece of text."""
        if self.state == "text":
            return text, ""
        self.buf += text
        thought = ""
        if self.state == "start":
            head = self.buf.lstrip()
            if head.startswith("<think>"):
                self.state, self.buf = "inside", head[7:]
            elif not final and "<think>".startswith(head):
                return "", ""                       # could still become the tag
            else:
                self.state, out, self.buf = "text", self.buf, ""
                return out, ""
        end = self.buf.find("</think>")
        if end >= 0:
            thought, rest = self.buf[:end], self.buf[end + 8:].lstrip()
            self.state, self.buf = "text", ""
            return rest, thought
        keep = 0 if final else 7                    # the end tag may be split
        cut = max(0, len(self.buf) - keep)
        thought, self.buf = self.buf[:cut], self.buf[cut:]
        return "", thought


# name: (base URL, page where a key is made)
PROVIDERS = {
    "Custom": ("", ""),
    "OpenAI (ChatGPT)": ("https://api.openai.com/v1", "https://platform.openai.com/api-keys"),
    "Anthropic (Claude)": ("https://api.anthropic.com/v1", "https://platform.claude.com/settings/keys"),
    "Google Gemini": ("https://generativelanguage.googleapis.com/v1beta/openai",
                      "https://aistudio.google.com/apikey"),
    "OpenRouter": ("https://openrouter.ai/api/v1", "https://openrouter.ai/settings/keys"),
    "Ollama (this computer)": ("http://localhost:11434/v1", ""),
    "LM Studio (this computer)": ("http://localhost:1234/v1", ""),
}


def provider_for(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    return next((name for name, (url, _key) in PROVIDERS.items() if url and url == base), "Custom")


def endpoint(base: str, path: str) -> str:
    base = (base or "").strip().rstrip("/")
    if not base:
        raise AIError("No API URL configured — open Settings → AI assistant.")
    for suffix in ("/chat/completions", "/models"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base + path


def _http_error(exc: urllib.error.HTTPError) -> AIError:
    try:
        body = exc.read().decode("utf-8", errors="replace")
    except Exception:
        body = ""
    message = body[:500]
    try:
        data = json.loads(body)
        err = data.get("error", data)
        message = err.get("message", message) if isinstance(err, dict) else str(err)
    except Exception:
        pass
    return AIError(f"HTTP {exc.code}: {message or exc.reason}",
                   overflow=exc.code == 413 or bool(_OVERFLOW.search(str(message))))


class AIClient:
    def __init__(self, base_url: str, api_key: str, model: str, timeout: int = 180,
                 verify_ssl: bool = True, thinking: bool = True):
        self.base_url = base_url
        self.thinking = thinking
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self._resp = None

    @classmethod
    def from_settings(cls, s: dict) -> "AIClient":
        return cls(s.get("ai_base_url", ""), s.get("ai_api_key", ""), s.get("ai_model", ""),
                   verify_ssl=bool(s.get("ai_verify_ssl", True)),
                   thinking=bool(s.get("ai_thinking", True)))

    def _open(self, req, timeout):
        ctx = None
        if req.full_url.lower().startswith("https") and not self.verify_ssl:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return urllib.request.urlopen(req, timeout=timeout, context=ctx)

    def resolve_model(self) -> str:
        """Use the configured model, or detect one from the server."""
        if not self.model:
            names = self.list_models()
            found = pick_model(names)
            if not found:
                raise AIError("The server lists no models — type a model name in Settings → AI assistant.")
            self.model = found
        return self.model

    def _headers(self, stream: bool = False) -> Dict[str, str]:
        headers = {"Content-Type": "application/json", "User-Agent": "ssh-terminal-studio"}
        if stream:
            headers["Accept"] = "text/event-stream"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def abort(self) -> None:
        resp = self._resp
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

    def list_models(self) -> List[str]:
        headers = self._headers()
        if self.api_key and urllib.parse.urlsplit(self.base_url).hostname == "api.anthropic.com":
            # the model list is part of the native API, which has its own headers
            del headers["Authorization"]
            headers.update({"x-api-key": self.api_key, "anthropic-version": "2023-06-01"})
        req = urllib.request.Request(endpoint(self.base_url, "/models"), headers=headers)
        try:
            with self._open(req, 20) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            raise _http_error(exc)
        except urllib.error.URLError as exc:
            raise _unreachable(exc)
        except (OSError, ValueError) as exc:
            raise AIError(f"Bad response from {endpoint(self.base_url, '/models')}: {exc}")
        items = data.get("data", data.get("models", [])) if isinstance(data, dict) else data
        names = []
        for item in items or []:
            name = item.get("id") or item.get("name") if isinstance(item, dict) else str(item)
            if name:
                names.append(name)
        return sorted(set(names), key=str.lower)

    def _post_chat(self, body: dict):
        """Open the completion request. With thinking off, tries this server's
        ways of saying so until one is accepted, and remembers it."""
        host = self.base_url.lower()
        variants = [{}] if self.thinking else next(v for k, v in _NO_THINKING.items() if k in host)
        key = (self.base_url, self.model)
        first = 0 if self.thinking else min(_no_thinking_choice.get(key, 0), len(variants) - 1)
        for i in range(first, len(variants)):
            req = urllib.request.Request(endpoint(self.base_url, "/chat/completions"),
                                         data=json.dumps({**body, **variants[i]}).encode("utf-8"),
                                         headers=self._headers(stream=True), method="POST")
            try:
                resp = self._open(req, self.timeout)
            except urllib.error.HTTPError as exc:
                error = _http_error(exc)
                if exc.code in (400, 422) and not error.overflow and i + 1 < len(variants):
                    continue
                raise error
            except urllib.error.URLError as exc:
                raise _unreachable(exc)
            except OSError as exc:
                raise AIError(f"Connection lost: {exc}")
            if not self.thinking:
                _no_thinking_choice[key] = i
            return resp

    def chat(self, messages: List[dict], tools: Optional[List[dict]] = None,
             on_text: Optional[Callable[[str], None]] = None,
             cancel: Optional[threading.Event] = None,
             on_thinking: Optional[Callable[[str], None]] = None) -> dict:
        """One completion. Streams text through on_text and returns the full
        assistant message (content + tool_calls). Reasoning goes to on_thinking
        and is never part of the message."""
        self.resolve_model()
        body = {"model": self.model, "messages": messages, "stream": True}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        resp = self._post_chat(body)
        self._resp = resp
        splitter = ThinkSplitter()
        content: List[str] = []

        def take(text: str, final: bool = False) -> None:
            visible, thought = splitter.feed(text, final)
            if visible:
                content.append(visible)
                if on_text:
                    on_text(visible)
            if thought and on_thinking:
                on_thinking(thought)
        try:
            ctype = resp.headers.get("Content-Type", "")
            if "event-stream" not in ctype:
                # server ignored "stream": plain JSON response
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                if data.get("error"):
                    raise self._body_error(data["error"])
                msg = data["choices"][0]["message"]
                take(msg.get("content") or "", final=True)
                return self._finish("".join(content), msg.get("tool_calls") or [])
            calls: Dict[int, dict] = {}
            for raw in resp:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except ValueError:
                    continue
                if chunk.get("error"):
                    raise self._body_error(chunk["error"])
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or choices[0].get("message") or {}
                thought = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(thought, str) and thought and on_thinking:
                    on_thinking(thought)
                if delta.get("content"):
                    take(delta["content"])
                for tc in delta.get("tool_calls") or []:
                    idx = tc.get("index", len(calls))
                    slot = calls.setdefault(idx, {"id": "", "type": "function",
                                                  "function": {"name": "", "arguments": ""}})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        slot["function"]["name"] += fn["name"]
                    args = fn.get("arguments")
                    if isinstance(args, dict):
                        args = json.dumps(args)
                    if args:
                        slot["function"]["arguments"] += args
            take("", final=True)
            return self._finish("".join(content), [calls[i] for i in sorted(calls)])
        except (OSError, ValueError, AttributeError) as exc:
            if cancel is not None and cancel.is_set():
                raise Cancelled()
            raise AIError(f"Connection lost: {exc}")
        finally:
            self._resp = None
            try:
                resp.close()
            except Exception:
                pass

    @staticmethod
    def _body_error(err) -> AIError:
        text = str(err.get("message", err) if isinstance(err, dict) else err)
        return AIError(text, overflow=bool(_OVERFLOW.search(text)))

    @staticmethod
    def _finish(content: Optional[str], calls: List[dict]) -> dict:
        # some chat templates open the reasoning block in the prompt, so only
        # its end shows up in the reply
        if content and "</think>" in content and "<think>" not in content \
                and "`</think>" not in content:
            content = content.rsplit("</think>", 1)[1].lstrip()
        msg: dict = {"role": "assistant", "content": content or ""}
        clean = []
        for i, call in enumerate(calls):
            fn = call.get("function") or {}
            if not fn.get("name"):
                continue
            clean.append({"id": call.get("id") or f"call_{i}_{int(time.time() * 1000)}",
                          "type": "function",
                          "function": {"name": fn["name"], "arguments": fn.get("arguments") or "{}"}})
        if clean:
            msg["tool_calls"] = clean
        return msg


# ------------------------------------------------------------------ tool schema --
def _fn(name: str, description: str, properties: dict, required: Optional[List[str]] = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required or []}}}


_SID = {"type": "string", "description": "Session id from list_sessions (or the tab/profile "
                                        "name). Omit to stay in the session you used last; "
                                        "at first that is the tab the user has open."}

TOOLS = [
    _fn("list_profiles", "List saved connection profiles (servers) the user can connect to.", {}),
    _fn("list_sessions", "List open terminal sessions (tabs) with their state.", {}),
    _fn("open_session", "Open a new terminal session (tab) for a saved profile and wait until "
                        "it is connected. Returns the session id and the first screen.",
        {"profile": {"type": "string", "description": "Profile name or id"}}, ["profile"]),
    _fn("read_terminal", "Read what is on a session's screen, or the recent scrollback history.",
        {"session_id": _SID,
         "lines": {"type": "integer", "description": "How many lines (default 60, max 400)"},
         "scrollback": {"type": "boolean", "description": "Include history above the screen"}}),
    _fn("run_command", "Run a shell command in a session, wait until it has finished and return "
                       "its output. Several lines are entered as one block. The result says if it "
                       "completed, is still running, or waits for input. Fails if the terminal is "
                       "still busy with something else.",
        {"command": {"type": "string"}, "session_id": _SID,
         "timeout": {"type": "integer", "description": "Seconds to wait (default 60, max 3600); "
                                                       "the command keeps running after that"}},
        ["command"]),
    _fn("run_script", "Run a whole script in a session: it is copied to a temporary file on the "
                      "host, run there, and removed. Returns output and exit status. Best for "
                      "anything longer than a few lines, or with heredocs, quotes or loops.",
        {"script": {"type": "string"}, "session_id": _SID,
         "interpreter": {"type": "string", "description": "default bash; e.g. sh, python3"},
         "args": {"type": "string", "description": "Arguments, as typed on the command line"},
         "timeout": {"type": "integer", "description": "Seconds to wait (default 300, max 3600)"}},
        ["script"]),
    _fn("wait_for", "Wait until the program running in a session finishes, or until some text shows "
                    "up in its output. Use after run_command reports it is still running, or while "
                    "the user types a password. Never use sleep for this.",
        {"text": {"type": "string", "description": "Optional text (or regular expression) to wait for"},
         "session_id": _SID,
         "timeout": {"type": "integer", "description": "Seconds (default 300, max 3600)"}}),
    _fn("send_input", "Type raw text into a session (e.g. answers to prompts). Does not press "
                      "Enter unless press_enter is true. Returns the screen afterwards.",
        {"text": {"type": "string"}, "session_id": _SID, "press_enter": {"type": "boolean"}},
        ["text"]),
    _fn("send_keys", "Press special keys in a session, e.g. ['ctrl+c'], ['q'], ['esc', ':wq', 'enter'], "
                     "['up','enter']. Names: enter, tab, esc, backspace, space, up, down, left, right, "
                     "home, end, pgup, pgdn, delete, f1-f12, ctrl+<letter>; anything else is typed.",
        {"keys": {"type": "array", "items": {"type": "string"}}, "session_id": _SID}, ["keys"]),
    _fn("focus_session", "Bring a session's tab to the front for the user.", {"session_id": _SID}),
    _fn("disconnect_session", "Disconnect a session but keep its tab and scrollback.", {"session_id": _SID}),
    _fn("reconnect_session", "Reconnect a disconnected session in its existing tab.", {"session_id": _SID}),
    _fn("close_session", "Close a session's tab.", {"session_id": _SID}),
    _fn("upload_file", "Copy a file or a whole folder from this computer to the session's host. "
                       "Creates missing folders; large ones are compressed on the way. An existing "
                       "file is replaced; a folder whose name is taken gets a new name (see \"to\").",
        {"local_path": {"type": "string", "description": "Path on this computer"},
         "remote_path": {"type": "string", "description": "Destination path on the host "
                                                          "(file path, or a folder ending in /). "
                                                          "~ is the remote home."},
         "session_id": _SID}, ["local_path", "remote_path"]),
    _fn("write_remote_file", "Create or overwrite a text file on the session's host with the given "
                             "content (e.g. a fixed config or a new script). By default an existing "
                             "file is backed up to <path>.bak first.",
        {"remote_path": {"type": "string"}, "content": {"type": "string"},
         "backup": {"type": "boolean", "description": "Keep <path>.bak (default true)"},
         "executable": {"type": "boolean", "description": "chmod +x after writing"},
         "session_id": _SID}, ["remote_path", "content"]),
    _fn("read_remote_file", "Read a text file from the session's host (no pager issues).",
        {"remote_path": {"type": "string"},
         "max_bytes": {"type": "integer", "description": "default 20000"},
         "session_id": _SID}, ["remote_path"]),
    _fn("download_file", "Copy a file or a whole folder from the session's host to this computer. "
                         "Large ones are compressed on the way. An existing file is replaced; a "
                         "folder whose name is taken gets a new name (see \"to\").",
        {"remote_path": {"type": "string"},
         "local_path": {"type": "string", "description": "Destination on this computer (file or folder)"},
         "session_id": _SID}, ["remote_path", "local_path"]),
    _fn("list_local_files", "List files in a folder on this computer (to find files to upload).",
        {"path": {"type": "string", "description": "Folder; default the user's home"},
         "pattern": {"type": "string", "description": "Glob such as *.conf (default *)"},
         "recursive": {"type": "boolean"}}),
    _fn("read_local_file", "Read a text file on this computer.",
        {"path": {"type": "string"}, "max_bytes": {"type": "integer"}}, ["path"]),
    _fn("create_profile", "Save a new connection profile.",
        {"name": {"type": "string"}, "host": {"type": "string"}, "port": {"type": "integer"},
         "user": {"type": "string"}, "type": {"type": "string", "enum": ["ssh", "local"]},
         "auth": {"type": "string", "enum": ["agent", "password", "key"]},
         "password": {"type": "string"}, "key_path": {"type": "string"},
         "tags": {"type": "array", "items": {"type": "string"}}}, ["name"]),
]

# tools that change something: these need the user's approval unless auto-run is on
MUTATING = {"open_session", "run_command", "run_script", "send_input", "send_keys", "disconnect_session",
            "reconnect_session", "close_session", "create_profile", "upload_file",
            "write_remote_file", "download_file"}

# tools that work inside one session
IN_SESSION = {t["function"]["name"] for t in TOOLS
              if "session_id" in t["function"]["parameters"]["properties"]}

# Commands worth a second look. Only a safety net for "auto": it recognises the
# usual destructive commands, it cannot understand every script.
_RISKY = re.compile(r"""(?ix)
    \brm\s+(?:-\S+\s+)*(?:-\w*[rf]|--recursive|--force)
  | \bfind\b[^\n]*\s-(?:delete|exec\s+rm)\b
  | \b(?:mkfs(?:\.\w+)?|wipefs|fdisk|sfdisk|sgdisk|parted|shred|blkdiscard|lvremove|vgremove)\b
  | \bdd\b[^\n;|]*\bof= | >\s*/dev/(?:sd|nvme|vd|hd|xvd|mmcblk) | \btruncate\s+-
  | (?:^|[;&|(]\s*|\bsudo\s+)(?:shutdown|reboot|poweroff|halt)\b | \binit\s+[06]\b
  | \bsystemctl\b[^\n;|]*\s(?:stop|restart|disable|mask|isolate|reboot|poweroff|halt|kill)\b
  | \bservice\s+\S+\s+(?:stop|restart)\b
  | \bip6?tables\b(?!\s+-[LSn]) | \bufw\s+(?!status) | \bnft\s+(?!list) | \bfirewall-cmd\b[^\n]*--(?:add|remove|reload|set)
  | \b(?:drop|truncate)\s+(?:table|database|schema|index|user)\b | \bdelete\s+from\b
  | \b(?:userdel|groupdel|visudo|killall|pkill)\b | \bkill\s+-(?!0\b|l\b)
  | (?:^|[;&|]\s*|\bsudo\s+)passwd\b | \bcrontab\s+-r\b
  | \bchmod\s+(?:-\S+\s+)*-\w*R | \bchown\s+(?:-\S+\s+)*-\w*R
  | \b(?:apt|apt-get|yum|dnf|zypper|snap|apk)\b[^\n;|]*\s(?:remove|purge|autoremove|erase|del)\b | \bpacman\s+-R
  | \bgit\s+(?:push\b[^\n;|]*(?:--force|\s-f\b)|reset\s+--hard|clean\s+-)
  | \bdocker\b[^\n;|]*\s(?:prune|rm|rmi|kill|stop|down)\b | \bkubectl\s+(?:delete|drain)\b | \bterraform\s+destroy\b
  | \b(?:curl|wget)\b[^\n;]*\|\s*(?:sudo\s+)?(?:ba|z|da|k)?sh\b | :\(\)\s*\{
  | \b(?:del|erase|rd|rmdir)\s+/[sqf]\b | \bformat\s+[a-z]: | \bRemove-Item\b | \bStop-(?:Service|Computer|Process)\b
""")


def is_risky(name: str, args: dict) -> bool:
    if name == "send_keys":
        keys = args.get("keys") or []
        text = " ".join(map(str, keys if isinstance(keys, list) else [keys]))
    else:
        text = str(args.get({"run_command": "command", "run_script": "script",
                             "send_input": "text"}.get(name, ""), ""))
    return bool(_RISKY.search(text))


MAX_READ = 200_000

_KEYS = {"enter": "\r", "return": "\r", "tab": "\t", "esc": "\x1b", "escape": "\x1b",
         "backspace": "\x7f", "space": " ", "delete": "\x1b[3~", "del": "\x1b[3~",
         "pgup": "\x1b[5~", "pageup": "\x1b[5~", "pgdn": "\x1b[6~", "pagedown": "\x1b[6~",
         "insert": "\x1b[2~", "shift+tab": "\x1b[Z",
         "f1": "\x1bOP", "f2": "\x1bOQ", "f3": "\x1bOR", "f4": "\x1bOS", "f5": "\x1b[15~",
         "f6": "\x1b[17~", "f7": "\x1b[18~", "f8": "\x1b[19~", "f9": "\x1b[20~",
         "f10": "\x1b[21~", "f11": "\x1b[23~", "f12": "\x1b[24~"}


_OSC = re.compile(r"\x1b[\]PX^_].*?(?:\x07|\x1b\\)", re.S)
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x9b[0-?]*[ -/]*[@-~]")
_ESC = re.compile(r"\x1b[()*+\-./#%].|\x1b.")
_CTRL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_CONTINUATION = re.compile(r"^(?:[a-z]+(?: [a-z]+)*)?> ?$")
_ASKS = re.compile(r"(?i)(?:password|passphrase|passcode|\by(?:es)?/no?\b|\[y|\(y|press |continue|select)"
                   r"|[:?\]]\s*$")


def clean_output(raw: bytes) -> str:
    """Terminal output as plain text: no escape sequences, and progress lines
    reduced to what was left standing."""
    text = raw.decode("utf-8", errors="replace")
    text = _OSC.sub("", text)
    text = re.sub(r"\x1b\[(\d*)C", lambda m: " " * min(200, int(m.group(1) or 1)), text)
    text = _ESC.sub("", _CSI.sub("", text))
    out = []
    for line in text.split("\n"):
        parts = [p for p in line.rstrip("\r").split("\r") if p]
        line = parts[-1] if parts else ""
        while "\b" in line:
            shorter = re.sub(r"[^\b]\x08|^\x08+", "", line)
            if shorter == line:
                break
            line = shorter
        out.append(_CTRL_CHARS.sub("", line).rstrip())
    return "\n".join(out)


def clip_middle(text: str, limit: int = 10000) -> str:
    """Keep the beginning and the end of long output."""
    if len(text) <= limit:
        return text
    head = limit * 3 // 10
    tail = limit - head
    return (f"{text[:head]}\n… [{len(text) - limit} characters left out here; read_terminal with "
            f"scrollback shows more] …\n{text[-tail:]}")


class OutputTap:
    """Collects the bytes a session prints while a command runs."""
    HEAD, TAIL = 200_000, 800_000

    def __init__(self):
        self.head, self.tail, self.total = bytearray(), bytearray(), 0

    def __call__(self, data: bytes) -> None:
        self.total += len(data)
        room = self.HEAD - len(self.head)
        if room > 0:
            self.head += data[:room]
            data = data[room:]
        self.tail += data
        if len(self.tail) > 2 * self.TAIL:
            del self.tail[:-self.TAIL]

    def raw(self) -> bytes:
        return bytes(self.head) + bytes(self.tail)


class TerminalTools:
    """Executes assistant tool calls against the running App."""

    def __init__(self, app, agent: Optional["Agent"] = None):
        self.app = app
        self.agent = agent
        # the session this agent works in. Kept here rather than following the
        # active tab, so clicking another tab can't redirect its commands
        self.current: Optional[str] = None

    # helpers ----------------------------------------------------------------
    def _main(self, fn, timeout: float = 30.0):
        return self.app.call_main(fn, timeout=timeout)

    def _tab(self, session_id: Optional[str]) -> dict:
        app = self.app
        if not session_id:
            if self.current is None and self.agent is not None and self.agent.parent is not None:
                raise AIError("open your own session with open_session first")
            tab = next((t for t in app.tabs if t["id"] == (self.current or app.active)), None)
            if tab is None:
                raise AIError("the session you were working in was closed; call list_sessions and "
                              "pass a session_id" if self.current else
                              "there is no open session; use open_session first")
            return tab
        want = str(session_id).strip().lower()
        for t in app.tabs:
            if t["id"].lower() == want:
                return t
        matches = [t for t in app.tabs if t["name"].lower() == want]
        live = [t for t in matches if t["session"].alive]
        if live or matches:
            return (live or matches)[-1]
        raise AIError(f"no session {session_id!r}; call list_sessions")

    def _profile(self, ref: str):
        store = self.app.store
        p = store.get(ref)
        if p:
            return p
        want = (ref or "").strip().lower()
        exact = [p for p in store.profiles if p.name.lower() == want]
        if exact:
            return exact[0]
        partial = [p for p in store.profiles if want and want in p.name.lower()]
        if len(partial) == 1:
            return partial[0]
        raise AIError(f"no profile matching {ref!r}; call list_profiles")

    def _screen_text(self, tab_id: str, lines: int = 60, scrollback: bool = False) -> dict:
        term = self.app.terminals.get(tab_id)
        if term is None:
            raise AIError("session has no terminal")
        s = term.screen
        rows = [("".join(c[0] for c in row)).rstrip() for row in s.buffer()]
        if scrollback and not s.in_alt():
            history = [("".join(c[0] for c in row)).rstrip() for row in s.scrollback]
            rows = history + rows
        while rows and not rows[-1]:
            rows.pop()
        lines = max(1, min(400, int(lines or 60)))
        text = "\n".join(rows[-lines:])
        return {"text": text, "cursor": {"row": s.cy + 1, "col": s.cx + 1},
                "full_screen_app": s.in_alt(), "size": f"{s.cols}x{s.rows}"}

    def _use(self, session_id: Optional[str]) -> dict:
        """Resolve a session and make it the one this agent works in."""
        tab = self._main(lambda: self._tab(session_id))
        self.current = tab["id"]
        return tab

    def _cancelled(self) -> bool:
        return self.agent is not None and self.agent.cancel.is_set()

    def _pause(self, seconds: float) -> None:
        if self._cancelled():
            raise Cancelled()
        time.sleep(seconds)

    def _wait_quiet(self, tab_id: str, since: float, timeout: float, quiet: float = 0.9) -> bool:
        """Wait until the session stops printing; True if it went quiet in time."""
        deadline = time.monotonic() + timeout
        self._pause(0.25)
        while time.monotonic() < deadline:
            term = self.app.terminals.get(tab_id)
            if term is None or not term.session.alive:
                return True
            last = max(term.screen.last_write, since)
            now = time.monotonic()
            if now - last >= quiet and now - since >= 0.5:
                return True
            self._pause(0.1)
        return False

    def _snapshot(self, tab_id: str) -> dict:
        """What the terminal looks like before a command (Tk thread)."""
        term = self.app.terminals.get(tab_id)
        if term is None:
            raise AIError("the session was closed")
        s = term.screen
        return {"state": term.shell_state(), "line": s.cursor_line(), "prompts": s.prompt_count,
                "bracketed": s.bracketed_paste, "typed": bool(term._typed.strip())}

    def _wait_done(self, tab_id: str, before: dict, tap: OutputTap, timeout: float,
                   pattern: Optional["re.Pattern"] = None) -> str:
        """Wait for a running command. Returns done | input (it asks something) |
        more (the shell wants the rest of an unfinished line) | app (a program
        took over the screen) | match | closed | running (timed out).

        A shell that uses bracketed paste announces every prompt, which is exact.
        Without that, a quiet terminal whose cursor sits behind something that
        reads like a prompt counts as finished. Silence alone never does."""
        started = time.monotonic()
        while True:
            term = self.app.terminals.get(tab_id)
            if term is None or not term.session.alive:
                return "closed"
            s = term.screen
            now = time.monotonic()
            quiet = now - max(s.last_write, started)
            line = s.cursor_line()
            busy = getattr(term.session, "busy", None)
            if pattern is not None and pattern.search(clean_output(tap.raw())):
                return "match"
            if busy is not None:
                if not busy and quiet >= 0.2 and now - started >= 0.3 and term.session.out.empty():
                    return "done"
            elif s.in_alt():
                if quiet >= 0.9:
                    return "app"
            elif s.bracketed_paste and s.prompt_count > before["prompts"]:
                if quiet >= 0.15:             # let the prompt itself arrive
                    if s.app_drawing:
                        return "app"
                    more = _CONTINUATION.match(line) and line != before["line"]
                    return "more" if more else "done"
            elif tap.total and quiet >= 0.9:
                shell = looks_like_prompt(line) or \
                    (line and line == before["line"] and before["state"] == "unknown")
                if shell and quiet >= (1.5 if before["prompts"] else 0.9):
                    return "more" if _CONTINUATION.match(line) and line != before["line"] else "done"
                if quiet >= 1.5 and line != before["line"] and _ASKS.search(line):
                    return "input"
            if now - started >= timeout:
                return "running"
            self._pause(0.06)

    def _send(self, tab: dict, send: Callable, label: str) -> None:
        """Call send(terminal) on the Tk thread, with the live screen in view."""
        def go():
            term = self.app.terminals.get(tab["id"])
            if term is None or not tab["session"].alive:
                raise AIError(f"session {tab['name']} is not connected")
            if term.pending_paste is not None:
                raise AIError("the user has a paste waiting at this prompt; ask them to run or "
                              "discard it first")
            if term.screen.offset:
                term.screen.scroll(-term.screen.offset)
            term.clear_selection()
            term.show_toast(f"Assistant: {label}"[:60])
            send(term)
        self._main(go)

    @staticmethod
    def _enter_command(term, command: str, before: dict) -> None:
        """Type a command and press Enter so that it arrives exactly as written."""
        session = term.session
        local = getattr(session, "kind", "") == "local"
        if (before["bracketed"] or before["typed"]) and not local:
            session.send("\x05\x15")          # clear anything half-typed at the prompt
        special = "\n" in command or "\t" in command
        term._typed = ""
        if not special or local:
            session.send(command.replace("\n", "\r") + "\r")
        elif before["bracketed"]:
            fold = pasting.label(command, verb="Assistant pasted") if pasting.is_large(command) else ""
            term.insert_text(command, enter=True, fold=fold)
        else:
            prompt = before["line"].strip()
            if "@" in prompt or prompt in ("#", "$", "%", "/ #", "/ $") or prompt[-1:] in ("$", "%"):
                # An older Unix shell. In a { group } it reads every line before
                # running any, so a command can't swallow the lines after it.
                # Ctrl+V keeps tabs from triggering completion.
                command = "{\n" + command + "\n}"
                command = command.replace("\t", "\x16\t")
            session.send(command.replace("\n", "\r") + "\r")

    def _run(self, tab: dict, command: str, timeout: float, label: str) -> dict:
        """Enter a command at the prompt, wait for it and collect its output."""
        tid = tab["id"]
        before = self._main(lambda: self._snapshot(tid))
        if before["state"] == "busy":
            raise AIError(f"the terminal is still busy with the previous command (last line: "
                          f"{before['line'][-120:]!r}). Nothing was typed. Use wait_for to let it "
                          "finish, send_input to answer it, or send_keys ['ctrl+c'] to stop it.")
        if before["state"] == "app":
            raise AIError("an interactive program is open in this terminal, not a shell prompt. "
                          "Nothing was typed. Look with read_terminal, then drive it with "
                          "send_input / send_keys, or quit it first.")
        tap = OutputTap()

        def send(term):
            term.taps.append(tap)
            self._enter_command(term, command, before)
        try:
            self._send(tab, send, label)
            outcome = self._wait_done(tid, before, tap, timeout)
        finally:
            term = self.app.terminals.get(tid)
            if term is not None and tap in term.taps:
                term.taps.remove(tap)
        return self._report(tab, outcome, tap, before, command)

    def _report(self, tab: dict, outcome: str, tap: OutputTap, before: dict, command: str = "") -> dict:
        raw = tap.raw()
        end = raw.rfind(b"\x1b[?2004h") if outcome in ("done", "more") else -1
        accepted = raw.find(b"\x1b[?2004l") if command else -1
        if accepted >= 0:
            # exactly what was printed between accepting the line and the next prompt
            output = clean_output(raw[accepted + 8:end if end > accepted else len(raw)]).strip("\n")
        else:
            lines = clean_output(raw[:end] if end >= 0 else raw).strip("\n").split("\n")
            if command and lines and lines[0].strip().endswith(command.split("\n")[0].strip()[-60:]):
                lines = lines[1:]
            if outcome == "done" and lines and looks_like_prompt(lines[-1] + " ") \
                    and lines[-1].strip() == before["line"].strip():
                lines = lines[:-1]
            output = "\n".join(lines).strip("\n")
        line = self._main(lambda: self._screen_line(tab["id"]))
        result = {"session": tab["name"], "session_id": tab["id"], "completed": outcome == "done"}
        if outcome == "running":
            result["note"] = ("still running when the wait ended. Call wait_for to keep waiting, or "
                              "send_keys ['ctrl+c'] to stop it. Do not type another command yet.")
        elif outcome == "input":
            result["waiting_for_input"] = line[-200:]
            result["note"] = ("the program seems to be waiting for an answer. Reply with send_input. "
                              "For a password, ask the user to type it in the terminal and call wait_for.")
        elif outcome == "more":
            result["note"] = ("the shell is waiting for the rest of the command (an open quote, "
                              "heredoc or block). Press send_keys ['ctrl+c'] and send it again.")
        elif outcome == "app":
            output = self._main(lambda: self._screen_text(tab["id"], 60))["text"]
            result["note"] = "an interactive program is open; output is the current screen"
        elif outcome == "closed":
            result["note"] = "the session was disconnected"
        elif outcome == "match":
            result["matched"] = True
        result["output"] = clip_middle(output)
        return result

    def _screen_line(self, tab_id: str) -> str:
        term = self.app.terminals.get(tab_id)
        return term.screen.cursor_line().strip() if term is not None else ""

    # files ------------------------------------------------------------------
    @staticmethod
    def _local(path: str) -> str:
        path = os.path.expandvars(os.path.expanduser((path or "~").strip().strip('"')))
        if not os.path.isabs(path):
            path = os.path.join(os.path.expanduser("~"), path)
        return os.path.abspath(path)

    def _target(self, session_id):
        """(tab, kind): kind is 'ssh' (SFTP available) or 'local'."""
        tab = self._use(session_id)
        sess = tab["session"]
        if not sess.alive:
            raise AIError(f"session {tab['id']} is not connected")
        kind = getattr(sess, "kind", "")
        if kind == "ssh":
            if getattr(sess, "client", None) is None:
                raise AIError("the SSH connection is not ready")
            return tab, "ssh"
        if kind == "local":
            return tab, "local"
        raise AIError(f"file transfer is not supported for {kind or 'this'} sessions")

    def _sftp(self, tab):
        try:
            return tab["session"].client.open_sftp()
        except Exception as exc:
            raise AIError(f"the host does not offer SFTP ({exc}); fall back to write via run_command")

    @staticmethod
    def _rpath(sftp, path: str) -> str:
        path = (path or "").strip()
        if not path:
            raise AIError("remote_path is empty")
        if path == "~" or path.startswith("~/"):
            home = sftp.normalize(".")
            path = posixpath.join(home, path[2:]) if len(path) > 1 else home
        return path

    @staticmethod
    def _rmkdirs(sftp, folder: str) -> None:
        parts, cur = [p for p in folder.split("/") if p], "/" if folder.startswith("/") else ""
        for part in parts:
            cur = posixpath.join(cur, part) if cur else part
            try:
                sftp.stat(cur)
            except IOError:
                sftp.mkdir(cur)

    def _local_dest(self, tab, path: str) -> str:
        base = getattr(tab["session"], "cwd", os.path.expanduser("~"))
        path = os.path.expanduser(path.strip())
        return os.path.abspath(path if os.path.isabs(path) else os.path.join(base, path))

    def _progress(self, tab, text: str) -> None:
        def go():
            term = self.app.terminals.get(tab["id"])
            if term is not None:
                term.show_toast(text[:60])
        try:
            self._main(go, timeout=5)
        except Exception:
            pass

    @staticmethod
    def _copy_local(src: str, dest: str) -> dict:
        """Both ends are this computer."""
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if os.path.isdir(src):
            if os.path.exists(dest):
                raise AIError(f"{dest} already exists")
            shutil.copytree(src, dest)
        else:
            shutil.copyfile(src, dest)
        return {"ok": True, "to": dest}

    def _transfer(self, tab, kind: str, work: Callable[[Transfer], str]) -> dict:
        """Run a transfer with the progress card in the session's terminal."""
        job = Transfer(tab["session"].client, kind, tab["session"].profile.host, stopped=self._cancelled)
        term = self.app.terminals.get(tab["id"])
        if term is not None:
            self.app._post(self.app.drops.watch, term, job)
        try:
            to = job.single(lambda: work(job))
        except TransferCancelled:
            if self._cancelled():
                raise Cancelled()
            raise AIError("the user cancelled the transfer")
        except OSError as exc:
            raise AIError(f"cannot {'upload' if kind == 'up' else 'download'}: {exc}")
        finally:
            if term is not None:
                self.app._post(self.app.drops.report, term, job)
        return {"ok": True, "to": to, "bytes": job.sent, "compressed": job.compressed}

    def upload_file(self, local_path: str, remote_path: str, session_id: Optional[str] = None):
        src = self._local(local_path)
        if not os.path.exists(src):
            raise AIError(f"no such local file: {src}")
        tab, kind = self._target(session_id)
        name = os.path.basename(src)
        if kind == "local":
            dest = self._local_dest(tab, remote_path)
            if remote_path.endswith(("/", "\\")) or os.path.isdir(dest):
                dest = os.path.join(dest, name)
            return {"uploaded": src, **self._copy_local(src, dest)}

        def work(job: Transfer) -> str:
            dest, there = self._rpath(job.sftp, remote_path), None
            try:
                there = job.sftp.stat(dest)
            except IOError:
                pass
            if remote_path.endswith("/") or (there is not None and stat.S_ISDIR(there.st_mode)):
                dest = posixpath.join(dest, name)
            if posixpath.dirname(dest):
                self._rmkdirs(job.sftp, posixpath.dirname(dest))
            return job.put(src, dest, replace=True)
        return {"uploaded": src, **self._transfer(tab, "up", work)}

    def write_remote_file(self, remote_path: str, content: str, backup: bool = True,
                          executable: bool = False, session_id: Optional[str] = None):
        data = (content or "").encode("utf-8")
        tab, kind = self._target(session_id)
        backed_up = None
        if kind == "local":
            dest = self._local_dest(tab, remote_path)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            if backup and os.path.exists(dest):
                backed_up = dest + ".bak"
                shutil.copyfile(dest, backed_up)
            with open(dest, "wb") as fh:
                fh.write(data)
            return {"ok": True, "path": dest, "bytes": len(data), "backup": backed_up}
        sftp = self._sftp(tab)
        try:
            dest = self._rpath(sftp, remote_path)
            folder = posixpath.dirname(dest)
            if folder:
                self._rmkdirs(sftp, folder)
            mode = None
            try:
                st = sftp.stat(dest)
                mode = st.st_mode & 0o777
                if backup:
                    backed_up = dest + ".bak"
                    with sftp.open(dest, "rb") as old, sftp.open(backed_up, "wb") as bak:
                        bak.write(old.read())
            except IOError:
                pass
            with sftp.open(dest, "wb") as fh:
                fh.write(data)
            if executable:
                sftp.chmod(dest, (mode or 0o644) | 0o111)
            elif mode is not None:
                sftp.chmod(dest, mode)
        finally:
            sftp.close()
        self._progress(tab, f"Assistant: wrote {posixpath.basename(dest)}")
        return {"ok": True, "path": dest, "bytes": len(data), "backup": backed_up}

    def read_remote_file(self, remote_path: str, max_bytes: int = 20000,
                         session_id: Optional[str] = None):
        limit = max(1, min(MAX_READ, int(max_bytes or 20000)))
        tab, kind = self._target(session_id)
        if kind == "local":
            return self.read_local_file(self._local_dest(tab, remote_path), limit)
        sftp = self._sftp(tab)
        try:
            path = self._rpath(sftp, remote_path)
            size = sftp.stat(path).st_size
            with sftp.open(path, "rb") as fh:
                data = fh.read(limit)
        except IOError as exc:
            raise AIError(f"cannot read {remote_path}: {exc}")
        finally:
            sftp.close()
        return self._text_result(path, data, size, limit)

    def download_file(self, remote_path: str, local_path: str, session_id: Optional[str] = None):
        tab, kind = self._target(session_id)
        dest = self._local(local_path)
        into = os.path.isdir(dest) or local_path.endswith(("/", "\\"))
        if kind == "local":
            src = self._local_dest(tab, remote_path)
            if not os.path.exists(src):
                raise AIError(f"no such file: {src}")
            return {"downloaded": src, **self._copy_local(src, os.path.join(dest, os.path.basename(src)) if into else dest)}

        def work(job: Transfer) -> str:
            src = self._rpath(job.sftp, remote_path)
            if into:
                return job.get(src, dest, replace=True)
            return job.get(src, os.path.dirname(dest), os.path.basename(dest), replace=True)
        return {"downloaded": remote_path, **self._transfer(tab, "down", work)}

    def list_local_files(self, path: str = "~", pattern: str = "*", recursive: bool = False):
        root = self._local(path)
        if not os.path.isdir(root):
            raise AIError(f"not a folder: {root}")
        out = []
        walker = os.walk(root) if recursive else [(root, [d for d in os.listdir(root)
                                                         if os.path.isdir(os.path.join(root, d))],
                                                  [f for f in os.listdir(root)
                                                   if os.path.isfile(os.path.join(root, f))])]
        for folder, dirs, files in walker:
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in sorted(files):
                if fnmatch.fnmatch(name.lower(), (pattern or "*").lower()):
                    full = os.path.join(folder, name)
                    try:
                        out.append({"path": full, "bytes": os.path.getsize(full)})
                    except OSError:
                        pass
                    if len(out) >= 300:
                        return {"folder": root, "files": out, "truncated": True}
            if not recursive:
                out.extend({"path": os.path.join(folder, d) + os.sep, "folder": True}
                           for d in sorted(dirs))
        return {"folder": root, "files": out}

    def read_local_file(self, path: str, max_bytes: int = 20000):
        full = self._local(path)
        limit = max(1, min(MAX_READ, int(max_bytes or 20000)))
        try:
            size = os.path.getsize(full)
            with open(full, "rb") as fh:
                data = fh.read(limit)
        except OSError as exc:
            raise AIError(f"cannot read {full}: {exc}")
        return self._text_result(full, data, size, limit)

    @staticmethod
    def _text_result(path: str, data: bytes, size: int, limit: int) -> dict:
        if b"\0" in data[:4096]:
            return {"path": path, "bytes": size, "binary": True,
                    "note": "binary file; content not shown"}
        result = {"path": path, "bytes": size, "content": data.decode("utf-8", errors="replace")}
        if size > limit:
            result["truncated"] = f"showing the first {limit} of {size} bytes"
        return result

    # tools --------------------------------------------------------------------
    def list_profiles(self):
        def go():
            return [{"id": p.id, "name": p.name, "type": p.type, "host": p.host, "port": p.port,
                     "user": p.user, "auth": p.auth, "tags": p.tags,
                     "has_saved_password": bool(p.password), "notes": p.notes[:200]}
                    for p in self.app.store.profiles]
        return {"profiles": self._main(go)}

    def list_sessions(self):
        def go():
            out = []
            for t in self.app.tabs:
                term = self.app.terminals.get(t["id"])
                out.append({"session_id": t["id"], "name": t["name"], "profile_id": t["profile_id"],
                            "state": self.app._tab_state(t), "active": t["id"] == self.app.active,
                            "you_work_here": t["id"] == self.current,
                            "terminal": term.shell_state() if term else "",
                            "kind": getattr(t["session"], "kind", ""),
                            "target": t["session"].profile.display_host(),
                            "full_screen_app": bool(term and term.screen.in_alt())})
            return out
        return {"sessions": self._main(go)}

    def open_session(self, profile: str):
        p = self._main(lambda: self._profile(profile))
        follow = self.agent is None or self.agent.follows()
        tab_id = self._main(lambda: self.app.connect(p.id, activate=follow, by_agent=True), timeout=600)
        if not tab_id:
            raise AIError("the session was not opened (missing host or the password prompt was cancelled)")
        self.current = tab_id
        if self.agent is not None:
            self.agent.at(tab_id, "Connecting")
        deadline = time.monotonic() + 30
        state = "connecting"
        while time.monotonic() < deadline:
            state = self._main(lambda: next((self.app._tab_state(t) for t in self.app.tabs
                                             if t["id"] == tab_id), "closed"))
            if state != "connecting":
                break
            self._pause(0.2)
        if state == "connected":
            # the login banner can take a while; the first prompt ends it
            until = time.monotonic() + 8
            while time.monotonic() < until:
                term = self.app.terminals.get(tab_id)
                if term is None or term.screen.prompt_count or looks_like_prompt(term.screen.cursor_line()):
                    break
                self._pause(0.1)
            self._wait_quiet(tab_id, time.monotonic(), 2.0, quiet=0.4)
        screen = self._main(lambda: self._screen_text(tab_id, 30))
        return {"session_id": tab_id, "state": state, "status": self.app.status_text,
                "screen": screen["text"]}

    def read_terminal(self, session_id: Optional[str] = None, lines: int = 60,
                      scrollback: bool = False):
        tab = self._use(session_id)
        data = self._main(lambda: self._screen_text(tab["id"], lines, scrollback))
        term = self.app.terminals.get(tab["id"])
        return {"session": tab["name"], "session_id": tab["id"], "state": self.app._tab_state(tab),
                "terminal": self._main(term.shell_state) if term else "", **data}

    @staticmethod
    def _seconds(value, default: int) -> int:
        try:
            return max(2, min(3600, int(value or default)))
        except (TypeError, ValueError):
            return default

    def run_command(self, command: str, session_id: Optional[str] = None, timeout: int = 60):
        command = pasting.normalize(command or "").strip("\n")
        if not command.strip():
            raise AIError("command is empty")
        tab = self._use(session_id)
        return self._run(tab, command, self._seconds(timeout, 60), command.split("\n")[0])

    def run_script(self, script: str, session_id: Optional[str] = None, interpreter: str = "bash",
                   args: str = "", timeout: int = 300):
        script = pasting.normalize(script or "").strip("\n") + "\n"
        if not script.strip():
            raise AIError("script is empty")
        interpreter = (interpreter or "bash").strip()
        tab, kind = self._target(session_id)
        # refuse before leaving a file on the host
        state = self._main(lambda: self._snapshot(tab["id"]))["state"]
        if state in ("busy", "app"):
            return self._run(tab, interpreter, 2, "script")       # raises the explanation
        name = f".sts-{uuid.uuid4().hex[:10]}"
        timeout = self._seconds(timeout, 300)
        args = " ".join((args or "").split())
        if kind == "local":
            import tempfile
            path = os.path.join(tempfile.gettempdir(), name)
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(script)
            result = self._run(tab, f'{interpreter} "{path}" {args}'.rstrip(), timeout, "script")
            if result["completed"]:
                try:
                    os.remove(path)
                except OSError:
                    pass
            return result
        path = f"/tmp/{name}"
        try:
            sftp = self._sftp(tab)
            try:
                with sftp.open(path, "wb") as fh:
                    fh.write(script.encode("utf-8"))
                sftp.chmod(path, 0o700)
            finally:
                sftp.close()
        except (AIError, OSError):
            # no SFTP on this host: hand the script to the interpreter directly
            mark = f"STS_{uuid.uuid4().hex[:6]}"
            feed = "-s -- " if args and interpreter in ("bash", "sh", "zsh", "dash", "ksh") else ""
            return self._run(tab, f"{interpreter} {feed}{args} <<'{mark}'\n{script}{mark}", timeout, "script")
        result = self._run(tab, f'{interpreter} {path} {args}'.rstrip()
                           + f'; echo "[exit $?]"; rm -f {path}', timeout, "script")
        found = re.search(r"\n?\[exit (\d+)\]\s*$", result["output"])
        if found:
            output = result.pop("output")[:found.start()]
            result["exit_status"] = int(found.group(1))
            if result["exit_status"] and path in output:
                result["note"] = ("if the script file was not found or not readable, this shell is in "
                                  "a container, nested ssh or another user's login: use run_command "
                                  "with the script text instead")
            result["output"] = output
        return result

    def wait_for(self, text: Optional[str] = None, session_id: Optional[str] = None, timeout: int = 300):
        tab = self._use(session_id)
        tid = tab["id"]
        pattern = None
        if text:
            try:
                pattern = re.compile(text)
            except re.error:
                pattern = re.compile(re.escape(text))
        tap = OutputTap()

        def begin():
            before = self._snapshot(tid)
            before["prompts"] = self.app.terminals[tid].screen.prompt_count
            self.app.terminals[tid].taps.append(tap)
            return before
        before = self._main(begin)
        try:
            if before["state"] == "prompt" and pattern is None:
                outcome = "done"              # nothing is running
            else:
                shown = self._main(lambda: self._screen_text(tid, 60))["text"]
                outcome = "match" if pattern is not None and pattern.search(shown) else \
                    self._wait_done(tid, before, tap, self._seconds(timeout, 300), pattern)
        finally:
            term = self.app.terminals.get(tid)
            if term is not None and tap in term.taps:
                term.taps.remove(tap)
        result = self._report(tab, outcome, tap, before)
        if not result["output"] and self.app.terminals.get(tid) is not None:
            result["output"] = self._main(lambda: self._screen_text(tid, 30))["text"]
        return result

    def send_input(self, text: str, session_id: Optional[str] = None, press_enter: bool = False):
        tab = self._use(session_id)
        text = pasting.normalize(text or "")
        sent_at = time.monotonic()

        def send(term):
            if "\n" in text.rstrip("\n"):
                term.insert_text(text, enter=bool(press_enter))
            else:
                term.session.send(text.replace("\n", "\r") + ("\r" if press_enter else ""))
        self._send(tab, send, "typing")
        self._wait_quiet(tab["id"], sent_at, 6.0, quiet=0.6)
        return self.read_terminal(tab["id"], 40)

    def send_keys(self, keys, session_id: Optional[str] = None):
        tab = self._use(session_id)
        if isinstance(keys, str):
            keys = [keys]
        app_cursor = self._main(lambda: self.app.terminals[tab["id"]].screen.app_cursor)
        data = []
        for key in keys:
            k = str(key)
            low = k.lower().strip()
            if low in _KEYS:
                data.append(_KEYS[low])
            elif low in ("up", "down", "right", "left"):
                data.append(("\x1bO" if app_cursor else "\x1b[") + "ABCD"[["up", "down", "right", "left"].index(low)])
            elif low in ("home", "end"):
                data.append(("\x1bO" if app_cursor else "\x1b[") + ("H" if low == "home" else "F"))
            elif low.startswith("ctrl+") and len(low) == 6 and low[5].isalpha():
                data.append(chr(ord(low[5]) - 96))
            elif low.startswith("alt+") and len(k) > 4:
                data.append("\x1b" + k[4:])
            else:
                data.append(k)
        sent_at = time.monotonic()
        self._send(tab, lambda term: term.session.send("".join(data)), " ".join(str(k) for k in keys))
        self._wait_quiet(tab["id"], sent_at, 5.0, quiet=0.6)
        return self.read_terminal(tab["id"], 40)

    def focus_session(self, session_id: Optional[str] = None):
        tab = self._use(session_id)
        self._main(lambda: self.app.activate_tab(tab["id"], focus=False))
        return {"ok": True, "session_id": tab["id"]}

    def disconnect_session(self, session_id: Optional[str] = None):
        tab = self._main(lambda: self._tab(session_id))
        self._main(lambda: self.app.disconnect_tab(tab["id"]))
        return {"ok": True, "session_id": tab["id"]}

    def reconnect_session(self, session_id: Optional[str] = None):
        tab = self._main(lambda: self._tab(session_id))
        self._main(lambda: self.app.reconnect_tab(tab["id"]), timeout=600)
        deadline = time.monotonic() + 30
        state = "connecting"
        while time.monotonic() < deadline:
            state = self._main(lambda: self.app._tab_state(tab))
            if state != "connecting":
                break
            self._pause(0.2)
        return {"session_id": tab["id"], "state": state, "status": self.app.status_text}

    def close_session(self, session_id: Optional[str] = None):
        tab = self._main(lambda: self._tab(session_id))
        self._main(lambda: self.app.close_tab(tab["id"], focus=False))
        if self.current == tab["id"]:
            self.current = None
        return {"ok": True, "closed": tab["id"]}

    def create_profile(self, name: str, host: str = "", port: int = 22, user: str = "",
                       type: str = "ssh", auth: str = "agent", password: str = "",
                       key_path: str = "", tags: Optional[List[str]] = None):
        from .config import Profile
        from . import theme

        def go():
            n = len(self.app.store.profiles)
            p = Profile(name=name, host=host, port=int(port or 22), user=user,
                        type=type if type in ("ssh", "local") else "ssh",
                        auth=auth if auth in ("agent", "password", "key") else "agent",
                        password=password or "", remember_password=bool(password),
                        key_path=key_path or "", tags=list(tags or []),
                        accent=theme.ACCENTS[n % len(theme.ACCENTS)])
            self.app.store.add(p)
            self.app._draw_sidebar()
            self.app._refresh_subtitle()
            return p.id
        return {"ok": True, "profile_id": self._main(go)}

    def execute(self, name: str, args: dict):
        fn = getattr(self, name, None) if name in {t["function"]["name"] for t in TOOLS} else None
        if fn is None:
            return {"error": f"unknown tool {name}"}
        try:
            return fn(**(args or {}))
        except Cancelled:
            raise
        except TypeError as exc:
            return {"error": f"bad arguments for {name}: {exc}"}
        except AIError as exc:
            return {"error": str(exc)}
        except Exception as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}


def _short(text) -> str:
    """First line of a command; the rest is folded into a count."""
    text = pasting.normalize(str(text or "")).strip("\n")
    lines = text.split("\n")
    first = lines[0] if len(lines[0]) <= 220 else lines[0][:219] + "…"
    return first + (f"  [+{len(lines) - 1} lines]" if len(lines) > 1 else "")


def full_text(name: str, args: dict) -> str:
    """What a call would type or write, in full (for approvals and details)."""
    key = {"run_command": "command", "run_script": "script", "send_input": "text",
           "write_remote_file": "content"}.get(name)
    return pasting.normalize(str(args.get(key) or "")).strip("\n") if key else ""


def describe_call(name: str, args: dict) -> str:
    """Short human label for a tool call."""
    tag = args.get("_agent")
    if tag:
        rest = {k: v for k, v in args.items() if k != "_agent"}
        return f"{tag}  {describe_call(name, rest)}"
    if name == "run_agents":
        n = len(args.get("agents") or [])
        return f"Run {n} agent{'s' if n != 1 else ''} in parallel"
    # the panel shows the session's name separately when it knows it
    sid = None if args.get("_session") else args.get("session_id")
    on = f" on {sid}" if sid else ""
    if name == "run_command":
        return f"Run  {_short(args.get('command'))}{on}"
    if name == "run_script":
        n = pasting.line_count(str(args.get("script") or ""))
        return f"Run {args.get('interpreter') or 'bash'} script  ({n} line{'s' if n != 1 else ''}){on}"
    if name == "wait_for":
        return f"Wait for  {args['text']!r}{on}" if args.get("text") else f"Wait until finished{on}"
    if name == "send_input":
        return f"Type  {_short(args.get('text'))!r}{' + Enter' if args.get('press_enter') else ''}{on}"
    if name == "send_keys":
        return f"Press  {' '.join(map(str, args.get('keys', [])))}{on}"
    if name == "open_session":
        return f"Open session  {args.get('profile', '')}"
    if name == "read_terminal":
        return f"Read terminal{on}"
    if name == "upload_file":
        return f"Upload  {args.get('local_path', '')}  →  {args.get('remote_path', '')}{on}"
    if name == "write_remote_file":
        n = len(args.get("content") or "")
        return f"Write  {args.get('remote_path', '')}  ({n} chars){on}"
    if name == "read_remote_file":
        return f"Read file  {args.get('remote_path', '')}{on}"
    if name == "download_file":
        return f"Download  {args.get('remote_path', '')}  →  {args.get('local_path', '')}{on}"
    if name == "list_local_files":
        return f"List local files  {args.get('path', '~')}  {args.get('pattern', '') or ''}".rstrip()
    if name == "read_local_file":
        return f"Read local file  {args.get('path', '')}"
    if name == "create_profile":
        return f"Create profile  {args.get('name', '')}  {args.get('user', '')}@{args.get('host', '')}"
    return name.replace("_", " ").capitalize() + on


SYSTEM_PROMPT = """You are the assistant built into SSH Terminal Studio, a desktop SSH client.
You can see and operate the user's terminal sessions through tools:
- list_profiles / list_sessions to discover servers and open tabs
- open_session to connect to a saved profile (creates a new tab)
- run_command to execute a shell command and get its output (preferred for shell work)
- run_script to run a script of more than a few lines
- wait_for to wait for a long command, or for text to appear
- read_terminal to look at the current screen or scrollback
- send_input / send_keys for interactive programs (answer prompts, 'q' to quit a pager,
  ctrl+c to interrupt, editor keystrokes)
- upload_file / download_file to move files or whole folders between this computer and a host,
  write_remote_file to create or fix a file on the host directly (keeps a .bak),
  read_remote_file to read one; list_local_files / read_local_file to find and read
  files on this computer
- focus/disconnect/reconnect/close_session and create_profile
Guidelines:
- Act, then report. Read output before drawing conclusions; never invent results.
{caution}
- Prefer write_remote_file over echo/heredoc tricks for multi-line files, and
  read_remote_file over cat for anything long.
- You stay in the session you used last. Pass session_id to work in another one, and check
  the "session" field of results when several are open.
- One command at a time: if a result says completed is false, the command is still running.
  Use wait_for; do not type the next command and do not use sleep.
- Avoid commands that page or never exit; prefer flags like --no-pager, -n 1, | head.
- Never guess a password. Ask the user to type it in the terminal and call wait_for meanwhile.
- Keep replies concise. Use markdown code blocks for commands and output excerpts.
"""


RUN_AGENTS = _fn(
    "run_agents",
    "Start several helper agents that work IN PARALLEL, each on its own task, and wait for "
    "all of them. Use it to split independent work, e.g. checking or fixing several servers at "
    "once. Give every agent a different session (session_id) or let it open its own, so they "
    "never type into the same terminal. Each returns a short report.",
    {"agents": {"type": "array", "description": "One entry per helper agent (max 6)",
                "items": {"type": "object", "properties": {
                    "task": {"type": "string", "description": "Complete, self-contained instructions"},
                    "session_id": {"type": "string", "description": "Session it should work in (optional)"}},
                    "required": ["task"]}}},
    ["agents"])

MAX_AGENTS = 6

SUB_PROMPT = """You are helper agent {n} of {total}, started by the main assistant to do ONE task
in parallel with other helpers. Do the task with the tools, then reply with a concise report
of what you found or changed (plain text, no questions back — you cannot talk to the user).
{where}Never type into a session another helper is using."""


class Agent:
    """Conversation state + the tool-calling loop. UI hooks (all called from
    the worker thread; the panel marshals them to Tk):

        on_text(delta)                      streamed assistant text
        on_message_done(message)            an assistant turn finished
        on_tool_start(call_id, name, args)
        on_tool_end(call_id, name, result, ok)
        ask_approval(call_id, name, args) -> str   'allow' | 'deny' | 'always' (blocking)
        on_thinking(delta)                  reasoning text (not part of the reply)
        on_error(text) / on_note(text) / on_paused(steps) / on_finished()

    The args given to hooks carry extra keys for display: _session and _tab (the
    session a call works in), _agent (helper label), _risky.

    A helper agent (run_agents) is an Agent with a parent: it shares the
    parent's cancel flag and approvals, and reports its tool calls through
    the parent's hooks, labelled "[agent N]".
    """

    _ids = 0

    def __init__(self, app, hooks: dict, parent: Optional["Agent"] = None, label: str = ""):
        Agent._ids += 1
        self.id = Agent._ids
        self.app = app
        self.hooks = hooks
        self.parent = parent
        self.label = label
        self.tools = TerminalTools(app, self)
        self.targets: Dict[str, tuple] = {}   # call id -> (tab id, session name)
        self.budget = 0                   # characters of history the model can take (0: unknown)
        self._followed: Optional[str] = None
        self._system_msg: Optional[tuple] = None
        self.messages: List[dict] = []
        self.cancel = parent.cancel if parent else threading.Event()
        self.client: Optional[AIClient] = None
        self.running = False
        self.allow_all = False
        self.partial = ""                 # text of the reply being streamed
        self.pending: Dict[str, tuple] = {}   # approvals waiting for the user
        self.title = ""                   # conversation title (first message)
        self.helpers: List["Agent"] = []
        self.notices: List[str] = []      # errors/stops shown under the chat

    def reset(self) -> None:
        self.stop()
        self.messages = []
        self.allow_all = False
        self.title = ""
        self.notices = []
        self.targets = {}

    def stop(self) -> None:
        self.cancel.set()
        for client in [self.client] + [h.client for h in list(self.helpers)]:
            if client:
                client.abort()

    def root(self) -> "Agent":
        return self if self.parent is None else self.parent.root()

    def mode(self) -> str:
        """ask | auto | dangerous"""
        return self.app.settings.get("ai_approval") or "ask"

    def needs_approval(self, name: str, args: dict) -> bool:
        if name not in MUTATING or self.mode() == "dangerous":
            return False
        if self.mode() == "auto" or self.root().allow_all:
            return is_risky(name, args)
        return True

    def follows(self) -> bool:
        """Should the window show the session this agent works in? Only for the
        conversation on screen: helpers and background chats would fight over it."""
        chat = self.app.chat
        return (self.parent is None and bool(self.app.settings.get("ai_follow", True))
                and (chat is None or chat.agent is self))

    def at(self, tab_id: str, doing: str = "") -> None:
        """Tell the window which session this agent is working in."""
        follow = self.follows() and tab_id != self._followed

        def go():
            if self.app.agent_at(self.id, self.label.capitalize() or "Assistant", tab_id, doing, follow):
                self._followed = tab_id
        self.app._post(go)

    def _system(self) -> dict:
        """Built once per message (and when the approval mode changes): a stable
        beginning lets the server reuse its prompt cache on every step."""
        mode = self.mode()
        if mode == "ask" and self.root().allow_all:
            mode = "auto"
        if self._system_msg is None or self._system_msg[0] != mode:
            self._system_msg = (mode, self._build_system(mode))
        return self._system_msg[1]

    def _build_system(self, mode: str) -> dict:
        try:
            sessions = self.tools.list_sessions()["sessions"]
        except Exception:
            sessions = []
        if mode == "dangerous":
            caution = ("- DANGEROUS MODE IS ON: the user has pre-approved every action. Do not ask "
                       "for confirmation or permission at any point; carry the task through to the "
                       "end, including destructive commands when the task calls for them. Report "
                       "what you did afterwards.")
            mode = "Actions run immediately with no confirmation of any kind (dangerous mode)."
        else:
            caution = ("- Before destructive or irreversible commands (rm -rf, dropping data, "
                       "shutdown, firewall changes) explain the risk and ask the user unless they "
                       "explicitly asked for it.")
            mode = ("Actions run immediately, except that the user is asked to approve ones that "
                    "look destructive. If one is denied, do not retry it." if mode == "auto" else
                    "Each action you take is shown to the user for approval first; if one is "
                    "denied, do not retry it — ask what they want instead.")
        extra = (f"\nCurrent time: {time.strftime('%Y-%m-%d %H:%M')}\n"
                 f"Open sessions when this message was sent: {json.dumps(sessions)}\n{mode}")
        if self.parent is None:
            extra += ("\nFor independent work on several servers or sessions, use run_agents to "
                      "do it in parallel.")
        else:
            extra += "\n" + self.sub_prompt
        return {"role": "system", "content": SYSTEM_PROMPT.replace("{caution}", caution) + extra}

    def tool_schema(self) -> List[dict]:
        return TOOLS + [RUN_AGENTS] if self.parent is None else TOOLS

    def send(self, text: str, display: Optional[str] = None) -> None:
        """Start on a message. `display` is how the chat shows it when large
        pastes are folded."""
        if self.running:
            return
        message = {"role": "user", "content": text}
        if display and display != text:
            message["_display"] = display
        self.messages.append(message)
        if not self.title:
            self.title = " ".join((display or text).split())[:40]
        # work in the tab the user is looking at now, wherever they click later
        self.tools.current = self._followed = self.app.active
        self.start()

    def start(self) -> None:
        """Run the loop on the conversation as it stands (also continues one
        that paused at the step limit)."""
        if self.running or not self.messages:
            return
        self.notices = []
        self.client = AIClient.from_settings(self.app.settings)
        self.cancel = threading.Event()
        self.running = True
        threading.Thread(target=self._run, daemon=True, name=f"ai-agent-{self.id}").start()

    def max_steps(self) -> int:
        try:
            return max(0, int(self.app.settings.get("ai_max_steps") or 0))
        except (TypeError, ValueError):
            return 0

    def _hook(self, name, *args):
        fn = self.hooks.get(name)
        if fn:
            return fn(*args)
        return None

    # helper agents ---------------------------------------------------------------
    def run_agents(self, agents) -> dict:
        if not isinstance(agents, list) or not agents:
            return {"error": "agents must be a non-empty list of {task, session_id}"}
        agents = agents[:MAX_AGENTS]
        total = len(agents)
        results: List[Optional[dict]] = [None] * total
        threads = []

        def forward(n):
            tag = f"[agent {n}]"

            def wrap_args(args):
                a = dict(args or {})
                a["_agent"] = tag
                return a
            return {
                "on_tool_start": lambda cid, name, args: self._hook(
                    "on_tool_start", f"a{n}:{cid}", name, wrap_args(args)),
                "on_tool_end": lambda cid, name, res, ok: self._hook(
                    "on_tool_end", f"a{n}:{cid}", name, res, ok),
                "ask_approval": lambda cid, name, args: self._hook(
                    "ask_approval", f"a{n}:{cid}", name, wrap_args(args)),
            }

        for i, spec in enumerate(agents, 1):
            spec = spec if isinstance(spec, dict) else {"task": str(spec)}
            task = str(spec.get("task") or "").strip()
            if not task:
                results[i - 1] = {"agent": i, "error": "empty task"}
                continue
            helper = Agent(self.app, forward(i), parent=self, label=f"agent {i}")
            sid = spec.get("session_id")
            if sid:
                try:
                    helper.tools.current = self.tools._main(lambda s=sid: self.tools._tab(s))["id"]
                except AIError as exc:
                    results[i - 1] = {"agent": i, "task": task, "error": str(exc)}
                    continue
            where = (f"Work in session {sid} (pass session_id={sid!r} to the tools).\n" if sid
                     else "If you need a terminal, open your own with open_session.\n")
            helper.sub_prompt = SUB_PROMPT.format(n=i, total=total, where=where)
            helper.client = AIClient.from_settings(self.app.settings)
            helper.client.model = self.client.model if self.client else helper.client.model
            helper.messages = [{"role": "user", "content": task}]
            self.helpers.append(helper)

            def go(h=helper, idx=i, t=task, sess=sid):
                try:
                    report = h._loop()
                    results[idx - 1] = {"agent": idx, "task": t, "session_id": sess,
                                        "report": report or "(no report)"}
                except Cancelled:
                    results[idx - 1] = {"agent": idx, "task": t, "error": "stopped"}
                except Exception as exc:
                    results[idx - 1] = {"agent": idx, "task": t, "error": str(exc)}
                finally:
                    self.app._post(self.app.agent_left, h.id)
            th = threading.Thread(target=go, daemon=True, name=f"ai-helper-{i}")
            threads.append(th)
            th.start()
        for th in threads:
            th.join()
        self.helpers = []
        if self.cancel.is_set():
            raise Cancelled()
        return {"agents": results}

    # history size --------------------------------------------------------------
    @staticmethod
    def _weight(m: dict) -> int:
        return len(m.get("content") or "") + sum(len(c["function"].get("arguments") or "")
                                                 for c in m.get("tool_calls") or [])

    @staticmethod
    def _wire(m: dict) -> dict:
        """A message as it is sent: without display keys, shortened if trimmed."""
        out = {k: v for k, v in m.items() if not k.startswith("_")}
        if m.get("_trimmed"):
            if m["role"] == "tool":
                out["content"] = json.dumps({"note": "old output, removed to save space"})
            elif m.get("tool_calls"):
                note = json.dumps({"note": "long arguments, removed to save space"})
                out["tool_calls"] = [
                    c if len(c["function"].get("arguments") or "") < 1000 else
                    {**c, "function": {**c["function"], "arguments": note}} for c in m["tool_calls"]]
            else:
                out["content"] = m["content"][:1000] + "\n… (shortened to save space)"
        return out

    def _size(self) -> int:
        return sum(self._weight(self._wire(m)) for m in self.messages)

    def _trim(self, target: float) -> bool:
        """Drop the oldest long outputs from what is sent until about `target`
        characters remain. The chat on screen keeps everything."""
        size, changed = self._size(), False
        newest = max((i for i, m in enumerate(self.messages) if m["role"] == "user"), default=-1)
        for i, m in enumerate(self.messages[:-4]):
            if size <= target:
                break
            if m.get("_trimmed") or i == newest:
                continue
            saved = self._weight(m) - self._weight(self._wire({**m, "_trimmed": True}))
            if saved > 0:
                m["_trimmed"] = True
                size -= saved
                changed = True
        return changed

    # loop --------------------------------------------------------------------
    def _complete(self) -> dict:
        """One model reply. If the conversation has outgrown the model's context,
        old command output is dropped and the request repeated."""
        root = self.parent is None
        while True:
            if self.budget and self._size() > self.budget:
                self._trim(self.budget * 0.7)
            try:
                return self.client.chat(
                    [self._system()] + [self._wire(m) for m in self.messages], self.tool_schema(),
                    on_text=(lambda d: self._hook("on_text", d)) if root else None,
                    on_thinking=(lambda d: self._hook("on_thinking", d)) if root else None,
                    cancel=self.cancel)
            except AIError as exc:
                size = self._size()
                if not exc.overflow or not self._trim(size * 0.5):
                    raise
                self.budget = int(size * 0.8)
                self._hook("on_note", "Older command output was dropped to fit the model's context.")

    def _loop(self) -> str:
        """Run model/tool steps until the model answers without tools.
        Returns the final text."""
        limit, step = self.max_steps(), 0
        self._system_msg = None
        while not limit or step < limit:
            if self.cancel.is_set():
                raise Cancelled()
            step += 1
            msg = self._complete()
            self.messages.append(msg)
            if self.parent is None:
                self._hook("on_message_done", msg)
            calls = msg.get("tool_calls") or []
            if not calls:
                return msg.get("content") or ""
            for call in calls:
                self._call(call)
        raise StepLimit(f"Stopped after {limit} steps.")

    def _call(self, call: dict) -> None:
        """Run one tool call: resolve its session, get approval, execute."""
        if self.cancel.is_set():
            raise Cancelled()
        cid, name = call["id"], call["function"]["name"]
        try:
            args = json.loads(call["function"].get("arguments") or "{}") or {}
            if not isinstance(args, dict):
                args = {}
        except ValueError:
            args = {}
        shown, result, tab = dict(args), None, None
        if name in IN_SESSION:
            # settle the session first, so what gets approved is what runs
            try:
                tab = self.tools._use(args.get("session_id"))
                args["session_id"] = tab["id"]
                shown.update(_session=tab["name"], _tab=tab["id"])
                self.targets[cid] = (tab["id"], tab["name"])
                self.at(tab["id"], " ".join(describe_call(name, shown).split()))
            except AIError as exc:
                result = {"error": str(exc)}
        self._hook("on_tool_start", cid, name, shown)
        if result is None and self.needs_approval(name, args):
            if is_risky(name, args):
                shown["_risky"] = True
            answer = self._hook("ask_approval", cid, name, shown) or "deny"
            if answer == "always":
                self.root().allow_all = True
            elif answer != "allow":
                result = {"error": "the user denied this action"}
        if self.cancel.is_set():
            raise Cancelled()
        if result is None:
            if name == "run_agents" and self.parent is None:
                result = self.run_agents(args.get("agents"))
            else:
                result = self.tools.execute(name, args)
        ok = not (isinstance(result, dict) and "error" in result)
        self._hook("on_tool_end", cid, name, result, ok)
        if tab is not None and name != "close_session":
            self.at(tab["id"])
        content = json.dumps(result, ensure_ascii=False)
        if len(content) > MAX_TOOL_CHARS:
            content = content[:MAX_TOOL_CHARS] + "…(truncated)"
        self.messages.append({"role": "tool", "tool_call_id": cid, "content": content})

    def _run(self) -> None:
        try:
            if not self.client.model:
                model = self.client.resolve_model()
                self._hook("on_model", model)
            self._loop()
        except Cancelled:
            self._repair()
            self._hook("on_error", "Stopped.")
        except StepLimit:
            self._hook("on_paused", self.max_steps())
        except AIError as exc:
            self._repair()
            self._hook("on_error", str(exc))
        except Exception as exc:
            self._repair()
            self._hook("on_error", f"{type(exc).__name__}: {exc}")
        finally:
            self.running = False
            self.app._post(self.app.agent_left, self.id)
            self._hook("on_finished")

    def _repair(self) -> None:
        """After an interruption make sure every tool call has a reply, or the
        next request would be rejected by the API."""
        answered = {m.get("tool_call_id") for m in self.messages if m.get("role") == "tool"}
        for m in list(self.messages):
            for call in m.get("tool_calls") or []:
                if call["id"] not in answered:
                    self.messages.append({"role": "tool", "tool_call_id": call["id"],
                                          "content": json.dumps({"error": "interrupted"})})
                    answered.add(call["id"])
