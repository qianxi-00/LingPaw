# 2026-12-25 · LingPaw 从 Orca 迁移至 Alma 高并行军团交接纪要

- **交接分支**：`feat/v42-p0-fixes`（已推送至 `origin/feat/v42-p0-fixes`）
- **冻存检查点 SHA**：`62543c6`（基于 `9a4d7f2`，含 10 个核心代码与测试文件 `+1482 / -387` 行修补；未跟踪的旧版 v3.3 `GEMINI_TASK.md` 未纳入提交）
- **新协作平台**：Alma Herdr（`灵爪高并行军团` · 9 人 `pincer` 高并行编组 + Lead 动态池 + `agy /swarm`），规范详见 [`docs/workflow/ALMA_COLLAB_PROTOCOL.md`](../../workflow/ALMA_COLLAB_PROTOCOL.md)
- **Orca 清理范围**：已清理 `winbox` 上 5 个 LingPaw 旧审查 worktree（`codex-v414-review`、`codex-v42-plan-review`、`kimi-v42-plan-review`、`codex-v42-rev-st`、`codex-v42-rev-ov`）；`dsh-paper-workbench` 的 6 个 Orca Bot 与 2 条定时任务零变动。

---

## 一、Orca 冻存前完整背景（零信息丢失）

1. **Slice 2 远程 Codex 复审回传（`ctx_215f03526bae` / `msg_846130016069` · Verdict `REVISE`）**：
   对 `9a4d7f2`（`packages/brain/lingpaw/`）复现并实锤了以下 **12 处深层并发与安全生命周期缺陷**，本机 Orca Swarm（`orch-fixer` + `safety-fixer`）已在检查点 **`62543c6`** 完成修补与回归测试编写（**尚未在 `62543c6` 上完成最终全仓双跑门禁与异构复审**）：
   1. **P0-4**（`core/orchestrator/general_agent.py`、`core/runtime/core_runtime.py`）：`act` 中重新授权先触发 `grant_replaced` 再清停机位发新授权，旧协程收到取消时再次 `trigger_stop` 反推新会话撤销新授权 → 改为按原 session 捕获并在生命周期锁内仅对同代触发停机。
   2. **P0-4**（`general_agent.py`、`cartridges/windows_desktop/transport.py`）：`GetCursorPos` 阻塞超 2s 后旧线程仍在而槽位已 `idle`，重授权释放阻塞后旧驱动向新会话发出 `LEFTDOWN` → 排空前保持 `cancelling`、绑定不可复位的本代取消信号并在派发前复验租约与代次。
   3. **P0-6**（`transport.py`、`capture.py`）：生产后端只暴露 `get_active_window()` 致键盘前台检查 0 次（切窗后 `press_key`/`hotkey`/`type_text` 仍成功）→ 改用 `get_active_window().hwnd` 并对未知/零值/失配一律拒绝。
   4. **P0-6**（`transport.py`、`pointer_fallback.py`）：先提交限流槽再测光标漂移，120ms 漂移查询把两次驱动入口间隔压到 40ms（7 次跨度 880ms）→ 将租约进入与漂移探测前移到提交前，提交紧贴驱动调用。
   5. **P0-6**（`transport.py`、`core/safety/grants.py`）：限流等待期间同 HWND 同标题但 PID 更换未拦 → 绑定/等待前记录原 PID 并与新 `geom.pid` 比对失配即拒。
   6. **P0-5**（`core/runtime/v3_bootstrap.py`）：授权在协程启动时才读取，无授权排队或启动前 `task.cancel()` 导致错结新授权或留存幽灵 watchdog/guard → 入槽即绑定 `session` 与 `grant_id`，未启动取消按原 ID 结算。
   7. **P0-5**（`v3_bootstrap.py`、`live_runner.py`）：外层重取未脱敏 `result.summary` 导致非正则占位敏感文本回漏到 512 字广播 → 统一按配置密钥表 `redact_text` 脱敏后再截断。
   8. **P0-5**（`v3_bootstrap.py`、`server/ws_server.py`）：终态 `send_text` 挂起期间 STOP 取消发送并跳过清理，遗留旧 `thought_pill` → 将清理前置到首个网络 `await` 前，独立保护终态与状态广播。
   9. **P0-5**（`ws_server.py`）：旧终态发送恢复后 `cancel_all()` 误取消新授权创建的确认项与新 pill → 携带任务代次，仅清理所属代的提示与确认。
   10. **P0-5**（`core_runtime.py`、`core/safety/physical_lease.py`）：`manual` 开启 `escalate_to_strict` 后在 300ms 尾窗内结算会解除 `strict_guard` 但残留 `strict` 模式 → 结算时同步取消尾窗并复位租约模式。
   11. **P0-5**（`ws_server.py`、`runtime/five_unit_runtime.py`）：v2 任务中 v1 授权切入未解除旧 core watchdog，后续超时误撤新 v1 授权 → v1 切换前在生命周期锁内结算旧 core 并解除旧 watchdog。
   12. **P0-5**（`ws_server.py`）：通过 `on_phase_observed` 显式设 `STOPPED`/`HARD_STOPPED` 且无授权时终态误报 `idle` → 保留显式相位，由重新授权入口显式转 `AUTHORIZED`。
2. **Slice 1 远程 Codex 复审状态（`codex-v42-rev-ov`）**：
   在 Orca 中断冻存时仍处于 `working`（正复审 `9a4d7f2` 的编排/Ponderer/Idle Gate/残局检测），尚未回传最终报告；须由 Alma 新军团在 `62543c6` 上重新发起后台 `winbox codex` 切片审计。

---

## 二、Alma 新主控（`zongguan`）首轮接棒清单

进入 Herdr `LingPaw` 工作区 `zongguan` 后，按以下高并行流水线直接续跑 `feat/v42-p0-fixes`：

1. **本地全仓双跑门禁验收（确认 `62543c6` 100% 绿灯）**：
   - `packages/brain`：`uv run --no-sync pytest -q` ×2、`uv run --no-sync ruff check .`、`uv run --no-sync mypy --strict lingpaw`
   - `apps/desktop-stage`：`pnpm test`
   - 5 路径零游戏词 `rg` 与 `git diff --check`
2. **快轨同步异构复审（本机 `kimi`，强制 `--effort high`）**：
   - 派 1–2 路 `kimi` 逐项核验 `62543c6` 针对上述 12 处 Slice 2 缺陷的修补与新增回归测试，若有疏漏立即由 `zhizao` / `wutai` 修补并复跑门禁。
3. **慢轨后台静默深审（远程 `winbox codex`，`group/xingchi-loop` + `ultra`）**：
   - 推送门禁全绿后的最新 `origin/feat/v42-p0-fixes`，在后台并行派发 2 路 `winbox codex`：
     - **Slice 1**：编排 / `ponderer` / `idle_gate` / `scene_grounding` 残局 1–2 项检测；
     - **Slice 2**：复验上述 12 处安全生命周期与限流传输修补是否全部闭环。
   - 实锤缺陷按协议写入 `qianxi-00/LingPaw` GitHub Issues（`codex-audit` + `p0/p1/p2`）；主线无需干等，可直接推进热重启 Brain + Electron 桌宠与《腾讯斗地主》真机复测准备。
