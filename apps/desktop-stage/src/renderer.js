"use strict";

(function initStageRenderer() {
  const api = window.lingpawStage;
  if (!api) return;

  const connDot = document.getElementById("conn-dot");
  const phaseBadge = document.getElementById("phase-badge");
  const grantBadge = document.getElementById("grant-badge");
  const metaLine = document.getElementById("meta-line");
  const btnGrant = document.getElementById("btn-grant");
  const btnStop = document.getElementById("btn-stop");
  const alertBanner = document.getElementById("alert-banner");
  const alertTitle = document.getElementById("alert-title");
  const alertDesc = document.getElementById("alert-desc");
  const btnResume = document.getElementById("btn-resume");
  const manualResetTag = document.getElementById("manual-reset-tag");

  let lastActionText = "";

  function renderState(state) {
    if (!state) return;

    connDot.className = "dot";
    if (state.is_stopped || state.phase === "HardStopped") {
      connDot.classList.add("stopped");
    } else if (state.connected) {
      connDot.classList.add("connected");
    }

    phaseBadge.textContent = state.phase || (state.connected ? "Idle" : "Disconnected");

    if (state.grant_active) {
      grantBadge.textContent = "单局已授权";
      grantBadge.className = "badge badge-grant-on";
    } else {
      grantBadge.textContent = "未授权";
      grantBadge.className = "badge badge-grant-off";
    }

    const hardStopped =
      state.phase === "HardStopped" || state.phase === "hard_stopped";
    btnGrant.disabled = !state.connected || Boolean(state.grant_active) || hardStopped;

    if (state.error) {
      metaLine.textContent = `状态异常: ${state.error}`;
    } else if (state.is_stopped) {
      metaLine.textContent = `已急停 (${state.last_stop_reason || "manual"}) · Session #${state.session_counter}`;
    } else if (lastActionText) {
      metaLine.textContent = `Session #${state.session_counter} · ${lastActionText}`;
    } else if (state.connected) {
      metaLine.textContent = `已连接 Brain · Session #${state.session_counter} · 按 Esc 随时急停`;
    } else {
      metaLine.textContent = "等待连接 Brain (127.0.0.1:8765) · 按 Esc 随时急停";
    }
  }

  function renderAlert(alert) {
    if (!alert) {
      alertBanner.className = "alert-banner";
      return;
    }

    const isHardStopped =
      alert.severity === "hard_stopped" || Boolean(alert.requires_manual_reset);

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
      metaLine.textContent = `授权失败: ${(res && res.error) || "unknown"}`;
      btnGrant.disabled = false;
    }
  });

  btnStop.addEventListener("click", () => {
    api.emergencyStop("stage_stop_button");
  });

  btnResume.addEventListener("click", async () => {
    const res = await api.resumeFromPause("operator_confirmed");
    if (!res || !res.ok) {
      metaLine.textContent = `恢复失败: ${(res && res.error) || "unknown"}`;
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
    metaLine.textContent = `Session #${action.session_counter} · ${lastActionText}`;
  });
})();
