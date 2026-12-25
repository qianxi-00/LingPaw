"use strict";

const { EventEmitter } = require("node:events");
const WebSocket = require("ws");
const {
  CONTROL_PATH, AUDIO_PATH, HEARTBEAT_TIMEOUT_MS, UPLINK_PCM, DOWNLINK_PCM, FLUSH_PLAYBACK,
  assertValidMessage, buildHello, buildAudioHello, buildEnvelope, verifyHelloAckHmac,
  packAudioFrame, unpackAudioFrame,
} = require("./protocol-v2");

const DEFAULT_BRAIN_URL = "ws://127.0.0.1:8765" + CONTROL_PATH;
const SERVER_MESSAGES = new Set([
  "heartbeat_ack", "state_update", "safety_alert", "confirm_request", "action_event", "overlay_draw",
  "overlay_clear", "task_progress", "voice_state", "error",
]);
const monotonicMs = () => Number(process.hrtime.bigint() / 1000000n);

function loopbackOrigin(rawUrl) {
  const url = new URL(rawUrl);
  if (url.protocol !== "ws:" || !["127.0.0.1", "[::1]", "localhost"].includes(url.hostname) ||
      url.username || url.password || url.search || url.hash || !["/", CONTROL_PATH].includes(url.pathname)) {
    throw new TypeError("Expected loopback ws:// URL for /v2/control");
  }
  if (url.hostname === "localhost") url.hostname = "127.0.0.1";
  return url.origin;
}

class BrainClientV2 extends EventEmitter {
  constructor({ url = DEFAULT_BRAIN_URL, ownerToken = process.env.LINGPAW_OWNER_TOKEN,
    clientVersion = "0.1.0", autoReconnect = false, reconnectDelayMs = 1500,
    handshakeTimeoutMs = 5000, now = monotonicMs } = {}) {
    super();
    this.origin = loopbackOrigin(url);
    this.ownerToken = ownerToken;
    this.clientVersion = clientVersion;
    this.autoReconnect = autoReconnect;
    this.reconnectDelayMs = reconnectDelayMs;
    this.handshakeTimeoutMs = handshakeTimeoutMs;
    this.now = now;
    this.isConnected = false;
    this.audioReady = false;
    this.pending = new Map();
  }

  connect() {
    if (this.control) return;
    clearTimeout(this.reconnectTimer);
    this.closed = false;
    const hello = buildHello({ token: this.ownerToken, clientVersion: this.clientVersion });
    const control = new WebSocket(this.origin + CONTROL_PATH, {
      perMessageDeflate: false, maxPayload: 256 * 1024, handshakeTimeout: this.handshakeTimeoutMs,
    });
    this.control = control;
    this.seq = 1;
    let sessionCounter;
    const watch = timeout => {
      clearTimeout(this.watchdog);
      this.watchdog = setTimeout(() => {
        this.emit("client_error", new Error(this.isConnected ? "Heartbeat timeout" : "Handshake timeout"));
        control.terminate();
      }, timeout);
    };
    watch(this.handshakeTimeoutMs);
    control.once("open", () => control.send(JSON.stringify(hello)));
    control.on("error", () => {
      if (this.control !== control || this.closed) return;
      this.emit("client_error", new Error("Control connection failed"));
    });
    control.on("message", (data, binary) => {
      if (control.readyState !== WebSocket.OPEN || this.closed) return;
      let message;
      try {
        if (binary) throw new Error("Binary control frame");
        message = assertValidMessage(JSON.parse(data.toString()), CONTROL_PATH);
      } catch {
        control.close(4400, "invalid_control_frame");
        return;
      }
      const { payload, type, ts_ms } = message;
      if (!this.isConnected) {
        if (type !== "hello_ack" || !verifyHelloAckHmac(this.ownerToken, hello.payload.client_nonce,
          payload.server_nonce, payload.audio_session_token, ts_ms, payload.hmac_sha256)) {
          control.close(4401, "invalid_hello_ack");
          return;
        }
        this.isConnected = true;
        sessionCounter = payload.session_counter;
        watch(HEARTBEAT_TIMEOUT_MS);
        this.heartbeat = setInterval(() => {
          if (control.readyState === WebSocket.OPEN) this._send("heartbeat", { client_ts_ms: Date.now() });
        }, payload.heartbeat_interval_ms);
        this._connectAudio(payload.audio_session_token);
        this.emit("connected", { sessionCounter });
        return;
      }
      if (!SERVER_MESSAGES.has(type)) return control.close(4400, "invalid_message_direction");
      if (type === "heartbeat_ack") watch(HEARTBEAT_TIMEOUT_MS);
      if (type === "heartbeat_ack" || type === "state_update") {
        if (sessionCounter !== payload.session_counter || payload.is_stopped) this._cancelConfirmations();
        sessionCounter = payload.session_counter;
      }
      if (type === "safety_alert") this._cancelConfirmations();
      if (type === "confirm_request") {
        const now = this.now();
        for (const [id, deadline] of this.pending) {
          if (now >= deadline) this.pending.delete(id);
        }
        if (now >= payload.expires_at_mono_ms || this.pending.has(payload.confirm_id)) return;
        this.pending.set(payload.confirm_id, payload.expires_at_mono_ms);
      }
      this.emit(type === "error" ? "brain_error" : type, payload);
    });
    control.once("close", code => {
      const wasAuthenticated = this.isConnected;
      this.isConnected = false;
      this.control = null;
      clearTimeout(this.watchdog);
      clearInterval(this.heartbeat);
      this._cancelConfirmations();
      this._disconnectAudio();
      if (!this.closed && this.autoReconnect) {
        this.reconnectTimer = setTimeout(() => this.connect(), this.reconnectDelayMs);
      }
      this.emit("disconnected", { code, wasAuthenticated });
    });
  }

  _connectAudio(audioSessionToken) {
    const audio = new WebSocket(this.origin + AUDIO_PATH, {
      perMessageDeflate: false, maxPayload: 128 * 1024, handshakeTimeout: Math.min(29000, this.handshakeTimeoutMs),
    });
    this.audio = audio;
    this.audioSeq = 0;
    audio.once("open", () => {
      if (this.audio !== audio || !this.isConnected) return audio.terminate();
      audio.send(JSON.stringify(buildAudioHello({ token: this.ownerToken, audioSessionToken })));
      this.audioReady = true;
      this.emit("audio_ready");
    });
    audio.on("message", (data, binary) => {
      if (this.audio !== audio || !this.audioReady || audio.readyState !== WebSocket.OPEN) return;
      let frame;
      try {
        if (!binary) throw new Error("Expected binary audio");
        frame = unpackAudioFrame(data);
      } catch {
        audio.close(4400, "invalid_audio_frame");
        return;
      }
      if (frame.frameType === FLUSH_PLAYBACK) this.emit("flush_playback");
      else if (frame.frameType === DOWNLINK_PCM) this.emit("downlink_audio", frame.payload, frame.sampleRateHz);
      else audio.close(4400, "invalid_audio_direction");
    });
    audio.on("error", () => {
      if (this.audio !== audio || this.closed) return;
      this.emit("audio_error", new Error("Audio connection failed"));
    });
    audio.once("close", () => {
      if (this.audio === audio) this._disconnectAudio();
    });
  }

  _disconnectAudio() {
    if (!this.audio) return;
    const audio = this.audio;
    this.audioReady = false;
    this.audio = null;
    audio.terminate();
    this.emit("flush_playback");
    this.emit("audio_disconnected");
  }

  _cancelConfirmations() {
    this.pending.clear();
    this.emit("confirm_cancelled");
  }

  _send(type, payload) {
    if (!this.isConnected || this.control.readyState !== WebSocket.OPEN) throw new Error("Not connected to Brain");
    const message = buildEnvelope(type, payload, { seq: this.seq++ });
    this.control.send(JSON.stringify(message));
  }

  sendConfirmDecision(confirmId, approved, source) {
    if (source !== "ui_click" && source !== "physical_key") throw new TypeError("Invalid confirmation source");
    const deadline = this.pending.get(confirmId);
    if (deadline === undefined || this.now() >= deadline) throw new Error("Unknown or expired confirmation");
    this._send("confirm_decision", { confirm_id: confirmId, approved, source });
    this.pending.delete(confirmId);
  }

  sendEmergencyStop(reason = "stage_emergency_stop") {
    this._send("emergency_stop", { reason });
    this._cancelConfirmations();
  }

  sendEmbodimentLevel(level) { this._send("set_embodiment_level", { level }); }
  sendSwitchCartridge(id) { this._send("switch_cartridge", { cartridge_id: id }); }
  sendTextCommand(text) { this._send("user_text_command", { text }); }
  sendVoiceControl(enabled) { this._send("voice_control", { enabled }); }
  grantTaskScope(scope) { this._send("grant_task_scope", scope); }
  grantSingleMatch(label = "session_authorized") { this._send("grant_single_match", { match_label: label }); }
  resumeFromPause(note = "") { this._send("resume_from_pause", { note }); }

  sendUplinkPcm(pcmBuf, sampleRateHz = 16000) {
    if (!this.isConnected || !this.audioReady || this.audio.readyState !== WebSocket.OPEN ||
        this.audio.bufferedAmount >= 640 * 10) return false;
    const frame = packAudioFrame(UPLINK_PCM, this.audioSeq, pcmBuf, sampleRateHz);
    this.audioSeq = (this.audioSeq + 1) >>> 0;
    this.audio.send(frame);
    return true;
  }

  async close() {
    this.closed = true;
    clearTimeout(this.reconnectTimer);
    const control = this.control;
    if (!control) return;
    this._disconnectAudio();
    if (control.readyState === WebSocket.CLOSED) return;
    const closed = new Promise(resolve => control.once("close", resolve));
    if (control.readyState === WebSocket.CONNECTING) control.terminate();
    else control.close(1000, "stage_quit");
    await closed;
  }
}

module.exports = { BrainClientV2, DEFAULT_BRAIN_URL, monotonicMs };
