# LingPaw 项目实时状态（STATUS）

> **维护铁律**：每次会话开工第一顺位先读本文件；每完成一个里程碑、新增权威文件或敲定关键决策，必须先更新本文件再结束交接。

- **最后更新**：2026-12-25
- **当前阶段**：`feat/v42-p0-fixes` 检查点 `95880cc` 已完成本地全仓双跑门禁与本机 kimi (--effort high) 异构快审闭环（含 Slice 2 `62543c6` 12 处缺陷修补，以及终态 thought_pill 竞态、取消语义、关停排空等追加修补）；正后台异步派发双路 winbox codex (ultra) 深审 Slice 1 / Slice 2，主线同步热启动 Brain + Electron 进入《腾讯斗地主》真机复测（ADR-013/014 维持 Proposed）
- **当前活跃分支**：`feat/v42-p0-fixes`（检查点 `95880cc` + 本次 STATUS 更新，已推送 `origin/feat/v42-p0-fixes`；默认开发分支 `dev`，远程：`https://github.com/qianxi-00/LingPaw`）
- **当前主航道（2026-12-25 `ADR-013` + `ADR-014` `v4.2 Wave 1` 校准）**：Windows 10/11 **纯通用零样本神经符号具身 AI 伙伴**（100% 零游戏词通用 OpenCV 网格/重叠条带抬起态及残局 1–2 项跟踪/按钮 SoM + Apache-2.0 RapidOCR `roi`/`full` + 竖排角标旋转兜底、常驻 `Win32JobObject` 纯计算沙箱与自测准入 `~/.lingpaw/memory/skills/<slug>/analyzer.{py,json}`、单脑基线 `auto/kimi-k3.2-flash (low, 1 帧, 精简 6 工具)` + 共享单飞 `_gateway_lock`、`TurnReadyIdleGate` 零空转、`agent_enable_idle_ponder` 与 `agent_enable_deep_turn_escalation` 默认 `False` opt-in、`<=6/s (160ms)` 原子提交限流、`hover` 入限流、单局原子结算 `complete_grant_session` 与 `Ctrl+F12` `<50ms` 纯按键急停、四层本地记忆与右下角紧凑折叠桌宠）。`ADR-012` 已标记 `Superseded by ADR-013`，`cartridges/jcc_s19/` 冻结归档待通用 Agent 跑通金铲铲后再清理。

---

## 已完成（v4.2 Wave 1 · 远程双审与 P0 止退修复，全仓门禁双跑全绿，2026-12-25）

- [x] **远程 Codex 全量只读架构评审（2026-12-25）**：`codex`（`xingchiapi/gpt-6.3-astra` / `persistent`，任务 `task_bedcc12b96af` / `ctx_5fb36484cd01`）完成 `origin/agent/v414-codex-review` @ `03d8b2f` 全仓 35 文件 / 25,804 行核验，定位 **6 P0 / 16 P1 / 6 P2**，纪要归档于 [`handoffs/2026-12-25-v4.1.4-codex-remote-architecture-review.md`](handoffs/2026-12-25-v4.1.4-codex-remote-architecture-review.md)（并纠偏下方 `v4.1.4` 纪要两处事实偏差：`detect_buttons` 阈值与可选 `board_obs` 表述）。
- [x] **双远程交叉复审与方案定稿（`v4.2-final`）**：合并远程主审 Codex（`xingchiapi/gpt-6.3-astra (persistent)` `ctx_69ca8ba67e0e`）、远程辅审 Claude-Kimi（`auto/kimi-k3.2-flash (high)` `ctx_42ac4090c745`）与本地逐行源码复核修订，提前拦截 10 处硬坑（如仅 `revoke()` 未解除核心 watchdog 触发 2.5s 幽灵 `heartbeat_timeout`、锁外超时挂起、P1-6 并入快探针突破 `25ms` 门禁等），定稿 [`docs/plans/phase4-v42-p0-baseline-plan.md`](../plans/phase4-v42-p0-baseline-plan.md)（显式暂缓 P1-6）。
- [x] **`v4.2 Wave 1` 并行代码实施摘要（分支 `feat/v42-p0-fixes`）**：
  - **编排止退与时间线闭环（P0-1 / P0-2 / P0-3）**：`config.py` / `.env.example` / `general_agent.py` / `ponderer.py` 将 `agent_enable_idle_ponder` 与 `agent_enable_deep_turn_escalation` 默认退回 `False`（单脑 `auto/kimi-k3.2-flash (low)` 基线）；共享 `_gateway_lock` 包入 `_run_cancellable(asyncio.wait_for(...))` 并覆盖 `ponderer` `infer_fn`/`_call_http`；移除 45s 跨回合策略复用，单次原子消费严格核验 TTL + 非空 `scene_hash` + `strip_count`（任意失配丢弃整条便签），`finish_reason=="length"` 与空白文本返回 `None`，`history_tail[-3200:]` 保留尾部最新回合；`act`/`wait_screen` 先写账本/历史再进 `post_act_settle` 并重跑 `after_frame` 接地保证同源时间线，按 `primary`/`browser` 隔离历史并修复 `switched_window` 误报 `execution_mismatch`；系统提示词区分 `[LOCAL_SKILL_ANALYSIS]` 与非约束 `[PONDER_NOTE]` 及残局拦截口径；`zoom` 重试重算预算并透传 `reasoning_effort`。
  - **安全生命周期、终局结算与限流 TOCTOU（P0-4 / P0-5 / P0-6）**：`core_runtime.py` 新增原子 `complete_grant_session(grant_id, reason)`；`general_agent.py` 对执行线程首等待即 `await asyncio.shield(exec_task)` 并在取消时触发停机、`release_all()` 与排空；`core/orchestrator/runtime.py` 新增只读 `has_active_tasks`；`v3_bootstrap.py` 维护 `_active_runner_session`、锁外触发 `StopSignal`、防二次 cancel、按身份清理槽位与唯一终态 `task_progress` 广播；`ws_server.py` 对齐 `current_phase()`、终态清 `thought_pill` / 取消确认项并在关机时先排空任务再停运行时；`core/runtime/transport.py` 拆分 `wait_until_ready()` 与 `try_commit_slot()`；`windows_desktop/transport.py` 消除等待前后几何/遮挡 TOCTOU 与 `1000` 边界错位并将 `hover()` 纳入限流；`live_runner.py` 双传输层共享持久 `_shared_rate_limiter` 并透传 `enable_deep_turn_escalation` 与共享 `gateway_lock`。
  - **等待门控与残局条带检测（P1-5 / P1-15，暂缓 P1-6）**：`idle_gate.py` 新增 `frame_motion_cells`（阈值 `>= 8.0` 屏蔽微闪）修复 `A -> 静态 B` 死等 10s，且探针异常 `None` 绝不触发 `controls_absent_static`；`scene_grounding.py` 新增线程安全 `_LastStripHint`（仅完整 `ground()` 更新、`detect_strip_only()` 只读、连续 2 次空/超时/变分辨率即失效）、1–2 项残局跟踪与保守冷启动 2 项检测（高度 `>= 0.14*h` 拒短胶囊按钮、底边容差 `<= 0.045*h`）。
- [x] **本机 `kimi (--effort high)` 异构快审与追加闭环修补（`95880cc`，Alma Herdr 军团 `op_e338d7920c`）**：闭合终态网络挂起恢复覆盖新会话 `thought_pill` 的 P1 竞态（`ws_server.py` 单调 `pill_epoch` + 授权/任务身份 + `await` 后复验）；`v3_bootstrap.py` 在 `finally` 中延后释放任务槽并重抛 `CancelledError`（保持 `task.cancelled() == True`），新增 `_pending_emit_tasks` 在 `stop()`/关停时排空取消；补充 `test_s2_04` 限流槽竞争回滚顺序单测与 `tests/conftest.py` 裸 `TEMP` `mkdtemp` 隔离回退（宿主机 pytest basetemp ACL 异常时自动兜底）。
- [x] **全仓双跑门禁与回归单测（基于 `95880cc` 裸默认 `$env:TEMP` 全绿，+41 条新增 P0/P1 确定性回归）**：
  - Python `packages/brain` `uv run --no-sync pytest -q` 连续双跑：Run 1 **`1314 passed, 3 skipped, 1 warning in 96.17s`** / Run 2 **`1314 passed, 3 skipped, 1 warning in 83.01s`**（3 skipped 为本地已清理的 `captures/live_desktop/` 实机帧夹具用例，0 error、0 fail、0 抖动）；
  - `uv run --no-sync ruff check .`：**`All checks passed!`**；`uv run --no-sync mypy --strict lingpaw`：**`Success: no issues found in 129 source files`**；
  - Electron `apps/desktop-stage` `pnpm test` 连续双跑：Run 1 **`80 passed, 0 failed`**（`3.98s`） / Run 2 **`80 passed, 0 failed`**（`4.54s`）；
  - 零游戏词 `rg`（`core` / `cartridges/windows_desktop` / 权威 6 目标）：**`ZERO_GAME_WORDS_OK`（`exit 1` / 0 命中）**；`git diff --check`：**exit 0**。

---

## 已完成（v4.1 神经符号提智与超低时延升级 Phase 0–4 全量工程落地与门禁验收，2026-12-24）

- [x] **Phase 0 离线真机帧横评探针（`lingpaw/probes/v41_latency_iq_probe.py`，`24/24` 实测、0 物理点击、0 密钥泄漏）**：
  - 复用 `task-4bc` 6 帧真实 `1400×855` 无损截图完成 `auto/deepseek-v4.1-flash` vs `auto/kimi-k3.2-flash` 矩阵横评（原始脱敏数据 `captures/v41_probe/benchmark.json`，汇总报告归档至 [`docs/research/reports/v41-latency-iq-benchmark.md`](../research/reports/v41-latency-iq-benchmark.md)）；
  - **关键实证**：`auto/deepseek-v4.1-flash` 在本机网关仅 `reasoning_effort="none"` 稳定关思考（Mean **`1,857 ms`** / P50 **`1,921 ms`** / P90 `2,024 ms` / 决策质量 **`0.883`** / `0` 超时；`low` 档输出 `584–5,783` reasoning tok 且 `2/9` 触发 `45 s` 超时）；`auto/kimi-k3.2-flash` 在 `medium` 档以 `4,316 ms`（`12/12` HTTP 200、缓存命中 `41%–99%`）拿下两道高难局面满分 **`1.000`**；`1 帧 + 5 精简工具 + SoM/OCR` 立省 `38.3%–39.3%` prompt tokens 与 `64.2%` 图像字节，`14/14` 符号 `mark` `100%` 合法命中且彻底根治 `DB-02` 抬起反选（`step_29_raw.png` `4/4` 满分 `1.000`）。
- [x] **Phase 1 通用视觉 Grounding 三件套（`core/vision_cache/scene_grounding.py` + `rapidocr-onnxruntime==1.4.4` Apache-2.0，零模型权重入库）**：
  - 落地 `GridLatticeDetector`（`>=5×5` 均匀及分段中隙网格 `A1..O15` + HSV/LAB 2 类占有聚类）、`StripAndControlDetector`（重叠条带安全暴露中心 `S1..SN` + 多数抬起基线 `raised` 判定 + 按钮 `B1..BN` & `action_bar`）、`LocalOcrBridge`（懒加载单例、原子 `_last_cache`、128 项精确像素 ROI 裁剪 LRU 缓存与缺失平滑降级）、`SceneGrounder`（`detect_controls_only`/`control_signature` **`8.5–11.2 ms`**，`ocr_mode="full"|"roi"`）与 `render_som_frame`（`1280` 无留白标号图）；
  - 5 帧真实 `task-4bc` 截图实测：纯 CV `28–32 ms`，热回合顺序 `ocr_mode="roi"` 总计 **`61.1–92.4 ms`**（较全图 `~450 ms` 提速 5×–14×，且 `step_08`/`step_10` 条带角标 `23/23`、`22/22` 补齐 `Q/J` 漏读）。
- [x] **Phase 2 常驻 `Win32JobObject` 纯计算沙箱与自沉淀 Skill 算子（`core/compute/*` + `core/memory/{sanitizer,backend,local_store}.py`）**：
  - 落地静态 AST 白名单 `ast_policy.py`（15 个纯计算 stdlib + `collections.abc`、`<=24,000` 字符、经红队 19 项实测拦截 `__subclasses__`/`getattr`/动态 `str.format`/`operator.methodcaller("format")`/3 参 `type()`/`type(cls)`/`make_dataclass`/`ForwardRef`/超大幂移位）、隔离常驻子进程 `worker_proc.py`（`python -I` 无密钥环境、净化 `__builtins__` + 只读模块代理、有界 stdout/异常/16KB JSON 返回、按 `code_sha256` 缓存编译模块）、`WarmComputeSandbox`（`Win32JobObject` `KILL_ON_JOB_CLOSE` + `256 MB` `JobMemoryLimit`，实测热调用 **P50 `0.183 ms` / P95 `0.334 ms`**、`StopSignal` 急停 **`2.20 ms` 零孤儿**）；
  - 记忆层保持 `SOUL.md` 严格只读与 Windows 路径/ADS/保留名/symlink/junction 防御不变，扩展 `skills/<slug>/analyzer.{py,json}`（Token 级脱敏保 Python 语法，禁止 `write_doc` 绕过自测门禁直接激活）；`SkillAnalyzerRuntime` 实现 `save_and_verify`（100% 自测通过才落盘）、`<30 ms` 自动预跑注入 `[LOCAL_SKILL_ANALYSIS]`（`<=1200 chars`）、磁盘手工编辑 AST 复检热生效与连续 `>=2` 次错误标 `degraded` 自愈。
- [x] **Phase 3 超低时延主循环、Turn-Ready 零空转门控、强哈希预思考与高速受控执行**：
  - `config.py` / `.env.example`：锁定双模型，默认切至 `agent_model="auto/deepseek-v4.1-flash"`、`default_reasoning_effort_for_model()` 分流 `deepseek->"none"` / `kimi->"low"`、`agent_visual_history_frames=1`、`agent_ponder_model="auto/kimi-k3.2-flash"` + `medium`、`agent_ocr_mode="roi"` 及 v4.1 开关；
  - `core/vision_cache/idle_gate.py` & `core/orchestrator/ponderer.py`：落地 `TurnReadyWaitSpec` / `run_turn_ready_wait`（本地 `<15 ms` 控件签名 + 振荡掩码落定唤醒，对手回合 0 LLM 空转，异常探针安全容错）与严格只读 `IdlePonderer`（仅 `wait_screen` 等待窗触发、强制 `scene_hash` + `15 s` TTL 防陈旧、`StopSignal` `<50 ms` 取消并清空旧便签防跨停机泄漏）；
  - `core/runtime/transport.py`、`core/orchestrator/general_agent.py` & `cartridges/windows_desktop/live_runner.py`：`RollingActionRateLimiter` 默认修订为 **`<=6 / 1000 ms（>=160 ms）`**；`UnifiedGeneralAgent` 落地 `V41_SLIM_TOOLS`(6) / `V41_FULL_TOOLS`(16) 自动切换、`python_calc` / `skill_analyzer_save` 内环工具、`act(mark/grid/mark2/grid2)` 符号直点（未知标号 fail-closed 绝不落回 `(0,0)`）、移除 `_execute_act_batch_sync` 冗余逐击截屏、紧缩批内时序并输出全链路分阶段耗时（`capture/cv/ocr/skill/llm/exec/idle_wait/total_turn_ms`）；CLI 与 `/v2/control` 双入口完成预热装配与 `finally` `aclose()` 零孤儿回收。
- [x] **v4.1.4 真机 `task-223` 复盘升级：全对局扩展上下文账本、博弈回合自适应 `medium`、对手揣牌推演与浮空文字章过滤（2026-12-24）**：
  - **全对局扩展上下文账本（可选 `board_obs`，`general_agent.py` + `ponderer.py`）**：为 `act`/`wait_screen` 新增可选 `board_obs` 客观局面记录字段写入 `PrefixLockedLedger` 与 `recent_history_tail`（容量 `6→30` 步、慢脑历史上限 `1400→3200` 字符、压缩阈值 `28→48` 步；注：2026-12-25 Codex 复审指出 `board_obs` 为模型可选填写且当时慢脑 `[:3200]` 截取头部，并非严格无损事件流，`v4.2 Wave 1` 已修为 `[-3200:]` 尾部最新回合）；
  - **解除 29-token `low` 思考枷锁并植入对手揣牌/2–3 步推演（`general_agent.py` + `ponderer.py`）**：删去压扁思维链的 `ultra-concise` 限制，所有活跃博弈决策回合统一走自适应 `medium`（简单过牌仍自动仅用 10–30 tok 保持 `~4.6 s`，复杂局面自由展开 250–500 tok 深度推演，大厅/等待/结算维持 `low`；注：`v4.2 Wave 1` 已将自动升档 `agent_enable_deep_turn_escalation` 退回默认 `False` opt-in），并在主脑与慢脑通用提示词补齐“读记数器 → 揣测对手手牌/威胁 → 向前推演 2–3 步（低余牌对手防直接跑完）”框架；
  - **过滤浮空状态文字章误判按钮（`scene_grounding.py`）**：`detect_buttons` 增补实心内部与上下边缘带填充率检查（内部 `>= 0.78`、上下边缘带均 `>= 0.82`，`scene_grounding.py:2344-2346`），彻底剔除过牌后弹出的无边框「不出」浮空字样（`task-223` `step_13/15/26/30` 从误检 1 按钮降为 0，单局立省 ~30 秒无效点击并还给 `post_act_settle` 等待窗口）。
- [x] **v4.1.3 真机 `task-329` 深度复盘修复：关键步同步慢脑决策 + 条带智能连选防反选守卫（2026-12-24）**：
  - **关键步同步慢脑升档（`general_agent.py` + `ponderer.py`）**：实测 `kimi medium`（`~5.2 s`）仅比 `low`（`~4.5 s`）慢 `0.7 s`，但开局首手/底牌增牌/残局拐点/报错后由旧滞后慢脑+快脑抢跑极易拆毁核心牌型（如 `444+333` 飞机）；现改为开局首次大结构步、条带数量增加（如拿底牌 `17→20`）、残局阈值（`<=8`/`<=5`）及校验失败后**同步直连 `reasoning_effort="medium"`** 深度定调并直接出招；同时后台 `IdlePonderer` 仅在 `post_act_settle`/`wait_screen` 触发并按 `source_strip_count` 自动淘汰旧手牌数过时战略（消灭 2 回合滞后误导）；
  - **条带智能连选防反选状态收敛（`scene_grounding.py` + `general_agent.py`）**：`task-329` `step_31/32` 红像素实证（`red_px 3672→0`）锁定应用内置智能连选在点第一张时自动弹起第二张、导致第二击反选按回（`AA` 连败 4 次超时、`王炸` 误拆成单大王）；新增纯 CV `<12 ms` `detect_strip_only` 在同批后续 `S*` 点击前核查目标 `raised` 是否已达预期状态，已达则安全跳过且绝不跳过 `B*` 按钮；同步在 `~/.lingpaw/memory/skills/doudizhu/analyzer.py` 补全飞机/连对客观检测。
- [x] **v4.1.2 真机胜局复盘升级：多模态战略快慢双脑、动作后自动落定与中文 Windows 沙箱 UTF-8 修复（基于 `task-5ff` 28 步胜局复盘，2026-12-24）**：
  - **激活真战略慢脑（`ponderer.py` + `general_agent.py`）**：修复 `task-5ff` 慢脑 `0/28` 命中的两大根因（每步开头误调 `cancel_current()` 提前掐断在途慢脑 + 仅 `wait_screen` 触发且纯文本盲态），升级为带单帧高清图的多模态只读战略慢脑（`kimi medium`，`max_tokens=1600`），通过 `start_if_idle` 在里程碑/大变动/动作后等待窗非阻塞推演，并通过 `consume_or_reuse_strategy` 跨回合复用 `45 s` 战略定调（`tactical_hint` 仍严守 `scene_hash`、`StopSignal` `<50 ms` 全清）；
  - **动作后自动落定与工具模式修正（`idle_gate.py` + `general_agent.py`）**：新增 `post_act_settle` + `static_fallback_s` 消灭出牌/炸弹动画过渡帧误判与盲猜坐标；`_select_tool_mode` 改为需同时存在操作栏与条带（或网格）才切 `slim`，解锁结算/大厅页记忆写入；收紧 `slim` 输出冗长并禁未验证 `SPACE`/同批重复点同一 `mark`；
  - **修复中文 Windows 隔离沙箱 IPC 乱码（`worker_proc.py`）**：`python -I` 下 `sys.stdin/stdout` 改走 `buffer` 二进制 UTF-8 管道，彻底修复含中文场景/技能在 Windows GBK 控制台下 `JSONDecodeError` 故障；并在用户记忆目录 `~/.lingpaw/memory/skills/doudizhu/analyzer.py`（核心仓库外）落盘轻量事实核验辅助算子（`<1 ms`，仅盘点手牌/抬起态/合法性红线，战略仍交由快慢双脑自主发挥）及精简 `doudizhu-notes.md`。
- [x] **v4.1.1 真机复盘热修（基于 `task-388` 49 步实机尸检的 6 项根因修复，2026-12-24）**：
  - **快轨模型实证回切**：`task-388` 实证 `auto/deepseek-v4.1-flash (none)`（`0` reasoning tok）在动态博弈中会出现手牌张数幻觉、违规组合与误点非动作控件，故将默认前台快轨切回 `auto/kimi-k3.2-flash (low)`（热步 `~3.3 s`、`50–100` reasoning tok；保留 `deepseek-v4.1-flash` 显式切换自动分流 `none`），并收紧 `max_inner_tool_rounds=2`；
  - **视觉 Grounding 三处加固（`scene_grounding.py`）**：① `_estimate_fundamental_pitch` 改为强峰整数约数步降 + 主下带优先 + 相位对齐缺口桥接，根治 `step_16`（5→20 项）与 `step_29/30` 次谐波碎切并保住 `4bc/step_29` 抬起态 `['S1','S2']`；② `detect_buttons` 绑定条带上沿范围过滤，彻底剔除上部状态气泡（`y≈380`）误判 `action_bar=True` 及底缘（`y≈907`）伪按钮；③ 新增 `_extract_vertical_strip_fallback_crops` 对低置信/空角标作 90° 逆时针旋转 ROI OCR，修复竖排角标截断为单字 `'J'`；
  - **编排三处加固（`general_agent.py`）**：移除 `_FULL_MODE_GOAL_PATTERN` 解除 49/49 步锁死 `full` 工具集、新增连续 2 次 `target_occluded` 自动熔断（`stop_reason="target_window_occluded"`）消灭 13 步空转、并在 `inner_notes` 透出脱敏工具报错摘要；
  - **全仓回归门禁全绿**：新增 4 条 `task-388` 真机帧/编排回归单测，Python `uv run --no-sync pytest -q` **`1253 passed, 1 warning in 72.87s`**、`ruff check .` 0 错、`mypy --strict lingpaw` **129 文件 0 错**、Electron `pnpm test` **`80 passed`**、零游戏词 `rg` **`RG_EXIT=1`（0 命中）**、`git diff --check` **exit 0**；同步修订 `ADR-014`。

---

## 已完成（v4.0-final Phase A.0 + Phase A + Phase B 全量工程落地与门禁验收，2026-12-24）

- [x] **Owner 4 轮 `/grill-me` 对齐 + Claude Code `max` 独立复审闭环（6 P0 / 11 P1 / 9 P2）**：定稿 [`docs/plans/phase3-v4-general-agent-memory-stage-plan.md`](../plans/phase3-v4-general-agent-memory-stage-plan.md)（`v4.0-final`）、归档 [`handoffs/2026-12-24-v4.0-claude-review-and-final.md`](handoffs/2026-12-24-v4.0-claude-review-and-final.md)，并在 [`docs/adr/DECISIONS.md`](../adr/DECISIONS.md) 登记 `ADR-013 (Proposed)`（`Supersedes ADR-012; Amends ADR-007 / ADR-010 clause 4 / ADR-011 clause 1 & 4`）。
- [x] **Phase A.0 真实网关实测探针（`lingpaw/probes/v4_gateway_probe.py`，6/6 HTTP 200 OK，0 物理点击）**：
  - 实测锁定 `auto/kimi-k3.2-flash`（R2 缓存命中 **`84.85%`**、`3525 ms`）与 `auto/deepseek-v4.1-flash`（R2 缓存命中 **`92.62%`**、`2120 ms`）在 3 帧 + 14 tools + `reasoning_effort="medium"` + `max_tokens=4096` + 纯文本 `role:"tool"` + 临时 `user` `zoom_inspect` 高清图（全局 `0..1000` 刻度）下均 `200 OK`、无 `finish_reason="length"` 截断，且双模型均准确读出裁剪小字 `SYNC-32`；脱敏报告落盘 `captures/v4_probe/gateway_probe.json`。
- [x] **Phase A 核心智力、四层伙伴记忆、联网/隔离浏览器、`Ctrl+F12` 纯按键急停与纯传输层**：
  - **清理与纯传输层**：删除 `cartridges/doudizhu/`；将 `Win32JobObject` 抽至共享 `core/runtime/win32_job.py`（`acp_coding/job_object.py` 留垫片）；将 `mumu_probe`/`mumu_ipc` 迁回零游戏词权威路径 `drivers/mumu_{probe,ipc}.py`（`jcc_s19` 留 `sys.modules` 垫片）；新增 `core/runtime/transport.py`（`ScreenTransport` / `TransportFrame` / `RollingActionRateLimiter`）、`drivers/mumu_transport.py`（`MuMuEmulatorTransport`）与 `cartridges/windows_desktop/transport.py`（`WindowsDesktopTransport` + `SmartCursorSession` 智能光标礼让 + 拖拽急停直接回退起点 + UTF-16 `type_text`）。
  - **四层本地伙伴记忆与自主联网**：落地 `core/memory/{backend,sanitizer,index,local_store}.py`（默认 `~/.lingpaw/memory/`、支持 `LINGPAW_MEMORY_DIR`、`SOUL.md` 严格只读防尾随空格/ADS/保留名/symlink/junction、SQLite WAL FTS5 `trigram` 短语转义 + 1–2 字 `LIKE` 兜底 + 损库重建、预留 `ExternalMemoryProxyAdapter`）与 `core/tools/web_research.py`（`MagpieMcpSearchClient` `2MiB` limit + `<50ms` JobObject 急停 + 可选 `AnySearchHttpClient` + `UntrustedWebSanitizer`）；落地 `cartridges/windows_desktop/browser_tool.py`（每会话临时隔离 Edge/Chrome `--user-data-dir` + 命令行校验 + `TaskScopeGrantManager` 会话级辅助 `(hwnd, pid)` 白名单 + 非阻塞 `<50ms` 急停清理）。
  - **`Ctrl+F12` 急停与真钱硬停收窄**：`native_input_guard.py` 主热键切换为 `Ctrl+F12`（回退 `Ctrl+Alt+Pause`，双失败 fail-closed）；`PhysicalInputLeaseManager` 默认 `escalate_to_strict=False`（`manual` 不创建 `strict_guard` 线程与 `0.30s` 尾窗，彻底取消物理鼠标移动中断）；`safety_rules.py` 定义统一 `REAL_MONEY_PAYMENT_HARD_STOP_PATTERN` + `NEGATED_PAYMENT_MENTION_PATTERN` 并接入 `DesktopSafetyGuard.evaluate()` 与 `UnifiedGeneralAgent` 硬停（放行游戏内虚拟币“购买经验”，严拦 `立即购买`/`确认付款`/`收银台`/`¥`/`元`）。
  - **统一强推理主脑、账本与配置**：`config.py`/`.env.example` 锁定 `ALLOWED_AGENT_MODELS`、`AliasChoices`、硬禁 `max`/`auto`、`any_search_api_key` 脱敏；`ledger.py` 放宽 `1200/1500` 字符、支持 2–3 最近帧与 `compact_strict`；新增 `core/orchestrator/general_agent.py`（`UnifiedGeneralAgent` 双层工具环 + `zoom_inspect` 全局刻度 + 4 轮外环收敛 + Pre-Compaction Flush + `<50ms` 跨线程取消在途 LLM）并接入 `live_runner.py`（`--transport desktop|mumu`、`try...finally` 完整资源回收）。
- [x] **Phase B 右下角紧凑折叠桌宠与 `/v2/control` 非阻塞端到端联动**：
  - `server/ws_server.py` & `core/runtime/v3_bootstrap.py`：v3 强制单一共享 `StopSignal` + 单一 `NativeInputGuard`（消除双守卫抢热键），`ws_server.main()` 切换至 `create_v3_app(..., manage_runtime_lifecycle=True)`；新增单任务槽 `GeneralAgentRunner`（非阻塞 `create_task` 保 `2.5s` 心跳与 `<50ms` STOP、`agent_busy` 并发拒入、`thought_pill<=80` / `cancel_reason<=120` 严格协议夹紧）。
  - `apps/desktop-stage/`：默认锚定主屏工作区右下角（`148×164` 紧凑折叠、`no-drag` 点击展开区 + 独立拖拽柄），按所在屏 `workArea` 钉住右下角向左上展开至 `540×236` / `540×340` 并原子持久化 `~/.lingpaw/stage-prefs.json`；默认热键更新为 `Ctrl+F12`，新增 `grantTaskScope` IPC 并清除 `"jcc_standard"` 硬编码；保留双重 `setContentProtection(true)` 与沙箱红线。
- [x] **全仓离线/隔离门禁 100% 通过（独立只读 Verifier 复核）**：
  - `packages/brain` `uv run pytest -q` 连续双跑：**`1148 passed, 1 warning in 66.56s`** / **`1148 passed, 1 warning in 67.02s`**（零失败零抖动）；
  - `uv run ruff check .`：**`All checks passed!`**；`uv run mypy --strict lingpaw`：**`Success: no issues found in 121 source files`**；
  - 扩展零游戏词 `rg` 门禁（5 路径全存在校验通过）：**`RG_EXIT=1`（0 命中）**；`cartridges/doudizhu` 已删除（`False`）；源码密钥扫描 **`0 命中`**；
  - `apps/desktop-stage` `pnpm test` 连续双跑：**`80 passed, 0 failed`**（`3.17s` / `3.06s`）+ hidden Electron smoke **`PASS`**；`git diff --check` **exit 0**。

---

## 已完成（v3.3-final · 通用桌面快慢双脑 Stage 0 实测校准与 Stage 1 落地，2026-12-24）

闭环 Claude Code `max` 独立复核（4 P0 / 8 P1 / 6 P2，见 [`handoffs/2026-12-24-v3.2-claude-review-and-v3.3-final.md`](handoffs/2026-12-24-v3.2-claude-review-and-v3.3-final.md)）并升级实施方案至 [`docs/plans/phase2-v3-dual-brain-desktop-loop-plan.md`](../plans/phase2-v3-dual-brain-desktop-loop-plan.md)（`v3.3-final`），以 `ADR-010 (Proposed)` 为底座登记 [`ADR-011 (Proposed)`](../adr/DECISIONS.md)。

- [x] **Stage 0 干净无损 PNG 实测校准（真实本地 Magpie `auto/kimi-k3.2-flash`，0 物理点击）**：
  - 干净样本：`captures/v32_stage0/clean_live/`（`腾讯斗地主` `1400×855` 无红点 PNG 4 帧，离线往返 `0 px`、`oob=0`、缓存命中 `65.1%–70.0%`）与 `clean_synthetic/`（8 帧多宽高比精确真值 PNG）；
  - 三档对比（32 次 VLM 调用 `32/32 200 OK`）：`1000_letterbox` `px_mean=112.38 px` / `954.0 tok`、`1280_letterbox` `px_mean=67.96 px` / `1339.0 tok`、**`1280_unpadded` 胜出锁定默认**（`desktop_canvas_size=1280`、`desktop_pad_to_square=False`：`l2_mean=0.98`、`px_mean=1.06 px`、`p95=2.24 px`、`small_text=100%`、`mean_tok=1011.5`，比 `1280_letterbox` 省 `24.5%` token；保留 `pad_to_square=True` 兼容选项）；
  - 8 轮 `PrefixLockedLedger(auto_compact_header=False)` 实测结论 **`prefix_cache_active`**（T2–T8 命中 **`58.8%–68.8%`**，缓存块 `1536`→`1792`，`all_alternating_ok=True`、`all_prefix_unchanged=True`、`all_history_image_free=True`、`zero_cache_degraded=False`）。
- [x] **Stage 1 核心实现与全仓门禁全绿**：完成 `ledger.py`（严格交替合并末尾 `user` + `extract_cached_tokens` 区分 `None`/`0`）、`idle_gate.py`（纯内存 `64×36` 双通道门控 + 5 类互斥双段差分）、`dual_brain.py`（严格只读 `AsyncStrategicAdvisor` + `TriggerSnapshot` + `20s`/`12s` TTL 丢弃 + 优先级 `3>2>1`）、`coord_canvas.py`、`capture.py`（`encode_jpeg=False`）、`pointer_fallback.py`（`stop_event` 可中断按压）、`live_runner.py`（`capture_lock`、`batch_state`+`abort_writes`、fail-closed 门禁+`dismiss_modal` 单击上限、`wait_until_change` 安全 deadline、选项 A `--takeover-mode manual|strict` 默认 `manual` + `heartbeat_timeout_s=35.0`、实时标题白名单、`blocked_duplicate_noop_batch`、`redact_text`）、`v32_stage0_eval.py`、`test_v3_dual_brain_loop.py`（54 条单测）及 `test_v3_windows_desktop.py` 1 个废弃 `pixel` 用例适配。
  - **门禁实测**：`uv run pytest -q` 连续双跑 **`1026 passed, 1 warning in 66.17s`** / **`1026 passed, 1 warning in 63.54s`**；`uv run ruff check .` **`All checks passed!`**；`uv run mypy --strict lingpaw` **`Success: no issues found in 107 source files`**；扩展零游戏词扫描 **`RG_EXIT=1`（0 命中）**；`apps/desktop-stage` `pnpm test` **`75 passed, 0 failed in 3.59s`**；`git diff --check` **exit 0**。

---

## 已完成（Phase 2 · v3 通用运行时、多卡带架构、全双工语音、双窗舞台与跨进程 E2E，2026-12-23）

全部实测与验收数据已归档于唯一真源报告 [`docs/research/reports/v3-probes-report.md`](../research/reports/v3-probes-report.md) 与 [`docs/research/reports/v3-desktop-acceptance-report.md`](../research/reports/v3-desktop-acceptance-report.md)。

全量集成门禁 100% 通过（Python `uv run pytest -q` **968 passed 全绿，零失败零抖动**、`ruff check .` 0 错误、`mypy --strict` **102 文件 0 错**；Electron `pnpm test` **75 passed 连续 2 次全绿，含 13 项原 v1 回归 + 真实 Python↔Node 跨进程 E2E**；`core/` 游戏专属词扫描 **0 命中**）：

- [x] **Wave 0.5 前置探针与真实云端/本地实测校准**（`a6164f0`、`c1c7347`、`b3afda1`、`c00dd9c`、`a4a5300`）：
  - `uia_probe --live` 本机 10/10 运行时校验全绿（Calculator P50 `21.81 ms` / P95 `22.79 ms`，`kill_ms = 3.97 ms`，`per_monitor_v2=true`，孤儿进程 `0`；单屏/未开 Edge·VS Code·保护窗已诚实标 `skipped_*`）；
  - `qwen_live_probe --live` **阿里云北京真实云端实测 11/11 全绿**（单 `DASHSCOPE_API_KEY` 直连 `wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=qwen-audio-3.1-realtime-flash`，无需 `DASHSCOPE_WORKSPACE_ID`，同时向下兼容空间 `/api-ws/v1/live`）：**`10/10` 轮问答 + `3/3` 原生 `response.cancel` 打断（0 错误）**，首音延迟 P50 `828.6 ms` / P95 `1984.1 ms`，本地打断队列清空 P50 `0.009 ms`，16kHz 上行 / 24kHz→48kHz 下行与 Fun-ASR 增量转写均实测通过；
  - `ptc_shadow_eval --live`（`auto/deepseek-v4.1-flash` 20 个桌面任务）经零安全妥协人体工学校准后从 `15%`（3/20）跃升至 **`100%`（20/20 语法通过 + 20/20 执行通过 + 0 OS 副作用）**，Fuel P50 `14.0` / P95 `33.1` / Max `35`，延迟 P50 `1746.1 ms` / P95 `2614.2 ms`。
- [x] **Wave 1A/B/C 核心运行时、PTC 沙箱与 `jcc_s19` 卡带剥离**（`d664c11`、`19fa038`、`95a827a`）：落地 `TaskScopeGrantManager`、`PhysicalInputLeaseManager`、`ConfirmGate`（UI/实体键独占、严禁语音放行）、`CoreSafetyRuntime`、`protocol/lingpaw-protocol.v2.json`、纯 AST Tree-Walk `RestrictedPTCRunner` + `HostToolProxy`、L0–L3 `HotFrameRing`、`UnifiedEnvEventBus`、`PrefixLockedLedger`、`EnvironmentCartridge` 5 方法协议、`CartridgeRegistry` 与 `JccS19Cartridge`（15 模块迁移 + 一周期兼容垫片）。
- [x] **Wave 2A/B/C 三大核心能力落地**（`3edcd96`、`9ed8935`、`45ed5dc`）：落地 `WindowsDesktopCartridge`（可强杀 Job Object UIA 子进程、DPI V2 抓窗、仅 `idempotent_nav` 持租约单次指针回退、`side_effect_mutating` 严禁自动重试一律 `UNCERTAIN`、UAC 硬停与坐标命中测试拦截密码/敏感控件）、`AcpCodingCartridge`（ACP 协议协商、Job Object、并发管道、超时 auto-deny、只读 CLI 兜底）以及 `DualDecoupledOrchestrator` + `QwenAudioLiveAdapter` + `VoiceCancelGuard`。
- [x] **Wave 3A/B 与跨进程总装验证**（`b1feaa1`、`f05135d`、`2b74a54`）：落地 Electron v2 双窗舞台（`pet-stage` + `overlay-l2` 双重 `setContentProtection(true)` + 沙箱 + `lingpaw-asset://` `realpathSync` 校验 + OpenPet 11-GIF/16 凝视 + WebRTC 16k/24k 音频桥 + 高危确认卡）、Brain `/v2/control` + `/v2/audio` 双通道 WS 服务（100 帧音频洪峰下急停 `< 50 ms` 零阻塞、`SixClocksLogger` v3 与 `DASHSCOPE_API_KEY` 脱敏）、卡带无关总装 `core/runtime/v3_bootstrap.py` 及真实 Python↔Node 跨进程 E2E 测试（75/75 全绿，零孤儿进程）。

---

## 已完成（Phase 1 · M2–M3 感知管线、S19 规则快照与 `TurnDirective` 对局闭环引擎）

> **2026-12-22 外部复核**：v3.0 通用运行时方案已完成只读评审，结论为“暂不批准直接执行 Wave 0 封板与 Wave 1 全面开工”。主要阻塞项是 MVP 北极星是否切换、`manual`/语音放行与安全边界冲突、UIA 线程无法硬取消及异步 Invoke 自动重试副作用、Qwen Live 音频协议假设不成立；详见 [`handoffs/2026-12-22-v3-plan-review.md`](handoffs/2026-12-22-v3-plan-review.md)。本次未修改业务代码。

全离线质量门禁 100% 通过（Python `pytest` **137 passed 连续 2 次全绿**、`ruff` 0 告警、`mypy --strict` 32 文件 0 错；Electron `pnpm test` **10 passed**）：

- [x] **版本化 16:9 布局与 S19「棱彩音乐盛典」规则快照**（`profiles/jcc_16_9.json`、`profiles/jcc_s19_prism_music_rules_snapshot.json`、`lingpaw/perception/models.py`）：全量元数据头（`jcc/cn/S19_prism_music/2026-12/standard_match`）、归一化按钮/商店/备战席/4×7 六角棋盘/10 装备槽/3 选框与安全夹紧框、4 套 S19 核心阵容与 8 散件/10 基础成装配方、及确定性 `build_state_snapshot()` 目标签名桥接。
- [x] **路径 A 变化门控、安全锚点与混合多模态观测器**（`lingpaw/perception/change_gate.py`、`observer.py`）：`ChangeGate`（`320×180` 灰度 MAE + `150 ms` 防抖）、`SafeAnchorResolver`（兼容 `1920×1080` 与 `1920×1092`，动态锚点严格夹紧在白名单框内）、`HybridGameObserver`（`reasoning_effort: "none"` + JPEG `image_url` + `HARD_STOPPED` 敏感词硬覆盖 + `< 0.55` 低置信度 `PAUSED_UNKNOWN` 覆盖 + 消耗品/窃贼手套分类覆盖 + 密钥脱敏）。
- [x] **`TurnDirective` 规划器、本地规则引擎、四态核验与全流程编排**（`lingpaw/agent/{planner,rule_engine,verifier,match_loop}.py`）：`4.0s` 硬超时 + `pet_comment[:120]` 截断与确定性兜底；严格状态白名单、`t_rem <= 10s/4s` 动态剪枝、超人口安全撤回禁盲卖核心卡、消耗品/窃贼手套过滤、版本化 3 张自动合星；`FourStateVerifier` 与 `UncertainTracker` 严禁 `Uncertain` 下盲目重发扣费动作；`MatchOrchestrator` 100% 经 `BrainRuntime -> SingleConsumerActionExecutor -> IdempotentTouchGuard` 派发并落盘 `SixClocksLogger` JSONL，端到端离线回放覆盖 `AUTHORIZED -> END_SCREEN -> IDLE` 自动吊销授权与零续排。

---

## 已完成（Phase 1 · M1 协议契约、Brain WS 服务与 Electron 最小托管条）

Python + Electron 跨进程实连与双端门禁 100% 通过（Python `pytest` **110 passed**、`ruff` 0 告警、`mypy --strict` 23 文件 0 错；Electron `pnpm test` **10 passed**，Python↔Node 字节级 HMAC-SHA256 与实时 Loopback WS E2E 全绿）：

- [x] **单一真源 WebSocket 协议 v1**（`protocol/lingpaw-protocol.v1.json`）：JSON Schema Draft 2020-12，顶层信封与全部 11 类消息载荷均强制 `additionalProperties: false`；锁定 `hello` / `hello_ack` 双向 HMAC-SHA256 握手公式并向 `.gitignore` 加入 `runs/`。
- [x] **Python Brain Loopback 服务与 Six Clocks 日志**（`packages/brain/lingpaw/server/`）：`ws_server.py` 强制 Loopback 与双向 HMAC（非法关闭码 `4401`/`4403`），支持单局授权/急停/恢复与断连即时 `trigger_emergency_stop("ws_disconnected")`（配合 `2.5s` 心跳看门狗，断连或挂起均 `< 50 ms` 中止拖拽且残留触点 `= 0`）；`six_clocks.py` 逐动作脱敏落盘 `runs/<match_id>.jsonl`。
- [x] **Electron 最小托管控制条**（`apps/desktop-stage/`）：无框置顶控制条创建即启 `setContentProtection(true)` 防截屏自遮挡，严格 `contextIsolation: true` / `nodeIntegration: false` / `sandbox: true`；实现纯 JS 严格 Schema 校验与恒定时间 HMAC 客户端、授权一局/急停 STOP 按钮、`Escape` 快捷键及 `safety_alert` 告警横幅。

---

## 已完成（Phase 1 · M0-C 受控空白界面输入与释放验证）

完整实测数据、DLL 返回码契约与急停延迟统计已归档于唯一真源报告 [`docs/research/reports/m0c-input-safety-report.md`](../research/reports/m0c-input-safety-report.md)：

- [x] **MuMu 12 IPC 触控驱动与受控探针**（`lingpaw/drivers/mumu_ipc.py`、`m0c_touch_probe.py`）：落地 `MuMuIpcDriver(EmulatorDriver)`（1-based `nemu_input_event_finger_touch_down`/`up` + `post_drag_cooldown_s` 可校准旋钮）及挂载完整 M0-B 安全栈的受控探针（fail-closed 前台非游戏守卫拦截 `com.tencent.jkchess`/支付/未知包名，`finally` 无条件恢复 `pointer_location=0`）；离线门禁 `pytest` **101 passed**、`ruff`、`mypy --strict`（19 文件 0 错）全绿。
- [x] **实机受控界面 5 项门禁全通过**（`app.lawnchair`，`all_gates_passed=true`，已独立 ADB 复核 `pointer_location=0`）：
  - 未按下 `touch_up(1)` 原生返回 `rc=0`（`0.0763 ms`）；3 次非对称点击与 12 步拖拽均 `rc=0`、坐标方向正确（误差 `(1, 1) px`）且抬手零残留；
  - 5 轮拖拽中途急停：停机到释放 **Min `0.1516 ms` / P50 `0.1875 ms` / P95 `0.2931 ms` / Max `0.3120 ms`**（远低于 `< 50 ms` 目标），**急停后新增正常动作 `= 0`**、**残留活动触点 `= 0`**、排队动作 `10/10 CANCELLED`；
  - 长拖拽紧接点击 `0 ms` 与 `100 ms` 冷却均 `3/3` 命中，默认 `post_drag_cooldown_s=0.0`；敲定 **ADR-005 主驱动为 `MuMuIpcDriver`**。

---

## 已完成（Phase 1 · M0-B 最小安全机制离线验收）

全离线 Mock 驱动验证通过（零 MuMu DLL 触控调用），离线质量门禁 `pytest` **94 passed（连续 2 次全绿，零线程泄漏）**、`ruff` 0 告警、`mypy --strict` 17 文件 0 错：

- [x] **无锁优先 `StopSignal` 与单局授权令牌**（`lingpaw/safety/models.py`、`stop_signal.py`）：`trigger_stop()` 在进入 `_counter_lock` 前即无锁置位 `event` 并在锁内二次置位以消除并发 `reset_for_new_session()` 竞态；`SingleMatchGrantManager` 在 `END_SCREEN`/`IDLE`/`STOPPED`/`HARD_STOPPED` 自动吊销单局授权。
- [x] **独立 Win32 原生输入监听线程**（`lingpaw/safety/native_input_guard.py`）：专用 `HWND_MESSAGE` 线程注册 `WM_INPUT`（`RIDEV_INPUTSINK` 键鼠）并校验 `hDevice != 0`、累计相对位移 `> 6px`、单次 `Esc`/任意物理键/物理鼠标按键，配 `WM_TIMER` `GetCursorPos` 冗余校核与 x64 ctypes 结构体 ABI 校验。
- [x] **幂等触点守卫与单消费者原子限流执行器**（`lingpaw/safety/touch_guard.py`、`action_executor.py`）：`IdempotentTouchGuard` 幂等释放且不因首按失败污染 `active_contacts`，`release_all_active()` 独立于限流器并重试一次；`SingleConsumerActionExecutor` 在单一消费线程内原子执行 `<= 3次/1000ms`（`>= 340ms`）限流、派发前状态/目标/有效期/`> 150ms` 快照刷新复核及分段可中断触控（拖拽中途急停 `< 50 ms`、急停后新增正常动作 `= 0`、残留触点 `= 0`）。
- [x] **五单元线程隔离运行时骨架**（`lingpaw/runtime/five_unit_runtime.py`）：落地 `HeartbeatWatchdog`（默认 `2.5s`）、`NativeInputGuard`、`VisualPerceptionPool`、`AsyncPlanner` 与 `SingleConsumerActionExecutor` 的 `BrainRuntime` 编排，验证 4 条独立 OS 线程隔离与 AsyncIO 事件循环零阻塞。

---

## 已完成（Phase 1 · M0-A 纯只读环境与网关探针）

完整实测数据、兼容矩阵与偏差分析已归档于唯一真源报告 [`docs/research/reports/m0a-probe-report.md`](../research/reports/m0a-probe-report.md)：

- [x] **Python Brain 基础设施与离线门禁**：初始化 `packages/brain/`（`uv` + Pydantic v2 `TurnDirective` + `LingPawSettings` `SecretStr` + 全局 `SecretRedactingFilter`）及根 `.env.example`；`pytest`（27 passed）、`ruff`、`mypy --strict`（9 文件 0 错）全绿，全仓严格零触控/按键写入绑定。
- [x] **MuMu 12 只读 IPC 探针与 200 帧实机基准**：确认 `D:\MuMu\nx_main\sdk\external_renderer_ipc.dll`（x64，11 导出，4/4 只读符号齐全，无独立 `touch_move`）；实机《金铲铲之战》3D Vulkan 大厅 200 帧端到端抓帧+`RGBA->BGR`+垂直翻转 **P50 `11.80 ms` / P95 `14.24 ms`**（桌面静态 `1920×1080` 基线 P50 `9.02 ms`），ADB `screencap` 交叉验证 `flipped_rgb` 方向与通道正确。
- [x] **场景采样 CLI 与实机大厅样本**：`mumu_probe sample / sample-loop` 支持 10 类预设并已落盘真实「棱彩音乐盛典」大厅样本（gitignored `captures/m0a/`）；用户决策 M0-A 暂不手动开局采集其余 9 类局内样本，留待开局联调时顺带采集并结合 VLM/在线攻略补齐。
- [x] **本地 Magpie 网关 20 次兼容摸底 + 120 次流式压力测试**（`auto/deepseek-v4.1-flash`）：
  - **关键发现（网关参数差异）**：Magpie 忽略 DeepSeek 原生 `thinking: {"type": "disabled"}`（仍输出 `reasoning_content`，~9.29 s），须使用 OpenAI 标准 **`reasoning_effort: "none"`** 关闭思考（~196 completion tokens）；
  - **120 次串行流式压测**（`json_mode` + `reasoning_effort: "none"`）：HTTP `120/120`（100%）、**TTFT P50 `802 ms` / P95 `990 ms`**、**完整输出 P50 `1.57 s` / P95 `1.84 s` / P99 `2.27 s` / Max `3.89 s`**（满足 `< 3.5 s` 高分位与 `4.0 s` 超时预算）；严格 Schema `96/120`（80%），抽样失败项全部为 `pet_comment` 超 120 字符（M3 提示词收紧长度即可收敛）；`compat` 长 prompt（`>= 1024` tokens）实测命中 `83.9%–88.4%` 前缀缓存，`image_url` 真实大图透传与 `tool_calls` 均验证可用；
  - 本机 Magpie 另备有 `Qwen3 VL 8B Instruct`、`qwen3-vl-4b-instruct`（`VISION_FALLBACK_*` 暂未写入 `.env`）。
- [x] **实机环境待前置锁定项**：实测《金铲铲之战》运行时 MuMu 分辨率漂移至 `1920×1092 / DPI 273`（+12 px），须在 M2 ROI 标定前锁定固定 `1920×1080 / DPI 280`、关闭动态分辨率与键位提示 HUD、确认关闭“应用后台保活运行”。

---

## 已完成（Phase 0）

- [x] 完成 Phase 1 MVP 实施方案 **`v2.1` 二次复核定稿与 4 项终审收口**（落盘 [`docs/plans/phase1-mvp-plan.md`](../plans/phase1-mvp-plan.md)，闭环全部 `R01–R17` 评审项）
- [x] 完成 `docs/` 五子目录规范化重构（`memory/`、`specs/`、`adr/`、`plans/`、`research/`，见 [`docs/README.md`](../README.md)），同步对齐 [`DECISIONS.md`](../adr/DECISIONS.md)（ADR-001～008）与 [`VISION_AND_PRD.md`](../specs/VISION_AND_PRD.md)（单次 `Esc` + 单局授权）
- [x] 归档 v2.1 交叉评审纪要（[`handoffs/2026-12-17-v2.1-review-closure.md`](handoffs/2026-12-17-v2.1-review-closure.md)）及上游生态调研（[`research/ecosystem-research.md`](../research/ecosystem-research.md)）
- [x] 初始化 GitHub 公开仓库 `qianxi-00/LingPaw` 与 `main`、`dev`、`test`、`prod` 四分支

---

## M4A 初版实机复盘与 v2 架构改造方案（2026-12-18）

- [x] **M4A 初版实机复盘与视频/上游拆解归档**（[`docs/research/reports/m4a-postmortem-and-video-analysis.md`](../research/reports/m4a-postmortem-and-video-analysis.md)）：
  - **结论**：M4A 初版实机验收**未通过**（暂不合入 `dev`）。约 **95%** 为软件架构与代码缺陷，仅 ~5% 为模拟器触控参数（原视频 OpenAI Skydive 同样跑在 macOS + BlueStacks Air 安卓模拟器上）。
  - **核心实锤根因**：`verifier.py` 假阳性 `VERIFIED`（`carousel_move`/`collect_orb`/`inspect_point` 无条件盖章）、`15 ms` 亚帧点击与 `0 ms` 起手按住拖拽致 `0 / 13` 拖拽失败、错按端游 TFT 建模左侧 10 格装备栏、单步循环丢弃 75% 计划致 5 分钟 47 次调用仅 9 次有效、`UncertainTracker` 连锁自锁 3/4 备战回合、981 输出 token 膨胀与 FIFO 滑窗破坏 KV 缓存（88%→33%）、以及测试期宿主机鼠标移动反复误触发急停。
- [x] **v2 Step 0 基线、Step 1 核心实现与 Step 1.5 审查收口已合入 `dev`**（[`docs/plans/phase1-v2-dual-track-agent-plan.md`](../plans/phase1-v2-dual-track-agent-plan.md)、[`docs/adr/DECISIONS.md`](../adr/DECISIONS.md)）：
  - **门禁全绿**：Python `pytest` **165 passed（连续 2 次全绿，零抖动）**、`ruff` 0 告警、`mypy --strict` **38 文件 0 错**；Electron `pnpm test` **13 passed**；Python↔Node 协议校验与 `setContentProtection(true)` 沙箱审计通过，全部 `R-V2-01 ~ R-V2-12` 与 Step 1.5 审查项（2×5 装备抽屉坐标与 `item_slot` 防误触、`_fresh_obs_revision` 门控 `UNCERTAIN` 解锁与换位免停机、双侧外缘 `wing` 抗动画误熔断、冒烟脚本 `--orb-xy`/`--drag-coords`/`ensure_satchel_for_orb`、严格 `user/assistant` 交替前缀、`escape_hotkey` 动态透传）全部闭合。
  - **核心交付**：ADR-007（`--takeover-mode manual|strict` + Win32 `RegisterHotKey` `Ctrl+Shift+F12` / `Ctrl+Alt+Pause` 回退逃生热键）与 ADR-009（双轨异步 + 1–6 步批处理）；Unity 三段拖拽物理（`130/380/100ms`、`250ms` 穿装）+ `70ms` 点击 + `min_post_release_gap_s=0.13` + `WAIT` 零配额 + `LocalPreDispatchCheck`；无黑边 `1280×728` 标尺与 `4×7`/`B0..B8` 底座圆点 + 静态 `>1,200` tok S19 Prompt + 只增不删 `MatchPlaybookMemory`；`BatchTranslator`/`BatchRunner`（3 条硬拆批规则 + `satchel_open` 门控 + `y∈[250,460]` 选牌夹紧 + 法球越球/选秀切线提前量）、零假阳性 `BatchLedgerVerifier` + `SingleActionUncertainGuard`、`DirectMagpieStrategist` + 只读 `search_s19_guide`（`COMBAT` 前 `5s` 准入、离战 `task.cancel()`）、`v2_loop.py`、`m4_mechanics_smoke.py` 及 Electron `640×108` 实时思考胶囊控制条。

- [x] **v2 Step 1.6 上机前专项收口 + Hermetic 单测隔离已合入 `dev`（2026-12-22）**：
  - 闭环 7 项审查隐患（爆英雄法球 `bench_cnt`/`board_cnt` 核验与抽屉开关一致性、开包门禁校验、去双重法球越球偏移、`choice_upper` 4 选 1 避中缝与 `0.75s` 退场等待、零扣费防假阳性与混合批次残差归因、纯坐标穿装吸附槽中心与窃贼手套提示词对齐、可中断 `0.09s` 买牌采帧延迟与默认坐标告警）；
  - 新增 `packages/brain/tests/conftest.py`（默认隔离宿主机真实 `WM_INPUT` 与真实光标漂移，保留 `@pytest.mark.win32_live_input` / `LINGPAW_LIVE_WIN32_INPUT=1` 硬件 opt-in，零削弱生产代码），全离线门禁 `uv run pytest -q` **173 passed（连续 2 次全绿，Hermetic 零抖动）**、`ruff` 0 告警、`mypy --strict` 38 文件 0 错、Electron `pnpm test` **13 passed**。
- [x] **v3.0 外部交叉复核与 v3.1-revised 方案落盘（2026-12-22）**：
  - 归档外部复核纪要 [`handoffs/2026-12-22-v3-plan-review.md`](handoffs/2026-12-22-v3-plan-review.md)；
  - Owner 正式拍板修订 [`DECISIONS.md`](../adr/DECISIONS.md) 中 `ADR-002` 主航道方向并追加 `ADR-010 (Proposed)`；
  - 闭环全部 `R-V3-01 ~ R-V3-12` 审查项并落盘 [`docs/plans/phase2-v3-general-runtime-and-cartridge-plan.md`](../plans/phase2-v3-general-runtime-and-cartridge-plan.md)（独立可强杀 UIA 子进程、`PhysicalInputLease` + UI 专属高危确认、仅 `idempotent_nav` 允许单次指针回退、百炼 24kHz JSON 协议适配、Tree-Walk 预检/返回值消毒/影子模式与 Wave 0.5 前置探针）。

---

## 下一步执行计划（Alma `zongguan` 接棒 `feat/v42-p0-fixes` `62543c6` → 全仓门禁 + 双速异构复审 → 真机成对复测与 `ADR-013`/`ADR-014` 转正）

> **跨工具交接入口**：Orca 冻存基线、Slice 2 12 处实锤缺陷清单与首轮续跑命令已完整归档于 [`handoffs/2026-12-25-orca-to-alma-migration.md`](handoffs/2026-12-25-orca-to-alma-migration.md)；Alma 多 Agent 协作与双速异构复审规范见 [`docs/workflow/ALMA_COLLAB_PROTOCOL.md`](../workflow/ALMA_COLLAB_PROTOCOL.md)。

1. **`v4.2 Wave 1` 门禁验收与双速异构复审（`62543c6` → `95880cc` 快轨已闭环，慢轨后台深审与真机复测进行中）**：
   - [x] **本地双跑门禁（`95880cc` 裸默认 `$env:TEMP` 全绿，已完成）**：Python `pytest -q` ×2 `1314 passed, 3 skipped`、`ruff check .` `All checks passed!`、`mypy --strict lingpaw` `129 source files` 0 错、Electron `pnpm test` ×2 `80 passed, 0 failed`、零游戏词 `rg` `ZERO_GAME_WORDS_OK`、`git diff --check` exit 0，真实输出已回填本文件；
   - [x] **快轨同步复审（已完成闭环）**：本机 `kimi`（`claude --model auto/kimi-k3.2-flash --effort high`，军团 `op_e338d7920c`）核验 `62543c6` 对 Slice 2 全部 12 处缺陷的修补与回归测试，并追加闭环修补 `95880cc`（终态 `thought_pill` P1 竞态、`v3_bootstrap.py` 取消语义与关停排空、`test_s2_04` 限流槽竞争回滚单测、`conftest.py` 裸 `TEMP` 隔离回退）；
   - [ ] **慢轨后台异步深审（进行中）**：推送全绿分支后，正后台并行派双路远程 `winbox codex`（`group/xingchi-loop` + `ultra`）执行 Slice 1（编排/视觉）与 Slice 2（安全生命周期复验）只读深审，实锤问题写 GitHub Issues（`codex-audit` + `p0/p1/p2`）；
   - [ ] **主线真机复测（进行中）**：主线同步热启动 Brain + Electron（`LINGPAW_STAGE_ALLOW_CAPTURE=1`、`Affinity=0x0`，ToDesk 可见）进入《腾讯斗地主》真机复测。
2. **三款游戏真机渐进实战闭环验收（审阅 `captures/live_desktop/<run_id>/review.md` 分阶段耗时与失误清单）**：
   - **第一关（优先攻克）— 微信小程序《腾讯斗地主》**：实战 `>= 2` 局，验证单脑基线时延、`S*`/`B*` 符号直点与残局 1–2 项检测、对手回合 `wait_screen` 不再死等 10s、`finish` 单局原子结算无幽灵 `heartbeat_timeout` 及 `Ctrl+F12` `<50 ms` 无残留急停；
   - **第二关（零改动横向验证）— 《天天象棋 / 腾讯象棋》**：验证 `GridLatticeDetector` `9×10` 交点、`LocalOcrBridge` 棋子识别与 `act(grid=...)` 0 偏移落子、`python_calc`/自建 `analyzer.py` 规则遵从；
   - **第三关（零改动横向验证）— 五子棋客户端**：验证 `15×15` 交点与黑白子聚类、`act(grid="H8")` 0 偏移落子、自建 `analyzer.py` 攻防响应；
   - 验收通过后归档脱敏报告并将 `ADR-013` / `ADR-014` 升格为 `Accepted`，按计划在通用 Agent 跑通金铲铲后清理冻结的 `cartridges/jcc_s19/`。
3. **Wave 2（后续迭代）与可选并行项**：追加式结构化事件账本、固定工具契约保 KV 缓存、算子结构化候选与版本化发布、死代码清理与三游戏同帧对照基准；可选并行 `V3-03`（实测阿里云北京单 Key `/api-ws/v1/realtime` 对 `session.update` 携带 `tools` 的兼容性）。
