"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");

const {
  PROTOCOL_SCHEMA_PATH,
  PROTOCOL_SCHEMA,
  PROTOCOL_VERSION,
  ProtocolValidationError,
  validateMessage,
  assertValidMessage,
  computeHelloHmac,
  verifyHelloHmac,
  computeHelloAckHmac,
  verifyHelloAckHmac,
  generateNonce,
  buildEnvelope,
  buildHello,
  buildHeartbeat,
  buildGrantSingleMatch,
  buildEmergencyStop,
  buildResumeFromPause,
} = require("../src/protocol");

test("loads protocol/lingpaw-protocol.v1.json as single source of truth", () => {
  assert.match(PROTOCOL_SCHEMA_PATH, /protocol[\\/]lingpaw-protocol\.v1\.json$/);
  assert.equal(PROTOCOL_VERSION, "1.0");
  assert.equal(PROTOCOL_SCHEMA.additionalProperties, false);
  assert.equal(PROTOCOL_SCHEMA.properties.type.enum.length, 11);
});

test("HMAC-SHA256 matches exact protocol formula for hello and hello_ack", () => {
  const token = "lingpaw-test-owner-token-0123456789abcdef";
  const clientNonce = "a1b2c3d4e5f60718293a4b5c6d7e8f90";
  const serverNonce = "0f1e2d3c4b5a69788796a5b4c3d2e1f0";
  const helloTs = 1765977600000;
  const ackTs = 1765977600015;

  const expectedHello = crypto
    .createHmac("sha256", Buffer.from(token, "utf8"))
    .update(`hello:${clientNonce}:${helloTs}`, "utf8")
    .digest("hex");

  const expectedAck = crypto
    .createHmac("sha256", Buffer.from(token, "utf8"))
    .update(`hello_ack:${clientNonce}:${serverNonce}:${ackTs}`, "utf8")
    .digest("hex");

  assert.equal(computeHelloHmac(token, clientNonce, helloTs), expectedHello);
  assert.equal(
    verifyHelloHmac(token, clientNonce, helloTs, expectedHello),
    true
  );

  assert.equal(
    computeHelloAckHmac(token, clientNonce, serverNonce, ackTs),
    expectedAck
  );
  assert.equal(
    verifyHelloAckHmac(token, clientNonce, serverNonce, ackTs, expectedAck),
    true
  );
});

test("rejects tampered HMAC, wrong token, wrong nonce, or wrong ts_ms", () => {
  const token = "secret-owner-token-abcdef0123456789";
  const clientNonce = generateNonce();
  const serverNonce = generateNonce();
  const tsMs = 1765977600123;

  const helloMac = computeHelloHmac(token, clientNonce, tsMs);
  const tamperedHelloMac =
    (helloMac[0] === "0" ? "1" : "0") + helloMac.slice(1);

  assert.equal(verifyHelloHmac(token, clientNonce, tsMs, tamperedHelloMac), false);
  assert.equal(verifyHelloHmac("wrong-token", clientNonce, tsMs, helloMac), false);
  assert.equal(verifyHelloHmac(token, clientNonce, tsMs + 1, helloMac), false);
  assert.equal(verifyHelloHmac(token, clientNonce, tsMs, "not-hex"), false);
  assert.equal(verifyHelloHmac(token, clientNonce, tsMs, helloMac.toUpperCase()), false);

  const ackMac = computeHelloAckHmac(token, clientNonce, serverNonce, tsMs);
  const tamperedAckMac = (ackMac[0] === "a" ? "b" : "a") + ackMac.slice(1);

  assert.equal(
    verifyHelloAckHmac(token, clientNonce, serverNonce, tsMs, tamperedAckMac),
    false
  );
  assert.equal(
    verifyHelloAckHmac("wrong-token", clientNonce, serverNonce, tsMs, ackMac),
    false
  );
  assert.equal(
    verifyHelloAckHmac(token, clientNonce, generateNonce(), tsMs, ackMac),
    false
  );
  assert.equal(
    verifyHelloAckHmac(token, clientNonce, serverNonce, tsMs + 1, ackMac),
    false
  );
});

test("Stage -> Brain builders produce schema-valid envelopes", () => {
  const token = "owner-token-xyz-1234567890";
  const messages = [
    buildHello({ token, seq: 0, tsMs: 1000 }),
    buildHeartbeat({ seq: 1, tsMs: 2000 }),
    buildGrantSingleMatch({ seq: 2, tsMs: 3000, matchLabel: "jcc_standard" }),
    buildEmergencyStop({ seq: 3, tsMs: 4000, reason: "stage_stop_button" }),
    buildResumeFromPause({ seq: 4, tsMs: 5000, note: "operator_ok" }),
  ];

  for (const msg of messages) {
    const res = validateMessage(msg);
    assert.equal(res.valid, true, `expected valid ${msg.type}: ${res.errors.join(", ")}`);
  }
});

test("validates all 11 protocol message types and rejects additionalProperties", () => {
  const token = "owner-token-for-all-11-types";
  const clientNonce = "11112222333344445555666677778888";
  const serverNonce = "9999aaaabbbbccccddddeeeeffff0000";

  const validSamples = [
    buildHello({ token, seq: 0, tsMs: 10, clientNonce }),
    buildEnvelope(
      "hello_ack",
      {
        server_nonce: serverNonce,
        hmac_sha256: computeHelloAckHmac(token, clientNonce, serverNonce, 11),
        session_counter: 0,
        heartbeat_interval_ms: 1000,
        heartbeat_timeout_ms: 2500,
      },
      { seq: 0, tsMs: 11 }
    ),
    buildHeartbeat({ seq: 1, tsMs: 12 }),
    buildEnvelope(
      "heartbeat_ack",
      { session_counter: 1, phase: "Idle", grant_active: false },
      { seq: 1, tsMs: 13 }
    ),
    buildGrantSingleMatch({ seq: 2, tsMs: 14, matchLabel: "match-1" }),
    buildEmergencyStop({ seq: 3, tsMs: 15, reason: "esc_pressed" }),
    buildResumeFromPause({ seq: 4, tsMs: 16, note: "" }),
    buildEnvelope(
      "state_update",
      {
        phase: "PVP_Prep",
        session_counter: 2,
        grant_active: true,
        grant_id: "grant-001",
        is_stopped: false,
        last_stop_reason: null,
        frame_id: 42,
        state_revision: 7,
      },
      { seq: 2, tsMs: 17 }
    ),
    buildEnvelope(
      "safety_alert",
      {
        severity: "paused_unknown",
        phase: "PausedUnknown",
        reason: "unknown_popup",
        description: "Detected unrecognized modal dialog.",
        requires_manual_reset: false,
      },
      { seq: 3, tsMs: 18 }
    ),
    buildEnvelope(
      "action_event",
      {
        match_id: "match-20261217-01",
        action_id: "act-001",
        action_name: "buy_shop_slot",
        verify_status: "verified",
        cancel_reason: null,
        session_counter: 2,
      },
      { seq: 4, tsMs: 19 }
    ),
    buildEnvelope(
      "error",
      { code: "AUTH_FAILED", message: "Invalid HMAC signature" },
      { seq: 5, tsMs: 20 }
    ),
  ];

  assert.equal(validSamples.length, 11);
  for (const sample of validSamples) {
    assert.equal(validateMessage(sample).valid, true);
  }

  // Reject extra top-level property
  const extraTop = { ...validSamples[2], unexpected: true };
  assert.equal(validateMessage(extraTop).valid, false);

  // Reject extra payload property
  const extraPayload = {
    ...validSamples[2],
    payload: { ...validSamples[2].payload, extra_key: 123 },
  };
  assert.equal(validateMessage(extraPayload).valid, false);

  // Reject wrong version
  assert.equal(
    validateMessage({ ...validSamples[2], version: "2.0" }).valid,
    false
  );

  // Reject non-integer seq
  assert.equal(
    validateMessage({ ...validSamples[2], seq: 1.5 }).valid,
    false
  );

  // Reject invalid safety_alert severity enum
  assert.throws(
    () =>
      assertValidMessage({
        ...validSamples[8],
        payload: { ...validSamples[8].payload, severity: "warning" },
      }),
    ProtocolValidationError
  );
});

test("state_update validates optional thought_pill, active_batch, and takeover_mode strictly", () => {
  const basePayload = {
    phase: "PVP_Prep",
    session_counter: 4,
    grant_active: true,
    grant_id: "grant-v2-01",
    is_stopped: false,
    last_stop_reason: null,
    frame_id: 108,
    state_revision: 12,
  };

  // Optional fields omitted (backwards-compatible)
  assert.equal(
    validateMessage(buildEnvelope("state_update", basePayload, { seq: 1, tsMs: 100 })).valid,
    true
  );

  // Full v2 optional fields populated (manual mode + escape_hotkey + CJK pill + active_batch)
  const fullManual = buildEnvelope(
    "state_update",
    {
      ...basePayload,
      thought_pill: "3-2 稳50利息，先买巴德和璐璐",
      active_batch: "2/4 buy_xp",
      takeover_mode: "manual",
      escape_hotkey: "Ctrl+Alt+Pause",
    },
    { seq: 2, tsMs: 101 }
  );
  assert.equal(validateMessage(fullManual).valid, true);

  // Nullable thought_pill / active_batch / escape_hotkey + strict mode
  const nullableStrict = buildEnvelope(
    "state_update",
    {
      ...basePayload,
      thought_pill: null,
      active_batch: null,
      takeover_mode: "strict",
      escape_hotkey: null,
    },
    { seq: 3, tsMs: 102 }
  );
  assert.equal(validateMessage(nullableStrict).valid, true);

  // Reject over-length escape_hotkey (> 32 chars)
  assert.equal(
    validateMessage({
      version: PROTOCOL_VERSION,
      type: "state_update",
      seq: 30,
      ts_ms: 102,
      payload: { ...basePayload, escape_hotkey: "K".repeat(33) },
    }).valid,
    false
  );

  // Exact boundary lengths (including surrogate-pair emoji code points)
  const exactMaxPill = "🎯".repeat(80);
  const exactMaxBatch = "b".repeat(64);
  assert.equal(
    validateMessage(
      buildEnvelope(
        "state_update",
        {
          ...basePayload,
          thought_pill: exactMaxPill,
          active_batch: exactMaxBatch,
          takeover_mode: "manual",
        },
        { seq: 4, tsMs: 103 }
      )
    ).valid,
    true
  );

  // Reject over-length thought_pill (> 80 chars)
  assert.equal(
    validateMessage({
      version: PROTOCOL_VERSION,
      type: "state_update",
      seq: 5,
      ts_ms: 104,
      payload: { ...basePayload, thought_pill: "a".repeat(81) },
    }).valid,
    false
  );

  // Reject over-length active_batch (> 64 chars)
  assert.equal(
    validateMessage({
      version: PROTOCOL_VERSION,
      type: "state_update",
      seq: 6,
      ts_ms: 105,
      payload: { ...basePayload, active_batch: "b".repeat(65) },
    }).valid,
    false
  );

  // Reject invalid takeover_mode enum or null
  for (const badMode of ["auto", "MANUAL", null, 1]) {
    assert.equal(
      validateMessage({
        version: PROTOCOL_VERSION,
        type: "state_update",
        seq: 7,
        ts_ms: 106,
        payload: { ...basePayload, takeover_mode: badMode },
      }).valid,
      false
    );
  }

  // Reject unknown extra keys (additionalProperties: false still enforced)
  assert.equal(
    validateMessage({
      version: PROTOCOL_VERSION,
      type: "state_update",
      seq: 8,
      ts_ms: 107,
      payload: {
        ...basePayload,
        thought_pill: "ok",
        active_batch: "1/2 buy_xp",
        takeover_mode: "manual",
        unknown_extra_field: "must_fail",
      },
    }).valid,
    false
  );
});
