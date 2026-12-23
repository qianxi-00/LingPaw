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
  const level = document.getElementById("level");
  const mic = document.getElementById("mic");
  const text = document.getElementById("text");
  const dialog = document.getElementById("preview");
  const audio = new AudioBridge({ onUplink: api.uplink });

  let latestState = null;
  let lastActionText = "";
  let countdown;
  let startingMic = false;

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
      !state.connected || Boolean(state.grant_active) || state.is_stopped || hardStopped;
    level.value = state.embodiment_level;
    level.disabled = text.disabled = document.getElementById("submit-text").disabled = !state.connected;
    mic.disabled = !state.connected || !state.audioReady || startingMic;
    if (!state.connected || !state.audioReady) stopMic();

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

  function reportError(error) {
    applyPill(formatPillState({ error }));
  }

  function stopMic() {
    audio.stop();
    mic.setAttribute("aria-pressed", "false");
    mic.textContent = "麦克风关";
  }

  level.addEventListener("change", async () => {
    const result = await api.setLevel(level.value);
    if (!result.ok) {
      level.value = latestState.embodiment_level;
      reportError(result.error);
    }
  });
  document.getElementById("command").addEventListener("submit", async event => {
    event.preventDefault();
    const command = text.value;
    if (!command.trim()) return;
    const result = await api.sendText(command);
    if (!result.ok) reportError(result.error);
    else if (text.value === command) text.value = "";
  });
  mic.addEventListener("click", async () => {
    if (audio.session) {
      stopMic();
      await api.setVoice(false);
      return;
    }
    startingMic = mic.disabled = true;
    try {
      if (!await audio.start()) return;
      const result = await api.setVoice(true);
      if (!result.ok) throw new Error(result.error);
      if (audio.session) {
        mic.setAttribute("aria-pressed", "true");
        mic.textContent = "麦克风开";
      }
    } catch (error) {
      stopMic();
      reportError(error.message);
    } finally {
      startingMic = false;
      mic.disabled = !latestState?.connected || !latestState.audioReady;
    }
  });
  api.onVoice(state => {
    if (state === "off" || state === "error") stopMic();
    else if (audio.session) mic.textContent = { listening: "聆听中", speaking: "说话中", thinking: "思考中" }[state];
  });
  api.onDownlink(({ pcm, sampleRateHz }) => audio.play(pcm, sampleRateHz));
  api.onFlush(() => audio.flushPlayback());
  window.addEventListener("pagehide", stopMic);
  api.onManifest(url => loadOpenPet(url, api).catch(() => reportError("宠物包加载失败")));
  api.onProgress(progress => {
    lastActionText = progress.summary || progress.status;
    applyPill(formatPillState(latestState, lastActionText));
  });
  document.getElementById("preview-stop").addEventListener("click", () => api.emergencyStop());
  dialog.addEventListener("cancel", event => event.preventDefault());
  api.onConfirm(request => {
    clearInterval(countdown);
    delete dialog.dataset.confirmId;
    if (!request) {
      dialog.close();
      return;
    }
    document.getElementById("cartridge").textContent = "操作预览 · " + request.cartridge_id;
    document.getElementById("summary").textContent = request.action_summary;
    document.getElementById("risk").textContent = request.risk_reason;
    document.getElementById("roi").textContent = request.roi_norm_box
      ? "目标区域 (0–1000)：" + request.roi_norm_box.join(", ") : "非视觉操作";
    dialog.dataset.confirmId = request.confirm_id;
    const deadline = performance.now() + request.remaining_ms;
    function tick() {
      const remaining = Math.max(0, deadline - performance.now());
      document.getElementById("countdown").textContent = Math.ceil(remaining / 1000) + " 秒后失效";
      if (!remaining) {
        clearInterval(countdown);
        delete dialog.dataset.confirmId;
        dialog.close();
      }
    }
    if (!dialog.open) dialog.showModal();
    countdown = setInterval(tick, 100);
    tick();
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
