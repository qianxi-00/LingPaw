"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { once, EventEmitter } = require("node:events");
const { spawn, spawnSync } = require("node:child_process");
const { WebSocketServer } = require("ws");
const { BrainClientV2 } = require("../src/brain-client-v2");
const { wireOverlay } = require("../src/main");

const REPO_ROOT = path.resolve(__dirname, "../../..");
const BRAIN_DIR = path.join(REPO_ROOT, "packages", "brain");
const OWNER_TOKEN = crypto.randomBytes(32).toString("hex");

function resolveBrainPython() {
  const candidates = [];
  if (process.env.LINGPAW_BRAIN_PYTHON) candidates.push(process.env.LINGPAW_BRAIN_PYTHON);
  if (process.env.LINGPAW_PYTHON) candidates.push(process.env.LINGPAW_PYTHON);
  if (process.env.UV_PROJECT_ENVIRONMENT) {
    candidates.push(path.join(process.env.UV_PROJECT_ENVIRONMENT, "Scripts", "python.exe"));
    candidates.push(path.join(process.env.UV_PROJECT_ENVIRONMENT, "bin", "python"));
  }
  candidates.push(
    path.join(BRAIN_DIR, ".venv", "Scripts", "python.exe"),
    path.join(BRAIN_DIR, ".venv", "bin", "python"),
  );
  const gitCommon = spawnSync("git", ["rev-parse", "--git-common-dir"], {
    cwd: REPO_ROOT,
    encoding: "utf8",
    timeout: 3000,
  });
  if (gitCommon.status === 0 && gitCommon.stdout.trim()) {
    const commonRepoRoot = path.dirname(path.resolve(REPO_ROOT, gitCommon.stdout.trim()));
    candidates.push(
      path.join(commonRepoRoot, "packages", "brain", ".venv", "Scripts", "python.exe"),
      path.join(commonRepoRoot, "packages", "brain", ".venv", "bin", "python"),
    );
  }
  for (const candidate of candidates) {
    if (candidate && fs.existsSync(candidate)) {
      const probe = spawnSync(
        candidate,
        ["-c", "import fastapi, uvicorn, websockets, pydantic"],
        { stdio: "ignore", timeout: 5000 },
      );
      if (probe.status === 0) return { command: candidate, prefixArgs: [] };
    }
  }
  const uvProbe = spawnSync("uv", ["run", "--project", BRAIN_DIR, "python", "-c", "import fastapi"], {
    stdio: "ignore",
    timeout: 8000,
  });
  if (uvProbe.status === 0) {
    return { command: "uv", prefixArgs: ["run", "--project", BRAIN_DIR, "python"] };
  }
  return null;
}

const PYTHON_HARNESS = `
import asyncio, os, socket, sys
import uvicorn
from lingpaw.cartridges.windows_desktop.cartridge import WindowsDesktopCartridge
from lingpaw.cartridges.windows_desktop.safety_rules import DesktopSafetyGuard
from lingpaw.core.runtime.v3_bootstrap import build_v3_runtime, create_v3_app

async def run():
    owner_token = os.environ["LINGPAW_OWNER_TOKEN"]
    bundle = build_v3_runtime(takeover_mode="manual")
    desktop = WindowsDesktopCartridge(
        safety_guard=DesktopSafetyGuard(
            bundle.core_runtime.grant_manager,
            bundle.core_runtime.confirm_gate,
        ),
        stop_signal=bundle.core_runtime.stop_signal,
    )
    bundle.register_cartridge(desktop)
    bg_tasks = set()

    async def on_uplink_pcm(frame):
        # Echo 24 kHz downlink PCM16 back over /v2/audio when 16 kHz uplink arrives.
        downlink = bytes([0x2A, 0x00]) * 240
        await app.send_audio_downlink(
            downlink,
            control_session_id=frame.control_session_id,
            sample_rate_hz=24000,
            channels=1,
        )

    async def on_user_text_command(text):
        if text != "trigger_confirm":
            return
        async def _confirm_flow():
            q = asyncio.Queue()
            waiter = asyncio.create_task(
                bundle.core_runtime.confirm_gate.request_and_wait(
                    cartridge_id="windows_desktop",
                    action_summary="Confirm cross-process action",
                    risk_reason="High-risk mutating action",
                    roi_norm_box=(100, 100, 400, 300),
                    on_request=q.put_nowait,
                    timeout_s=10.0,
                )
            )
            req = await q.get()
            await app.broadcast_confirm_request(req)
            status = await waiter
            await app.broadcast_task_progress(
                task_id="confirm-e2e",
                status="completed" if status == "approved" else "cancelled",
                summary=f"confirm:{status}",
            )
        task = asyncio.create_task(_confirm_flow())
        bg_tasks.add(task)
        task.add_done_callback(bg_tasks.discard)

    app = create_v3_app(
        owner_token,
        v3_bundle=bundle,
        manage_runtime_lifecycle=True,
        on_uplink_pcm=on_uplink_pcm,
        on_user_text_command=on_user_text_command,
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        ws="websockets-sansio",
    )
    server = uvicorn.Server(config)
    loop = asyncio.get_running_loop()

    def _watch_stdin_eof():
        try:
            sys.stdin.read()
        except Exception:
            pass
        loop.call_soon_threadsafe(setattr, server, "should_exit", True)

    import threading
    threading.Thread(target=_watch_stdin_eof, daemon=True).start()
    serve_task = asyncio.create_task(server.serve())
    while not server.started:
        if serve_task.done():
            await serve_task
            raise RuntimeError("server exited early")
        await asyncio.sleep(0.01)
    print(f"READY {port}", flush=True)
    await serve_task

asyncio.run(run())
`;

async function killProcessTree(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null) return;
  const exited = new Promise(resolve => child.once("exit", resolve));
  try {
    child.stdin?.end();
  } catch {
    // ignore closed pipe
  }
  if (process.platform === "win32" && child.pid) {
    // Kill entire process tree FIRST while any uv trampoline parent PID is still alive.
    spawnSync("taskkill", ["/PID", String(child.pid), "/T", "/F"], {
      stdio: "ignore",
      timeout: 5000,
    });
    const killed = await Promise.race([
      exited.then(() => true),
      new Promise(resolve => setTimeout(() => resolve(false), 1200)),
    ]);
    if (killed) return;
  }
  try {
    child.kill();
  } catch {
    // ignore if already gone
  }
  const raced = await Promise.race([
    exited.then(() => true),
    new Promise(resolve => setTimeout(() => resolve(false), 1200)),
  ]);
  if (!raced && process.platform !== "win32") {
    try {
      child.kill("SIGKILL");
    } catch {
      // ignore if already gone
    }
    await Promise.race([exited, new Promise(resolve => setTimeout(resolve, 1000))]);
  }
}

async function startBrainServer(py, ownerToken) {
  const existingPyPath = process.env.PYTHONPATH ? `${BRAIN_DIR}${path.delimiter}${process.env.PYTHONPATH}` : BRAIN_DIR;
  const child = spawn(
    py.command,
    [...py.prefixArgs, "-u", "-c", PYTHON_HARNESS],
    {
      cwd: BRAIN_DIR,
      env: {
        ...process.env,
        LINGPAW_OWNER_TOKEN: ownerToken,
        PYTHONPATH: existingPyPath,
        PYTHONUNBUFFERED: "1",
      },
      stdio: ["pipe", "pipe", "pipe"],
    },
  );
  let stderr = "";
  child.stderr.on("data", chunk => { stderr += chunk.toString(); });

  try {
    const port = await new Promise((resolve, reject) => {
      let stdout = "";
      const timer = setTimeout(() => {
        reject(new Error(`Timed out waiting for Python Brain server. stderr=${stderr}`));
      }, 10000);
      child.stdout.on("data", chunk => {
        stdout += chunk.toString();
        const match = stdout.match(/^READY (\d+)\r?$/m);
        if (match) {
          clearTimeout(timer);
          resolve(Number(match[1]));
        }
      });
      child.once("error", err => {
        clearTimeout(timer);
        reject(err);
      });
      child.once("exit", (code, signal) => {
        clearTimeout(timer);
        reject(new Error(`Python Brain exited prematurely (code=${code}, signal=${signal}). stderr=${stderr}`));
      });
    });
    return { child, port };
  } catch (err) {
    await killProcessTree(child);
    throw err;
  }
}

function waitForEvent(emitter, event, predicate = () => true, timeoutMs = 4000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      emitter.removeListener(event, onEvent);
      reject(new Error(`Timed out waiting for '${event}'`));
    }, timeoutMs);
    function onEvent(...args) {
      if (predicate(...args)) {
        clearTimeout(timer);
        emitter.removeListener(event, onEvent);
        resolve(args);
      }
    }
    emitter.on(event, onEvent);
  });
}

test("cross-process Node BrainClientV2 <-> real Python FastAPI /v2/control + /v2/audio E2E", { timeout: 20000 }, async t => {
  const py = resolveBrainPython();
  if (!py) {
    t.skip("Python Brain venv not available");
    return;
  }

  const { child, port } = await startBrainServer(py, OWNER_TOKEN);
  let client = null;
  try {
    client = new BrainClientV2({
      url: `ws://127.0.0.1:${port}/v2/control`,
      ownerToken: OWNER_TOKEN,
      autoReconnect: false,
    });

    const errors = [];
    client.on("client_error", err => errors.push(err));
    client.on("audio_error", err => errors.push(err));

    // 1. Mutual HMAC-SHA256 /v2/control + /v2/audio handshake
    const connectedP = waitForEvent(client, "connected");
    const initStateP = waitForEvent(client, "state_update");
    const audioReadyP = waitForEvent(client, "audio_ready");
    client.connect();
    await connectedP;
    const [initState] = await initStateP;
    await audioReadyP;
    assert.equal(client.isConnected, true);
    assert.equal(client.audioReady, true);
    assert.equal(initState.grant_active, false);

    // 2. Heartbeat -> heartbeat_ack
    const hbAckP = waitForEvent(client, "heartbeat_ack");
    client._send("heartbeat", { client_ts_ms: Date.now() });
    const [hbAck] = await hbAckP;
    assert.equal(hbAck.grant_active, false);

    // 3. switch_cartridge + grant_task_scope -> state_update
    const cartStateP = waitForEvent(client, "state_update", s => s.cartridge_id === "windows_desktop");
    client.sendSwitchCartridge("windows_desktop");
    const [cartState] = await cartStateP;
    assert.equal(cartState.cartridge_id, "windows_desktop");

    const grantStateP = waitForEvent(client, "state_update", s => s.grant_active === true);
    client.grantTaskScope({
      policy: "window_allowlist",
      label: "cross_process_calc",
      allowed_windows: ["Calculator"],
    });
    const [grantState] = await grantStateP;
    assert.equal(grantState.grant_active, true);
    assert.ok(grantState.grant_id);

    // 4. confirm_request -> "voice" rejected (client + Python server), "ui_click" accepted
    const confirmReqP = waitForEvent(client, "confirm_request");
    client.sendTextCommand("trigger_confirm");
    const [confirmReq] = await confirmReqP;
    assert.equal(confirmReq.cartridge_id, "windows_desktop");

    // Client-side voice guard
    assert.throws(() => client.sendConfirmDecision(confirmReq.confirm_id, true, "voice"), /source/);

    // Server-side voice guard (raw frame bypass attempt over /v2/control)
    const voiceErrP = waitForEvent(client, "brain_error", err => err.code === "invalid_confirm_source");
    client.control.send(JSON.stringify({
      version: "2.0",
      type: "confirm_decision",
      seq: client.seq++,
      ts_ms: Date.now(),
      payload: {
        confirm_id: confirmReq.confirm_id,
        approved: true,
        source: "voice",
      },
    }));
    const [voiceErr] = await voiceErrP;
    assert.equal(voiceErr.code, "invalid_confirm_source");

    // Legitimate ui_click approval -> Python ConfirmGate resolves to "approved"
    const progressP = waitForEvent(
      client,
      "task_progress",
      p => p.task_id === "confirm-e2e" && p.status === "completed",
    );
    client.sendConfirmDecision(confirmReq.confirm_id, true, "ui_click");
    const [progress] = await progressP;
    assert.equal(progress.summary, "confirm:approved");

    // 5. 16 kHz uplink PCM -> 24 kHz downlink PCM binary roundtrip over /v2/audio
    const downlinkP = waitForEvent(client, "downlink_audio");
    const uplinkPcm = Buffer.alloc(640, 0x15);
    assert.equal(client.sendUplinkPcm(uplinkPcm, 16000), true);
    const [downlinkPcm, sampleRateHz] = await downlinkP;
    assert.equal(sampleRateHz, 24000);
    assert.equal(downlinkPcm.length, 480);
    assert.deepEqual(downlinkPcm.subarray(0, 2), Buffer.from([0x2A, 0x00]));

    // 6. emergency_stop -> state_update(is_stopped=true) + 0x03 FLUSH_PLAYBACK on /v2/audio
    const stoppedP = waitForEvent(client, "state_update", s => s.is_stopped === true);
    const flushP = waitForEvent(client, "flush_playback");
    client.sendEmergencyStop("cross_process_panic");
    const [stopped] = await stoppedP;
    await flushP;
    assert.equal(stopped.is_stopped, true);
    assert.equal(stopped.grant_active, false);
    assert.equal(stopped.last_stop_reason, "cross_process_panic");
    assert.deepEqual(errors, []);
  } finally {
    if (client) await client.close();
    await killProcessTree(child);
  }
});

test("P2 hardening: wireOverlay guards destroyed windows & detaches listeners on close", () => {
  const screen = new EventEmitter();
  screen.getAllDisplays = () => [{ bounds: { x: 0, y: 0, width: 1920, height: 1080 } }];
  const client = new EventEmitter();
  let destroyed = false;
  let boundsCalls = 0;
  let sendCalls = 0;
  const overlay = new EventEmitter();
  overlay.isDestroyed = () => destroyed;
  overlay.getBounds = () => {
    if (destroyed) throw new Error("Object has been destroyed");
    return { x: 0, y: 0, width: 1920, height: 1080 };
  };
  overlay.setBounds = () => {
    if (destroyed) throw new Error("Object has been destroyed");
    boundsCalls++;
  };
  overlay.webContents = { send: () => { sendCalls++; } };

  wireOverlay(overlay, screen, client);
  screen.emit("display-added");
  assert.equal(boundsCalls, 1);

  // Guard while destroyed before closed event fires (including state_update -> L2)
  destroyed = true;
  assert.doesNotThrow(() => screen.emit("display-metrics-changed"));
  assert.doesNotThrow(() => client.emit("state_update", { is_stopped: false, embodiment_level: "L2" }));
  assert.doesNotThrow(() => client.emit("overlay_clear", { overlay_id: null }));
  assert.equal(boundsCalls, 1);

  // Detach all screen & client listeners on closed
  overlay.emit("closed");
  for (const ev of ["display-added", "display-removed", "display-metrics-changed"]) {
    assert.equal(screen.listenerCount(ev), 0);
  }
  for (const ev of ["state_update", "overlay_draw", "overlay_clear", "safety_alert", "disconnected"]) {
    assert.equal(client.listenerCount(ev), 0);
  }
  assert.ok(sendCalls >= 1);
});

test("P2 hardening: close() during CONNECTING suppresses spurious control/audio error events", { timeout: 4000 }, async t => {
  const server = new WebSocketServer({ host: "127.0.0.1", port: 0 });
  await once(server, "listening");
  t.after(async () => {
    for (const socket of server.clients) socket.terminate();
    await new Promise(resolve => server.close(resolve));
  });
  const client = new BrainClientV2({
    url: `ws://127.0.0.1:${server.address().port}/v2/control`,
    ownerToken: OWNER_TOKEN,
  });
  const errors = [];
  client.on("client_error", err => errors.push(err));
  client.on("audio_error", err => errors.push(err));
  client.connect();
  await client.close();
  assert.deepEqual(errors, []);
});
