# Changelog
All notable changes to comcon-node. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [2.3.121] - unreleased
### Added
- Joining videos: each meeting point can have its own transition (cut, crossfade or fade through black), and an "even loudness" choice brings the clips' sound to one level.

## [2.3.120] - unreleased
### Fixed
- After a send that fails part way, nothing else is written on that connection, not even by a send that was already waiting.

## [2.3.119] - unreleased
### Changed
- Your computer compresses the list of its ComfyUI nodes and models before it sends it to Comcon. The upload is several times smaller, so it is far less likely to time out on a slow line.

## [2.3.118] - unreleased
### Added
- The app can show a small picture of a video before the video has crossed your computer's upload. Your computer makes it when the app asks and writes nothing to disk.

### Fixed
- A render that takes more than 2 hours is no longer dropped. Comcon waits as long as ComfyUI is working on it, up to 24 hours, and a job waiting behind it is not failed for being quiet.
- With the computer's disk full, ComfyUI starts. It hung while loading Comcon and never came up.
- A job is no longer marked as failed when the line between Comcon and ComfyUI closes while it is still being made. Comcon asks ComfyUI what became of it and sends the result. If ComfyUI no longer knows the job, the job fails and says so.

## [2.3.117] - 2026-12-30
### Fixed
- After a sign-out that could not be saved, the message names the step that brings the Sign out button back: restart ComfyUI.
- On Windows, the connection to Comcon no longer breaks when a large file arrives while the computer is sending previews.
- Signing in again right after a sign-out connects at once while the server answers. It could wait up to 10 seconds for the old connection to end.
- After a send that fails, the connection is opened again instead of carrying a damaged message.
- The light copy of a large joined film drags smoothly on the app's timeline: it has a key frame every 12 frames. The copy is bigger, up to about 80% more for a short still film, and still far smaller than the film.

## [2.3.116] - 2026-12-29
### Fixed
- A run whose result file was deleted meanwhile (ComfyUI answers an unchanged workflow with the earlier file) is no longer shown as done with a picture that can't be opened. It says "The file of this result was deleted. Run it again.", and running again makes the file again.
- With ComfyUI stopped and its page still open, the Comcon panel says ComfyUI is not responding instead of showing the welcome card.

## [2.3.115] - 2026-12-28
### Changed
- The sound track of a joined video takes its fade in and its fade out separately.
- The Comcon panel shows where the connection stands: connecting, taking longer than usual, connected, reconnecting, or what went wrong and what to do. The dashboard button works once comcon.run has answered, and the panel shows which account the computer is signed in to.

### Fixed
- The logo dot turns green within about a second of connecting; it could stay red for up to 10 seconds after a sign-in.
- After Sign out the logo dot no longer says the computer was removed from the account.

## [2.3.114] - 2026-12-28
### Fixed
- The Comcon panel in ComfyUI says what went wrong instead of showing the welcome card or a single word: opened from another computer or by a computer name, a ComfyUI error, a Link click that was refused, and a sign-out that could not be saved.
- A wrong password or a lost connection no longer empties the email field.

## [2.3.113] - 2026-12-27
### Added
- A joined video can have a sound track over the whole film: one sound file, a volume for it and for the clips' own sound, and a fade in and out. It starts again when it is shorter than the film.
- A large joined video gets a second, smaller copy for watching in the app, so it starts sooner on a slow connection. Downloads and Media keep the full video, and deleting the video deletes the copy too.

## [2.3.112] - 2026-12-25
### Fixed
- A joined video can start playing before it has fully arrived: its index is now at the start of the file, and its sound sits next to the picture it belongs to.
- A joined video that had to be re-encoded now stores each frame in one piece, like the clips it is made from. Before, a frame was split into several pieces.
- A join whose video cannot be finished, for example because the disk is full, now ends as failed instead of done.

## [2.3.111] - 2026-12-24
### Fixed
- When you delete a job with its media while it runs, the files it had already finished go to that computer's trash too. A job you only stop keeps its files.
- When ComfyUI refuses two results of one job, each line in the job's log names its own reason.
- When a copied disk is refused again after a good connection, the ComfyUI window says so again.
- A ComfyUI tab that stayed open over an update no longer runs the old Comcon page for days: it reloads itself once, but only after a minute in the background, with nothing running or waiting, no window open in ComfyUI and no unsaved change in any open workflow.
- When a job only opened a file (for example with Load Video) and saved no new one, the node tells the server so, and the job shows that reason instead of a general one.
- After a node update, Comcon's workflow editor draws the graph picture again instead of showing the one an older node drew.
- When two ComfyUI tabs are open and one still runs the page from before an update, the up-to-date tab draws the graph picture.
- The graph picture is complete when the display scale changed while the ComfyUI tab was in the background, and it shows the nodes when ComfyUI's "Nodes 2.0" is on.

## [2.3.110] - 2026-12-24
### Added
- When a disk was copied to another computer and both connect, the ComfyUI window says so and tells you how to give the copy its own identity.
- When ComfyUI refuses one result of a job and makes the others, the job's log says which result is missing and why. Before, the job ended as done without a word.
### Fixed
- A video that a node only loaded no longer counts as a result of the job. It could give the job the wrong clip length, or make a job you stopped inside ComfyUI look completed.
- "Refresh models" names the GGUF files of the ComfyUI-GGUF pack too.
- After the server signs a computer out, and right after you sign in, the Comcon panel shows the right sign-in state at once.
- The README says which file names the node sends for the lists in Comcon, and names the ComfyUI versions it was tested on.

## [2.3.109] - 2026-12-24
### Fixed
- The graph picture in Comcon's workflow editor shows every node again on newer ComfyUI versions, and it is complete when Windows or the browser scales the display.
- The Comcon button no longer disappears from ComfyUI's left bar the first time you open a new ComfyUI.
- After you change your Comcon password, a ComfyUI without the `websocket-client` package now shows the sign-in card too, in less than a minute. Before, it kept saying "This ComfyUI is linked."
- The sign-in card after a password change no longer goes away again for a few minutes when a sign-in answer was already on its way.

## [2.3.108] - 2026-12-24
### Fixed
- Several refresh requests from the dashboard at once no longer make the node scan your models folders again for each one: those that come during a scan share the next one.
- Saving a setting from the dashboard (start after a reboot, restart after a crash, analytics consent, local Comi model) no longer delays a Stop on a slow disk.
- After you change your Comcon password, the Comcon panel in ComfyUI shows the sign-in card within a few seconds. Before, it kept saying "This ComfyUI is linked." until you pressed Sign out or restarted ComfyUI. A lost connection or a server that does not answer does not bring up that card.

## [2.3.107] - 2026-12-23
### Added
- Clips and sound can follow each other from step to step. When Comcon asks for it, the node copies a clip that is already on this PC into ComfyUI's input folder, saves the sound of a video there as a wav, and sets a workflow's length so the video covers its sound. It reads only files in the output, temp and input folders and never downloads anything. A step that cannot be done fails the job with a clear reason instead of rendering the wrong file, and the files made for a job that fails or is stopped before its render are removed again.
- Before such a step the node can ask ComfyUI to unload the models of the job before it, when the new job uses different ones and ComfyUI has nothing running or waiting.
### Fixed
- ComfyUI 0.50.0 prints a warning for every address the node used without `/api` in front, because ComfyUI plans to remove those. The node now uses the `/api` addresses, so the warnings are gone and jobs, Stop and media keep working after the removal. On a ComfyUI from before June 2024, which has only the old addresses, the node keeps using those.
- Stop no longer waits while the node scans your nodes, models and disk space for the dashboard.
- The README no longer lists macOS next to Windows and Linux: the node has not been tested on a Mac yet. It may work, and nothing in the node changed for it.
- A job you stopped more than 30 seconds before it ended no longer reports a result, neither directly nor in the later re-send.

## [2.3.106] - 2026-12-22
### Fixed
- A model file you add to ComfyUI's diffusion_models or unet folder (LTX, Wan, MiniMax, GGUF builds) now shows up in Comcon within about a minute, like checkpoints and LoRAs do. Before, it took up to about 14 minutes.

## [2.3.105] - 2026-12-22
### Fixed
- Saving a setting (or signing out) while Windows or a virus scanner briefly locks `comcon_config.json`, or after a half-written file, no longer erases your worker link. The node now tells a locked file from a missing or damaged one, never writes over a locked one, restores a damaged one from the `.bak` copy next to it, and writes through a flushed temp file. The `.bak` holds the same worker token as the config and has the same owner-only permissions.
- ComfyUI no longer freezes while the node waits on the network: the status page, the sign-in token request and editor syncing no longer block ComfyUI's event loop.
- Large results through the tunnel no longer take several times their size in memory: files up to the backend's limit (about 48 MiB) are sent in pieces, and a larger one is refused straight away with a clear 413 instead of after reading it all.
- A result that is sent again after an outage keeps its output folders (subfolder and type), instead of arriving as plain output files.
### Changed
- The node sends its machine identifier with its poll, token and sync requests (and a User-Agent on the node-registry sync), so the backend can tell workers apart even when two share the same name label. A refused node-registry sync (403) is now logged as a warning.

## [2.3.104] - 2026-12-22
### Fixed
- Joining very short clips with a crossfade no longer makes the sound shorter than the picture. Before, a clip shorter than the half-second seam was blended into its neighbours twice on the sound side, so the joined sound could end a fraction of a second early (for example 3.75 s of sound under 4.0 s of picture). The sound now follows the same seams as the picture for clips of any length.

## [2.3.103] - 2026-12-21
### Security
- The ComfyUI tab's editor sync calls now need a secret that only the node's own script in the tab gets (a new `/comcon/sync-token` route, same page checks, no sign-in and no step for you). A program that only copies the page's headers can no longer push a workflow to Comcon, read a queued one or claim an editor command. The workflow push also checks the size and kind of what it receives. A tab that is still running an older script across this update is not counted as an open tab, so the dashboard opens a fresh one that loads the new script. SECURITY.md now lists every route that works without a pairing session (14, not 6).
- Windows only: if recording an in-place ComfyUI restart fails, the node now logs a warning instead of staying silent.
### Fixed
- A worker whose GPU name ComfyUI reports with a memory-allocator suffix other than `cudaMallocAsync` (for example "RTX 5060 Ti : native") is now named "Ubuntu - RTX 5060 Ti" with nothing added, also when you clear its custom name.
### Changed
- Package metadata: an OS classifier was added.

## [2.3.102] - 2026-12-20
### Fixed
- Joining clips with sound no longer holds the whole sound track in memory. Before, a long join (up to 10 minutes) used about 210 MB of RAM just for the sound. The node now decodes and encodes the sound in small pieces, so the memory use stays small however long the join is, and stopping a join or hitting its time limit now takes effect while the sound is being written, too.

## [2.3.101] - 2026-12-20
### Added
- Join clips on your PC. The node can now join video clips that are already in ComfyUI's folders into one MP4 in your output folder, with a cut, a crossfade or a fade through black between clips, with or without sound, and report its progress. It can also save one picture of a clip, its last frame or the frame at a time, to ComfyUI's temp folder. It reads only files in the output, temp and input folders and never downloads anything. Stopping a join does not pause your runs. This adds the `av` (PyAV) package to the node's requirements.

## [2.3.100] - 2026-12-18
### Fixed
- Usage telemetry counts your runs again. If you share usage data, the node now reports how many workflows it ran, how many images they made and which node types they used. Since 2.3.43 these counts were always sent as 0.

## [2.3.99] - 2026-12-16
### Fixed
- After you stop one job of a run, the run's next jobs no longer pause for 3 to 6 seconds now and then. The server sends a stop more than once to make sure it arrives; the node now treats a repeat as the same stop, not a new one.

## [2.3.98] - 2026-12-15
### Fixed
- After you stop one job of a run, the run's next jobs start right away again. Before, the next two jobs after a stop each waited about 3 seconds before starting.
- When two Save nodes write files with the same name into different folders, the node now reports both. Before, the second one was left out, so chaining that Save node's image into another slot was refused.

## [2.3.97] - 2026-12-15
### Fixed
- Stopping a job while it renders no longer leaves the worker idle for several seconds. The node now sees the stop at once and asks for the next job of the run 3 seconds later, as it does for any other stop.
- A job stopped from ComfyUI's own window now shows as failed ("Stopped in ComfyUI") on your dashboard, not as completed with no pictures.

## [2.3.96] - 2026-12-14
### Fixed
- Stopping one job of a chained run no longer pauses the rest of the run for 30 seconds. After a stop, the node now asks for the next job again after 3 seconds, so the work that is still ready starts right away. A stop still stops the jobs that depended on the stopped one.

## [2.3.95] - 2026-12-14
### Changed
- The ComfyUI console carries less: a normal start prints one line, `[Comcon] Connected to comcon.run.`, plus one line asking you to turn on "Share usage and diagnostics data" when it is off. Everything else the node prints is a problem or a step you need to take, each as one short line under the one `[Comcon]` prefix (the launch-window lines no longer say `COMCON:`, and the duplicate-port box is one line).
### Removed
- The privacy wording from the start line, and the "Usage analytics is now on/off" lines. What the setting covers is in the privacy policy.
- The "A Comcon job failed" line: ComfyUI already prints the failure, and the full error is on your dashboard.
- The data directory line from the installer, and the start-after-reboot guard's line when ComfyUI simply stays off.

## [2.3.94] - 2026-12-14
### Fixed
- The workflow picture comcon.run shows for your editor is no longer saved at low resolution when ComfyUI is still starting: the capture waits for the page to be ready, and a capture that lands at low resolution tries once more at full resolution. When a low-resolution picture still happens, the worker now tells comcon.run why, so the cause can be found.

## [2.3.93] - 2026-12-13
### Added
- Each output file the worker reports now names the ComfyUI node that wrote it (`node_id`), on every path: the live run events and the history fallbacks. With two Save Image nodes in a workflow, comcon.run can chain the image you picked from the right node, and never a Preview Image. Older comcon.run servers ignore the new field.

## [2.3.92] - 2026-12-10
### Fixed
- A model file you add to ComfyUI (a LoRA, checkpoint, VAE or ControlNet) shows up on comcon.run within about a minute. Before, the worker sent its model list again only every 12 minutes or so, so a new file could stay invisible for up to 15 minutes.

## [2.3.91] - 2026-12-06
### Fixed
- A job this worker took but never started is handed out again: comcon.run may read ComfyUI's queue (`GET /api/queue`, nothing else on that path) through the tunnel to check that the job is not still running or waiting before it does. 2.3.89 and 2.3.90 refused that read, so such a job stayed stuck.
- Signing in with Google or GitHub: the panel moves on as soon as the sign-in is done, even when the sign-in window stays open or is hidden behind ComfyUI, and closes that window. Before, it showed "Connecting…" until the window closed, for up to 2 minutes.
### Removed
- The `/comcon/image` route (serve an output file to the dashboard) and the `/comcon/upload-media` route (save an attached file into ComfyUI's input folder). The dashboard has not used either for a while, so they were reachable routes that served no one.
### Security
- The tunnel's list of ComfyUI requests matches each path exactly to its end: a request with a line break or another control character in it is refused.

## [2.3.90] - 2026-12-04
### Changed
- Signing in is the pairing: sign in in the Comcon panel (email, Google or GitHub), click **Link and open dashboard**, and the panel works in this browser until **Sign out**. The node links the browser only after the Comcon server confirms that your account owns this worker; another account is refused. No pairing code at start; it is asked for only when a never-linked ComfyUI is opened from another computer.
- Removed from the panel: "Pair another browser", "Unpair this browser" and "Model servers on your network" (list them in `comcon_config.json` as `llm_allowed_hosts`, see README).
- **Sign out** signs this ComfyUI out of your account, as before 2.3.89: the worker goes offline until you sign in again. **Open dashboard** opens comcon.run as a plain link; you use your browser's own comcon.run sign-in.

## [2.3.89] - 2026-12-03
### Security
- The Comcon panel works only in a browser you paired with this ComfyUI: the node writes a pairing code to the terminal ComfyUI was started from (and to a file only your user can read), you type it once in the panel. Without pairing, every panel route answers 401 and returns no account details. The code is never written to ComfyUI's own log.
- A container's network gateway no longer counts as this computer.
- The model server Comi uses must be a plain host name or IP address that you added on this worker (this computer is always allowed). Link-local and cloud metadata addresses are always refused.
- Image metadata is written only to files inside ComfyUI's output folder.

## [2.3.88] - 2026-12-02
### Changed
- Code comments no longer carry internal ticket or check names.
- A PID file with bytes that are not text no longer stops the node from reading it.
- The README names the ComfyUI versions the node was tested on (0.18.1 and 0.20.1).

## [2.3.87] - 2026-12-02
### Changed
- SECURITY.md lists every process the node starts or stops, every host it contacts and every folder it writes.
- No file in the package starts a shell: the launcher of the Windows boot guard is not part of it any more.
- Two internal imports and two file reads use plain forms.

## [2.3.86] - 2026-12-01
### Changed
- The console connection lines name the server this install talks to.
- The "Connected" line is printed only after the server has accepted the connection.
- The sign-in message after a refused sign-in also names the email verification step.
- LICENSE holds the GPL-3.0 text only; the copyright and "or later" notice are in NOTICE.
- The worker no longer sends two fields at connect time that nothing read.
### Fixed
- The panel opened by a network address says it only works on the computer that runs ComfyUI and links the dashboard, instead of showing a sign-in screen that cannot work there.
- The start-after-reboot status says "at login" unless this user's services start without a login.
- SD-Turbo models are recognised as SD2 at 512, not SDXL.

## [2.3.85] - 2026-12-01
### Added
- Comi on your own computer can ask which model is loaded in LM Studio or Ollama and use that one, so it is no longer chosen a second time in Comcon.
### Changed
- httpx is now a normal dependency, installed with the node. Comi on a local model needs it.

## [2.3.84] - 2026-11-30
### Changed
- A new install gets its own random machine id, stored in the Comcon data folder. Before, it was derived from the hardware, so machines cloned from one image (rented GPU boxes, VM templates) shared it and could not both be used.
- Existing installs keep their id. Deleting the Comcon data folder now makes the machine appear as a new worker; the old one stays in your list as offline.

## [2.3.83] - 2026-11-30
### Fixed
- Signing in with email and password works again. Before, the panel answered "Could not reach Comcon server" even though the sign-in had succeeded.
- A failed sign-in or sign-up now shows its reason in the panel instead of an empty line.
- After Create Account the panel asks you to check your email and verify, instead of looking signed in.
- The Comcon icon in the ComfyUI sidebar is placed below Templates on newer ComfyUI too, where it was cut in half together with the Templates icon.
### Changed
- The panel uses the same blue as the Comcon website.

## [2.3.82] - 2026-11-24
### Fixed
- A worker that connects by polling now works out its own name (operating system and GPU) the same way a live-connected worker does, as soon as ComfyUI is ready. Before, it never did, so it could not take jobs or send its node list to Comcon.

## [2.3.81] - 2026-11-24
### Fixed
- A worker that connects by polling (transport: poll, or when the websocket-client package is missing) now sends its node list to Comcon, the same way a live-connected worker does. Before, Comcon could not check workflows against it, so they stayed "Unvalidated".

## [2.3.80] - 2026-11-24
### Changed
- A running job now shows a live preview of the image in the Comcon job queue while ComfyUI samples it. When ComfyUI was started without previews, comcon-node asks for the cheapest preview kind (latent2rgb) for its own jobs only; a preview setting you chose is kept. The preview frame stays in memory on your machine and is relayed to your own dashboard while the job runs; it is never saved.
- The next job of a batch starts sooner: the job claim, step progress and result reports reuse one connection to Comcon instead of opening a new one for each.

## [2.3.79] - 2026-11-19
### Fixed
- Windows: the Comcon metadata (job details and the workflow) is now added to output PNGs that another program, such as an antivirus scan, briefly held open; before, about 1 in 9 images on a Windows worker was saved without it. A miss that still happens is logged as a warning with its reason.

## [2.3.78] - 2026-11-18
### Fixed
- Linux/macOS: when ComfyUI is started through a pipe (for example `start.sh 2>&1 | tee`) and another start takes it over, the old terminal now shows the existing "moved" line, once. A terminal that cannot be proven to be the launch's own gets nothing.

## [2.3.77] - 2026-11-18
### Changed
- The README points to the new place of the usage switch: Settings > Privacy.
- The console line shown when usage data is off now names the switch: Comcon Settings -> Privacy -> "Share usage and diagnostics data".
- The typed prompt is written into the bound prompt node's own text widget (`text`, `string` or `tags`, subgraphs included), so prompt nodes whose widget is not named `text` (for example Qwen `string`, ACE-Step `tags`) get the prompt. A node whose only text input is a link keeps today's behaviour.

## [2.3.76] - 2026-11-15
### Fixed
- A job is no longer started twice when the connection to Comcon drops and comes back while it runs, so the same picture is not made twice.
- Adding Comcon's details to a saved image can no longer damage the image file.
- A finished image is listed once, not twice.

## [2.3.75] - 2026-11-13
### Fixed
- Checking a large model that is already installed no longer drops the connection to Comcon, so Comi shows "already installed" instead of "the computer stopped responding".

## [2.3.74] - 2026-11-12
### Added
- Two starter image models can be downloaded through Comi (SD 1.5 and DreamShaper XL Turbo).
### Fixed
- A model kept in an extra ComfyUI model folder (extra_model_paths.yaml) now counts as installed, so it is not downloaded again.
- After a few automatic restarts, ComfyUI could stop starting on some graphics cards. Comcon no longer passes ComfyUI's own memory setting back to it on a restart.

## [2.3.73] - 2026-11-09

## [2.3.72] - 2026-11-09
### Changed
- The uninstaller and the README now point to the files in the scripts folder.
- Removed six temporary files that 2.3.71 kept so older installs could update safely.

## [2.3.71] - 2026-11-09
### Changed
- The uninstaller now works the same on Windows, macOS and Linux, stops the Comcon helper and signs the machine out.
- The node folder's top level now holds only the files ComfyUI and the installers need.

## [2.3.70] - 2026-11-09

### Fixed
- A new ComfyUI start no longer stops a program that only reuses the process number of an older ComfyUI; if Comcon cannot tell, the new start ends and the running one is left alone.

## [2.3.69] - 2026-11-09
### Security
- ComfyUI-Manager's folders stay unreachable through Comcon on Windows too.
### Fixed
- A server address that is not https now says so in the panel instead of "Not logged in".
- The README now lists exactly what Comcon can reach on your machine.

## [2.3.68] - 2026-11-08
First public release on GitHub and the Comfy Registry.
### Added
- Connects ComfyUI to your Comcon account: queue jobs from the dashboard and your phone, see progress and results.
- Stop, restart and automatic crash restart from the dashboard.
- Model downloads from a list shipped with each release, checked by SHA-256.
### Security
- Custom nodes and Python packages are never installed by the service.
- A local language model key is sent only to the address you set.
- Settings files that hold your sign-in are readable only by your user.
- The panel frames only the Comcon dashboard, over https.
