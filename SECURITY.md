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
For reviewers and automated scanners. This is the list for this version; every item is in the source of this repository. The README section "What this node does on your machine" is the user-facing version. The node does not run downloaded code: there is no `eval`, no `exec` of data, and no `pip install` at run time. The `base64` calls encode image and file bytes inside the Comcon connection's own messages.

### Processes it starts
Every start uses an argument list and no shell. The commands are fixed, except the one ComfyUI start command that ComfyUI was started with.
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

There is no use of a shell (`shell=True`) in this package. A Windows boot-guard `.cmd` that the node never calls has its own launcher, which is not part of this package.

### Processes it stops or checks
- **Stops:** the ComfyUI it started (Stop and Restart in the dashboard, or when you start a second ComfyUI on the same port), its own helper and console window (`runtime/supervisor.py`, `runtime/ownership.py`, `uninstall.py`, `runtime/boot_console.py`). Windows `TerminateProcess` or POSIX signals, always on a process id the node recorded itself.
- **Its own process:** `connection/__init__.py` installs a SIGTERM handler (SIGBREAK on Windows) in ComfyUI's process. It records why ComfyUI is ending (a Stop from the dashboard, a shutdown, a logout) and then lets ComfyUI end as it would have, by sending the same signal to itself.
- **Checks only:** whether a recorded process id is alive (`os.kill(pid, 0)`, or `OpenProcess` on Windows) in `__init__.py`, `core/proc_info.py`, `runtime/boot_console.py`.

### Network
| Host | Why |
|---|---|
| `https://comcon.run` | the one encrypted connection (a WebSocket, plus HTTPS calls to fetch jobs and report results), signed with your worker token. What goes to it is listed in the README, section "What this node does on your machine" ("What it sends to Comcon"), plus your sign-in from the Comcon panel (email and password, or Google / GitHub). The Comcon service also sends requests to your ComfyUI through it (next section) |
| your ComfyUI at `127.0.0.1` on ComfyUI's port (since 2.3.107 at its `/api` addresses, for example `/api/prompt`; one place in the code decides it, `core/comfy_http.py`) | queue workflows, read results and its state; since 2.3.107 also `POST /free` (`jobs/memory_release.py`): before a step of a movie run that uses other models, and only while ComfyUI has nothing running or waiting, the node asks it to unload its models and free memory. The node also calls it once when a run answered with a result file that was already deleted (`jobs/result_files.py`), so that the next run makes the file again; this call does not wait for ComfyUI to be idle, and ComfyUI unloads its models on it too |
| `huggingface.co` | model downloads, only the files in `power_tools/allowlist.json`, each checked by size and SHA-256 |
| the language-model server you choose (default `http://127.0.0.1:1234`) | only if you use a local model with Comi, and only this computer or a host you list on this worker in `comcon_config.json` as `"llm_allowed_hosts": ["192.168.0.20"]` (plain host names or IP addresses, see README); link-local and cloud metadata addresses are always refused |
| `127.0.0.1:17188`, listening (`runtime/supervisor.py`) | the helper's control channel; accepts only messages carrying a key that changes at every boot |

### What the Comcon service can ask of your ComfyUI over that connection
The service sends HTTP requests that the node forwards to your ComfyUI on `127.0.0.1`. Allowed, as an exact list of method and path (`core/state.py`, `TUNNEL_EXACT`): `GET` and `HEAD /view` (read an image or file ComfyUI made or was given; since 2.3.107 the node opens it at ComfyUI's `/api/view`, the same route), `POST /api/upload/image` (put an input image in place), `GET /api/history?max_items=N` (how long recent jobs took), `GET /api/queue` (since 2.3.91: whether a job this worker took is still running or waiting, before the service hands it out again; a `POST` there, which would clear the queue, is refused), and the node's own eight `/comcon/` commands, each with its one method. Nothing else: no other ComfyUI route, no custom-node route, no ComfyUI-Manager route (`TUNNEL_DENY_RE`), no `..` path. The node never follows a redirect and never relays an answer over 512 MiB. The node adds the `/comcon/` routes to ComfyUI's web server; it does not change ComfyUI's origin check or page-framing rule.

### The Comcon panel and pairing
Every `/comcon/` panel route (`core/route_policy.py`, policy `PAGE`) answers only a browser that holds a pairing session; without it the answer is 401 with no account details. A browser without a session gets no account details from `/comcon/pair/state`: yes/no answers (linked, connected, accepted by the server, its own sign-in step) and one code word for why the computer is not connected (such as `clock_skew`). One exception: the browser that has just signed in and holds the single-use link cookie, with no pairing code left to enter, also gets the account e-mail, so the panel can show which account the computer is linked to. Since 2.3.90 the session comes from signing in: only after the Comcon server confirms that the signed-in account owns this worker (or links a never-linked one; another account gets 409 and nothing of that sign-in is kept) does the node set a single-use link cookie, and the panel's **Link and open dashboard** click turns it into the session. The pairing code is asked for only when the worker was never linked and the browser is not on this computer: after the confirmed sign-in and before the Link click, the node writes it to the terminal ComfyUI was started from (directly to the terminal, never through ComfyUI's log, which ComfyUI serves without a login) and to `comcon-pairing-code.txt` in the Comcon data folder, readable only by your user. The code is used once and works for 10 minutes; after 5 wrong tries a new code replaces it, at most 3 times per start. Pairing sets an HttpOnly, SameSite=Strict cookie for `/comcon/` on this ComfyUI's port; the node keeps only a hash of it (`comcon_pair_sessions.json`) until **Sign out**. The browser checks (same origin, this computer's address) stay as protection against other web pages. A container's network gateway is not counted as this computer.

Two residuals, disclosed on purpose:
- **A never-linked worker behind a same-host forwarder.** A proxy or port forwarder on this computer that adds no forwarding headers makes every client look like this computer, so no pairing code is asked for. While the worker was never linked, whoever reaches it through that forwarder and signs in first can link it to their own account. A worker that is already linked is not affected: another account gets the server's 409.
- **Routes without a pairing session (14 in all, policy `PAIR`, all listed in `core/route_policy.py`).** Each has its own guard:
  - The ComfyUI tab's own sync routes (6): `workflow-push`, `workflow-pull`, `pending-command`, `command-ack`, `command-claim`, `sync-ready`. They need the page-level checks (same origin, this computer's address and Host, no forwarding headers) and, since 2.3.103, a per-process tab-sync secret: the node's own script in the ComfyUI tab gets it from `GET /comcon/sync-token` (the 7th route here: same page checks, no sign-in, no user step) and sends it as `X-Comcon-Sync`. Without it the answer is 403 and nothing runs, so no workflow is stored, forwarded, queued, returned or claimed. `workflow-push` also checks the body's types and size (64 MiB at most). The secret is random per node process, kept only in memory and never logged. It does not stop a program that runs on this computer (it can fetch the secret as the page does), as before; it does stop a client that only copies the page's headers.
  - The sign-in and linking routes (7): `pair`, `pair/state`, `link`, `unpair`, `auth/login`, `auth/register`, `oauth/{provider}/start`. Each keeps the page checks; `pair` needs the code, `link` the single-use link cookie from a sign-in the server confirmed, `unpair` only ends this browser's own waiting link, `auth/*` and `oauth/start` link only on the server's yes (another account gets 409), and `pair/state` answers as described above. Earlier versions of this file said "six"; that counted only the sync routes.

### Files it writes, changes or deletes
- **The Comcon data folder** (`%APPDATA%\Comcon`, `~/Library/Application Support/Comcon`, `~/.config/Comcon`): settings and sign-in, a local SQLite job database, logs, state files, the helper's PID file, and `comcon_supervisor.json` (a copy of ComfyUI's environment variables without secret-looking names, readable only by you, used to start ComfyUI again).
- **The login entry**, only after you turn on "Start ComfyUI again after a reboot" in the dashboard (off until then), plus the small `comcon_boot_hook.py`: `ComconBootRecover` under the Windows Run key, a systemd user unit or autostart file (Linux), a LaunchAgent (macOS). `python uninstall.py` removes it.
- **ComfyUI's output folder:** `jobs/metadata.py` rewrites the PNG files of Comcon jobs (temp file, then replace) to add a `comcon` text entry with the job details and workflow. `connection/messages.py` moves an output file to your operating system's trash (`send2trash`) when you delete the image in the dashboard; only files inside the output folder.
- **ComfyUI's input folder:** since 2.3.107 `jobs/media_prep.py` writes here, only for a step of a movie run: a copy of a clip or sound that is already in ComfyUI's output, temp or input folder, or the sound of such a clip as a wav. The files are named `comcon_<job>_<node>.<ext>` (with the input's name added when one node gets two), at most 512 MiB each, written through a `.part` file. If the job fails or is cancelled before ComfyUI accepts it, the node removes the files it made for that job, by their exact path and only if they are unchanged; it never removes a file that was there before. The files of a job that rendered stay, like any other input. Nothing is downloaded. The node has no upload route of its own (since 2.3.91 there is no `/comcon/upload-media`). Images the service uploads through ComfyUI's own `POST /api/upload/image` (the tunnel list above) land there, written by ComfyUI.
- **The model folders:** `power_tools/download.py` downloads allow-listed files into one of ComfyUI's model folders (`checkpoints`, `loras`, `vae`, `controlnet`, `clip`, `clip_vision`, `unet`, `diffusion_models`, `embeddings`, `upscale_models`, `gguf`; the allow list in this release has files for `checkpoints` and `vae`), through a `.part` file that it removes if the download fails. The node also reads the free space of those folders and the names of the model files in them.

### Environment variables
- **Read:** `APPDATA`, `XDG_CONFIG_HOME`, `XDG_SESSION_ID`, `DISPLAY`, `WAYLAND_DISPLAY`, `SystemRoot`, `PROCESSOR_IDENTIFIER`, and the node's own `COMCON_*` and `LOCAL_LLM_*` settings. The node copies ComfyUI's whole environment, minus names that look secret, into `comcon_supervisor.json` (above).
- **Changed:** `__init__.py` removes one legacy variable of an older node version (`os.environ.pop`) from ComfyUI's own process at start; `uninstall.py` sets `COMCON_UNINSTALL=1` in the uninstaller's own process only. Nothing else is set. The helper starts the restarted ComfyUI with that saved environment, plus a few `COMCON_` markers, as the new process's environment.
- **`os.execv` / `os.execve`:** the node wraps these in ComfyUI's process so that a ComfyUI-Manager restart is recorded and the helper does not start a second ComfyUI. It changes nothing else about them.
The node does not read your browser data, SSH keys, cloud credentials or password stores.

## Config backup file (2.3.105)

Next to `comcon_config.json` the node keeps `comcon_config.json.bak`, a same-content copy it restores from if the config is ever found half-written. It holds the same worker token as the config and is written with the same owner-only permissions; treat it exactly like the config file.
