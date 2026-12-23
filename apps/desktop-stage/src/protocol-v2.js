"use strict";

const crypto = require("node:crypto");
const { isNormalizedBox } = require("./overlay-l2");

const PROTOCOL_VERSION = "2.0";
const CONTROL_PATH = "/v2/control";
const AUDIO_PATH = "/v2/audio";
const HEARTBEAT_TIMEOUT_MS = 2500;
const AUDIO_HEADER_SIZE = 11;
const UPLINK_PCM = 0x01;
const DOWNLINK_PCM = 0x02;
const FLUSH_PLAYBACK = 0x03;
const formats = new Map([[UPLINK_PCM, [16000, 1]], [DOWNLINK_PCM, [24000, 1]], [FLUSH_PLAYBACK, [0, 0]]]);

class ProtocolValidationError extends Error {
  constructor(message) {
    super(message);
    this.name = "ProtocolValidationError";
    this.code = "SCHEMA_INVALID";
  }
}

const counter = value => Number.isSafeInteger(value) && value >= 0;
const bool = value => typeof value === "boolean";
const choice = (...values) => value => values.includes(value);
const nullable = check => value => value === null || check(value);
const string = (max, required = true) => value => typeof value === "string" &&
  (!required || /\S/u.test(value)) && Array.from(value).length <= max;
const id = string(128);
const level = choice("L0", "L1", "L2", "L3");
const nonce = value => typeof value === "string" && /^[A-Za-z0-9_-]{16,128}$/.test(value);
const audioToken = value => nonce(value) && value.length >= 32;
const digest = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
const confirmId = value => typeof value === "string" &&
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(value);

function exact(fields) {
  const names = Object.keys(fields);
  return value => value !== null && typeof value === "object" && !Array.isArray(value) &&
    Object.keys(value).length === names.length &&
    names.every(name => Object.hasOwn(value, name) && fields[name](value[name]));
}

const windowScope = exact({
  policy: choice("window_allowlist"), label: string(64),
  allowed_windows: titles => Array.isArray(titles) && titles.length > 0 && titles.length <= 64 &&
    new Set(titles).size === titles.length && Array.from(titles).every(string(512)),
});
const workspaceScope = exact({
  policy: choice("workspace_scoped"), label: string(64), workspace_path: string(32767),
  os_sandbox_enforced: choice(false),
});
const payloads = {
  hello: exact({
    client_nonce: nonce, client_version: value => string(64, false)(value) && value.length > 0,
    hmac_sha256: digest,
  }),
  hello_ack: exact({
    server_nonce: nonce, hmac_sha256: digest, audio_session_token: audioToken,
    session_counter: counter, heartbeat_timeout_ms: choice(HEARTBEAT_TIMEOUT_MS),
    heartbeat_interval_ms: value => counter(value) && value >= 100 && value <= 2000,
  }),
  audio_hello: exact({ audio_session_token: audioToken, hmac_sha256: digest }),
  heartbeat: exact({ client_ts_ms: counter }),
  heartbeat_ack: exact({ session_counter: counter, phase: string(64), grant_active: bool }),
  emergency_stop: exact({ reason: string(120) }),
  resume_from_pause: exact({ note: string(200, false) }),
  set_embodiment_level: exact({ level }),
  switch_cartridge: exact({ cartridge_id: id }),
  grant_task_scope: value => windowScope(value) || workspaceScope(value),
  grant_single_match: exact({ match_label: string(64) }),
  confirm_request: exact({
    confirm_id: confirmId, cartridge_id: id, expires_at_mono_ms: counter,
    action_summary: string(512), risk_reason: string(512), roi_norm_box: nullable(isNormalizedBox),
  }),
  confirm_decision: exact({
    confirm_id: confirmId, approved: bool, source: choice("ui_click", "physical_key"),
  }),
  overlay_draw: exact({
    overlay_id: id, kind: choice("box", "arrow", "label"), roi_norm_box: isNormalizedBox,
    label: string(200, false),
  }),
  overlay_clear: exact({ overlay_id: nullable(string(128, false)) }),
  task_progress: exact({
    task_id: id, status: choice("pending", "running", "paused", "completed", "cancelled", "failed"),
    summary: string(512, false),
  }),
  voice_control: exact({ enabled: bool }),
  voice_state: exact({ state: choice("off", "listening", "thinking", "speaking", "error") }),
  user_text_command: exact({ text: string(4096) }),
  state_update: exact({
    phase: string(64), session_counter: counter, grant_active: bool, grant_id: nullable(string(128, false)),
    is_stopped: bool, last_stop_reason: nullable(string(200, false)), cartridge_id: nullable(string(128, false)),
    embodiment_level: level, takeover_mode: choice("manual", "strict"), escape_hotkey: nullable(string(32, false)),
    thought_pill: nullable(string(80, false)), active_batch: nullable(string(64, false)),
    frame_id: counter, state_revision: counter,
  }),
  safety_alert: exact({
    severity: choice("paused_unknown", "hard_stopped"), phase: string(64), reason: string(120),
    description: string(400, false), requires_manual_reset: bool,
  }),
  action_event: exact({
    task_id: id, action_id: id, action_name: string(128), session_counter: counter,
    verify_status: choice("verified", "rejected", "uncertain", "cancelled"),
    cancel_reason: nullable(string(120, false)),
  }),
  error: exact({ code: string(64), message: string(400) }),
};
const envelope = exact({
  version: choice(PROTOCOL_VERSION), type: choice(...Object.keys(payloads)),
  seq: counter, ts_ms: counter, payload: () => true,
});

function validateMessage(message, channel) {
  const errors = [];
  if (!envelope(message)) errors.push("Invalid v2 envelope");
  else if (!payloads[message.type](message.payload)) errors.push("Invalid " + message.type + " payload");
  else if (channel !== undefined && channel !== (message.type === "audio_hello" ? AUDIO_PATH : CONTROL_PATH)) {
    errors.push("Unexpected message on this channel");
  }
  return { valid: errors.length === 0, errors };
}

function assertValidMessage(message, channel) {
  const { errors } = validateMessage(message, channel);
  if (errors.length) throw new ProtocolValidationError(errors[0]);
  return message;
}

function buildEnvelope(type, payload, { seq = 0, tsMs = Date.now() } = {}) {
  return assertValidMessage({ version: PROTOCOL_VERSION, type, seq, ts_ms: tsMs, payload });
}

function sign(token, type, ...parts) {
  if (typeof token !== "string" || !token.trim()) throw new TypeError("Missing owner secret");
  return crypto.createHmac("sha256", token).update(["v2", type, ...parts].join(":")).digest("hex");
}

function verify(compute, ...args) {
  const candidate = args.pop();
  if (!digest(candidate) || typeof args[0] !== "string" || !args[0].trim()) return false;
  return crypto.timingSafeEqual(Buffer.from(compute(...args), "hex"), Buffer.from(candidate, "hex"));
}

const computeHelloHmac = (token, clientNonce, tsMs) => sign(token, "hello", clientNonce, tsMs);
const computeHelloAckHmac = (token, clientNonce, serverNonce, sessionToken, tsMs) =>
  sign(token, "hello_ack", clientNonce, serverNonce, sessionToken, tsMs);
const computeAudioHelloHmac = (token, sessionToken, tsMs) => sign(token, "audio_hello", sessionToken, tsMs);

function buildHello({ token, clientNonce = crypto.randomBytes(24).toString("hex"),
  clientVersion = "0.1.0", seq = 0, tsMs = Date.now() }) {
  return buildEnvelope("hello", {
    client_nonce: clientNonce, client_version: clientVersion,
    hmac_sha256: computeHelloHmac(token, clientNonce, tsMs),
  }, { seq, tsMs });
}

function buildAudioHello({ token, audioSessionToken, seq = 0, tsMs = Date.now() }) {
  return buildEnvelope("audio_hello", {
    audio_session_token: audioSessionToken,
    hmac_sha256: computeAudioHelloHmac(token, audioSessionToken, tsMs),
  }, { seq, tsMs });
}

function checkAudio(frameType, seq, sampleRateHz, channels, length) {
  const expected = formats.get(frameType);
  if (!expected || !counter(seq) || sampleRateHz !== expected[0] || channels !== expected[1] ||
      length % 2 || (frameType === FLUSH_PLAYBACK && length !== 0)) {
    throw new ProtocolValidationError("Invalid audio header or PCM16 payload");
  }
}

function packAudioFrame(frameType, seq, payload = Buffer.alloc(0),
  sampleRateHz = formats.get(frameType)?.[0], channels = formats.get(frameType)?.[1]) {
  if (!(payload instanceof Uint8Array)) throw new TypeError("Expected PCM bytes");
  checkAudio(frameType, seq, sampleRateHz, channels, payload.byteLength);
  const frame = Buffer.allocUnsafe(AUDIO_HEADER_SIZE + payload.byteLength);
  frame.writeUInt8(frameType, 0);
  frame.writeUInt32BE(seq >>> 0, 1);
  frame.writeUInt32BE(sampleRateHz, 5);
  frame.writeUInt16BE(channels, 9);
  frame.set(payload, AUDIO_HEADER_SIZE);
  return frame;
}

function unpackAudioFrame(frame) {
  if (!Buffer.isBuffer(frame) || frame.length < AUDIO_HEADER_SIZE) {
    throw new ProtocolValidationError("Truncated audio frame");
  }
  const frameType = frame.readUInt8(0);
  const seq = frame.readUInt32BE(1);
  const sampleRateHz = frame.readUInt32BE(5);
  const channels = frame.readUInt16BE(9);
  const payload = frame.subarray(AUDIO_HEADER_SIZE);
  checkAudio(frameType, seq, sampleRateHz, channels, payload.length);
  return { frameType, seq, sampleRateHz, channels, payload };
}

module.exports = {
  PROTOCOL_VERSION, CONTROL_PATH, AUDIO_PATH, HEARTBEAT_TIMEOUT_MS,
  ProtocolValidationError, validateMessage, assertValidMessage, buildEnvelope, buildHello, buildAudioHello,
  computeHelloHmac, computeHelloAckHmac, computeAudioHelloHmac,
  verifyHelloHmac: verify.bind(null, computeHelloHmac),
  verifyHelloAckHmac: verify.bind(null, computeHelloAckHmac),
  verifyAudioHelloHmac: verify.bind(null, computeAudioHelloHmac),
  AUDIO_HEADER_SIZE, UPLINK_PCM, DOWNLINK_PCM, FLUSH_PLAYBACK, packAudioFrame, unpackAudioFrame,
};
