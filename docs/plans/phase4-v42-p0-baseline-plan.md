# LingPaw v4.2 Wave 1 最终实施方案（`v4.2-final` · 三方交叉复审定稿）

- **文档状态**：`v4.2-final`（已合并远程主审 Codex `xingchiapi/gpt-6.3-astra (persistent)` `ctx_69ca8ba67e0e`、远程辅审 Claude-Kimi `auto/kimi-k3.2-flash (high)` `ctx_42ac4090c745` 与本地协调者逐行源码复核修订，进入并行 Gemini `xhigh` Swarm 实施阶段）
- **代码基准**：`origin/agent/v414-codex-review` @ `03d8b2f3914aac36c8cf645e611ee52e87c187ff`（实施分支：`feat/v42-p0-fixes`）
- **交叉复审关键修正摘要**（相比 `v4.2-draft` 提前拦下的 10 处实测硬坑）：
  1. **P0-4**：首次等待即 `await asyncio.shield(exec_task)`，取消后循环排空至线程真正结束并回收异常，防止旧线程向新会话写入；`_runner_lock` 锁外触发 `StopSignal` 防非重入死锁；按 `(task, session)` 过滤且跳过已 `cancelling` 避免二次 cancel 打断排空；sync `done_callback` 按 `task` 身份清理全部槽字段并补启动前取消终态。
  2. **P0-5**：在 `CoreSafetyRuntime` 生命周期锁内新增原子 `complete_grant_session(grant_id, reason)`，按所属 `grant_id` 撤权并同步解除 `heartbeat_watchdog` 与输入守卫（实测仅 `revoke()` 会使核心 watchdog 2.5s 后触发幽灵 `heartbeat_timeout`！），绝不误撤新授权；`_run_agent_slot` 独占唯一终态 `task_progress` 广播并同步清理旧 `thought_pill` + 推送 `state_update`（仅在同代无 core/v1 授权的 `AUTHORIZED` 时转 `IDLE`，保留 `STOPPED`/`HARD_STOPPED`/`PAUSED_UNKNOWN`）。
  3. **P0-6**：拆出 `RollingActionRateLimiter.wait_until_ready()` + `try_commit_slot()`（保留 `acquire_slot()` 兼容入口），避免 post-wait 校验耗时 120ms 导致实际派发间距坍缩到 40ms / 1s 7 次；等待期间不持 `_capture_lock` 与租约；等待前后核对 `hwnd / _bind_epoch / pid / session / grant_id`；用同一 `(hwnd, px, py)` 调 `capturer.is_occluded` 修复 `1000` 边界 `(1280,720)` vs `(1279,719)` 错位；持久限流器同时注入桌面与 MuMu 两条传输链路。
  4. **P0-3**：`_gateway_lock` 必须在 `_run_cancellable` 内部获取并统一受总超时管束（实测放外部会导致停机挂起 >60ms）；锁外先取消 `ponderer`；锁内复查 `is_stopped`；`ponderer.py` 覆盖 `infer_fn` 与 `_call_http`；`zoom` 重试同步重算剩余预算与传递本步 `effort`。
  5. **P0-1/2**：`after_frame` 提前初始化，先写 `ledger`/`feedback`/`history` 再进入 `post_act_settle`/`wait_screen`；`ponderer.py` `finish_reason=="length"` 返回 `None`（空串不再误记成功/覆盖旧 note），`history_tail[-3200:]`，严格单次原子消费 + 清除 `_active_strategy`/`has_fresh_strategy`/45s 入口，切窗按 `target_kind` 隔离 `recent_history_tail` 并修复 `switched_window` 误报 `execution_mismatch`；系统提示词保持 `[LOCAL_SKILL_ANALYSIS]` 与非约束 `[PONDER_NOTE]` 区分。
  6. **P1-5**：`frame_motion_cells` 放 `IdleGateObservation` 末尾，首轮两个返回路径与稳态路径（振荡掩码更新后）全部计算，采用 `step_max >= self._osc_jump_threshold`（`8.0`）杜绝 `3..7` 微闪拉满 10s，且探针异常（返回 `None`）绝不视作已确认缺控件。
  7. **P1-15 & 暂缓 P1-6**：双审一致否决把 `detect_strip` 塞进 `detect_controls_only`（实测 P95 飙至 `28.23ms` 突破 `25ms` 门禁）；`StripAndControlDetector` 缓存加 `threading.Lock`、仅完整 `ground()` 更新（`detect_strip_only()` 只读）、切窗/失配连续 2 次/超时/分辨率变即失效防 `A→B→A` 复活，预留抬升高度与 `<= 0.045*h` 底边对齐容差，并要求 `>= 0.14*h` 卡片级高度杜绝把 2 个胶囊按钮误当条带。

---

## 1. 严格互不冲突的 3 条并行 Swarm 工作流

### 工作流 A（`worker-orch` · Gemini Neon XHigh）：编排止退、P0-1/2/3、P1-3 与 P0-4/5 在 `general_agent.py` 内的钩子
**独占修改文件**：
- `packages/brain/lingpaw/config.py`
- `.env.example`
- `packages/brain/lingpaw/core/orchestrator/ponderer.py`
- `packages/brain/lingpaw/core/orchestrator/general_agent.py`

**精确改造清单**：
1. **`config.py` & `.env.example`**：
   - `agent_enable_idle_ponder: bool = False`，新增 `agent_enable_deep_turn_escalation: bool = False`；同步更新 `.env.example`。
2. **`ponderer.py`**：
   - `__init__` 增可选 `gateway_lock: asyncio.Lock | None = None` 及 `set_gateway_lock(lock)`；
   - `_call_http`：`snapshot.history_tail[-3200:]`；`finish_reason == "length"` 返回 `None`；空/全空白文本返回 `None`；
   - `_run_snapshot`：若绑了 `_gateway_lock`，在 `asyncio.wait_for(..., timeout=self._timeout_s)` 保护下用 `async with self._gateway_lock:` 包裹 `infer_fn` / `_call_http`（锁内二次核查 `stop_signal.is_stopped` 与 `generation`）；若结果为空 note（三字段全空）直接返回，不增 `calls_succeeded`、不覆盖 `_latest_note`；
   - 移除 `_active_strategy`、`has_fresh_strategy` 与 `"strategic_active"` 跨回合复用（`PonderConsumeReason` 保留兼容字面量或收紧，确保 `mypy --strict` 0 错）；
   - `consume_fresh(current_scene_hash, *, ttl_s=15.0, current_strip_count=-1)` 与 `consume_or_reuse_strategy(...)` 统一走单次原子取出（取出时递增 `_generation` 防消费后迟到旧结果残留）：校验 `age_s <= ttl_s`、非空 `current_scene_hash == note.source_scene_hash`、以及双侧均 `>= 0` 时 `current_strip_count == note.source_strip_count`（`0` 为有效数量、`-1` 为未知）；任意不匹配丢弃整条（含 `strategic_note` / `tactical_hint` / `skill_patch_idea`）返回 `(None, "hash_mismatch_tactical_dropped")` 或 `(None, "expired")`。
3. **`general_agent.py`**：
   - `GeneralAgentConfig`：`enable_idle_ponder: bool = False`、`enable_deep_turn_escalation: bool = False`；移除过时 `strategic_ttl_s`/`strategic_refresh_interval_s` 跨步逻辑（保留字段默认兼容不破坏关键字调用，注明已废弃）；
   - `GENERAL_AGENT_SYSTEM_PROMPT`：
     - 区分 `[LOCAL_SKILL_ANALYSIS]`（本地自测验证的确定性分析，动手前仍须核对 `[SCENE_GROUNDING]`）与 `[PONDER_NOTE]`（严格非约束参考意见，绝不可盲从）；
     - 柔和化 L241–242 与 L231–234 的自相矛盾（权衡组合价值与出牌权，当对手下轮可能直接结束或我方可直接获胜时果断动用关键储备）；
   - `UnifiedGeneralAgent.__init__`：增可选 `gateway_lock: asyncio.Lock | None = None`，默认 `self._gateway_lock = gateway_lock or asyncio.Lock()`，若注入 `ponderer` 且有 `set_gateway_lock` 则绑定共享锁；
   - `_post_llm`：锁外调用 `self._ponderer.cancel_current()`；构造内部协程 `_locked_post()` 将 `async with self._gateway_lock:` + `if self._stop_signal.is_stopped: raise asyncio.CancelledError(...)` + `await client.post(...)` **整体放进 `self._run_cancellable(asyncio.wait_for(_locked_post(), timeout=timeout_s))`**，正确捕获 `TimeoutError` 返回 `(0, None, "llm_timeout")`；
   - `_run_inner_tool_loop` `zoom_fallback_retried`：重算剩余 `remaining_s` 与 `req_timeout`，并透传 `reasoning_effort=reasoning_effort`；
   - **P0-1 时间线闭环**：外层循环每步开始初始化 `after_frame: TransportFrame | None = None`、`history_appended = False`；用 `history_by_target: dict[str, deque[str]]` 按 `"primary"`/`"browser"` 隔离 `recent_history_tail`；成功 `open_browser`/`switch_window` 时调用 `self._ponderer.cancel_current(clear_note=True)`、清空目标侧临时状态（`saw_deep_opening=False`, `prev_active_strip_n=0`, `last_noop_sig=None`, `last_noop_baseline=None`）、调用 `self._grounder.reset_hint()`（若有），且不把成功的 `switched_window` 判为 `execution_mismatch`；
   - 在 `act` 分支先完成 `ledger.append_turn`、`last_feedback_or_error` 与 `recent_history_tail.append`（标注 `board_obs` 为动作前观测），**然后再**进入 `post_act_settle`；若 `enable_idle_ponder=True`，在 `post_act_settle` 内经 `await asyncio.to_thread(self._ground_frame_sync, after_frame.frame_bgr, enable_ocr=False, ocr_mode="roi")` 重算 `after_packet`（失败或无内容则跳过 ponder），确保图/文/哈希/张数 100% 同源 `after_frame`；`wait_screen` 分支同样先写 `ledger` 与 `recent_history_tail` 再启动 `ponderer`；
   - **P0-4 首次即 `shield` 排空执行线程**：`exec_task = asyncio.create_task(asyncio.to_thread(self._execute_act_batch_sync, ...))` → `batch_out = await asyncio.shield(exec_task)`；`except asyncio.CancelledError:` 中若未停则 `trigger_stop("task_cancelled")`，调用 `self._transport.release_all()`，并循环等待 `await asyncio.wait_for(asyncio.shield(exec_task), timeout=2.0)` 直到 `exec_task.done()`（超时再保底 `release_all()` 并挂异常回收回调），最后 bare `raise` 保留原 `CancelledError`！正常返回后若 `self._stop_signal.is_stopped`，跳过 `post_batch_verify` 直接收敛退出；
   - **P0-5 `finish` 精准结算本局授权**：调用 `self._core_runtime.complete_grant_session(self._grant_id, f"finish:{fin_status}")`（仅当 `self._core_runtime is not None and self._grant_id` 且有该方法，否则回退安全检查匹配 `grant_id` 后 revoke）。

---

### 工作流 B（`worker-safety` · Gemini Helium XHigh）：安全生命周期、终局结算与限流 TOCTOU（P0-4 / P0-5 / P0-6）
**独占修改文件**：
- `packages/brain/lingpaw/core/runtime/core_runtime.py`
- `packages/brain/lingpaw/core/runtime/v3_bootstrap.py`
- `packages/brain/lingpaw/core/orchestrator/runtime.py`（仅补只读 `has_active_tasks` 属性）
- `packages/brain/lingpaw/server/ws_server.py`
- `packages/brain/lingpaw/core/runtime/transport.py`
- `packages/brain/lingpaw/cartridges/windows_desktop/transport.py`
- `packages/brain/lingpaw/cartridges/windows_desktop/live_runner.py`

**精确改造清单**：
1. **`core_runtime.py`（P0-5 原子会话结算）**：
   - 新增 `complete_grant_session(self, grant_id: str, reason: str) -> bool`：在 `with self._lifecycle_lock:` 内校验 `cur = self.grant_manager.current_grant()` 为非空且 `cur.grant_id == grant_id`（不匹配直接返回 `False` 绝不误撤新授权、不改 `stop_signal`）；撤销该授权并同步调用 `self.heartbeat_watchdog.disarm()`、`self.input_guard.disarm()` 及 `strict_guard.disarm()`（若独立），返回 `True`。
2. **`core/orchestrator/runtime.py`**：
   - 为 `DualDecoupledOrchestrator` 新增 `@property def has_active_tasks(self) -> bool`（检查 `self._running` 是否存在未结束任务）。
3. **`v3_bootstrap.py`（P0-4 + P0-5 单一终态广播）**：
   - 新增 `self._active_runner_session: int | None = None`；
   - `_cancel_runner_task(self, *, session: int | None = None)`: 在 `_runner_lock` 内检查 `task is None or task.done()`、`self._runner_state == "cancelling"`（已排空中不再二次 cancel！）以及 `session is not None and self._active_runner_session is not None and session < self._active_runner_session`（过期回调不取消新任务）；置 `self._runner_state = "cancelling"` 后在**锁外** `task.cancel()`；
   - `_on_stop_signal(self, _reason: str, session: int)`：透传 `session=session` 调用 `_cancel_runner_task(session=session)`；
   - `stop_active_task(self, reason: str = "task_cancelled")`: 在 `_runner_lock` 内取快照（是否有活跃 runner task 或 `orchestrator.has_active_tasks`）后**释放 `_runner_lock`**；仅当确有活跃任务且 `not self.core_runtime.stop_signal.is_stopped` 时在锁外调用 `self.core_runtime.trigger_emergency_stop(reason)`；再取消 orchestrator 与 runner task；
   - `user_text_command`：记录 `_active_runner_session = self.core_runtime.stop_signal.session_counter`，给新建 `task` 挂同步 `add_done_callback(_on_runner_done)`（严格按 `self._active_runner_task is task` 身份清理全部 5 个槽字段并置 `idle`；若未进入 `_run_agent_slot` 主体即被取消，则调度一次异步 `"cancelled"` 终态进度通知）；
   - `_run_agent_slot`：进入前记录 `bound_grant_id`；拦截传给 `runner.run_command` 的 `on_task_progress`（非终态直接透传，终态仅缓存最新 `(status, summary)`）；在退出时按优先级决定唯一终态（`CancelledError`/stopped → `cancelled`，`goal_completed`/`ok=True` → `completed`，`finish:paused`/`target_window_occluded` → `paused`，其余 → `failed`），对非预检例外（`{"window_not_found", "missing_llm_config", "missing_grant"}`）原子调用 `self.core_runtime.complete_grant_session(bound_grant_id, f"task_terminal:{stop_reason}")`，最后**严格只发一次**脱敏且 `<=512` 字的终态 `task_progress`（在 `finally` 释放槽位前确保已排空）。
4. **`ws_server.py`（P0-4 关机顺序 + P0-5 状态广播与 Phase 一致性）**：
   - `current_phase()`（L343–358）：未停机时若 `self.runtime.current_phase is MatchPhase.AUTHORIZED` 且 `self.current_grant_id() is None` 且 `self.runtime.grant_manager.current_grant() is None`，返回 `MatchPhase.IDLE.value`（严格保留 `STOPPED`/`HARD_STOPPED`/`PAUSED_UNKNOWN`/其他相位与独立 v1 授权）；
   - `_bridge_task_progress`：对所有终态（`completed`/`failed`/`cancelled`/`paused`），清理本任务旧 `thought_pill=""`，取消未决确认项（`v2_hub.confirm_gate.cancel_all("task_terminal")`），仅当 `v2_hub.current_grant_id() is None` 且 `runtime.grant_manager.current_grant() is None` 且 `runtime.current_phase is MatchPhase.AUTHORIZED` 时将兼容层置 `MatchPhase.IDLE`，并**始终调用 `await v2_hub.broadcast_state(thought_pill="")`** 刷新 Stage 授权按钮；
   - `_lifespan` 关机：无论 `manage_runtime_lifecycle` 真假，均调用 `v3_bundle.stop_active_task("server_shutdown")` 并以 `asyncio.wait_for(..., timeout=5.0)` 等待活跃 runner 排空，再停止 `core_runtime` / `runtime`；
   - `/v2/control` `emergency_stop`（L1413）：传 `v3_bundle.stop_active_task(reason)` 保留原急停原因与单次音频 flush。
5. **`core/runtime/transport.py` & `windows_desktop/transport.py` & `live_runner.py`（P0-6）**：
   - `RollingActionRateLimiter`：新增 `wait_until_ready(stop_signal) -> bool`（可中断等待、不记账）与 `try_commit_slot(stop_signal) -> bool`（锁内原子核验窗口与 `160ms` 间隔并记账）；`acquire_slot(stop_signal)` 改为调用二者循环（保持 100% 兼容）；
   - `WindowsDesktopTransport`：拆分 `_prepare_dispatch` 为先验参数校验 → 锁外/租约外循环 `wait_until_ready(stop)` → 重查 `stop`/`session`/`hwnd`/`_bind_epoch`/`grant_id` → `_capture_lock` 内取新 `geom` + UAC 硬停 + 非空矩形 + 键盘检查前台窗口（若 backend 提供 `get_foreground_hwnd`）→ 用同一 `(hwnd, px, py)` 调 `capturer.is_occluded(hwnd, (px, py))`（彻底消除 `1000` 边界 `(1280,720)` vs `(1279,719)` 错位）→ 申请租约 → 物理派发前瞬间原子 `try_commit_slot(stop)`（竞争失败则释放租约重试等待与重验！）；`hover()` 改为 `use_rate_limit=True`；
   - `LiveGeneralAgentRunner`：持有跨命令持久 `self._shared_rate_limiter = RollingActionRateLimiter()`，并同时注入 `WindowsDesktopTransport`（`:1960`）与 `MuMuEmulatorTransport`（`:1982`）；`run_live_desktop_session` 与 `LiveGeneralAgentRunner.run_command` 均透传 `enable_deep_turn_escalation=settings.agent_enable_deep_turn_escalation` 与共享 `gateway_lock`。

---

### 工作流 C（`worker-vision` · Gemini Neon XHigh）：等待门控与残局 1–2 张条带检测（P1-5 / P1-15，暂缓 P1-6）
**独占修改文件**：
- `packages/brain/lingpaw/core/vision_cache/idle_gate.py`
- `packages/brain/lingpaw/core/vision_cache/scene_grounding.py`

**精确改造清单**：
1. **`idle_gate.py`（P1-5）**：
   - `IdleGateObservation` 末尾新增 `frame_motion_cells: int = 0`；
   - `VisualIdleGate.observe()`：在首轮两个返回路径（`:242`, `:252`）及稳态返回路径（`:317`，在 `_osc_mask` 更新之后）均计算 `frame_motion_cells = int(np.count_nonzero((~self._osc_mask) & (step_max >= self._osc_jump_threshold)))`（`>= 8.0`，屏蔽 `3..7` 微闪且高频闪烁自动入 `_osc_mask`）；
   - `run_turn_ready_wait()`：将 `last_motion_mono` 刷新条件从 `obs.changed_non_osc_cells > 0` 改为 `obs.frame_motion_cells > 0`；并追踪 `controls_confirmed_absent: bool`——当 `_probe_controls_safe` 返回 `None`（探针异常）时置 `False`，禁止在探针异常时触发 `controls_absent_static`。
2. **`scene_grounding.py`（P1-15；不改动 `detect_controls_only` 保持 P1-6 暂缓与 `<15ms` 门禁）**：
   - `StripAndControlDetector` 新增线程安全（`self._hint_lock = threading.Lock()`）`_LastStripHint` 缓存（字段：`frame_wh`, `by0`, `by1`, `pitch`, `item_width_px`, `fg_lab`, `bg_lab`, `fg_luma`, `baseline_top`, `baseline_bot`, `tray_x1`, `tray_x2`, `updated_mono`, `miss_streak`）及 `reset_hint()`；`SceneGrounder` 暴露 `reset_hint()` 转发给 `self._strip.reset_hint()`；
   - `detect_strip(bgr, *, update_hint: bool = True)`：`SceneGrounder.ground()` 传 `update_hint=True`；`SceneGrounder.detect_strip_only()` 传 `update_hint=False`（只读探针不写缓存）；
   - 仅当主周期 `>= 3` 检测产出可信结果（至少 2 项在合理静置带内防全抬污染基线）时刷新 `_last_strip_hint`（存末项真实完整宽 `last_right - last_left`）；若连续 `>= 2` 次完整检测返回空、缓存超 `120s` 或 `(w, h)` 变化，立即失效缓存防 `A→B→A` 复活；
   - 主检测未返回结果时：
     1. 优先尝试暖缓存 `_detect_residual_strip_items(bgr, hint)`（最多 2 项）：向上留足抬升空间（`min(hint.by0, int(hint.baseline_top - h * 0.10))`），要求实时背景对比 `>= 14.0` LAB 且前景匹配 `hint.fg_lab`，要求每个候选高度 `>= max(int(h * 0.14), int((hint.baseline_bot - hint.baseline_top) * 0.50))`（排除短胶囊按钮），单宽段 `> 1.28 * item_width_px` 仅在内部 `[rx1 + 0.55*pitch, rx2 - 0.55*item_width_px]` 存在连续纵向 Sobel 接缝支持（`>= 50%` 核心行）且宽度比 `<= 2.2:1` 时拆为 2 项，歧义返回空；用 `hint.baseline_top` 计算 `raised`；
     2. 无暖缓存时执行独立保守冷启动 2 项候选 `_detect_cold_two_item_strip(bgr)`（绝不放松主周期 `>= 3` 链且禁止间隙插值伪造）：区分右外缘与真实左边界，要求高对比度 `>= 22.0` LAB、卡片级高度 `>= 0.14 * h`、底边对齐误差 `<= 0.045 * h`（兼容 `720h` 下 `26px` 抬升）、以及持续纵向接缝与合理间距，歧义返回空。

---

## 2. 验证与收尾流水线（Wave 1 完成定义）

1. **工作流 D（`worker-tests` · Gemini Helium XHigh，待 A/B/C 完成后更新与扩写全套确定性单测）**：更新 Codex 与 Kimi 点名的既有断言，补齐 P0-1..P0-6、P1-5、P1-15 全部新增回归测试（含 `A→静态B`、微闪屏蔽、探针异常、`3→2→1→0`、冷启动 2 项、切窗清缓存、2 胶囊按钮负例、屏蔽线程排空、防幽灵 `heartbeat_timeout`、后验 120ms 限流不破 6/s）。
2. **本地全仓门禁双跑**：`uv run --no-sync pytest -q` ×2、`ruff check .`、`mypy --strict lingpaw`、Electron `pnpm test`、5 路径零游戏词 `rg`、`git diff --check`。
3. **远程 Codex 代码复审**：同步提交至评审分支并由远程 `codex`（`xingchiapi/gpt-6.3-astra` / `persistent`）对最终代码做复审验收。
4. **文档同步与热重启**：更新 `docs/memory/STATUS.md` 与 `docs/adr/DECISIONS.md`（校准 `ADR-013/014`），核对 `.env` 无旧覆写，热重启 Brain + Electron（ToDesk 可见 `Affinity=0x0`）交由真机复测斗地主。
