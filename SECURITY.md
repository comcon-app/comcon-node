# Security policy

## Supported versions
Security fixes go into the latest release of comcon-node. Please update before reporting.

## Report a vulnerability
Please do not open a public issue. Report it privately:
- GitHub: the **Report a vulnerability** button on this repository's Security tab, or
- email: security@comcon.run

Include the comcon-node version, your OS and ComfyUI version, and the steps to reproduce.

We reply within 5 working days, keep you informed, and publish a fix and an advisory. We ask you to give us 90 days before you disclose. We credit reporters who want it.

## Scope
This repository: the comcon-node code that runs on your computer. Problems with the comcon.run service itself can be reported the same way; we will route them.

## What this code starts, contacts and touches
For reviewers and automated scanners. This is the list for version 2.3.86; every item is in the source of this repository. The README section "What this node does on your machine" is the user-facing version. The node does not run downloaded code: there is no `eval`, no `exec` of data, and no `pip install` at run time. The `base64` calls encode image and file bytes inside the Comcon connection's own messages.

### Processes it starts
Every start uses an argument list, with one exception (named below the table). The commands are fixed, except the one ComfyUI start command that ComfyUI was started with.
| What | Where | Why |
|---|---|---|
| its own helper, `runtime/supervisor.py`, with the Python that runs ComfyUI | `__init__.py` | restart ComfyUI after a crash, carry out Stop / Restart from the dashboard |
| ComfyUI itself, from the helper | `runtime/supervisor.py` | the restart |
| the helper or ComfyUI, from the small login-entry script (`os.execv` / `subprocess.call`) | `core/boot_autostart.py` | start ComfyUI again after a reboot, only if it was running |
| `systemctl --user`, `loginctl`, `busctl` (Linux) | `core/boot_autostart.py`, `runtime/os_lifecycle.py`, `runtime/boot_console.py` | install, reload and check the login entry; read whether the desktop session or the machine is shutting down |
| `ps` (macOS, Linux) | `core/proc_info.py`, `uninstall.py` | read a process's parent name, start time or command line |
| `powershell Get-CimInstance Win32_Process` (Windows) | `uninstall.py` | read the command line of the helper, to check it is Comcon's before stopping it |
| `wmic`, then `powershell Get-CimInstance Win32_ComputerSystemProduct` (Windows); `ioreg`, `sysctl` (macOS) | `storage/identity.py`, `connection/handshake.py` | read the machine UUID once (for the hashed hardware ID) and the CPU name |
| `wevtutil` (Windows) | `runtime/app_control.py` | read Code Integrity events when Windows blocks a file, to tell you which one |
| a terminal program, `gsettings`, `open -a Terminal`, `notify-send` | `runtime/boot_console.py` | show ComfyUI's output after an automatic restart |
| `core/focus_helper.py` with `python -I`, and your default browser (`open` on macOS) | `core/window_focus.py` | open a dashboard page in a new browser window and keep your focus where it was |

**One use of a shell:** `runtime/app_control.py`, function `run_with_hard_error_mode`, calls `subprocess.call(command, shell=True)`. The node itself never calls it. Only `_main` in the same file calls it (`--launch-env`, `--launch-file`), and the only caller of that is a Windows boot-guard `.cmd` that is not part of this package. It runs a Windows launch script with Windows error dialogs suppressed. It moves out of the shipped files in version 2.3.87.

### Processes it stops or checks
- **Stops:** the ComfyUI it started (Stop and Restart in the dashboard, or when you start a second ComfyUI on the same port), its own helper and console window (`runtime/supervisor.py`, `runtime/ownership.py`, `uninstall.py`, `runtime/boot_console.py`). Windows `TerminateProcess` or POSIX signals, always on a process id the node recorded itself.
- **Its own process:** `connection/__init__.py` installs a SIGTERM handler (SIGBREAK on Windows) in ComfyUI's process. It records why ComfyUI is ending (a Stop from the dashboard, a shutdown, a logout) and then lets ComfyUI end as it would have, by sending the same signal to itself.
- **Checks only:** whether a recorded process id is alive (`os.kill(pid, 0)`, or `OpenProcess` on Windows) in `__init__.py`, `core/proc_info.py`, `runtime/boot_console.py`.

### Network
| Host | Why |
|---|---|
| `https://comcon.run` | the one encrypted connection (a WebSocket, plus HTTPS calls to fetch jobs and report results), signed with your worker token. What goes to it is listed in the README, section "What this node does on your machine" ("What it sends to Comcon"), plus your sign-in from the Comcon panel (email and password, or Google / GitHub). The Comcon service also sends requests to your ComfyUI through it (next section) |
| your ComfyUI at `127.0.0.1` on ComfyUI's port | queue workflows, read results and its state |
| `huggingface.co` | model downloads, only the files in `power_tools/allowlist.json`, each checked by size and SHA-256 |
| `wdcp.microsoft.com`, after a reboot | an empty connection check (Windows Smart App Control); off with `COMCON_BOOT_NET_WAIT_S=0` |
| the language-model server you choose (default `http://127.0.0.1:1234`) | only if you use a local model with Comi |
| `127.0.0.1:17188`, listening (`runtime/supervisor.py`) | the helper's control channel; accepts only messages carrying a key that changes at every boot |

### What the Comcon service can ask of your ComfyUI over that connection
The service sends HTTP requests and WebSocket messages that the node forwards to your ComfyUI on `127.0.0.1`. Allowed: paths under `/api/`, `/extensions/`, `/view`, `/ws`, `/comfyui/` and `/upload/`, and the node's own eight `/comcon/` commands (`core/state.py`, `ALLOWED_PATH_RE`). So the service can queue and cancel workflows, read history and images, upload files, and read and write ComfyUI user files, including routes that your installed custom nodes add. Refused: `..` paths, and every ComfyUI-Manager route and Manager folder (`TUNNEL_DENY_RE`), so ComfyUI-Manager cannot be used through this node. The node adds the `/comcon/` routes to ComfyUI's web server, and it patches ComfyUI's origin check (for GET, HEAD and OPTIONS on `/comcon/` paths only) and its page-framing header so the dashboard can show ComfyUI inside it.

### Files it writes, changes or deletes
- **The Comcon data folder** (`%APPDATA%\Comcon`, `~/Library/Application Support/Comcon`, `~/.config/Comcon`): settings and sign-in, a local SQLite job database, logs, state files, the helper's PID file, and `comcon_supervisor.json` (a copy of ComfyUI's environment variables without secret-looking names, readable only by you, used to start ComfyUI again).
- **The login entry**, plus the small `comcon_boot_hook.py`: `ComconBootRecover` under the Windows Run key, a systemd user unit or autostart file (Linux), a LaunchAgent (macOS). `python uninstall.py` removes it.
- **ComfyUI's output folder:** `jobs/metadata.py` rewrites the PNG files of Comcon jobs (temp file, then replace) to add a `comcon` text entry with the job details and workflow. `connection/messages.py` moves an output file to your operating system's trash (`send2trash`) when you delete the image in the dashboard; only files inside the output folder.
- **ComfyUI's input folder:** `api/routes.py` (`/comcon/upload-media`) saves media you attach in the dashboard; a file whose first bytes do not match its type is removed again. Files the service uploads through ComfyUI's own `/upload/` land there too.
- **The model folders:** `power_tools/download.py` downloads allow-listed files into one of ComfyUI's model folders (`checkpoints`, `loras`, `vae`, `controlnet`, `clip`, `clip_vision`, `unet`, `diffusion_models`, `embeddings`, `upscale_models`, `gguf`; the allow list in this release has files for `checkpoints` and `vae`), through a `.part` file that it removes if the download fails. The node also reads the free space of those folders and the names of the model files in them.

### Environment variables
- **Read:** `APPDATA`, `XDG_CONFIG_HOME`, `XDG_SESSION_ID`, `DISPLAY`, `WAYLAND_DISPLAY`, `SystemRoot`, `PROCESSOR_IDENTIFIER`, and the node's own `COMCON_*` and `LOCAL_LLM_*` settings. The node copies ComfyUI's whole environment, minus names that look secret, into `comcon_supervisor.json` (above).
- **Changed:** `__init__.py` removes one legacy variable of an older node version (`os.environ.pop`) from ComfyUI's own process at start; `uninstall.py` sets `COMCON_UNINSTALL=1` in the uninstaller's own process only. Nothing else is set. The helper starts the restarted ComfyUI with that saved environment, plus a few `COMCON_` markers, as the new process's environment.
- **`os.execv` / `os.execve`:** the node wraps these in ComfyUI's process so that a ComfyUI-Manager restart is recorded and the helper does not start a second ComfyUI. It changes nothing else about them.
The node does not read your browser data, SSH keys, cloud credentials or password stores.
