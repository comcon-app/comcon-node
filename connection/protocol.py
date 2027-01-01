"""The node <-> backend control-WebSocket protocol catalog (SSOT-D37 MASTER).

ONE place that states what crosses the worker control WS (`/api/worker/live/ws`):
the message types in each direction and who reads them, the WORKER_HELLO
fields, the close codes, and the keepalive/probe timing that couples the two
sides. Without a single catalog, a node could send a frame no backend branch
reads, or keep a handler for a query the backend never sends, without anything
going red.

Why it lives HERE: comcon-node ships to users separately and cannot import
backend code, and the prod image excludes comcon-node/ (.dockerignore). So the
node owns the master and the backend keeps a data MIRROR in
backend/core/worker_ws_protocol.py, pinned equal by
backend/tests/test_worker_ws_protocol_ssot.py (which also checks every entry
against the real senders and readers on both sides).

PURE DATA. No imports: the backend golden test loads this file by path.
"""

PROTOCOL_VERSION = 1

# --- node -> backend --------------------------------------------------------
# "read": the backend's worker_live_ws loop has an explicit branch for it.
# "ignored": the backend drops it on purpose (debug log, never "unknown
# message type"); the reason says why the node still sends it.
NODE_TO_BACKEND = {
    "WORKER_HELLO": {"backend": "read"},
    "WORKFLOW_CHANGED": {"backend": "read"},
    "GRAPH_SNAPSHOT": {"backend": "read"},
    "HTTP_RESPONSE": {"backend": "read"},
    "HTTP_RESPONSE_CHUNK": {"backend": "read"},
    "TELEMETRY": {"backend": "read"},
    "PING": {"backend": "read"},
    "PONG": {"backend": "read"},
    "WORKER_OFFLINE": {"backend": "read"},
    "REGISTRY_SYNC_READY": {"backend": "read"},
    "REGISTRY_SYNC_FAILED": {"backend": "read"},
    "POWERTOOL_STATUS": {"backend": "read"},
    "WORKER_STOP_RESULT": {"backend": "read"},
    "IMAGE_DELETE_RESULT": {"backend": "read"},
    "INVENTORY_REFRESH_RESULT": {"backend": "read"},
    "VIDEO_LAST_FRAME_RESULT": {"backend": "read"},
    "VIDEO_JOIN_PROGRESS": {"backend": "read"},
    "VIDEO_JOIN_RESULT": {"backend": "read"},
    "LLM_CANCEL_ACK": {"backend": "read"},
    "WORKER_SETTINGS_RESULT": {"backend": "read"},   # login entry state
    "POWERTOOL_ACK": {
        "backend": "ignored",
        "reason": "informational accept; progress and the terminal outcome ride "
                  "POWERTOOL_STATUS frames correlated by command_id",
    },
}

# Types the backend still reads only for OLDER nodes; no current node sends them.
BACKEND_LEGACY_READS = {
    "node_progress": "retired in node 2.3.39; "
                     "nodes 2.3.31-2.3.38 still relay it, dropped quietly",
}

# --- backend -> node --------------------------------------------------------
# "handled": comcon-node connection/messages.py:_handle_message has a branch.
# "ignored": the node drops it on purpose (reason given).
BACKEND_TO_NODE = {
    "HELLO_ACK": {"node": "handled"},
    "PING": {"node": "handled"},
    "PONG": {"node": "handled"},
    "HTTP_REQUEST": {"node": "handled"},
    "LLM_REQUEST": {"node": "handled"},
    "LLM_CANCEL": {"node": "handled"},
    "LOAD_WORKFLOW": {"node": "handled"},
    "EMBED_MODE": {"node": "handled"},
    "GET_WORKFLOW": {"node": "handled"},
    "JOB_AVAILABLE": {"node": "handled"},
    "JOB_CANCEL": {"node": "handled"},
    "IMAGE_DELETE": {"node": "handled"},
    "VIDEO_LAST_FRAME": {"node": "handled"},
    "VIDEO_JOIN": {"node": "handled"},
    "WORKER_STOP": {"node": "handled"},
    "FORCE_LOGOUT": {"node": "handled"},
    "USER_SWITCHED": {"node": "handled"},
    "USER_DATA_DELETE": {"node": "handled"},
    "TELEMETRY_CONFIG": {"node": "handled"},
    "WORKER_SETTINGS_UPDATE": {"node": "handled"},
    "COMI_LLM_CONFIG": {"node": "handled"},
    "INVENTORY_REFRESH": {"node": "handled"},
    "POWERTOOL_DOWNLOAD": {"node": "handled"},
    "POWERTOOL_INSTALL": {"node": "handled"},
    "ERROR": {
        "node": "ignored",
        "reason": "always followed by a close; the close code carries the meaning",
    },
    "FORCE_DISCONNECT": {
        "node": "ignored",
        "reason": "admin kick; the backend closes 4000 right after and the close "
                  "drives the reconnect",
    },
    "server_restart": {
        "node": "ignored",
        "reason": "shutdown hint; the close that follows drives the reconnect",
    },
}

# --- POWERTOOL_INSTALL (backend -> node) ---------------------------------------
# The node does not install custom nodes or Python packages on a backend
# command. It answers every POWERTOOL_INSTALL with one terminal POWERTOOL_STATUS
# failure carrying this message, which the dashboard shows as is.
POWERTOOL_INSTALL_UNSUPPORTED = (
    "This version of comcon-node does not install custom nodes. "
    "Install them with ComfyUI-Manager, then restart ComfyUI."
)

# --- WORKER_STOP (backend -> node) ---------------------------------------------
# ONE command for the dashboard's Stop and Restart. "intent" absent == "stop"
# (an older node ignores the field -- so it would STOP on a restart;
# that is why the backend sends intent "restart" only to a node at or above
# WORKER_RESTART_MIN_NODE_VERSION and answers 409 restart_unsupported otherwise).
# The node answers both with the same WORKER_STOP_RESULT (stopping |
# stop_unavailable + reason): a restart IS the stop, followed by the
# supervisor's normal relaunch.
WORKER_STOP_FIELDS = {
    "type": {"type": "str", "required": True},
    "intent": {"type": "str", "required": False},
}
WORKER_STOP_INTENTS = ("stop", "restart")
WORKER_RESTART_MIN_NODE_VERSION = "2.3.47"

# --- LLM_CANCEL (backend -> node) / LLM_CANCEL_ACK (node -> backend) ----------
# When the backend no longer waits for an LLM_REQUEST, the node aborts it --
# shuts the dial socket, the local model stops generating. request_id is the
# LLM_REQUEST's own id; cmd_id is this command's id, echoed in the ACK so a
# late ACK can never be read as another cancel's. Sent ONLY to a node at or
# above LLM_CANCEL_MIN_NODE_VERSION (an older node drops unknown types, but the
# backend never relies on that). Outcomes: "cancelled" (was in flight,
# aborted), "unknown" (nothing in flight with that id: already answered or
# never seen, a logged no-op), "invalid" (the frame had no usable request_id).
LLM_CANCEL_FIELDS = {
    "type": {"type": "str", "required": True},
    "cmd_id": {"type": "str", "required": True},
    "request_id": {"type": "str", "required": True},
}
LLM_CANCEL_ACK_FIELDS = {
    "type": {"type": "str", "required": True},
    "cmd_id": {"type": "str", "required": True},
    "request_id": {"type": "str", "required": True},
    "outcome": {"type": "str", "required": True},
}
LLM_CANCEL_OUTCOMES = ("cancelled", "unknown", "invalid")
LLM_CANCEL_MIN_NODE_VERSION = "2.3.49"

# --- WORKER_HELLO -------------------------------------------------------------
# required=True: every current node always sends the key (the value may be
# empty / None as the type says). Optional keys are sent only when known.
HELLO_FIELDS = {
    "type": {"type": "str", "required": True},
    "comfyui_url": {"type": "str", "required": True},
    "hostname": {"type": "str", "required": True},
    "version": {"type": "str", "required": True},
    "timestamp": {"type": "int", "required": True},
    "signature": {"type": "str", "required": True},
    "machine_id": {"type": "str", "required": True},
    "launch_id": {"type": "str", "required": True},
    "os_name": {"type": "str", "required": True},
    "gpu_name": {"type": "str", "required": True},
    "python_version": {"type": "str", "required": True},
    "cpu_model": {"type": "str", "required": True},
    "ram_total_mb": {"type": "int|None", "required": True},
    "autostarted_at": {"type": "str|None", "required": True},
    "app_control": {"type": "dict|None", "required": True},
    # Sorted sha256 digests of
    # the shipped allowlist.json entries (power_tools.node_allowlist.entry_digest).
    "model_allowlist": {"type": "list[str]", "required": True},
    "comfyui_version": {"type": "dict", "required": False},
    # Sent, True, only when the node's
    # code version and its pyproject.toml disagree (an interrupted update).
    "partial_update": {"type": "bool", "required": False},
    # {surface, supervisor_started_at}.
    "console_facts": {"type": "dict|None", "required": True},
}

# --- IMAGE_DELETE (backend -> node) -------------------------------------------
# The frame of the durable delete queue (backend/core/image_delete_queue.py).
# image_id is the queue row id (echoed back verbatim in IMAGE_DELETE_RESULT).
# Exactly one of abs_path / filename names the target. expect_mtime_max
# is the identity bound: the
# job's finish time + slack, as epoch seconds; the node refuses a file modified
# later (a newer file that reused the name). Absent = name-only (older rows /
# cloud-cache abs_path targets); older nodes ignore it.
IMAGE_DELETE_FIELDS = {
    "type": {"type": "str", "required": True},
    "image_id": {"type": "str", "required": True},
    "abs_path": {"type": "str|None", "required": True},
    "filename": {"type": "str", "required": False},
    "expect_mtime_max": {"type": "float", "required": False},
}
# The fixed codes the node puts in a failed IMAGE_DELETE_RESULT "error" (any
# other value is an OSError's free text, stored as "os_error"). PERMANENT ones
# reject the frame itself: a retry cannot fix them, the row closes "failed".
IMAGE_DELETE_ERROR_CODES = frozenset({
    "output_dir_unavailable", "path_outside_output_dir", "not_a_regular_file",
    "identity_mismatch", "send2trash_missing", "unexpected_error",
})
IMAGE_DELETE_PERMANENT_ERROR_CODES = frozenset({
    "path_outside_output_dir", "not_a_regular_file", "identity_mismatch",
})

# --- VIDEO_LAST_FRAME / VIDEO_JOIN (GUYLIST-1211 7-A, node 2.3.101) -----------
# Two video jobs the node does with PyAV, on files already in
# this PC's ComfyUI folders. The node NEVER fetches a URL: a cloud clip is staged
# into ComfyUI's input folder by the backend first. The flat frames name the
# file's folder "folder_type" (output|temp|input) because a top-level "type" is
# the message type; the clips[] entries of VIDEO_JOIN are nested, so they keep
# "type".
VIDEO_FOLDER_TYPES = ("output", "temp", "input")
VIDEO_BETWEEN = ("cut", "crossfade", "fade_black")
VIDEO_SOUND = ("keep", "none")
VIDEO_QUALITY = ("original", "high", "smaller")
VIDEO_JOIN_STEPS = ("fetch", "join", "save")

# VIDEO_LAST_FRAME (backend -> node): one PNG of a clip, written to temp.
# at_s absent/None = the last frame; else the frame at that time (a trim end).
VIDEO_LAST_FRAME_FIELDS = {
    "type": {"type": "str", "required": True},
    "request_id": {"type": "str", "required": True},
    "filename": {"type": "str", "required": True},
    "subfolder": {"type": "str", "required": True},
    "folder_type": {"type": "str", "required": True},
    "at_s": {"type": "float|None", "required": False},
}
# VIDEO_LAST_FRAME_RESULT (node -> backend). On failure only request_id, ok
# false and error are meaningful.
VIDEO_LAST_FRAME_RESULT_FIELDS = {
    "type": {"type": "str", "required": True},
    "request_id": {"type": "str", "required": True},
    "ok": {"type": "bool", "required": True},
    "filename": {"type": "str", "required": False},
    "subfolder": {"type": "str", "required": False},
    "folder_type": {"type": "str", "required": False},
    "width": {"type": "int", "required": False},
    "height": {"type": "int", "required": False},
    "at_s": {"type": "float", "required": False},
    "error": {"type": "str|None", "required": True},
}
# VIDEO_JOIN (backend -> node). A repeated job_id is the SAME join (a restart or
# a re-send after reconnect: same output_name, never a second file). Cancel is
# the existing JOB_CANCEL frame with this job_id and batch_id null.
VIDEO_JOIN_FIELDS = {
    "type": {"type": "str", "required": True},
    "job_id": {"type": "str", "required": True},
    "clips": {"type": "list[dict]", "required": True},
    "between": {"type": "str", "required": True},
    "sound": {"type": "str", "required": True},
    "quality": {"type": "str", "required": True},
    "skip_repeated_frame": {"type": "bool", "required": True},
    "output_name": {"type": "str", "required": True},
    # 2.3.113: one sound file over the whole film, or absent/None. See VIDEO_JOIN_TRACK_FIELDS.
    "soundtrack": {"type": "dict|None", "required": False},
    # 2.3.121: every clip's sound brought to one level; sent only when asked for.
    "even_loudness": {"type": "bool", "required": False},
}
# soundtrack: the file (already in this PC's ComfyUI folders), the two volumes in
# percent and the fade in and out of the track in seconds (0 = a plain cut).
VIDEO_JOIN_TRACK_FIELDS = {
    "filename": {"type": "str", "required": True},
    "subfolder": {"type": "str", "required": True},
    "type": {"type": "str", "required": True},
    "track_volume": {"type": "int", "required": True},
    "clip_volume": {"type": "int", "required": True},
    "fade_s": {"type": "float", "required": True},
    # 2.3.115: sent only when the two ends differ; they replace fade_s.
    "fade_in_s": {"type": "float", "required": False},
    "fade_out_s": {"type": "float", "required": False},
}
VIDEO_JOIN_CLIP_FIELDS = {
    "filename": {"type": "str", "required": True},
    "subfolder": {"type": "str", "required": True},
    "type": {"type": "str", "required": True},
    "start_s": {"type": "float|None", "required": True},
    "end_s": {"type": "float|None", "required": True},
    # 2.3.121: how this clip comes in, when not as the whole join does.
    "between": {"type": "str", "required": False},
}
VIDEO_JOIN_PROGRESS_FIELDS = {
    "type": {"type": "str", "required": True},
    "job_id": {"type": "str", "required": True},
    "step": {"type": "str", "required": True},
    "percent": {"type": "int", "required": True},
}
VIDEO_JOIN_RESULT_FIELDS = {
    "preview_filename": {"type": "str", "required": False},  # a light copy for the first playback
    "type": {"type": "str", "required": True},
    "job_id": {"type": "str", "required": True},
    "ok": {"type": "bool", "required": True},
    "filename": {"type": "str", "required": False},
    "subfolder": {"type": "str", "required": False},
    "folder_type": {"type": "str", "required": False},
    "duration_s": {"type": "float", "required": False},
    "width": {"type": "int", "required": False},
    "height": {"type": "int", "required": False},
    "fps": {"type": "float", "required": False},
    "size_bytes": {"type": "int", "required": False},
    "error": {"type": "str|None", "required": True},
}
# The fixed codes in a failed VIDEO_LAST_FRAME_RESULT / VIDEO_JOIN_RESULT "error".
VIDEO_JOIN_ERROR_CODES = frozenset({
    "not_found", "outside_allowed", "decode_failed", "too_long", "too_large",
    "timeout", "cancelled", "av_missing", "encode_failed", "unexpected_error",
})
# Why the node could not prepare a job's files (jobs/media_prep.py). The job fails
# with error "media_prep:<code>"; sound_too_long adds ":<needed>:<allowed>:<unit>".
MEDIA_PREP_ERROR_CODES = frozenset({
    "not_found", "outside_allowed", "no_sound", "decode_failed", "sound_too_long",
    "too_large", "av_missing", "unexpected_error",
})

# --- close codes the backend uses on the control WS -------------------------
# node: what comcon-node/connection/websocket.py does on that code.
#   "force_dormant" = stop reconnecting (retrying cannot fix auth);
#   "reconnect" = the normal backoff reconnect.
# legacy=True: no current backend sends it (worker_live_ws never closes with
#   it); the node keeps the handler for older backends -- it maps to the
#   DUPLICATE_CONNECTION console message, so the handler is not dead copy.
CLOSE_CODES = {
    1013: {"meaning": "try again later (replay nonce reused / back off)",
           "node": "reconnect"},
    4000: {"meaning": "admin force-disconnect", "node": "reconnect"},
    4003: {"meaning": "HMAC required / worker limit exceeded", "node": "reconnect"},
    4005: {"meaning": "worker banned", "node": "reconnect"},
    4008: {"meaning": "auth failed (missing/invalid token, bad signature, "
                      "clock skew, re-auth required)", "node": "force_dormant"},
    4009: {"meaning": "duplicate connection (legacy: the current backend "
                      "supersedes with 4010 instead)", "node": "force_dormant",
           "legacy": True},
    4010: {"meaning": "superseded by a newer connection of this worker",
           "node": "reconnect"},
    4011: {"meaning": "worker not registered to any user", "node": "force_dormant"},
    4013: {"meaning": "supersede debounced (flap guard)", "node": "reconnect"},
}

# --- keepalive / liveness timing (seconds) -----------------------------------
# The node sends an application PING every KEEPALIVE_INTERVAL_S and declares the
# backend half-open after KEEPALIVE_INTERVAL_S + KEEPALIVE_TIMEOUT_S of silence.
# The backend probes a worker after PROBE_AFTER_SILENCE_S of silence and tears it
# down if nothing arrives within PROBE_PONG_DEADLINE_S.
# INVARIANT (no-flap): KEEPALIVE_INTERVAL_S < PROBE_AFTER_SILENCE_S, so a healthy
# idle worker is never probed; and PROBE_AFTER_SILENCE_S < the backend's
# config.WORKER_WS_READ_DEADLINE_SECONDS, else the backstop fires first.
KEEPALIVE_INTERVAL_S = 30
KEEPALIVE_TIMEOUT_S = 15
PROBE_AFTER_SILENCE_S = 40
PROBE_PONG_DEADLINE_S = 15

# --- reconnect schedule (seconds) --------------------------------------------
# The node's reconnect timing
# is a cross-side fact -- the backend's day-0 monitor holds a failing
# workers_online for the longest wait between two reconnect attempts after a
# deploy restart -- so it lives HERE, not in websocket.py / state.py.
# RECONNECT_BACKOFF_S: the ACTIVE-state backoff, attempt n waits
#   RECONNECT_BACKOFF_S[min(n - 1, len - 1)] (jittered); its max is the cap.
# TRANSPORT_RETRY_INTERVAL_S: the DORMANT probe cadence for a transport-class
#   outage (jittered); auth-class dormancy probes on the slower
#   state.DORMANT_PROBE_INTERVAL (node-only, a retry cannot fix auth).
RECONNECT_BACKOFF_S = (2, 4, 8, 16, 30)
TRANSPORT_RETRY_INTERVAL_S = 60

# --- supervisor -> backend (HTTPS, NOT the control WS) -------------------------
# The one thing the node cannot report is a
# ComfyUI that never comes up (e.g. its main thread parked in a modal "Bad
# Image" dialog: no node, no WS, no HELLO). The
# supervisor -- a separate stdlib process -- then POSTs one small status to this
# path, authenticated with the worker token (X-Worker-Token, the same header the
# job-poll routes use). Best-effort: 5 s timeout, backoff, never retried hard.
# The backend keeps it beside workers.app_control for SUPERVISOR_STATUS_TTL_S;
# the next WORKER_HELLO rewrites that column and so retires it.
# blocks: the same block dicts as HELLO app_control.blocks, paths already
# display paths (relative to the ComfyUI install, else "").
SUPERVISOR_STATUS_PATH = "/api/worker/live/{worker_id}/supervisor-status"
# "serving": ComfyUI came up after a not_serving report -- the backend drops the
# report at once instead of letting it stand until its TTL (a slow cold boot
# that crossed the 5-minute stage must not keep a stale note).
SUPERVISOR_STATUS_STAGES = ("not_serving", "serving", "halted")
SUPERVISOR_STATUS_FIELDS = {
    "stage": {"type": "str", "required": True},
    "elapsed_s": {"type": "int", "required": True},
    "launch_id": {"type": "str", "required": True},
    "sac_state": {"type": "str|None", "required": True},
    "blocks": {"type": "list[dict]", "required": True},
    # True on a report whose sender obeys a queued command.
    # Absent from older supervisors: they are never offered Restart.
    "polls": {"type": "bool", "required": False},
    # True on a not_serving report for a ComfyUI that served, then
    # stopped answering (frozen), rather than one still starting.
    "hung": {"type": "bool", "required": False},
}
# How long the backend shows a supervisor status with no fresher report; the
# supervisor re-posts every SUPERVISOR_STATUS_TTL_S / 2 while ComfyUI is still
# not serving, so a live condition never lapses and a dead supervisor's does.
SUPERVISOR_STATUS_TTL_S = 1800
# While ComfyUI is not serving the supervisor
# reports every SUPERVISOR_POLL_S; the response may carry one queued command.
SUPERVISOR_POLL_S = 20
SUPERVISOR_COMMANDS = ("restart",)
