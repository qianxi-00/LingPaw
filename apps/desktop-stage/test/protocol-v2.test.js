"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const protocol = require("../src/protocol-v2");
const { owner, audioSession, clientNonce, serverNonce, tsMs, payloads } = require("./fixtures-v2");
const {
  validateMessage, assertValidMessage, buildEnvelope, packAudioFrame, unpackAudioFrame,
  UPLINK_PCM, DOWNLINK_PCM, FLUSH_PLAYBACK, ProtocolValidationError,
} = protocol;

for (const [type, payload] of Object.entries(payloads)) {
  test("v2 strict schema and channel: " + type, () => {
    const message = buildEnvelope(type, payload);
    const audio = type === "audio_hello";
    assert.equal(validateMessage(message, audio ? "/v2/audio" : "/v2/control").valid, true);
    assert.throws(() => assertValidMessage(message, audio ? "/v2/control" : "/v2/audio"), ProtocolValidationError);
    for (const invalid of [{ version: "1.0" }, { type: "bad" }, { seq: -1 }, { ts_ms: 2 ** 53 },
      { extra: null }, { payload: null }, { payload: { ...payload, extra: true } }]) {
      assert.equal(validateMessage({ ...message, ...invalid }).valid, false);
    }
    for (const name of Object.keys(payload)) {
      const missing = { ...payload };
      delete missing[name];
      assert.throws(() => buildEnvelope(type, missing), ProtocolValidationError);
    }
  });
}

test("v2 validators reject invalid enum, nullability, counters and Unicode length overflows", () => {
  const invalid = [
    ["hello", { client_nonce: "x" }], ["hello_ack", { server_nonce: "+".repeat(32) }],
    ["hello_ack", { heartbeat_timeout_ms: 3000 }], ["hello_ack", { heartbeat_interval_ms: 99 }],
    ["hello_ack", { heartbeat_interval_ms: 2001 }], ["hello_ack", { audio_session_token: "x".repeat(31) }],
    ["heartbeat", { client_ts_ms: 0.5 }], ["heartbeat_ack", { grant_active: 1 }],
    ["state_update", { session_counter: -1 }], ["state_update", { thought_pill: "💡".repeat(81) }],
    ["state_update", { takeover_mode: "voice" }], ["audio_hello", { hmac_sha256: "A".repeat(64) }],
    ["voice_control", { enabled: "false" }], ["voice_state", { state: "on" }],
    ["user_text_command", { text: "  " }], ["set_embodiment_level", { level: "L4" }],
    ["confirm_decision", { confirm_id: "1234" }], ["confirm_decision", { approved: 1 }],
    ["overlay_draw", { ttl_ms: 100 }], ["overlay_draw", { kind: "image" }],
    ["action_event", { verify_status: "ok" }], ["task_progress", { status: "done" }],
  ];
  for (const [type, patch] of invalid) {
    assert.throws(() => buildEnvelope(type, { ...payloads[type], ...patch }), ProtocolValidationError);
  }
  buildEnvelope("state_update", { ...payloads.state_update, thought_pill: "💡".repeat(80) });
  for (const source of ["ui_click", "physical_key"]) buildEnvelope("confirm_decision", { ...payloads.confirm_decision, source });
  for (const source of ["voice", "keyboard", "UI_CLICK", "", null]) {
    assert.throws(() => buildEnvelope("confirm_decision", { ...payloads.confirm_decision, source }), ProtocolValidationError);
  }
});

test("v2 grants enforce mutually exclusive scopes and explicitly false OS sandbox", () => {
  const workspace = { policy: "workspace_scoped", label: "repo", workspace_path: "C:/repo", os_sandbox_enforced: false };
  const windows = payloads.grant_task_scope;
  buildEnvelope("grant_task_scope", workspace);
  for (const invalid of [{ ...workspace, os_sandbox_enforced: true }, { ...workspace, allowed_windows: ["one"] },
    { ...windows, os_sandbox_enforced: false }, { ...windows, allowed_windows: ["A", "A"] },
    { ...windows, allowed_windows: [] }, { ...windows, allowed_windows: [" "] },
    { ...windows, workspace_path: "C:/" }, { ...workspace, workspace_path: "" }]) {
    assert.throws(() => buildEnvelope("grant_task_scope", invalid), ProtocolValidationError);
  }
});

test("normalized ROI enforces finite ordered corners and permits null only for nonvisual confirmation", () => {
  for (const type of ["confirm_request", "overlay_draw"]) {
    const withBox = roi_norm_box => buildEnvelope(type, { ...payloads[type], roi_norm_box });
    withBox([0, 0, 1000, 1000]);
    for (const invalid of [[-1, 0, 1, 1], [1, 0, 1, 1], [0, 1, 1, 0], [0, 0, 1, 1001],
      [0, 0, 1001, 999], [0, 0, 1, 1, 2], [0, 0, 1], [0, 0, NaN, 1], [0, 0, "1", 1]]) {
      assert.throws(() => withBox(invalid), ProtocolValidationError);
    }
    if (type === "confirm_request") withBox(null);
    else assert.throws(() => withBox(null), ProtocolValidationError);
  }
});

test("HMAC matches independent UTF-8 preimages including the audio binding, rejects tampered input", () => {
  const checks = [
    [protocol.computeHelloHmac, protocol.verifyHelloHmac, [owner, clientNonce, tsMs], payloads.hello],
    [protocol.computeHelloAckHmac, protocol.verifyHelloAckHmac, [owner, clientNonce, serverNonce, audioSession, tsMs], payloads.hello_ack],
    [protocol.computeAudioHelloHmac, protocol.verifyAudioHelloHmac, [owner, audioSession, tsMs], payloads.audio_hello],
  ];
  for (const [compute, verify, args, { hmac_sha256 }] of checks) {
    assert.equal(compute(...args), hmac_sha256);
    assert.ok(verify(...args, hmac_sha256));
    assert.ok(!verify(...args, hmac_sha256.slice(1)));
    assert.ok(!verify(...args.with(-1, tsMs + 1), hmac_sha256));
    assert.ok(!verify(...args.with(0, ""), hmac_sha256));
    assert.ok(!verify(...args.with(-2, "tamper"), hmac_sha256));
    assert.throws(() => compute(...args.with(0, "  ")));
  }
});

test("audio header is !BIIH, sequence wraps unsigned and PCM bytes remain little endian", () => {
  const samples = Buffer.from([0x00, 0x80, 0xff, 0x7f]);
  const uplink = packAudioFrame(UPLINK_PCM, 0x100000001, samples);
  assert.equal(uplink.toString("hex"), "010000000100003e8000010080ff7f");
  const downlink = packAudioFrame(DOWNLINK_PCM, 0xffffffff, samples);
  assert.equal(downlink.toString("hex"), "02ffffffff00005dc000010080ff7f");
  assert.deepEqual(unpackAudioFrame(downlink), {
    frameType: DOWNLINK_PCM, seq: 0xffffffff, sampleRateHz: 24000, channels: 1, payload: samples,
  });
  assert.equal(packAudioFrame(FLUSH_PLAYBACK, 0).toString("hex"), "0300000000000000000000");
});

test("audio refuses malformed format, truncation, odd bytes and any flush payload", () => {
  const empty = Buffer.alloc(0);
  for (const args of [[0, 0], [4, 1], [1, -1], [1, 0.1], [1, 0, empty, 0], [2, 1, empty, 16000],
    [1, 0, empty, 16000, 0], [2, 0, empty, 24000, 2], [3, 0, empty, 1],
    [3, 0, Buffer.alloc(2)], [2, 0, Buffer.alloc(1)]]) {
    assert.throws(() => packAudioFrame(...args), ProtocolValidationError);
  }
  const pcm = packAudioFrame(UPLINK_PCM, 0);
  for (const frame of [pcm.subarray(0, 10), Buffer.concat([pcm, Buffer.alloc(1)]),
    Buffer.concat([packAudioFrame(FLUSH_PLAYBACK, 0), Buffer.alloc(2)]),
    Buffer.from(pcm).fill(0, 5, 9), Buffer.from(pcm).fill(0, 9), Buffer.from(pcm).fill(7, 0, 1)]) {
    assert.throws(() => unpackAudioFrame(frame), ProtocolValidationError);
  }
});
