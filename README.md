<div align="center">

<img src="sshman/assets/app.png" width="96" alt="">

# SSH Terminal Studio

**A desktop SSH manager with tabs, a real terminal, and an AI assistant that asks before it acts.**

![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![Windows](https://img.shields.io/badge/Windows-x64-0078D4)
![Linux](https://img.shields.io/badge/Linux-x86__64-FCC624?logo=linux&logoColor=black)
![MCP](https://img.shields.io/badge/MCP-2026--07--28-6E56CF)
[![Release](https://img.shields.io/github/v/release/frontierstack/ssh-terminal-studio?color=3dd68c)](https://github.com/frontierstack/ssh-terminal-studio/releases/latest)

[**Download**](https://github.com/frontierstack/ssh-terminal-studio/releases/latest) ·
[Features](#features) ·
[Run from source](#run-from-source) ·
[Build](#build-it-yourself) ·
[AI assistant](#ai-assistant) ·
[Connect Claude or ChatGPT](#connect-claude-or-chatgpt-mcp) ·
[Security](#security)

<img src="docs/images/window.png" alt="Main window: server profiles on the left, a terminal session on the right">

</div>

## Features

| | |
|---|---|
| **Profiles** | Cards with tags, favorites, search, notes and drag-to-reorder. Imports `~/.ssh/config`. |
| **Sign-in** | SSH agent, key file or password. *Test connection* does a real handshake before you save. |
| **Tabs** | Any number of sessions, each with live status. Reconnect in place and keep the scrollback. |
| **Terminal** | Its own xterm-compatible engine: true color, `vim`, `htop`, `less`, bracketed paste, scrollback, zoom. |
| **Safe pasting** | A large paste at a prompt is held until you press Enter. |
| **Quick commands** | One-click commands per profile. |
| **Drag files in** | Drop files or folders anywhere on the window. They upload to the folder the SSH terminal is in. On Linux, right-click the terminal and pick **Upload files…** |
| **Drag files out** | Files and folders on the host are underlined. Hold `Ctrl` and drag one to the desktop or a folder (on Linux: out of the window, into Downloads). `Ctrl`+click selects several; right-click for a menu. |
| **Works in root shells** | After `sudo` in the terminal, dragging uses root's rights too, so any folder works. The app runs `sudo` on that server with the password you signed in with. It never does this for the assistant or MCP. |
| **Transfer progress** | An animated card for every upload and download: speed, time left, cancel. Large files are compressed on the way when that helps. |
| **Files for the assistant** | It can move files and folders both ways, and edit remote files with `.bak` copies. |
| **AI assistant** | Bring your own API key: OpenAI, Claude, Gemini, OpenRouter, or a local model. |
| **MCP server** | Optional. Lets Claude, the ChatGPT desktop app and Codex use your sessions, with your approval. |
| **Themes** | Midnight, Slate, Graphite, Forest, Ember, Aurora and Paper. |

It is written in Python with Tkinter and Pillow, plus `paramiko` for SSH. There is no Electron and no
web view.

## Download

There is nothing to install, and Python is not needed. Get the file for your system from the
[latest release](https://github.com/frontierstack/ssh-terminal-studio/releases/latest); its SHA-256 is in
the release notes.

### Windows

Run `SSH-Terminal-Studio-1.2.0-win-x64.exe`. It is not code-signed, so Windows SmartScreen may warn about
it. To check the file:

```powershell
Get-FileHash .\SSH-Terminal-Studio-1.2.0-win-x64.exe
```

Your data is kept in `%APPDATA%\SSH Terminal Studio`.

### Linux

For 64-bit Intel and AMD desktops with glibc 2.28 or newer: Ubuntu 20.04, Debian 10, Fedora, RHEL 8 and
later. Runs on X11, and on Wayland through XWayland.

```bash
tar xzf SSH-Terminal-Studio-1.2.0-linux-x86_64.tar.gz
./ssh-terminal-studio/ssh-terminal-studio
```

Your data is kept in `~/.config/SSH Terminal Studio`.

## Run from source

You need Python 3.11 or newer with Tkinter. It comes with Python on Windows; on Debian or Ubuntu
install `python3-tk`. The app is developed on Windows 10; the Linux version is newer and less tested.

```bash
git clone https://github.com/frontierstack/ssh-terminal-studio.git
cd ssh-terminal-studio

python -m venv .venv
.venv\Scripts\activate            # Linux: source .venv/bin/activate

pip install -r requirements.txt
python app.py
```

| Option | What it does |
|---|---|
| `--connect "Lab box"` | Open that profile at start |
| `--profiles FILE` | Use another profile file |
| `--known-hosts FILE` | Use another host key file |
| `--font-size 14` | Terminal font size, 8 to 20 |
| `--mcp-stdio` | Bridge for MCP clients; they start it themselves |

### Try it without a server

The repo has a small demo SSH server that listens on your computer only:

```bash
python tools/ssh_test_server.py --port 2222
```

Create a profile with host `127.0.0.1`, port `2222`, user `demo` and password `s3cret`. Or use a
profile of type **Local**, which needs no server at all.

## Build it yourself

```bash
pip install pyinstaller
python tools/build_exe.py
```

On Windows this writes `dist/SSH Terminal Studio.exe`, a single file of about 25 MB with Python inside. On
Linux it writes `dist/ssh-terminal-studio` (about 50 MB) and needs the package `fonts-dejavu-core`. A Linux
build runs on systems with the same or a newer glibc than the Python and packages it was built with.

## AI assistant

The simplest way to use AI here is an API key. Open the panel with **Assistant** or `Ctrl+Shift+I`.

1. Go to **Settings → AI assistant** and pick a provider.
2. Click **Get an API key**, then paste the key.
3. Click **Test connection**.

| Provider | Notes |
|---|---|
| OpenAI (ChatGPT) | |
| Anthropic (Claude) | Uses Anthropic's OpenAI-compatible endpoint, which Anthropic describes as meant mainly for testing |
| Google Gemini, OpenRouter | |
| Ollama, LM Studio | Run on your computer; no key needed |
| Custom | Any OpenAI-compatible Chat Completions API |

API use is billed by the provider. A ChatGPT or Claude subscription does not include it; to use a
subscription, [connect the app you already have](#connect-claude-or-chatgpt-mcp) instead.

You choose how much it may do:

| Mode | Behavior |
|---|---|
| **Ask first** (default) | Every action that changes something waits for your approval |
| **Auto** | Ordinary actions run; commands that look destructive still ask |
| **Dangerous** | Nothing asks. A red banner stays on screen |

It can also hold several conversations at once and split work across up to 6 parallel helpers.
Terminal text and files it reads are sent to the provider you chose.

## Connect Claude or ChatGPT (MCP)

The app has a built-in [MCP](https://modelcontextprotocol.io) server, so AI apps you already use can
work in your sessions. It is **off until you turn it on**.

<img src="docs/images/settings_connect.png" width="620" alt="Settings page with the MCP switch, one-click connect buttons and access modes">

Open **Settings → Connect AI apps**, then:

| App | How |
|---|---|
| **Claude Desktop** | Click **Connect Claude Desktop**, then restart Claude |
| **ChatGPT desktop app, Codex CLI, Codex in your editor** | Click **Connect ChatGPT / Codex**, then restart the app |
| **Claude Code** | Click **Copy Claude Code command** and run it in a terminal |
| **Others that use stdio** | Click **Copy JSON for other apps** |

The buttons add one entry to the other app's configuration, keep the rest, and save a `.bak` copy.
Keep SSH Terminal Studio open while you use it.

The ChatGPT **website** cannot connect, because it cannot reach a server on your computer.

### Approvals

<img src="docs/images/approval.png" width="440" alt="Approval dialog showing the session, the server and the full command">

| Access | Behavior |
|---|---|
| **Read only** | See servers, tabs and terminal text. Nothing else |
| **Ask first** (default) | Everything except looking needs a click on *Allow once* |
| **Auto** | Ordinary server commands run. Destructive-looking ones, file writes and anything on your computer still ask |

### Actions

Every action has its own switch.

| Action | What it does | Default | In Auto mode |
|---|---|---|---|
| `list_profiles` | List saved servers, never passwords | On | Runs |
| `list_sessions` | List open tabs and their state | On | Runs |
| `read_terminal` | Read a session's screen or scrollback | On | Runs |
| `wait_for` | Wait for a command to finish, or for text | On | Runs |
| `open_session` | Connect to a saved profile | On | Runs |
| `focus_session` | Bring a tab to the front | On | Runs |
| `disconnect_session` | Disconnect and keep the tab | On | Runs |
| `reconnect_session` | Reconnect in the same tab | On | Runs |
| `close_session` | Close a tab | On | Runs |
| `run_command` | Run a shell command and return its output | On | Asks if it looks destructive |
| `run_script` | Run a whole script on the host | On | Asks if it looks destructive |
| `send_input` | Type text, such as an answer to a prompt | On | Asks if it looks destructive |
| `send_keys` | Press keys such as `ctrl+c` or `esc` | On | Asks if it looks destructive |
| `read_remote_file` | Read a text file on the host | On | Runs |
| `write_remote_file` | Create or replace a file, keeping a `.bak` | On | Always asks |
| `list_local_files` | List files on your computer | **Off** | Always asks |
| `read_local_file` | Read a file on your computer | **Off** | Always asks |
| `upload_file` | Copy a local file or folder to the host | **Off** | Always asks |
| `download_file` | Save a remote file or folder on your computer | **Off** | Always asks |
| `create_profile` | Save a new server, without a password | **Off** | Always asks |

In a **Local** tab, commands run on your own computer, so they always ask.

## Security

**Passwords and keys**
- Saved passwords, the API key and the MCP token are encrypted: with DPAPI on Windows (tied to your
  Windows account), elsewhere with a key file only you can read.
- Exported profiles leave passwords out. Changing AI provider clears the old key.
- Host keys are trusted on first use. If one changes later, the connection is refused.

**MCP server**
- Listens on `127.0.0.1` only. There is no setting to change that.
- Every request needs a random 256-bit token. Requests from web pages are rejected.
- Approval dialogs show the whole request, with hidden characters spelled out. No answer within two
  minutes counts as no.
- Turning the server off cancels anything still waiting.
- Calls are recorded in `logs/mcp-audit.log`.

**Limits to know about**
- The check for destructive commands knows the common ones. It cannot catch everything.
- Text on a server can try to mislead an AI. Prefer *Ask first* on machines that matter.
- Programs running under your own account can read what your account can, including the MCP token.
- Session transcripts in `logs/` are plain text and contain whatever appeared in the terminal.

## Keyboard shortcuts

Keys typed in the terminal go to the server, so app shortcuts use `Ctrl+Shift`.

| Shortcut | Action |
|---|---|
| `Ctrl+Shift+T` | Connect the selected profile |
| `Ctrl+Shift+N` | New profile |
| `Ctrl+Shift+F` | Search profiles |
| `Ctrl+Shift+W` | Close tab |
| `Ctrl+Tab` / `Ctrl+Shift+Tab` | Next / previous tab |
| `Ctrl+Shift+C` / `Ctrl+Shift+V` | Copy / paste |
| `Ctrl+Shift+B` | Collapse the sidebar |
| `Ctrl+Shift+K` | Clear the terminal |
| `Ctrl+Shift+I` | Assistant |
| `Ctrl` + mouse wheel | Zoom |
| `Ctrl` + click / drag on a file name | Select it / download it by dragging |
| `Ctrl+,` | Settings |

## Project layout

```
app.py                 entry point
sshman/
  ui.py                main window, dialogs, settings
  terminal.py          terminal widget: drawing, input, selection
  vterm.py             VT100/xterm screen model
  ssh.py               SSH and local sessions
  config.py            profiles and settings
  vault.py             encryption of saved secrets
  ai.py, chat.py       assistant: API client, tools, panel
  transfer.py          uploads and downloads, compression
  drop.py, links.py    dragging files in and out, clickable names
  mcp_server.py        MCP server, stdio bridge, easy connect
  mcp_ui.py            MCP approvals and settings page
tools/                 exe build, demo SSH server, screenshots
```

## Troubleshooting

| Problem | Try |
|---|---|
| Host key verification failed | If you know why the key changed, remove that host from `known_hosts.json` |
| Letters are not evenly spaced | Pick a monospace font in **Settings → Terminal** |
| Nothing opens on Linux, from source | Install `python3-tk` |
| An AI app says the server is not reachable | Open SSH Terminal Studio and turn on **Settings → Connect AI apps** |
| The MCP port is taken | Change it under **Connect AI apps → Advanced**, then switch the server off and on |

## License

[MIT](LICENSE)
