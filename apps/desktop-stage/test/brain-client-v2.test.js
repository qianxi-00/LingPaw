"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const { once, EventEmitter } = require("node:events");
const { WebSocketServer } = require("ws");
const { BrainClientV2 } = require("../src/brain-client-v2");
const { buildEnvelope, assertValidMessage, packAudioFrame, unpackAudioFrame,
  UPLINK_PCM, DOWNLINK_PCM, FLUSH_PLAYBACK } = require("../src/protocol-v2");
const { owner, audioSession, serverNonce, confirmId, payloads, sign } = require("./fixtures-v2");

async function setup(context, { tamperAck = false, ackHeartbeats = true, now = () => 100 } = {}) {
  const server = new WebSocketServer({ host: "127.0.0.1", port: 0 });
  await once(server, "listening");
  const client = new BrainClientV2({ url: "ws://127.0.0.1:" + server.address().port + "/v2/control", ownerToken: owner, now });
  const peer = new EventEmitter();
  peer.audioConnections = 0;
  peer.send = (type, payload = payloads[type]) => peer.control.send(JSON.stringify(buildEnvelope(type, payload)));
  server.on("connection", (socket, request) => {
    if (request.url === "/v2/audio") {
      peer.audioConnections++;
      peer.audio = socket;
      let bound = false;
      socket.on("message", (data, binary) => {
        if (!bound) {
          assert.equal(binary, false);
          const { payload, ts_ms } = assertValidMessage(JSON.parse(data), "/v2/audio");
          assert.equal(payload.audio_session_token, audioSession);
          assert.ok(payload.hmac_sha256 === sign("v2:audio_hello:" + audioSession + ":" + ts_ms));
          bound = true;
          peer.emit("bound");
          return;
        }
        assert.ok(binary);
        peer.emit("uplink", unpackAudioFrame(data));
      });
      return;
    }
    assert.equal(request.url, "/v2/control");
    peer.control = socket;
    socket.on("message", (data, binary) => {
      assert.equal(binary, false);
      const { type, payload, ts_ms } = assertValidMessage(JSON.parse(data), "/v2/control");
      if (type === "hello") {
        assert.ok(payload.hmac_sha256 === sign("v2:hello:" + payload.client_nonce + ":" + ts_ms));
        const tsMs = Date.now();
        const digest = sign(["v2:hello_ack", payload.client_nonce, serverNonce, audioSession, tsMs].join(":"));
        socket.send(JSON.stringify(buildEnvelope("hello_ack", {
          ...payloads.hello_ack, hmac_sha256: digest, audio_session_token: tamperAck ? audioSession + "A" : audioSession,
        }, { tsMs })));
      } else if (type === "heartbeat" && ackHeartbeats) peer.send("heartbeat_ack");
      peer.emit(type, payload);
    });
  });
  context.after(async () => {
    await client.close();
    for (const socket of server.clients) socket.terminate();
    await new Promise(resolve => server.close(resolve));
  });
  const ready = tamperAck ? once(client, "disconnected") : once(peer, "bound");
  client.connect();
  await ready;
  return { client, peer };
}

test("v2 rejects non-loopback, credentials, unexpected paths and unauthenticated commands", () => {
  for (const url of ["ws://example.org", "http://localhost", "ws://127.0.0.1/v1/session",
    "ws://user@localhost", "ws://localhost/v2/control?other", "ws://localhost.example.org/v2/control"]) {
    assert.throws(() => new BrainClientV2({ url }), /loopback/);
  }
  const client = new BrainClientV2({ url: "ws://[::1]:8765", ownerToken: "" });
  assert.throws(() => client.connect(), /owner/);
  assert.throws(() => client.sendTextCommand("hello"), /Not connected/);
  assert.equal(client.sendUplinkPcm(Buffer.alloc(640)), false);
});

test("tampered audio binding in hello_ack never opens audio", { timeout: 4000 }, async context => {
  const { client, peer } = await setup(context, { tamperAck: true });
  assert.equal(client.isConnected, false);
  assert.equal(peer.audioConnections, 0);
});

test("authenticated v2 control JSON, heartbeat and typed callbacks use independent audio WS", { timeout: 5000 }, async context => {
  const { client, peer } = await setup(context);
  assert.equal(client.isConnected, true);
  assert.equal(client.audioReady, true);
  assert.deepEqual((await once(client, "heartbeat_ack"))[0], payloads.heartbeat_ack);
  for (const type of ["state_update", "overlay_draw", "overlay_clear", "voice_state", "task_progress", "action_event", "safety_alert"]) {
    const received = once(client, type);
    peer.send(type);
    assert.deepEqual((await received)[0], payloads[type]);
  }
  for (const [type, send] of [
    ["set_embodiment_level", () => client.sendEmbodimentLevel("L2")],
    ["switch_cartridge", () => client.sendSwitchCartridge("windows_desktop")],
    ["user_text_command", () => client.sendTextCommand("show preview")],
    ["voice_control", () => client.sendVoiceControl(true)],
    ["grant_task_scope", () => client.grantTaskScope(payloads.grant_task_scope)],
    ["grant_single_match", () => client.grantSingleMatch()],
    ["resume_from_pause", () => client.resumeFromPause()],
    ["emergency_stop", () => client.sendEmergencyStop("stop")],
  ]) {
    const received = once(peer, type);
    send();
    assert.deepEqual((await received)[0], payloads[type]);
  }
  const customGrant = once(peer, "grant_single_match");
  client.grantSingleMatch("custom_scope");
  assert.deepEqual((await customGrant)[0], { match_label: "custom_scope" });
  const disconnected = once(client, "audio_disconnected");
  peer.control.close();
  await disconnected;
  assert.equal(client.audioReady, false);
});

test("preview is one-shot, monotonic, cancelled by STOP, and never answered by voice", { timeout: 4000 }, async context => {
  let clock = 10;
  const { peer, client } = await setup(context, { now: () => clock });
  const request = async id => {
    const received = once(client, "confirm_request");
    const payload = { ...payloads.confirm_request, confirm_id: id };
    peer.send("confirm_request", payload);
    assert.deepEqual((await received)[0], payload);
  };
  await request(confirmId);
  assert.throws(() => client.sendConfirmDecision(confirmId, true, "voice"), /source/);
  assert.throws(() => client.sendConfirmDecision(confirmId, true, "text"), /source/);
  assert.throws(() => client.sendConfirmDecision(crypto.randomUUID(), true, "ui_click"), /Unknown/);
  const decision = once(peer, "confirm_decision");
  client.sendConfirmDecision(confirmId, true, "ui_click");
  assert.throws(() => client.sendConfirmDecision(confirmId, false, "physical_key"), /Unknown/);
  assert.deepEqual((await decision)[0], payloads.confirm_decision);
  const denyId = crypto.randomUUID();
  await request(denyId);
  const denied = once(peer, "confirm_decision");
  client.sendConfirmDecision(denyId, false, "physical_key");
  assert.deepEqual((await denied)[0], { confirm_id: denyId, approved: false, source: "physical_key" });
  const stopId = crypto.randomUUID();
  await request(stopId);
  client.sendEmergencyStop();
  assert.throws(() => client.sendConfirmDecision(stopId, true, "physical_key"), /Unknown/);
  const lateId = crypto.randomUUID();
  await request(lateId);
  clock = payloads.confirm_request.expires_at_mono_ms;
  assert.throws(() => client.sendConfirmDecision(lateId, true, "ui_click"), /expired/);
});

test("PCM round trip preserves 24 kHz downlink and barge-in flush; invalid audio leaves STOP live", { timeout: 4000 }, async context => {
  const { peer, client } = await setup(context);
  const pcm = Buffer.alloc(640, 7);
  const received = once(peer, "uplink");
  assert.ok(client.sendUplinkPcm(pcm, 16000));
  assert.deepEqual((await received)[0], { frameType: UPLINK_PCM, seq: 0, sampleRateHz: 16000, channels: 1, payload: pcm });
  const downlink = once(client, "downlink_audio");
  const flush = once(client, "flush_playback");
  peer.audio.send(packAudioFrame(DOWNLINK_PCM, 1, pcm));
  peer.audio.send(packAudioFrame(FLUSH_PLAYBACK, 2));
  assert.deepEqual(await downlink, [pcm, 24000]);
  await flush;
  const audioClosed = once(client, "audio_disconnected");
  peer.audio.send("{} ");
  await audioClosed;
  assert.equal(client.sendUplinkPcm(pcm), false);
  const stopped = once(peer, "emergency_stop");
  client.sendEmergencyStop();
  await stopped;
});

test("STOP crosses control while saturated audio receiver remains paused", { timeout: 5000 }, async context => {
  const { client, peer } = await setup(context);
  peer.audio.pause();
  const pcm = Buffer.alloc(640);
  let sent = 0;
  while (sent < 10000 && client.sendUplinkPcm(pcm)) sent++;
  assert.ok(sent > 0);
  const stopped = once(peer, "emergency_stop");
  client.sendEmergencyStop("stop");
  assert.deepEqual((await stopped)[0], { reason: "stop" });
  assert.ok(peer.audio.isPaused);
  peer.audio.resume();
});

test("invalid server schema and message direction disconnect control", { timeout: 4000 }, async context => {
  const { client, peer } = await setup(context);
  const closed = once(client, "disconnected");
  const message = buildEnvelope("state_update", { ...payloads.state_update });
  message.payload.unknown = true;
  peer.control.send(JSON.stringify(message));
  assert.equal((await closed)[0].code, 4400);
});

test("missing heartbeat acknowledgements close control and audio at the 2.5 s watchdog", { timeout: 6000 }, async context => {
  const { client, peer } = await setup(context, { ackHeartbeats: false });
  const error = once(client, "client_error");
  const disconnected = once(client, "disconnected");
  peer.send("state_update");
  assert.match((await error)[0].message, /Heartbeat timeout/);
  await disconnected;
  assert.equal(client.audioReady, false);
});

test("close() while CONNECTING terminates cleanly without throwing", { timeout: 4000 }, async context => {
  const server = new WebSocketServer({ host: "127.0.0.1", port: 0 });
  await once(server, "listening");
  context.after(async () => {
    for (const socket of server.clients) socket.terminate();
    await new Promise(resolve => server.close(resolve));
  });
  const client = new BrainClientV2({
    url: "ws://127.0.0.1:" + server.address().port + "/v2/control",
    ownerToken: owner,
  });
  client.on("client_error", () => {});
  client.connect();
  await client.close();
  assert.equal(client.isConnected, false);
  assert.equal(client.control, null);
});
