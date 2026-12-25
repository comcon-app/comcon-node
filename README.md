<div align="center">

<img src="assets/logo.png" alt="Comcon" width="320">

# Your ComfyUI. Anywhere.

<img src="assets/comcon-mobile.webp" alt="Running a ComfyUI batch from a phone with Comcon" width="300">

Run your own ComfyUI from any browser or phone. No port forwarding.

**Batches, schedules and an AI assistant for ComfyUI, running on your own GPU.**

[![License: GPL v3+](https://img.shields.io/badge/license-GPL--3.0--or--later-1e6ff5)](LICENSE)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-1e6ff5)
![Windows | Linux](https://img.shields.io/badge/Windows%20%7C%20Linux-1e6ff5)

[**Get started**](https://comcon.run) &nbsp;·&nbsp; 14-day free trial, no credit card

[Install](#quick-start) &nbsp;·&nbsp; [Docs](https://comcon.run/docs) &nbsp;·&nbsp; [Pricing](https://comcon.run/pricing) &nbsp;·&nbsp; [Support](#support)

<br>

<img src="assets/hero.webp" alt="The Comcon dashboard: a project with its batch rows and a gallery of results">

</div>

## Why Comcon

- 🖥️ **Your GPU, your models.** Jobs run in ComfyUI on your computer.
- 🗂️ **Batches without the busywork.** One workflow, a row for every variation, one click.
- 🌙 **Work while you are away.** Schedule runs for tonight or every day.
- 📱 **In your pocket.** Follow progress and browse results from your phone.

## What you can do

<table>
<tr>
<td width="50%" valign="top">

### Batch it
Pick the fields to change, add a row per variation, run them all.

<img src="assets/batch.webp" alt="Batch rows, one prompt per row">

</td>
<td width="50%" valign="top">

### Ask Comi
Describe what you want. Comi proposes a plan; you approve it before it runs.

<img src="assets/comi.webp" alt="Comi proposing a batch plan">

</td>
</tr>
<tr>
<td width="50%" valign="top">

### Schedule it
Run a project at a set time, once or daily.

<img src="assets/schedule.webp" alt="The schedule view">

</td>
<td width="50%" valign="top">

### See your machines
Live status for every connected computer, with Stop and Restart for ComfyUI.

<img src="assets/workers.webp" alt="Connected computers with their GPUs">

</td>
</tr>
</table>

<div align="center">

<img src="assets/phone.webp" alt="The gallery on a phone" width="300">
&nbsp;&nbsp;&nbsp;
<img src="assets/phone-queue.webp" alt="The job queue on a phone with a job running" width="300">

</div>

Some features need a paid plan; see [pricing](https://comcon.run/pricing).

## Quick start

**1. Install the node** (tested on ComfyUI 0.18.1 and 0.49.0, other versions are not tested yet; needs Python 3.10 or newer)

Not tested on macOS yet. It may work.

**For the git way you need git** (Windows: [git-scm.com](https://git-scm.com/downloads)). On Ubuntu or Debian: `sudo apt install git python3-venv` (`python3-venv` is for ComfyUI's virtual environment).

On Windows portable, `ComfyUI/custom_nodes` is inside the `ComfyUI_windows_portable` folder. The clone makes a `comcon-node` folder there.

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/comcon-app/comcon-node.git
cd comcon-node
```
Then install the dependencies into the Python that runs ComfyUI: on Windows portable double-click `scripts\install.bat`; on Linux or macOS run `bash scripts/install.sh` (it finds ComfyUI's `venv` or `.venv`; for conda, activate the environment first). Restart ComfyUI.

On Windows portable the full path is `ComfyUI\custom_nodes\comcon-node\scripts\install.bat`. When it worked, the script says `Done!`. After the restart the ComfyUI log says `[Comcon] Not signed in` until you sign in; that is expected.

**2. Sign in.**

1. Click the Comcon icon in the ComfyUI sidebar.
2. No account yet? Choose **Create Account**, open the email we send you and verify your address, then **Log In** in the panel. You can also continue with Google or GitHub.

**3. Run.**

1. Open [comcon.run](https://comcon.run): your computer is there and online. That is the sign that everything worked.
2. Create a project, load a workflow, press **Add row**, type a prompt, then press **Run**.

**ComfyUI on another machine (remote or without a screen):** open its page as `127.0.0.1` through an SSH tunnel, for example `ssh -L 8188:127.0.0.1:8188 user@machine`, then go to `http://127.0.0.1:8188` and sign in there.

## FAQ

**Do my models leave my computer?** No. Comcon receives the names of your node types and model files, not the files.

**Do I need to open a port or set up a VPN?** No. The node makes an outgoing encrypted connection to comcon.run.

**Can I keep using ComfyUI normally?** Yes. Comcon jobs wait in ComfyUI's queue like any other.

**Will it install custom nodes or Python packages by itself?** No.

**Can I host the dashboard myself?** Not with this node: it connects to the Comcon service at comcon.run.

## Privacy

- **Images made on your computer** pass through our servers encrypted in transit and held in memory only. We do not store them or thumbnails of them.
- **Prompts, workflows and job settings are stored** in your account, so jobs can be queued, scheduled, retried and shown.
- **Prompts are safety-checked** by OpenAI's moderation service before they run.
- **Comi** conversations are stored and processed by a cloud model through OpenRouter on zero-data-retention endpoints. Files you attach to Comi are stored for up to 90 days.
- **Usage analytics are off** until you opt in.

Full details: [Privacy Policy](https://comcon.run/privacy).

## The details

Everything the node does on your machine, in plain words.

<details>
<summary><b>What this node does on your machine</b></summary>
<br>

Everything below is what the code does. If you find a difference, please report it (see Security).

**Connections it opens**
- One WebSocket to the Comcon server (`https://comcon.run`), encrypted, signed in with your worker token. It stays open while ComfyUI runs and reconnects after 2, 4, 8, 16, then every 30 seconds; after about a minute it retries quietly every 60 seconds. It refuses a server address that is not `https`, except `localhost` for development.
- HTTPS calls to the same server to fetch jobs and report results.
- Model downloads, only from huggingface.co, only for files listed in `power_tools/allowlist.json` in this release, each checked by size and SHA-256.
- After a reboot, before it starts ComfyUI again, a plain network check (it opens a connection and sends nothing) to the Comcon server only, for up to 90 seconds. `COMCON_BOOT_NET_WAIT_S=0` turns it off.
- If you use a local language model with Comi, requests to the model server you choose in Comi settings (only its model API paths, no redirects). That server must be this computer, or a host name or IP address you list in `comcon_config.json` on this worker, for example `"llm_allowed_hosts": ["192.168.0.20"]` (plain host names or IP addresses only); any other address is refused. An API key you set in `LOCAL_LLM_API_KEY` is sent only to the `LOCAL_LLM_BASE_URL` in the same file (default `http://127.0.0.1:1234`): if your model server is elsewhere, set `LOCAL_LLM_BASE_URL` to it too.

**What it sends to Comcon**
- To identify your machine: OS, GPU, CPU, RAM, ComfyUI and Python versions, free disk space, and a hashed hardware ID.
- So the dashboard can build jobs: the names of your installed node types and model files (with their folder), and the names of files and folders that your nodes offer as choices, for example from ComfyUI's input folder, sent when it connects and about every 12 minutes. The files themselves are not sent with this list. Full paths that start with a Windows drive letter or a home folder are removed first; other full paths that a node offers can be included.
- While the Comcon tab is open in ComfyUI: that tab's workflow and a picture of its canvas, so the dashboard can show and edit it. Other tabs are never sent.
- Job results: images and videos from your machine reach the dashboard through the Comcon server. We pass them through; we do not store full-size copies.
- A small status message (node version, connected) while it is connected.
- Usage analytics, off until you opt in from your account (Settings > Privacy). They include job counts, the node types used, your custom-node and model file names and sizes, error types and VRAM. To turn them off on this machine whatever the account says, set `"telemetry_enabled": false` in `comcon_config.json`.

**What the Comcon service can do on your machine**
- Queue workflows in your ComfyUI and read, upload and delete files through ComfyUI's API, including the routes your installed custom nodes add, using the connection above. Your ComfyUI user files (saved workflows, settings) are reachable this way. ComfyUI-Manager and its own folders are not.
- Stop or restart ComfyUI when you press Stop or Restart in the dashboard. Deleted images go to your trash, and only from ComfyUI's output folder.
- It never installs custom nodes or Python packages.

**Processes and files on your machine**
- A small helper process (the supervisor) starts with ComfyUI. It restarts ComfyUI after a crash, carries out Stop and Restart, and keeps running after ComfyUI exits so the dashboard can start it again. It listens only on `127.0.0.1:17188` and acts only on messages carrying a key that changes at every boot. `COMCON_NO_SUPERVISOR=1` turns it off; `"auto_restart_on_crash": false` (or the dashboard switch) stops the crash restarts.
- If you start a second ComfyUI on the same port, the new one takes over and the older Comcon-started one is stopped (one ComfyUI per port).
- Only if you turn it on in Dashboard > Settings > Workers ("Start ComfyUI again after a reboot"; it is off until you do): a login entry that starts ComfyUI again after a reboot, only if ComfyUI was running when the PC went down: `ComconBootRecover` under the registry Run key (Windows), a systemd user unit `comcon-boot-recover.service` or an autostart file `comcon-boot-recover.desktop` (Linux), `run.comcon.boot-recover.plist` in LaunchAgents (macOS).
- After a reboot it waits up to 3 minutes for a missing drive that held your custom nodes or models, so ComfyUI does not start with them missing. `COMCON_BOOT_DRIVE_WAIT_S=0` turns it off.
- When ComfyUI is started without a terminal, a read-only window shows its output.
- The node does not change ComfyUI's own security settings (its origin check and page-framing rule stay as ComfyUI sets them).
- In the Comcon data folder: the environment variables ComfyUI needs to start again, only names on a fixed list and never one that looks like a secret (`comcon_supervisor.json`, readable only by you; the list is in `runtime/launch_env.py`), the small script the login entry runs (`comcon_boot_hook.py`), the pairing code when one was asked for (`comcon-pairing-code.txt`, removed once a browser pairs) and the linked browsers (`comcon_pair_sessions.json`, only a hash of each, readable only by you).
- Files: the Comcon data folder (settings, sign-in, a local job database, logs up to 3 MB, state files). The images Comcon jobs save get a `comcon` text entry with the job details and workflow, like ComfyUI's own workflow entry. When one step of a movie run uses the clip or sound of an earlier step, the node puts a copy (`comcon_<job>_<node>.<ext>`) in ComfyUI's input folder; it stays there after the render, like any other input. Between two such steps the node may ask ComfyUI to unload its models.

</details>

<details>
<summary><b>Connect your account</b></summary>
<br>

1. Click the Comcon icon in the ComfyUI sidebar and sign in (email, Google or GitHub), then click **Link and open dashboard**. Comcon checks with the server that your account owns this ComfyUI (or links a new one); another account is refused. The panel then works in this browser until you click **Sign out**. Only when this ComfyUI was never linked and you open it from another computer (for example with `--listen`, or in a container) does the panel, after you sign in, also ask for the pairing code from the terminal window ComfyUI was started from (it is also in `comcon-pairing-code.txt` in the Comcon data folder).
2. No account yet? Choose **Create Account**, open the email we send you and verify your address, then **Log In** in the panel. You can also continue with Google or GitHub.
3. Open [comcon.run](https://comcon.run): your computer is there and online. That is the sign that everything worked.
4. Create a project, load a workflow, press **Add row**, type a prompt, then press **Run**.

**ComfyUI on another machine (remote or without a screen):** open its page as `127.0.0.1` through an SSH tunnel, for example `ssh -L 8188:127.0.0.1:8188 user@machine`, then go to `http://127.0.0.1:8188` and sign in there.

The node stores a worker token for this machine in `comcon_config.json` in the Comcon data folder (below), readable only by your user. Removing the worker in the dashboard disconnects it. Sign out in the panel signs this ComfyUI out of your account: the worker goes offline until you sign in again.

Comcon data folder:
| OS | Folder |
|---|---|
| Windows | `%APPDATA%\Comcon` |
| macOS | `~/Library/Application Support/Comcon` |
| Linux | `~/.config/Comcon` |

</details>

<details>
<summary><b>Turn things off, uninstall</b></summary>
<br>

- Disconnect: **Sign out** in the Comcon panel (in the browser you signed in with), or remove the worker in the dashboard.
- Remove the login entry: the dashboard switch above, or `python uninstall.py` in the node folder.
- Uninstall: with ComfyUI closed, run the uninstaller from the `comcon-node` folder: Windows portable `..\..\..\python_embeded\python.exe uninstall.py` (or double-click `scripts\uninstall.bat`); other installs `python uninstall.py` with the Python that runs ComfyUI. It removes the login entry, stops the Comcon helper, signs this machine out of Comcon and removes it from your workers. Add `--remove-data` to also move the Comcon data folder to the trash. Then delete the `comcon-node` folder.

</details>

<details>
<summary><b>Troubleshooting</b></summary>
<br>

- **The worker does not show in the dashboard:** look for `[Comcon]` lines in the ComfyUI log, check you are signed in in the panel, and that this machine can reach `comcon.run` on port 443.
- **Jobs wait:** ComfyUI runs Comcon jobs after the job it is running now. Check the ComfyUI log for errors from the job itself.
- **Windows: "An Application Control policy has blocked this file" (WinError 4551):** Windows Smart App Control blocked a file ComfyUI or a custom node needs. The dashboard names the file. Right after a reboot a retry often works; if it keeps happening, Smart App Control does not trust that file, and the only fix is to turn Smart App Control off (Windows Security > App & browser control). Since the April 2026 Windows update you can turn it back on later.
- **Two ComfyUI installs on one computer:** under the same operating-system user they share one Comcon sign-in and show as one worker.

</details>

## Support

- 🐞 Bug in the node: open an issue with your OS, ComfyUI version and the `[Comcon]` log lines.
- ✉️ Account or billing: [support@comcon.run](mailto:support@comcon.run)
- 🔒 Security report: see [SECURITY.md](SECURITY.md).

This repository is a generated copy of the source we maintain: accepted changes are applied there and appear in the next release.

## License

GPL-3.0-or-later, see [LICENSE](LICENSE). Using the Comcon service is covered by the [terms](https://comcon.run/terms) and [privacy policy](https://comcon.run/privacy).
