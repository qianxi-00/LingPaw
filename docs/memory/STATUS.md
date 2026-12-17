# LingPaw 项目实时状态（STATUS）

> **维护铁律**：每次会话开工第一顺位先读本文件；每完成一个里程碑、新增权威文件或敲定关键决策，必须先更新本文件再结束交接。

- **最后更新**：2026-12-17
- **当前阶段**：`Phase 1 · M2–M3 完成（进入 M4A 首局闭环预检与联调）`
- **当前活跃分支**：`feat/m4a-live-match`（M0-A / M0-B / M0-C / M1 / M2–M3 均已合入 `dev`；远程：`https://github.com/qianxi-00/LingPaw`）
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

## 下一步执行计划（按 [`docs/plans/phase1-mvp-plan.md`](../plans/phase1-mvp-plan.md) §6 推进）

已完成 M0-A / M0-B / M0-C / M1 / M2–M3 并合入 `dev`，进入 **M4A**：

1. **M4A · 首局闭环只读预检与实机联调（下一步）**：加固 `match_loop.py` 实机运行遥测与 CLI 单局心跳保活（保持 `--with-ws` 严格 `2.5s` 看门狗与 `NativeInputGuard` 100% 布防），先执行零触控 `--preflight` 实机大厅观测校准，随后在人工显式单局授权下完成首局完整闭环。
2. **M4B · 连续 5 局独立授权初步稳定性验收**：每局独立人工授权触发，逐局披露 `Six Clocks` 耗时分布、网关真实账单与安全门禁指标。
