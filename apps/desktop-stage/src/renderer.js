"use strict";

const DEFAULT_ESCAPE_HOTKEY = "Ctrl+F12";
const DEFAULT_SESSION_GRANT_LABEL = "session_authorized";

function isHardStoppedPhase(value) {
  if (typeof value !== "string") return false;
  return value.trim().toLowerCase().replace(/[\s_-]+/g, "") === "hardstopped";
}

function formatTakeoverMode(mode, escapeHotkey) {
  if (mode === "manual") {
    let label = DEFAULT_ESCAPE_HOTKEY;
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
      bubbleClass: "compact-bubble bubble-error",
      batchText: "",
      text: `状态异常: ${state.error}`,
    };
  }
  if (state && (state.is_stopped || hardStopped)) {
    const reason = state.last_stop_reason || (hardStopped ? "hard_stopped" : "manual");
    return {
      rowClass: "pill-row pill-stopped",
      textClass: "thought-text danger",
      bubbleClass: "compact-bubble bubble-stopped",
      batchText: "",
      text: `已急停 (${reason}) · Session #${state.session_counter || 0}`,
    };
  }
  if (thoughtText || batchText) {
    return {
      rowClass: "pill-row",
      textClass: "thought-text",
      bubbleClass: "compact-bubble",
      batchText,
      text: thoughtText || "执行批次中...",
    };
  }
  if (lastActionText) {
    return {
      rowClass: "pill-row",
      textClass: "thought-text muted",
      bubbleClass: "compact-bubble",
      batchText: "",
      text: `Session #${(state && state.session_counter) || 0} · ${lastActionText}`,
    };
  }
  if (state && state.connected) {
    return {
      rowClass: "pill-row",
      textClass: "thought-text muted",
      bubbleClass: "compact-bubble",
      batchText: "",
      text: `已连接 Brain · Session #${state.session_counter || 0} · 等待任务指令`,
    };
  }
  return {
    rowClass: "pill-row",
    textClass: "thought-text muted",
    bubbleClass: "compact-bubble",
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
  const compactBubble = document.getElementById("compact-bubble");
  const compactThought = document.getElementById("compact-thought");
  const petToggle = document.getElementById("pet-toggle");
  const btnToggle = document.getElementById("btn-toggle");
  const btnCollapse = document.getElementById("btn-collapse");
  const scopeWindow = document.getElementById("scope-window");
  const btnGrant = document.getElementById("btn-grant");
  const btnStop = document.getElementById("btn-stop");
  const btnRestart = document.getElementById("btn-restart");
  const btnCaptureProtect = document.getElementById("btn-capture-protect");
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
  let stageExpanded = false;
  let hasActiveAlert = false;
  let hasActiveConfirm = false;

  function syncStageMode() {
    const panelOpen = stageExpanded || hasActiveAlert;
    document.body.classList.toggle("mode-expanded", panelOpen);
    document.body.classList.toggle("mode-compact", !panelOpen);
    document.body.classList.toggle("has-alert", hasActiveAlert);
    document.body.classList.toggle("has-confirm", hasActiveConfirm);
    if (petToggle) petToggle.setAttribute("aria-expanded", String(panelOpen));
    if (btnToggle) {
      btnToggle.setAttribute("aria-expanded", String(panelOpen));
      btnToggle.textContent = panelOpen ? "▶" : "◀";
      btnToggle.setAttribute("aria-label", panelOpen ? "收起控制面板" : "展开控制面板");
    }
  }

  async function setExpanded(nextExpanded) {
    const normalized = Boolean(nextExpanded);
    if (normalized === stageExpanded) return;
    stageExpanded = normalized;
    syncStageMode();
    if (typeof api.setStageExpanded === "function") {
      const res = await api.setStageExpanded(stageExpanded);
      if (res && !res.ok) reportError(res.error);
    }
  }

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
    const fullText = pill.batchText ? `${pill.batchText} ${pill.text}` : pill.text;
    thoughtText.title = fullText;
    if (compactBubble && compactThought) {
      compactBubble.className = pill.bubbleClass || "compact-bubble";
      compactThought.className = pill.textClass.includes("muted") ? "compact-thought muted" : "compact-thought";
      compactThought.textContent = fullText;
      compactThought.title = fullText;
    }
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

    const isStopped = Boolean(state.is_stopped || hardStopped);
    const grantDisabled = !state.connected || Boolean(state.grant_active);
    btnGrant.disabled = grantDisabled;
    if (scopeWindow) scopeWindow.disabled = grantDisabled;
    btnGrant.classList.toggle("btn-resume-grant", !grantDisabled && isStopped);
    btnGrant.textContent = hardStopped
      ? "复核重置并授权"
      : state.is_stopped
        ? "重新授权"
        : "授权会话";

    if (btnRestart) {
      const showRestart = Boolean(state.connected && isStopped);
      btnRestart.hidden = !showRestart;
      btnStop.hidden = showRestart;
    }

    if (btnCaptureProtect && typeof state.captureProtected === "boolean") {
      btnCaptureProtect.setAttribute("aria-pressed", String(state.captureProtected));
      btnCaptureProtect.textContent = state.captureProtected ? "防截屏开" : "可截图";
    }

    level.value = state.embodiment_level;
    level.disabled = text.disabled = document.getElementById("submit-text").disabled = !state.connected;
    mic.disabled = !state.connected || !state.audioReady || startingMic;
    if (!state.connected || !state.audioReady) stopMic();

    applyPill(formatPillState(state, lastActionText));
  }

  function renderAlert(alert) {
    hasActiveAlert = Boolean(alert);
    syncStageMode();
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

  if (petToggle) {
    petToggle.addEventListener("click", () => setExpanded(!stageExpanded));
    petToggle.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        setExpanded(!stageExpanded);
      }
    });
  }
  if (btnToggle) {
    btnToggle.addEventListener("click", () => setExpanded(!stageExpanded));
  }
  if (btnCollapse) {
    btnCollapse.addEventListener("click", () => setExpanded(false));
  }
  if (compactBubble) {
    compactBubble.addEventListener("click", () => setExpanded(true));
  }

  async function requestAuthorization() {
    btnGrant.disabled = true;
    const rawWindows = scopeWindow ? scopeWindow.value : "";
    const allowedWindows = rawWindows
      .split(/[,;\r\n]+/)
      .map(item => item.trim())
      .filter(Boolean);
    const res =
      allowedWindows.length > 0 && typeof api.grantTaskScope === "function"
        ? await api.grantTaskScope({
            policy: "window_allowlist",
            label: DEFAULT_SESSION_GRANT_LABEL,
            allowed_windows: [...new Set(allowedWindows)],
          })
        : await api.grantSingleMatch(DEFAULT_SESSION_GRANT_LABEL);
    if (!res || !res.ok) {
      applyPill({
        rowClass: "pill-row pill-error",
        textClass: "thought-text danger",
        bubbleClass: "compact-bubble bubble-error",
        batchText: "",
        text: `授权失败: ${(res && res.error) || "unknown"}`,
      });
      btnGrant.disabled = false;
      return false;
    }
    return true;
  }

  btnGrant.addEventListener("click", () => {
    void requestAuthorization();
  });

  btnStop.addEventListener("click", () => {
    api.emergencyStop("stage_stop_button");
  });

  if (btnRestart) {
    btnRestart.addEventListener("click", async () => {
      const hardStopped = Boolean(latestState && isHardStoppedPhase(latestState.phase));
      const hasWindowScope = Boolean(scopeWindow && scopeWindow.value.trim());
      await setExpanded(true);
      if (!hardStopped && hasWindowScope && latestState && latestState.connected && !latestState.grant_active) {
        await requestAuthorization();
        text.focus();
      } else if (scopeWindow && !scopeWindow.disabled) {
        scopeWindow.focus();
      } else if (!btnGrant.disabled) {
        btnGrant.focus();
      }
    });
  }

  if (btnCaptureProtect) {
    btnCaptureProtect.addEventListener("click", async () => {
      if (typeof api.setCaptureProtection !== "function") return;
      const current = btnCaptureProtect.getAttribute("aria-pressed") !== "false";
      const res = await api.setCaptureProtection(!current);
      if (res && !res.ok) reportError(res.error);
    });
  }

  btnResume.addEventListener("click", async () => {
    const res = await api.resumeFromPause("operator_confirmed");
    if (!res || !res.ok) {
      applyPill({
        rowClass: "pill-row pill-error",
        textClass: "thought-text danger",
        bubbleClass: "compact-bubble bubble-error",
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
      hasActiveConfirm = false;
      syncStageMode();
      dialog.close();
      return;
    }
    hasActiveConfirm = true;
    syncStageMode();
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
        hasActiveConfirm = false;
        syncStageMode();
        dialog.close();
      }
    }
    if (!dialog.open) dialog.showModal();
    countdown = setInterval(tick, 100);
    tick();
  });

  syncStageMode();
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
    DEFAULT_ESCAPE_HOTKEY,
    DEFAULT_SESSION_GRANT_LABEL,
    isHardStoppedPhase,
    formatTakeoverMode,
    formatPillState,
    initStageRenderer,
  };
} else {
  initStageRenderer();
}
