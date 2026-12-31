"""A local stand-in for the Comcon server: sign-in, registration, the control socket and one tiny job."""
import asyncio, base64, json, time
from aiohttp import web, WSMsgType

WORKFLOW = {
    "1": {"class_type": "EmptyImage", "inputs": {"width": 256, "height": 256, "batch_size": 1, "color": 3381759}},
    "2": {"class_type": "ImageBlur", "inputs": {"image": ["1", 0], "blur_radius": 3, "sigma": 1.0}},
    "3": {"class_type": "SaveImage", "inputs": {"images": ["2", 0], "filename_prefix": "comcon-mac"}},
}
state = {"ws": None, "claimed": False, "hello": None}

def say(*a):
    print("[stand-in]", *a, flush=True)

def jwt():
    part = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{part({'alg': 'none'})}.{part({'exp': int(time.time()) + 3600})}.x"

async def handle(req: web.Request):
    path = req.path
    body = await req.read()
    if path.startswith("/api/worker/live/") and req.headers.get("Upgrade", "").lower() == "websocket":
        ws = web.WebSocketResponse(max_msg_size=0)
        await ws.prepare(req)
        state["ws"] = ws
        say("socket open", path.rsplit("/", 1)[0])
        async for m in ws:
            if m.type != WSMsgType.TEXT:
                continue
            d = json.loads(m.data)
            kind = d.get("type")
            if kind == "PING":
                await ws.send_json({"type": "PONG", "ping_id": d.get("ping_id")})
            elif kind == "WORKER_HELLO":
                p = d.get("payload", d)
                state["hello"] = p
                say("HELLO", json.dumps({k: p.get(k) for k in ("os_name", "os", "gpu_name", "cpu_model", "ram_total_mb",
                                        "python_version", "comfyui_version", "comcon_node_version")}))
                await ws.send_json({"type": "HELLO_ACK", "tier": "pro", "worker_id": "11111111-1111-4111-8111-111111111111"})
            else:
                say("frame", kind)
        say("socket closed")
        return ws
    if path == "/api/auth/login":
        say("login asked")
        return web.json_response({"jwt": jwt(), "tier": "pro"})
    if path == "/api/workers/register":
        say("register:", json.dumps({k: v for k, v in json.loads(body).items() if k not in ("worker_token", "machine_id", "hardware_id")}))
        return web.json_response({"worker_id": "11111111-1111-4111-8111-111111111111"})
    if path == "/api/worker/auth/mint-jwt":
        return web.json_response({"jwt": jwt()})
    if path == "/api/worker/job":
        if state["claimed"] or not state.get("offer"):
            return web.Response(status=204)
        state["claimed"] = True
        say("job claimed")
        return web.json_response({"job_id": "macjob01-0000-4000-8000-000000000001", "workflow": WORKFLOW, "user_id": "u1"})
    if path.endswith("/result") or path.endswith("/progress"):
        say(path.rsplit("/", 1)[1], body.decode()[:600])
        return web.json_response({"ok": True})
    if path == "/api/worker/sync-registry":
        say("node list synced,", len(json.loads(body).get("object_info", {})), "node types")
        return web.json_response({"ok": True})
    say("other", req.method, path, len(body))
    return web.json_response({})

async def offer(_req):
    state["offer"] = True
    if state["ws"] is None or state["ws"].closed:
        return web.json_response({"error": "no socket"}, status=409)
    await state["ws"].send_json({"type": "JOB_AVAILABLE", "job_id": "macjob01-0000-4000-8000-000000000001"})
    return web.json_response({"ok": True})

async def send(req):
    frame = await req.json()
    await state["ws"].send_json(frame)
    return web.json_response({"ok": True})

app = web.Application(client_max_size=1 << 28)
app.router.add_get("/_offer", offer)
app.router.add_post("/_send", send)
app.router.add_route("*", "/{tail:.*}", handle)
web.run_app(app, host="127.0.0.1", port=9999, print=None)
