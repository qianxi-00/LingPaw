# LingPaw 项目实时状态（STATUS）

> **维护铁律**：每次会话开工第一顺位先读本文件；每完成一个里程碑、新增权威文件或敲定关键决策，必须先更新本文件再结束交接。

- **最后更新**：2026-12-18
- **当前阶段**：`Phase 1 · v2 Step 1 + Step 1.5 离线核心实现与审查收口已合入 dev → 进入 Step 2（2 分钟上机手脚物理冒烟）`
- **当前活跃分支**：`dev`（已合入 `feat/v2-dual-track-batch-agent` 并推送至 `origin/dev`，已清理全部旧 `feat/*` 分支与废弃 v1 实验分支 `feat/m4a-live-match`；远程：`https://github.com/qianxi-00/LingPaw`）
- **目标对局版本与模式**：国服《金铲铲之战》（`com.tencent.jkchess`）**「棱彩音乐盛典」（2026-12-03 开启 / S19 Prismatic Tour）— 匹配 · 标准匹配**
- **阶段目标（MVP 北极星）**：Windows 10/11 + MuMu 模拟器 12 下，在单局显式人工授权前提下，LingPaw 安全受控、低成本独立打完《金铲铲之战》完整对局并挂载基础陪伴/急停舞台。

---

## 已完成（Phase 1 · M2–M3 感知管线、S19 规则快照与 `TurnDirective` 对局闭环引擎）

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

---

## 下一步执行计划（按 [`docs/plans/phase1-v2-dual-track-agent-plan.md`](../plans/phase1-v2-dual-track-agent-plan.md) §7 推进）

1. **Step 2 · 2 分钟上机「手脚物理冒烟」（下一步）**：运行 `lingpaw/drivers/m4_mechanics_smoke.py`（挂载完整安全执行器与 `manual` 按钮/`Ctrl+Shift+F12` 逃生热键），在实机前 2 分钟逐项实证 `buy_xp repeat=4`、拖拽上阵、展开装备包悬停穿装、越球偏移捡法球与 3/4/5 选 1 上半区点击 100% 生效且假 `VERIFIED = 0`，归档 `m4a-mechanics-smoke-report.md`。
2. **Step 3 · M4A 正式首局端到端闭环**：启动 Brain WS + Electron 实时思考胶囊条，经人工点击「授权一局」打完一整把 S19 标准匹配并自动吊销授权归回 `Idle`，达成门禁后归档 `m4a-v2-first-match-report.md`。
