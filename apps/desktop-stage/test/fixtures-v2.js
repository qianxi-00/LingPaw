"use strict";

const crypto = require("node:crypto");

const owner = crypto.randomBytes(32).toString("hex");
const audioSession = crypto.randomBytes(24).toString("base64url");
const clientNonce = crypto.randomBytes(16).toString("hex");
const serverNonce = crypto.randomBytes(16).toString("hex");
const confirmId = crypto.randomUUID();
const tsMs = 1700000000123;
const box = [0, 0.5, 1000, 500];
const sign = text => crypto.createHmac("sha256", owner).update(text, "utf8").digest("hex");
const payloads = {
  hello: { client_version: "0.1.0", client_nonce: clientNonce, hmac_sha256: sign("v2:hello:" + clientNonce + ":" + tsMs) },
  hello_ack: {
    server_nonce: serverNonce, audio_session_token: audioSession, session_counter: 7,
    hmac_sha256: sign(["v2:hello_ack", clientNonce, serverNonce, audioSession, tsMs].join(":")),
    heartbeat_interval_ms: 100, heartbeat_timeout_ms: 2500,
  },
  audio_hello: { audio_session_token: audioSession, hmac_sha256: sign("v2:audio_hello:" + audioSession + ":" + tsMs) },
  heartbeat: { client_ts_ms: tsMs },
  heartbeat_ack: { session_counter: 7, phase: "Idle", grant_active: false },
  emergency_stop: { reason: "stop" },
  resume_from_pause: { note: "" },
  set_embodiment_level: { level: "L2" },
  switch_cartridge: { cartridge_id: "windows_desktop" },
  grant_task_scope: { policy: "window_allowlist", label: "app", allowed_windows: ["Untitled"] },
  grant_single_match: { match_label: "session_authorized" },
  confirm_request: { confirm_id: confirmId, cartridge_id: "windows_desktop", expires_at_mono_ms: 123456,
    action_summary: "保存文档", risk_reason: "覆盖已有内容", roi_norm_box: box },
  confirm_decision: { confirm_id: confirmId, approved: true, source: "ui_click" },
  overlay_draw: { overlay_id: "target", kind: "box", roi_norm_box: box, label: "目标" },
  overlay_clear: { overlay_id: null },
  task_progress: { task_id: "task", status: "completed", summary: "完成" },
  voice_control: { enabled: true },
  voice_state: { state: "speaking" },
  user_text_command: { text: "show preview" },
  state_update: { phase: "Idle", session_counter: 7, grant_active: false, grant_id: null, is_stopped: false,
    last_stop_reason: null, cartridge_id: null, embodiment_level: "L2", takeover_mode: "manual",
    escape_hotkey: null, thought_pill: "💡", active_batch: null, frame_id: 0, state_revision: 2 },
  safety_alert: { severity: "hard_stopped", phase: "HardStopped", reason: "user", description: "", requires_manual_reset: true },
  action_event: { task_id: "task", action_id: "action", action_name: "preview", verify_status: "verified",
    cancel_reason: null, session_counter: 7 },
  error: { code: "INVALID", message: "Unexpected message" },
};

module.exports = { owner, audioSession, clientNonce, serverNonce, confirmId, tsMs, sign, payloads };
