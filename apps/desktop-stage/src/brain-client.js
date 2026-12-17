"use strict";

const { EventEmitter } = require("node:events");
const WebSocket = require("ws");

const {
  validateMessage,
  verifyHelloAckHmac,
  generateNonce,
  buildHello,
  buildHeartbeat,
  buildGrantSingleMatch,
  buildEmergencyStop,
  buildResumeFromPause,
} = require("./protocol");

const DEFAULT_BRAIN_URL = "ws://127.0.0.1:8765/v1/session";
const LOOPBACK_HOSTS = new Set(["127.0.0.1", "::1", "[::1]", "localhost"]);

function assertLoopbackWsUrl(rawUrl) {
  let parsed;
  try {
    parsed = new URL(rawUrl);
  } catch {
    throw new Error(`Invalid Brain WebSocket URL: ${rawUrl}`);
  }
  if (parsed.protocol !== "ws:") {
    throw new Error(`Unsupported protocol "${parsed.protocol}"; expected ws:`);
  }
  if (!LOOPBACK_HOSTS.has(parsed.hostname)) {
    throw new Error(
      `Refusing non-loopback Brain WebSocket host "${parsed.hostname}"`
    );
  }
  return parsed.toString();
}

class BrainClient extends EventEmitter {
  constructor(options = {}) {
    super();
    this.url = assertLoopbackWsUrl(options.url || DEFAULT_BRAIN_URL);
    this._ownerToken =
      options.ownerToken !== undefined
        ? options.ownerToken
        : process.env.LINGPAW_OWNER_TOKEN || "";
    this.clientVersion = options.clientVersion || "0.1.0";
    this.heartbeatIntervalMsOverride =
      options.heartbeatIntervalMs !== undefined
        ? options.heartbeatIntervalMs
        : null;
    this.handshakeTimeoutMs = options.handshakeTimeoutMs || 5000;
    this.autoReconnect = Boolean(options.autoReconnect);
    this.reconnectDelayMs = options.reconnectDelayMs || 1500;
    this._WebSocketImpl = options.WebSocketImpl || WebSocket;

    this._ws = null;
    this._seq = 0;
    this._authenticated = false;
    this._clientNonce = null;
    this._heartbeatTimer = null;
    this._handshakeTimer = null;
    this._reconnectTimer = null;
    this._manualClose = false;
  }

  get isConnected() {
    return (
      this._authenticated &&
      this._ws !== null &&
      this._ws.readyState === this._WebSocketImpl.OPEN
    );
  }

  _nextSeq() {
    const current = this._seq;
    this._seq += 1;
    return current;
  }

  _clearTimers() {
    if (this._heartbeatTimer) {
      clearInterval(this._heartbeatTimer);
      this._heartbeatTimer = null;
    }
    if (this._handshakeTimer) {
      clearTimeout(this._handshakeTimer);
      this._handshakeTimer = null;
    }
    if (this._reconnectTimer) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
  }

  _emitError(message, details = {}) {
    const err = new Error(message);
    Object.assign(err, details);
    this.emit("error", err);
  }

  _send(message) {
    if (!this._ws || this._ws.readyState !== this._WebSocketImpl.OPEN) {
      throw new Error("BrainClient WebSocket is not open");
    }
    this._ws.send(JSON.stringify(message));
    return message;
  }

  connect() {
    if (!this._ownerToken || typeof this._ownerToken !== "string") {
      throw new Error("LINGPAW_OWNER_TOKEN is required to connect to Brain");
    }
    if (
      this._ws &&
      (this._ws.readyState === this._WebSocketImpl.OPEN ||
        this._ws.readyState === this._WebSocketImpl.CONNECTING)
    ) {
      return this;
    }

    this._manualClose = false;
    this._clearTimers();
    this._seq = 0;
    this._authenticated = false;
    this._clientNonce = generateNonce();

    const ws = new this._WebSocketImpl(this.url);
    this._ws = ws;

    ws.on("open", () => {
      if (this._ws !== ws) return;
      try {
        const helloMsg = buildHello({
          token: this._ownerToken,
          seq: this._nextSeq(),
          clientNonce: this._clientNonce,
          clientVersion: this.clientVersion,
        });
        this._send(helloMsg);
      } catch (err) {
        this._emitError(`Failed to send hello: ${err.message}`);
        ws.close(4400, "hello_build_failed");
        return;
      }

      this._handshakeTimer = setTimeout(() => {
        if (!this._authenticated && this._ws === ws) {
          this._emitError("Handshake timed out waiting for hello_ack", {
            code: "HANDSHAKE_TIMEOUT",
          });
          ws.close(4408, "handshake_timeout");
        }
      }, this.handshakeTimeoutMs);
    });

    ws.on("message", (raw) => {
      if (this._ws !== ws) return;
      this._handleIncomingRaw(ws, raw);
    });

    ws.on("error", (err) => {
      if (this._ws !== ws) return;
      this._emitError(err.message || "WebSocket transport error", {
        code: err.code || "WS_ERROR",
      });
    });

    ws.on("close", (code, reasonBuf) => {
      if (this._ws !== ws) return;
      const wasAuthenticated = this._authenticated;
      this._clearTimers();
      this._authenticated = false;
      this._ws = null;
      const reason = Buffer.isBuffer(reasonBuf)
        ? reasonBuf.toString("utf8")
        : String(reasonBuf || "");
      this.emit("disconnected", { code, reason, wasAuthenticated });

      if (this.autoReconnect && !this._manualClose) {
        this._reconnectTimer = setTimeout(() => {
          this._reconnectTimer = null;
          if (!this._manualClose) {
            this.connect();
          }
        }, this.reconnectDelayMs);
      }
    });

    return this;
  }

  _handleIncomingRaw(ws, raw) {
    let msg;
    try {
      const text = Buffer.isBuffer(raw) ? raw.toString("utf8") : String(raw);
      msg = JSON.parse(text);
    } catch {
      this._emitError("Received invalid JSON from Brain", {
        code: "INVALID_JSON",
      });
      if (!this._authenticated) {
        ws.close(4400, "invalid_json");
      }
      return;
    }

    const validation = validateMessage(msg);
    if (!validation.valid) {
      this._emitError(
        `Protocol schema violation: ${validation.errors.join("; ")}`,
        { code: "SCHEMA_INVALID", errors: validation.errors }
      );
      if (!this._authenticated) {
        ws.close(4401, "invalid_handshake_schema");
      }
      return;
    }

    if (!this._authenticated) {
      if (this._handshakeTimer) {
        clearTimeout(this._handshakeTimer);
        this._handshakeTimer = null;
      }

      if (msg.type === "error") {
        this._emitError(msg.payload.message, {
          code: msg.payload.code,
          payload: msg.payload,
        });
        ws.close(4401, "handshake_rejected");
        return;
      }

      if (msg.type !== "hello_ack") {
        this._emitError(
          `Expected hello_ack before other messages, got "${msg.type}"`,
          { code: "UNEXPECTED_HANDSHAKE_MESSAGE" }
        );
        ws.close(4401, "expected_hello_ack");
        return;
      }

      const hmacOk = verifyHelloAckHmac(
        this._ownerToken,
        this._clientNonce,
        msg.payload.server_nonce,
        msg.ts_ms,
        msg.payload.hmac_sha256
      );
      if (!hmacOk) {
        this._emitError("Brain hello_ack HMAC-SHA256 verification failed", {
          code: "INVALID_HELLO_ACK_HMAC",
        });
        ws.close(4401, "invalid_hello_ack_hmac");
        return;
      }

      this._authenticated = true;
      const intervalMs =
        this.heartbeatIntervalMsOverride !== null
          ? this.heartbeatIntervalMsOverride
          : msg.payload.heartbeat_interval_ms || 1000;

      this._startHeartbeat(intervalMs);
      this.emit("connected", {
        sessionCounter: msg.payload.session_counter,
        heartbeatIntervalMs: intervalMs,
        heartbeatTimeoutMs: msg.payload.heartbeat_timeout_ms,
        serverNonce: msg.payload.server_nonce,
      });
      return;
    }

    switch (msg.type) {
      case "state_update":
        this.emit("state_update", msg.payload, msg);
        break;
      case "safety_alert":
        this.emit("safety_alert", msg.payload, msg);
        break;
      case "action_event":
        this.emit("action_event", msg.payload, msg);
        break;
      case "heartbeat_ack":
        this.emit("heartbeat_ack", msg.payload, msg);
        break;
      case "error":
        this._emitError(msg.payload.message, {
          code: msg.payload.code,
          payload: msg.payload,
        });
        break;
      default:
        this._emitError(`Unexpected server message type "${msg.type}"`, {
          code: "UNEXPECTED_MESSAGE_TYPE",
        });
        break;
    }
  }

  _startHeartbeat(intervalMs) {
    if (this._heartbeatTimer) {
      clearInterval(this._heartbeatTimer);
    }
    this._heartbeatTimer = setInterval(() => {
      if (!this.isConnected) return;
      try {
        this._send(buildHeartbeat({ seq: this._nextSeq() }));
      } catch (err) {
        this._emitError(`Heartbeat send failed: ${err.message}`, {
          code: "HEARTBEAT_SEND_FAILED",
        });
      }
    }, intervalMs);
  }

  grantSingleMatch(label = "jcc_standard") {
    if (!this.isConnected) {
      throw new Error("Cannot grant single match: BrainClient not connected");
    }
    return this._send(
      buildGrantSingleMatch({
        seq: this._nextSeq(),
        matchLabel: label,
      })
    );
  }

  emergencyStop(reason = "stage_emergency_stop") {
    if (!this._ws || this._ws.readyState !== this._WebSocketImpl.OPEN) {
      throw new Error("Cannot send emergency stop: WebSocket not open");
    }
    return this._send(
      buildEmergencyStop({
        seq: this._nextSeq(),
        reason,
      })
    );
  }

  resumeFromPause(note = "") {
    if (!this.isConnected) {
      throw new Error("Cannot resume from pause: BrainClient not connected");
    }
    return this._send(
      buildResumeFromPause({
        seq: this._nextSeq(),
        note,
      })
    );
  }

  close(code = 1000, reason = "client_close") {
    this._manualClose = true;
    this._clearTimers();
    const ws = this._ws;
    if (!ws || ws.readyState === this._WebSocketImpl.CLOSED) {
      this._authenticated = false;
      this._ws = null;
      return Promise.resolve();
    }
    return new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (!settled) {
          settled = true;
          resolve();
        }
      };
      ws.once("close", done);
      try {
        if (ws.readyState === this._WebSocketImpl.CONNECTING) {
          ws.terminate();
        } else {
          ws.close(code, reason);
        }
      } catch {
        done();
      }
    });
  }
}

module.exports = {
  DEFAULT_BRAIN_URL,
  assertLoopbackWsUrl,
  BrainClient,
};
