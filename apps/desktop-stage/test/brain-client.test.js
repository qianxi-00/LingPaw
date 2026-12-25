"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { once } = require("node:events");
const { WebSocketServer } = require("ws");

const {
  validateMessage,
  verifyHelloHmac,
  computeHelloAckHmac,
  generateNonce,
  buildEnvelope,
} = require("../src/protocol");
const { BrainClient, assertLoopbackWsUrl } = require("../src/brain-client");
const {
  COMPACT_WIDTH,
  COMPACT_HEIGHT,
  EXPANDED_WIDTH,
  EXPANDED_HEIGHT,
  CONFIRM_HEIGHT,
  BOTTOM_RIGHT_MARGIN,
  BAR_WIDTH,
  BAR_HEIGHT,
  ALERT_HEIGHT,
  WINDOW_WEB_PREFERENCES,
  buildWindowOptions,
  createControlBarWindow,
} = require("../src/main");
const {
  isHardStoppedPhase,
  formatTakeoverMode,
  formatPillState,
} = require("../src/renderer");

async function startMockBrainServer({ token, tamperAckHmac = false }) {
  const wss = new WebSocketServer({ host: "127.0.0.1", port: 0 });
  await once(wss, "listening");
  const { port } = wss.address();
  const received = [];
  let activeSocket = null;
  let serverSeq = 0;

  function sendToClient(ws, type, payload, tsMs = Date.now()) {
    const msg = buildEnvelope(type, payload, { seq: serverSeq++, tsMs });
    ws.send(JSON.stringify(msg));
    return msg;
  }

  wss.on("connection", (ws) => {
    activeSocket = ws;
    let authed = false;

    ws.on("message", (raw) => {
      const msg = JSON.parse(raw.toString("utf8"));
      assert.equal(validateMessage(msg).valid, true);
      received.push(msg);

      if (!authed) {
        assert.equal(msg.type, "hello");
        const ok = verifyHelloHmac(
          token,
          msg.payload.client_nonce,
          msg.ts_ms,
          msg.payload.hmac_sha256
        );
        if (!ok) {
          sendToClient(ws, "error", {
            code: "AUTH_FAILED",
            message: "Invalid hello HMAC",
          });
          ws.close(4401, "auth_failed");
          return;
        }
        authed = true;
        const serverNonce = generateNonce();
        const ackTs = Date.now();
        let ackHmac = computeHelloAckHmac(
          token,
          msg.payload.client_nonce,
          serverNonce,
          ackTs
        );
        if (tamperAckHmac) {
          ackHmac = (ackHmac[0] === "0" ? "1" : "0") + ackHmac.slice(1);
        }
        sendToClient(
          ws,
          "hello_ack",
          {
            server_nonce: serverNonce,
            hmac_sha256: ackHmac,
            session_counter: 1,
            heartbeat_interval_ms: 100,
            heartbeat_timeout_ms: 2500,
          },
          ackTs
        );
        return;
      }

      if (msg.type === "heartbeat") {
        sendToClient(ws, "heartbeat_ack", {
          session_counter: 1,
          phase: "Idle",
          grant_active: false,
        });
      } else if (msg.type === "grant_single_match") {
        sendToClient(ws, "state_update", {
          phase: "Authorized",
          session_counter: 2,
          grant_active: true,
          grant_id: "grant-test-01",
          is_stopped: false,
          last_stop_reason: null,
          frame_id: 1,
          state_revision: 1,
        });
      } else if (msg.type === "emergency_stop") {
        sendToClient(ws, "state_update", {
          phase: "Stopped",
          session_counter: 3,
          grant_active: false,
          grant_id: null,
          is_stopped: true,
          last_stop_reason: msg.payload.reason,
          frame_id: 2,
          state_revision: 2,
        });
      } else if (msg.type === "resume_from_pause") {
        sendToClient(ws, "state_update", {
          phase: "PVP_Prep",
          session_counter: 3,
          grant_active: true,
          grant_id: "grant-test-01",
          is_stopped: false,
          last_stop_reason: null,
          frame_id: 3,
          state_revision: 3,
        });
      }
    });
  });

  return {
    url: `ws://127.0.0.1:${port}/v1/session`,
    received,
    pushAlert(payload) {
      assert.ok(activeSocket, "expected active client socket");
      return sendToClient(activeSocket, "safety_alert", payload);
    },
    pushAction(payload) {
      assert.ok(activeSocket, "expected active client socket");
      return sendToClient(activeSocket, "action_event", payload);
    },
    pushState(payload) {
      assert.ok(activeSocket, "expected active client socket");
      return sendToClient(activeSocket, "state_update", payload);
    },
    pushRaw(rawObj) {
      assert.ok(activeSocket, "expected active client socket");
      activeSocket.send(JSON.stringify(rawObj));
    },
    async close() {
      for (const client of wss.clients) {
        client.terminate();
      }
      await new Promise((resolve) => wss.close(resolve));
    },
  };
}

test("BrainClient enforces loopback-only WebSocket URLs", () => {
  assert.equal(
    assertLoopbackWsUrl("ws://127.0.0.1:8765/v1/session"),
    "ws://127.0.0.1:8765/v1/session"
  );
  assert.throws(() => assertLoopbackWsUrl("ws://192.168.1.10:8765/v1/session"));
  assert.throws(() => assertLoopbackWsUrl("http://127.0.0.1:8765/v1/session"));
});

test("BrainClient full lifecycle: handshake, heartbeat, grant, alert, resume, stop, disconnect", async () => {
  const token = "mock-brain-owner-token-0123456789abcdef";
  const server = await startMockBrainServer({ token });
  const client = new BrainClient({
    url: server.url,
    ownerToken: token,
    heartbeatIntervalMs: 100,
  });

  const errors = [];
  client.on("error", (err) => errors.push(err));

  try {
    const connectedPromise = once(client, "connected");
    const firstHbAckPromise = once(client, "heartbeat_ack");
    client.connect();

    const [connectedInfo] = await connectedPromise;
    assert.equal(connectedInfo.sessionCounter, 1);
    assert.equal(client.isConnected, true);

    const [hbAck] = await firstHbAckPromise;
    assert.equal(hbAck.phase, "Idle");

    // grant_single_match -> state_update
    const grantStatePromise = once(client, "state_update");
    client.grantSingleMatch("jcc_standard");
    const [grantState] = await grantStatePromise;
    assert.equal(grantState.phase, "Authorized");
    assert.equal(grantState.grant_active, true);
    assert.equal(grantState.grant_id, "grant-test-01");

    // action_event push
    const actionPromise = once(client, "action_event");
    server.pushAction({
      match_id: "m1-test",
      action_id: "act-1",
      action_name: "buy_shop_slot",
      verify_status: "verified",
      cancel_reason: null,
      session_counter: 2,
    });
    const [actionPayload] = await actionPromise;
    assert.equal(actionPayload.verify_status, "verified");

    // safety_alert -> resume_from_pause
    const alertPromise = once(client, "safety_alert");
    server.pushAlert({
      severity: "paused_unknown",
      phase: "PausedUnknown",
      reason: "unknown_popup",
      description: "Needs human review",
      requires_manual_reset: false,
    });
    const [alertPayload] = await alertPromise;
    assert.equal(alertPayload.severity, "paused_unknown");

    const resumedStatePromise = once(client, "state_update");
    client.resumeFromPause("checked_by_operator");
    const [resumedState] = await resumedStatePromise;
    assert.equal(resumedState.phase, "PVP_Prep");

    // state_update with v2 optional thought_pill, active_batch, takeover_mode
    const livePillPromise = once(client, "state_update");
    server.pushState({
      phase: "PVP_Prep",
      session_counter: 3,
      grant_active: true,
      grant_id: "grant-test-01",
      is_stopped: false,
      last_stop_reason: null,
      frame_id: 4,
      state_revision: 4,
      thought_pill: "3-2 稳50利息，先买巴德和璐璐",
      active_batch: "2/4 buy_xp",
      takeover_mode: "manual",
    });
    const [livePillState] = await livePillPromise;
    assert.equal(livePillState.thought_pill, "3-2 稳50利息，先买巴德和璐璐");
    assert.equal(livePillState.active_batch, "2/4 buy_xp");
    assert.equal(livePillState.takeover_mode, "manual");

    // emergency_stop
    const stoppedStatePromise = once(client, "state_update");
    client.emergencyStop("stage_escape_key");
    const [stoppedState] = await stoppedStatePromise;
    assert.equal(stoppedState.phase, "Stopped");
    assert.equal(stoppedState.is_stopped, true);
    assert.equal(stoppedState.last_stop_reason, "stage_escape_key");

    // Clean disconnect
    const disconnectedPromise = once(client, "disconnected");
    await client.close();
    const [disconnectInfo] = await disconnectedPromise;
    assert.equal(disconnectInfo.wasAuthenticated, true);
    assert.equal(client.isConnected, false);
    assert.deepEqual(errors, []);

    const receivedTypes = server.received.map((m) => m.type);
    assert.ok(receivedTypes.includes("hello"));
    assert.ok(receivedTypes.includes("heartbeat"));
    assert.ok(receivedTypes.includes("grant_single_match"));
    assert.ok(receivedTypes.includes("resume_from_pause"));
    assert.ok(receivedTypes.includes("emergency_stop"));
  } finally {
    await client.close();
    await server.close();
  }
});

test("BrainClient rejects tampered hello_ack HMAC and closes without emitting connected", async () => {
  const token = "mock-brain-owner-token-tamper-check";
  const server = await startMockBrainServer({ token, tamperAckHmac: true });
  const client = new BrainClient({
    url: server.url,
    ownerToken: token,
  });

  let connectedFired = false;
  client.on("connected", () => {
    connectedFired = true;
  });

  try {
    const errorPromise = new Promise((resolve) => client.once("error", resolve));
    const disconnectedPromise = new Promise((resolve) =>
      client.once("disconnected", resolve)
    );
    client.connect();

    const err = await errorPromise;
    assert.equal(err.code, "INVALID_HELLO_ACK_HMAC");

    const disconnectInfo = await disconnectedPromise;
    assert.equal(connectedFired, false);
    assert.equal(disconnectInfo.wasAuthenticated, false);
    assert.equal(client.isConnected, false);
  } finally {
    await client.close();
    await server.close();
  }
});

test("BrainClient fails handshake cleanly when Brain rejects wrong owner token", async () => {
  const server = await startMockBrainServer({ token: "server-real-token-1234" });
  const client = new BrainClient({
    url: server.url,
    ownerToken: "client-wrong-token-9999",
  });

  let connectedFired = false;
  client.on("connected", () => {
    connectedFired = true;
  });

  try {
    const errorPromise = new Promise((resolve) => client.once("error", resolve));
    const disconnectedPromise = new Promise((resolve) =>
      client.once("disconnected", resolve)
    );
    client.connect();

    const err = await errorPromise;
    assert.equal(err.code, "AUTH_FAILED");

    const disconnectInfo = await disconnectedPromise;
    assert.equal(connectedFired, false);
    assert.equal(disconnectInfo.wasAuthenticated, false);
  } finally {
    await client.close();
    await server.close();
  }
});

test("BrainClient rejects state_update with unknown extra property", async () => {
  const token = "mock-brain-owner-token-schema-guard";
  const server = await startMockBrainServer({ token });
  const client = new BrainClient({
    url: server.url,
    ownerToken: token,
    heartbeatIntervalMs: 5000,
  });

  let receivedState = false;
  client.on("state_update", () => {
    receivedState = true;
  });

  try {
    const connectedPromise = once(client, "connected");
    client.connect();
    await connectedPromise;

    const schemaErrPromise = new Promise((resolve) => client.once("error", resolve));
    server.pushRaw({
      version: "1.0",
      type: "state_update",
      seq: 99,
      ts_ms: Date.now(),
      payload: {
        phase: "PVP_Prep",
        session_counter: 1,
        grant_active: true,
        grant_id: "grant-1",
        is_stopped: false,
        last_stop_reason: null,
        frame_id: 5,
        state_revision: 5,
        thought_pill: "ok",
        active_batch: "1/2 buy_xp",
        takeover_mode: "manual",
        unexpected_key: 42,
      },
    });

    const err = await schemaErrPromise;
    assert.equal(err.code, "SCHEMA_INVALID");
    assert.equal(receivedState, false);
  } finally {
    await client.close();
    await server.close();
  }
});

test("src/main.js enforces 148x164 compact default, expanded aliases, setContentProtection(true), and sandboxed webPreferences", () => {
  assert.equal(COMPACT_WIDTH, 148);
  assert.equal(COMPACT_HEIGHT, 164);
  assert.equal(EXPANDED_WIDTH, 540);
  assert.equal(EXPANDED_HEIGHT, 236);
  assert.equal(CONFIRM_HEIGHT, 340);
  assert.equal(BOTTOM_RIGHT_MARGIN, 16);
  assert.equal(BAR_WIDTH, EXPANDED_WIDTH);
  assert.equal(BAR_HEIGHT, EXPANDED_HEIGHT);
  assert.equal(ALERT_HEIGHT, CONFIRM_HEIGHT);
  assert.equal(WINDOW_WEB_PREFERENCES.contextIsolation, true);
  assert.equal(WINDOW_WEB_PREFERENCES.nodeIntegration, false);
  assert.equal(WINDOW_WEB_PREFERENCES.sandbox, true);

  const opts = buildWindowOptions();
  assert.equal(opts.width, COMPACT_WIDTH);
  assert.equal(opts.height, COMPACT_HEIGHT);
  assert.equal(opts.frame, false);
  assert.equal(opts.alwaysOnTop, true);
  assert.equal(opts.webPreferences.contextIsolation, true);
  assert.equal(opts.webPreferences.nodeIntegration, false);
  assert.equal(opts.webPreferences.sandbox, true);

  let receivedOptions = null;
  const protectionCalls = [];
  class MockBrowserWindow {
    constructor(winOptions) {
      receivedOptions = winOptions;
    }
    setContentProtection(enabled) {
      protectionCalls.push(enabled);
    }
  }

  createControlBarWindow(MockBrowserWindow);
  assert.ok(receivedOptions);
  assert.deepEqual(protectionCalls, [true]);
  assert.equal(receivedOptions.width, COMPACT_WIDTH);
  assert.equal(receivedOptions.height, COMPACT_HEIGHT);
  assert.equal(receivedOptions.webPreferences.contextIsolation, true);
  assert.equal(receivedOptions.webPreferences.nodeIntegration, false);
  assert.equal(receivedOptions.webPreferences.sandbox, true);

  const mainSource = fs.readFileSync(
    path.join(__dirname, "..", "src", "main.js"),
    "utf8"
  );
  assert.match(mainSource, /setContentProtection\(true\)/);
  assert.match(mainSource, /contextIsolation:\s*true/);
  assert.match(mainSource, /nodeIntegration:\s*false/);
  assert.match(mainSource, /sandbox:\s*true/);
});

test("src/renderer.js normalizes hard_stopped/HardStopped and formats takeover mode & thought pill", () => {
  assert.equal(isHardStoppedPhase("HardStopped"), true);
  assert.equal(isHardStoppedPhase("hard_stopped"), true);
  assert.equal(isHardStoppedPhase("HARD_STOPPED"), true);
  assert.equal(isHardStoppedPhase("Stopped"), false);
  assert.equal(isHardStoppedPhase(null), false);

  assert.equal(formatTakeoverMode("manual").text, "MANUAL [Ctrl+F12]");
  assert.equal(formatTakeoverMode("manual", null).text, "MANUAL [Ctrl+F12]");
  assert.equal(
    formatTakeoverMode("manual", "Ctrl+Alt+Pause").text,
    "MANUAL [Ctrl+Alt+Pause]"
  );
  assert.equal(formatTakeoverMode("manual", "").text, "MANUAL [STOP BTN]");
  assert.equal(formatTakeoverMode("strict").text, "STRICT");
  assert.equal(formatTakeoverMode(null).text, "MODE --");

  const activePill = formatPillState({
    connected: true,
    phase: "PVP_Prep",
    session_counter: 2,
    is_stopped: false,
    thought_pill: "3-2 稳50利息，先买巴德和璐璐",
    active_batch: "2/4 buy_xp",
    takeover_mode: "manual",
  });
  assert.equal(activePill.batchText, "[2/4 buy_xp]");
  assert.equal(activePill.text, "3-2 稳50利息，先买巴德和璐璐");

  const hardStoppedPill = formatPillState({
    connected: true,
    phase: "hard_stopped",
    session_counter: 3,
    is_stopped: false,
    last_stop_reason: "payment_screen",
    thought_pill: "should be hidden",
    active_batch: "1/2 buy_xp",
  });
  assert.equal(hardStoppedPill.batchText, "");
  assert.match(hardStoppedPill.text, /已急停 \(payment_screen\)/);
});
