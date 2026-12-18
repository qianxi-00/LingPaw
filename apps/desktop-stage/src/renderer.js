"use strict";

function isHardStoppedPhase(value) {
  if (typeof value !== "string") return false;
  return value.trim().toLowerCase().replace(/[\s_-]+/g, "") === "hardstopped";
}

function formatTakeoverMode(mode, escapeHotkey) {
  if (mode === "manual") {
    let label = "Ctrl+Shift+F12";
    if (typeof escapeHotkey === "string") {
      const trimmed = escapeHotkey.trim();
      label = trimmed ? trimmed : "STOP BTN";
    }
    return {
      text: `MANUAL [${label}]`,
      className: "badge badge-mode-manual",
    };
  }
  if (mode === "strict") {
    return {
      text: "STRICT",
      className: "badge badge-mode-strict",
    };
  }
  return {
    text: "MODE --",
    className: "badge badge-mode-unknown",
  };
}

function formatPillState(state, lastActionText = "") {
  const hardStopped = isHardStoppedPhase(state && state.phase);
  const batchText =
    state && typeof state.active_batch === "string" && state.active_batch.trim()
      ? `[${state.active_batch.trim()}]`
      : "";
  const thoughtText =
    state && typeof state.thought_pill === "string" && state.thought_pill.trim()
      ? state.thought_pill.trim()
      : "";

  if (state && state.error) {
    return {
      rowClass: "pill-row pill-error",
      textClass: "thought-text danger",
      batchText: "",
      text: `状态异常: ${state.error}`,
    };
  }
  if (state && (state.is_stopped || hardStopped)) {
    const reason = state.last_stop_reason || (hardStopped ? "hard_stopped" : "manual");
    return {
      rowClass: "pill-row pill-stopped",
      textClass: "thought-text danger",
      batchText: "",
      text: `已急停 (${reason}) · Session #${state.session_counter || 0}`,
    };
  }
  if (thoughtText || batchText) {
    return {
      rowClass: "pill-row",
      textClass: "thought-text",
      batchText,
      text: thoughtText || "执行批次中...",
    };
  }
  if (lastActionText) {
    return {
      rowClass: "pill-row",
      textClass: "thought-text muted",
      batchText: "",
      text: `Session #${(state && state.session_counter) || 0} · ${lastActionText}`,
    };
  }
  if (state && state.connected) {
    return {
      rowClass: "pill-row",
      textClass: "thought-text muted",
      batchText: "",
      text: `已连接 Brain · Session #${state.session_counter || 0} · 等待回合观测`,
    };
  }
  return {
    rowClass: "pill-row",
    textClass: "thought-text muted",
    batchText: "",
    text: "等待连接 Brain (127.0.0.1:8765)",
  };
}

function initStageRenderer() {
  if (typeof window === "undefined" || typeof document === "undefined") return;
  const api = window.lingpawStage;
  if (!api) return;

  const connDot = document.getElementById("conn-dot");
  const phaseBadge = document.getElementById("phase-badge");
  const grantBadge = document.getElementById("grant-badge");
  const modeBadge = document.getElementById("mode-badge");
  const pillRow = document.getElementById("pill-row");
  const batchBadge = document.getElementById("batch-badge");
  const thoughtText = document.getElementById("thought-text");
  const btnGrant = document.getElementById("btn-grant");
  const btnStop = document.getElementById("btn-stop");
  const alertBanner = document.getElementById("alert-banner");
  const alertTitle = document.getElementById("alert-title");
  const alertDesc = document.getElementById("alert-desc");
  const btnResume = document.getElementById("btn-resume");
  const manualResetTag = document.getElementById("manual-reset-tag");

  let latestState = null;
  let lastActionText = "";

  function applyPill(pill) {
    pillRow.className = pill.rowClass;
    if (pill.batchText) {
      batchBadge.textContent = pill.batchText;
      batchBadge.hidden = false;
    } else {
      batchBadge.textContent = "";
      batchBadge.hidden = true;
    }
    thoughtText.className = pill.textClass;
    thoughtText.textContent = pill.text;
    thoughtText.title = pill.batchText ? `${pill.batchText} ${pill.text}` : pill.text;
  }

  function renderState(state) {
    if (!state) return;
    latestState = state;

    const hardStopped = isHardStoppedPhase(state.phase);

    connDot.className = "dot";
    if (state.is_stopped || hardStopped) {
      connDot.classList.add("stopped");
    } else if (state.connected) {
      connDot.classList.add("connected");
    }

    const phaseLabel =
      state.phase || (state.connected ? "Idle" : "Disconnected");
    phaseBadge.textContent = phaseLabel;
    phaseBadge.title = phaseLabel;

    if (state.grant_active) {
      grantBadge.textContent = "已授权";
      grantBadge.className = "badge badge-grant-on";
    } else {
      grantBadge.textContent = "未授权";
      grantBadge.className = "badge badge-grant-off";
    }

    const modeInfo = formatTakeoverMode(state.takeover_mode, state.escape_hotkey);
    modeBadge.textContent = modeInfo.text;
    modeBadge.className = modeInfo.className;

    btnGrant.disabled =
      !state.connected || Boolean(state.grant_active) || hardStopped;

    applyPill(formatPillState(state, lastActionText));
  }

  function renderAlert(alert) {
    if (!alert) {
      alertBanner.className = "alert-banner";
      return;
    }

    const isHardStopped =
      isHardStoppedPhase(alert.severity) ||
      isHardStoppedPhase(alert.phase) ||
      Boolean(alert.requires_manual_reset);

    alertBanner.className = isHardStopped
      ? "alert-banner visible hard-stopped"
      : "alert-banner visible";

    alertTitle.textContent = isHardStopped
      ? `硬停机 HardStopped · ${alert.reason}`
      : `未知界面暂停 PausedUnknown · ${alert.reason}`;
    alertDesc.textContent = alert.description || `阶段: ${alert.phase}`;

    btnResume.hidden = isHardStopped;
    manualResetTag.hidden = !isHardStopped;
  }

  btnGrant.addEventListener("click", async () => {
    btnGrant.disabled = true;
    const res = await api.grantSingleMatch("jcc_standard");
    if (!res || !res.ok) {
      applyPill({
        rowClass: "pill-row pill-error",
        textClass: "thought-text danger",
        batchText: "",
        text: `授权失败: ${(res && res.error) || "unknown"}`,
      });
      btnGrant.disabled = false;
    }
  });

  btnStop.addEventListener("click", () => {
    api.emergencyStop("stage_stop_button");
  });

  btnResume.addEventListener("click", async () => {
    const res = await api.resumeFromPause("operator_confirmed");
    if (!res || !res.ok) {
      applyPill({
        rowClass: "pill-row pill-error",
        textClass: "thought-text danger",
        batchText: "",
        text: `恢复失败: ${(res && res.error) || "unknown"}`,
      });
    }
  });

  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      api.emergencyStop("stage_escape_key");
    }
  });

  api.onState(renderState);
  api.onAlert(renderAlert);
  api.onAction((action) => {
    if (!action) return;
    const suffix = action.cancel_reason ? ` (${action.cancel_reason})` : "";
    lastActionText = `${action.action_name} -> ${action.verify_status}${suffix}`;
    if (!latestState || (!latestState.thought_pill && !latestState.active_batch)) {
      applyPill(
        formatPillState(
          latestState || { session_counter: action.session_counter },
          lastActionText
        )
      );
    }
  });
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    isHardStoppedPhase,
    formatTakeoverMode,
    formatPillState,
    initStageRenderer,
  };
} else {
  initStageRenderer();
}
