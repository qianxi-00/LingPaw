# 架构决策日志（ADR）

记录 LingPaw 的关键技术与产品决策，避免跨会话遗忘背景或重复争论。状态分为：`Accepted`（已定）、`Proposed`（待确认）、`Deferred`（延后评审）、`Superseded`（已替代）。

---

## ADR-001：项目命名、公开 MIT 仓库与四分支模型
- **状态**：`Accepted`（2026-12-17）
- **决策**：仓库名为 `qianxi-00/LingPaw`（公开，MIT License）；固定四分支 `main`（对外门面与发布说明）、`dev`（默认开发分支）、`test`（集成测试）、`prod`（生产发布）。
- **依据**：对齐个人 Git 工作流规范，确保 `main` 始终干净可读，所有 Agent 开发活动隔离在 `dev` 及由 `dev` 派生的特性分支上。

## ADR-002：Windows-First 与 MVP 主航道演进（2026-12-22 经 Owner 确认修订）
- **状态**：`Accepted (Amended 2026-12-22)`
- **原始决策（2026-12-17）**：前期只做 Windows 10/11 端；将“在安卓模拟器中受控独立打完一整把《金铲铲之战》”作为首个可量化验证的 MVP 里程碑，优先安全可控、低成本与快速闭环，暂不并行开发 macOS/Linux 与《炉石传说》适配器。
- **2026-12-22 正式修订（Owner 拍板）**：继续坚持 Windows-First，但正式确认 LingPaw 并非针对单一游戏的脚本工具——主航道由《金铲铲之战》单游戏闭环调整为 **通用桌面具身 AI 伙伴（`windows_desktop` + `acp_coding` + 全双工语音/OpenPet）优先**。《金铲铲之战》S19（截至 v2 Step 1.6 已完成离线静态校验与 Hermetic 回归单测入库 `dev`，M4A 实机 Step 2/3 尚未运行）正式降级为可插拔游戏卡带 `cartridges/jcc_s19/`，待具备真机条件时再按既有冒烟/首局门禁补验。
- **依据**：Phase 1 M0–M3 与 v2 已充分验证安全底座、急停延迟与双轨批处理模式，但继续深挖单一赛季像素特判偏离 [`../specs/VISION_AND_PRD.md`](../specs/VISION_AND_PRD.md) 的通用具身伙伴愿景；显式修订北极星后，可在 `core/` 与 `cartridges/` 边界下集中资源打穿高价值通用桌面与编码协同场景。

## ADR-003：MIT 开源许可证防火墙
- **状态**：`Accepted`（2026-12-17）
- **决策**：主仓库坚持 100% MIT 协议。严禁在仓库内打包 Live2D Cubism Core、Spine 运行时、CC-BY-4.0 / AGPL 模型权重（如 OmniParser 默认权重）、模拟器私有 DLL 或未授权美术素材；非 MIT 运行时/工具（如 LGPL-3.0 的 `MaaFramework`）若采用，须严格通过独立动态库/外部进程/插件边界调用。
- **依据**：规避许可证传染和专有 SDK 分发合规风险（详见 [`../research/ecosystem-research.md`](../research/ecosystem-research.md)）。

---

## ADR-004：Phase 1 架构分层与五单元线程隔离（Python Brain + Electron Stage）
- **状态**：`Accepted`（2026-12-17，经 v2.1 二次复核批准）
- **背景**：前期评估了全栈 Electron + 自研 Rust `napi-rs` 与 Python Sidecar + Electron 两种路线。本机未安装 Rust 工具链，且 MVP 首要目标是在 Windows 安卓模拟器上安全、快速跑通《金铲铲之战》完整对局。
- **决策**：
  1. **大脑与游戏引擎（Python `uv` + FastAPI / WebSocket Sidecar）**：负责模拟器抓帧与后台触控、独立原生输入接管监听、单消费者安全执行队列、本地 ROI 裁剪 + 中文 OCR（`RapidOCR`）、赛季规则快照查表、LLM 路由与观测驱动状态机。
  2. **进程内五单元线程隔离（防阻塞急停）**：严格隔离 `AsyncIO 通信线程`、`独立原生输入监听线程`（`WM_INPUT` Raw Input / 专用轻量钩子）、`视觉感知工作线程池`、`异步规划器` 与 `唯一动作执行线程`，严禁同步 DLL、分段拖拽或 OCR 阻塞通信与急停回路。
  3. **桌宠与标注覆盖层（Electron）**：M1 先交付最小托管控制条（含 `setContentProtection(true)`、单局授权钮、急停钮），M6 扩展完整透明桌宠窗、`lingpaw-asset://` 沙箱资源协议与 L2 战术涂鸦层。

## ADR-005：安卓模拟器首选 MuMu 12（主触控驱动已由 M0-C 实测锁定为 `MuMuIpcDriver`）
- **状态**：`Accepted (MuMuIpcDriver Verified Primary by M0-C)`（2026-12-17）
- **决策**：
  - 首选 **MuMu 模拟器 12**（默认基准 **`1920×1080` 16:9 横屏 / DPI 280**，归一化 ROI 兼容任意 16:9；开启 ADB，关闭“应用后台保活运行”），采用后台触控避免持续抢占宿主机物理鼠标。
  - 经 **M0-C 实机受控界面验收**（[`m0c-input-safety-report.md`](../research/reports/m0c-input-safety-report.md)）：`MuMuIpcDriver`（`external_renderer_ipc.dll` 1-based `finger_touch_down`/`up`）原生 0-幂等（未按下 `touch_up` 返回 `rc=0`）、点击/12 步拖拽误差 `(1, 1) px` 且方向准确、5 轮拖拽中途急停延迟 P50 `0.19 ms` / Max `0.31 ms`（急停后新增动作 `= 0`、残留触点 `= 0`）、`0 ms` 拖拽后冷却无丢点，正式锁定为 Phase 1 主驱动（仍保留 `EmulatorDriver` 接口抽象供后续 `scrcpy`/`adbutils` 兜底扩展）。

## ADR-006：模型分层与 `TurnDirective` 回合战术意图机制
- **状态**：`Accepted (Gateway Parameters Subject to M0-A Probe)`（2026-12-17）
- **决策**：
  - **视觉结构化层（本地零 API 成本）**：路径 A 采用 `ChangeGate` + ROI 切片 + `RapidOCR` + 模板匹配输出结构化快照。
  - **战略/战术职责切分（`TurnDirective`）**：LLM（默认走本地网关 `deepseek-v4.1-flash`，同网关支持 Fast/Deep 双档路由）常规每备战回合调用 1–2 次生成回合级 `TurnDirective`（目标棋子、保底金币线、目标等级、站位与穿装意图）及海克斯/转阵抉择；**高频商店刷新、识牌命中判断、前置合法性校验与四态反馈核验（`Verified/Rejected/Uncertain/Cancelled`）全部由本地确定性规则引擎闭环执行**。
  - **网关能力门禁**：图片透传（`image_url`）、原生 `tool_calls`、`thinking` 开关与真实生成延迟分布以 `M0-A` 探针实测报告为准。

## ADR-007：分模式停机与无干扰逃生热键策略（`--takeover-mode manual|strict`）
- **状态**：`Accepted`（2026-12-18，由 M4A 实机联调与 v2.0 交叉评审批准升级）
- **背景**：M4A 实机验证表明，在开发/测试联调阶段启用全局鼠标位移（`> 6px`）与普通按键拦截会因用户在宿主机看日志、聊天或办公而反复误触发急停；但放宽全局鼠标拦截后，仍必须保留不依赖前端渲染进程存活的进程内原生急停逃生通道。
- **决策**：引入 `--takeover-mode manual|strict` 双模式停机开关，完整保留单消费者限流、`IdempotentTouchGuard`、`HARD_STOPPED` 与单局授权红线：
  1. **`manual`（测试期默认）**：关闭宿主机全局鼠标位移与普通键盘误停，由 4 重独立硬急停源兜底——Electron 悬浮条显式红色 **「停止 STOP」** 按钮、Python Brain 独立 Win32 消息泵线程通过 `RegisterHotKey` 注册的全局逃生热键 **`Ctrl+Shift+F12`**（占用时自动回退 **`Ctrl+Alt+Pause`** 并告警，`< 1 ms` 无锁直达 `StopSignal`）、`2.5 s` WebSocket 心跳/断连看门狗、以及支付/商城/分解 `HARD_STOPPED`。
  2. **`strict`**：完整保留 M0-B 验收通过的 Win32 `WM_INPUT` 全局单次 `Esc`、任意物理按键与物理鼠标位移 `> 6px` 立即停机还权策略。

## ADR-008：单局显式人工授权生命周期与派发前临门状态复核
- **状态**：`Accepted`（2026-12-17）
- **决策**：
  1. **单局授权边界**：每次人工授权仅签发覆盖 **1 局** 的 `SingleMatchGrant` 令牌；对局到达 `EndScreen` 返回大厅或中途触发人工接管停机后，立即清除令牌退回 `Idle`，严禁无人值守无限自动续排。
  2. **派发前临门复核（Pre-Dispatch Re-verification）**：单消费者执行队列在滚动限流等待结束后、真正调用触控驱动前，除复核 `session_counter` 外，必须同时校验动作过期时间 `expires_at_monotonic`、最新观测快照阶段 `expected_phase` 与局部 `target_identity`，防止模型推理窗口期内弹出新界面导致过期动作误触。

## ADR-009：Phase 1 v2 双轨异步 + 1–6 步批处理 Agent 架构
- **状态**：`Accepted`（2026-12-18，详见 [`../plans/phase1-v2-dual-track-agent-plan.md`](../plans/phase1-v2-dual-track-agent-plan.md) `v2.0`）
- **背景**：M4A 初版实机复盘证实（[`../research/reports/m4a-postmortem-and-video-analysis.md`](../research/reports/m4a-postmortem-and-video-analysis.md)），单动作同步循环丢弃 75% 计划、假阳性 `VERIFIED`、`0/13` 拖拽失败（`0 ms` 起手按住 + `15 ms` 亚帧点击 + 错按端游左侧装备栏建模）及 `981` token 输出膨胀与 FIFO 缓存失效是性能与决策失灵的 ~95% 根因。
- **决策**：
  1. **前台快轨 `observe` + `act(plan)` 批处理**：无黑边 `1280×728` + `0..1000` 标尺 + 校准 `4×7`/`B0..B8` 底座圆点叠加；紧凑黄金子集 JSON（~180–230 tok）配合静态 `>= 1,100` tok S19 System Prompt 与只增不删 `MatchPlaybookMemory` 保活 KV 前缀缓存；执行 3 条硬拆批规则（Barrier Ops / 买牌与上阵分离 / `satchel_open` 门控）、Unity 三段拖拽物理 + `min_post_release_gap_s=0.13` 抬手间隙 + 批内 `LocalPreDispatchCheck`。
  2. **零假阳性 `BatchLedgerVerifier`**：彻底移除无条件 `VERIFIED` 兜底，步间用商店费用框 HSV 饱和度/边缘骤降抗舞台光效，批尾以累计 `ΣΔgold` 对齐逐条归因并区分跨回合发钱跳变；单动作 `SingleActionUncertainGuard` 禁盲目重发同一笔扣费操作但不锁死整回合。
  3. **后台慢思考轨 `StrategistBackend` 抽象**：定义 2 方法协议（`analyze_combat` / `close`），v2.0 落地 `DirectMagpieStrategist`（`COMBAT` 前 `5 s` 准入、`14 s` 硬超时、离开 `COMBAT` 立即 `task.cancel()`，挂载只读 `search_s19_guide` + `CompGuideSanitizer`），为后续 v2.1 插拔 Codex/Claude Code CLI 或本地 MCP Server 保留零重构扩展位。

## ADR-010：v3.1 通用前后台具身底座收敛、纯 Python AST Tree-Walk PTC、独立 UIA 子进程与音控双通道协议
- **状态**：`Proposed`（2026-12-22，已吸收外部复核 `R-V3-01 ~ R-V3-12`，待终审通过并完成 Wave 0.5 探针后转 `Accepted`；详见 [`../plans/phase2-v3-general-runtime-and-cartridge-plan.md`](../plans/phase2-v3-general-runtime-and-cartridge-plan.md)）
- **背景**：截至 v2 Step 1.6，`perception` 与 `agent` 核心模块已沉淀约 40% 的《金铲铲之战》S19 单赛季耦合逻辑；随着 `ADR-002` 正式将主航道调整为通用桌面具身伙伴，需要将通用安全/运行时/视觉/编排内核提纯为 `core/` 并与具体环境卡带物理隔离，同时闭环外部复核定位的 UIA 线程硬超时、异步 `Invoke()` 副作用重试、物理指针与 `manual` 冲突、语音放行风险以及百炼 `qwen-audio-3.1-live` 24kHz JSON 协议差异。
- **决策**：
  1. **内核与卡带物理隔离**：将安全执行器、五单元运行时、分级视觉环、PTC 解释器与双工编排器抽入 `lingpaw/core/`，硬门禁要求 `rg -i "jcc|hextech|satchel|carousel|金铲铲|海克斯" packages/brain/lingpaw/core/` 命中为 **0**；《金铲铲之战》S19 全量下沉至 `lingpaw/cartridges/jcc_s19/`（保留 `SingleMatchGrant` 单局吊销与 1 个周期的兼容垫片）。
  2. **零 `exec()` 纯 Python AST Tree-Walk PTC**：禁用 `exec()`/`eval()`/`compile()`/`Try`/`While`/幂运算/`_` 属性/复杂 f-string；增加 `<=8KB`/`<=300` 节点/`<=8` 深度预检、`ctx.*` 返回值有界 JSON 原语深拷贝消毒、`ToolResult`/`FatalPolicyError`/`StopAbortedError` 三层模型与 `ctx.wait_until_control` 原语；先通过 Wave 0.5 影子模式校准 `fuel` 单位与语法成功率。
  3. **独立可强杀 UIA 子进程与分级副作用回退**：Windows UIA 放入带 **Win32 Job Object（`KILL_ON_JOB_CLOSE`）** 的独立 MTA COM 辅助子进程（`250ms` 软超时降级 / `600ms` 硬强杀重启）；明确区分 `idempotent_nav`（仅此类允许最多 1 次指针回退）与 `side_effect_mutating`（无变化一律进 `UNCERTAIN`，严禁自动重试或补点）；双端启用 Per-Monitor DPI Awareness V2 并以目标窗口 `ClientRect` 物理像素为基准。
  4. **物理指针租约与 UI 专属高危确认**：后台 UIA 允许 `manual` 模式，但任何物理指针/键盘注入必须自动持有短期 `PhysicalInputLease`（动态激活 `strict` 鼠标 `>6px`/键盘接管）；高危操作 Preview-and-Commit 确认严禁语音单独放行，`confirm_decision.source` 仅限 `"ui_click" | "physical_key"` 且附带一次性 `confirm_id` + 过期时间 + 原子消费锁。
  5. **双解耦语音、ACP 诚实边界与音控物理双通道**：新建 `protocol/lingpaw-protocol.v2.json` 物理拆分 `/v2/control`（HMAC JSON Schema）与 `/v2/audio`（HMAC 二进制帧且帧头带 `sample_rate_hz`，支持上行 16kHz / 下行 24kHz）；`QwenAudioLiveAdapter` 按百炼官方 Workspace WSS + JSON 事件 + 24kHz 下行规范实现并受 Wave 0.5 实测探针门控（语音半途抢跑延至 v3.2）；`acp_coding` 优先接入单个标准 ACP 适配器（版本协商 + Job Object + 不可逆审批超时 auto-deny），CLI `stream-json` 兜底仅限只读/预授权分析且明确 `workspace_scoped` 非 OS 沙箱。

## ADR-011：v3.3 通用桌面异步快慢双脑运行时、单一 `0..1000` 内容区等比留白坐标契约与 `windows_desktop/` 隔离门禁
- **状态**：`Proposed`（2026-12-24；**明确注明以 `ADR-010 (Proposed)` 为底座经 Owner 确认推进**；已闭环 Claude Code `max` 4 P0 / 8 P1 / 6 P2 独立源码交叉复核并签发 [`../plans/phase2-v3-dual-brain-desktop-loop-plan.md`](../plans/phase2-v3-dual-brain-desktop-loop-plan.md) `v3.3-final`，待 Stage 2 真机验收与多屏补验后分别评估与 `ADR-010` 同步转 `Accepted`）
- **背景**：初版纯视觉桌面循环 `live_runner.py` 在 41 步无 UIA 纯画布应用中暴露出非操作态盲点污染（`DB-01`）、已选态视盲反向取消（`DB-02`）、`pixel`/`0..1000` 双坐标系提示词矛盾（`DB-03`）、短窗口失忆与单快模型认知过载（`DB-04`）及等待期空转轮询 VLM（`DB-05`，精确基线 `wait_ms>0 = 13/41`、`noop = 14/41`）5 项通用架构缺陷；2026-12-24 独立源码复核又定位出账本 `user/user` 连撞、坐标域二义、`ToolResult` 非中断反噬、门禁 fail-open、门控漏屏蔽 1Hz 秒表与 `wait_until_change` 触发 `ptc_tool_timeout` 等阻断项（详见 [`../memory/handoffs/2026-12-24-v3.2-claude-review-and-v3.3-final.md`](../memory/handoffs/2026-12-24-v3.2-claude-review-and-v3.3-final.md)）。
- **决策**：
  1. **通用桌面异步快慢双脑架构**：前台 System 1（`FastVisualActor`，`max_tokens=2000` + `parse_json_reply` 容错 + 严格 fail-closed `Host Interaction-Ready Gate` 与 `dismiss_modal` 单击上限）负责实时状态核实与闭环 PTC 执行；后台 System 2（`AsyncStrategicAdvisor`，严格只读，禁止持有 `driver`/`grant`/`lease`/`core_runtime`/`capturer`）消费不可变 `TriggerSnapshot`（无网格高清原图 + 只读客观账本快照），按 `source_captured_at_mono` 计 TTL（默认 `20s`，`idle_window_entered` `high` 收紧 `12s`），过期直接丢弃不注入，采用单飞优先级 `recovery_needed(3) > idle/session_start(2) > cadence(1)` 与 `recovery_min_interval_s=2.5`（覆写 `6.0`），并经 `loop.call_soon_threadsafe` 取消与 `advisor.aclose() -> httpx -> core_runtime.stop()` 顺序回收。
  2. **严格交替前缀账本与区分式零缓存降级**：`PrefixLockedLedger` 新增 `system_prompt_override`（完整替换不含 `_SIGNATURES`）、`user_anchor`（开启严格交替）与 `auto_compact_header=False`；`append_turn(assistant_summary, env_receipt)` 成对落账并由 `build_request_messages()` 将末尾 `user` 与当前帧合并为单条末尾 `user` 消息（零 `user/user`，`self.messages` 保持纯 `str` 无 `image_url`）；`record_gateway_usage()` 严格区分 `cached_tokens is None` 与显式 `0`，仅连续 `>=3` 次显式 `0` 才切确定性双层纯文本降级（`<=600 tok`）。
  3. **单一 `0..1000` 内容区等比标尺坐标契约**：永久废弃模型侧 `pixel` 模式，统一仅向模型暴露内容区 `0..1000` 归一化整数标尺；`LetterboxCanvas` 等比防拉伸、内部统一 `round(n*(W-1)/1000)` 映射与 `compute_roi_mae` `0px` 对齐且严格界定于 `[left, right-1] × [top, bottom-1]`（不改共享 `capture.norm_to_physical_xy`）。经 **Stage 0 干净无损 PNG 实测（2026-12-24，32 次真实 Magpie `auto/kimi-k3.2-flash`）**，锁定默认 **`1280` 等比无留白 `0..1000` 标尺（`desktop_canvas_size=1280`、`desktop_pad_to_square=False`：`px_mean=1.06 px` vs `1280_letterbox` `67.96 px` / `1000_letterbox` `112.38 px`，省 `24.5%` token）**，同时保留 `pad_to_square=True`（死区零网格线、标签画内容区内沿）兼容选项；`test_v3_windows_desktop.py` 显式更新 1 个废弃 `pixel` 用例。
  4. **零改动沙箱下的批内熔断、纯内存双通道门控与可中断接管（选项 A）**：不改共享 `HostToolProxy`/`RestrictedPTCRunner` 异常模型，在 `live_runner.py` 闭包维护 `batch_state` + `abort_writes`（越界/遮挡/几何或标题漂移返 `ToolResult(ok=False, code=...)` 并熔断，`_do_roi_changed` 固定纯 `bool`，`ctx.wait_until_change` 内设 `max_wall_time_s - 0.20` 预算防全局 `ptc_tool_timeout`，统一 `ctx.wait_ms`）；`VisualIdleGate` 为纯内存 `64×36` 双通道状态机（`20` 帧/`4.0s` 跨步滑窗 + `10` 帧/`2.0s` 恢复 + 面积分级防抖，外部统一经 `capture_lock` 与 `encode_jpeg=False` 调用，不喂心跳）；接管模式保持 `--takeover-mode manual|strict` 默认 **`manual`**（对齐 `ADR-007`：非点击期全局逃生热键 + `heartbeat_timeout_s=35.0` 主循环进度监督 + 支付/购买/UAC 硬停；物理点击 `PhysicalInputLease` + `0.30s` 尾窗自动激活 `strict` `<50ms` 接管），并为 `Win32SendInputDriver` 增补 `stop_event` 可中断按压。
  5. **扩展 `windows_desktop/` 零游戏词隔离门禁**：将 `ADR-010` 第 1 条的静态扫描边界扩展覆盖 `packages/brain/lingpaw/cartridges/windows_desktop/`，门禁 `rg -i "doudizhu|斗地主|地主|王炸|欢乐豆|jcc|hextech|satchel|carousel|金铲铲|海克斯" packages/brain/lingpaw/core packages/brain/lingpaw/cartridges/windows_desktop` 必须 **0 命中**。
  6. **副作用诚实取舍声明**：为避免无人值守桌面会话因阻塞式确认弹窗挂起，普通 `pointer_click` 维持 `idempotent_nav` 不强接阻塞 `ConfirmGate`，全部支付/购买/转账/确认订单类高危敏感动作（扫描 `screen_summary`/`thought`/`preselected_items` 与实时 `frame.geometry.title`）一律触发硬停交人兜底。

## ADR-012：回归桌宠陪伴主航道 + 专精游戏卡带分层（`doudizhu` / `jcc_s19`）与通用办公可选外挂 DeskDive MCP
- **状态**：`Superseded by ADR-013`（2026-12-24；原决策因转向斗地主硬编码模板与死规则求解器，经 Owner 4 轮 `/grill-me` 复盘后正式废止，保留此条目仅作历史溯源）
- **背景**：2026-12-24 实机验证证实，仅靠轻量多模态 Flash VLM（`deepseek-v4.1-flash` / `kimi-k3.2-flash`）以纯通用视觉方式硬扛实时博弈存在固有空间/大小推理上限；同时对 `saadkamal/opensky` (`v0.9.12`)、`lymvista/DeskDive` (`v0.5.0`)、`Valen-Team/open-skydive` (`v0.6.4`)、`walidboulanouar/freefall` (`v0.3.1`) 的源码核验证实，4 款项目均面向静态 UIA 短办公任务，无法直接打通动态非 UIA 游戏（无拖拽 / 1 轮 1 击 / 动画触发 `StalePlan` / 拦截重复点击与中文“购买” / 缺失 MuMu IPC 后台通道）。
- **原决策（已被 `ADR-013` 替代）**：
  1. **三层清晰分工（Windows-Only 聚焦）**：
     - **桌宠陪伴舞台（`apps/desktop-stage/`）**：作为灵爪核心差异化体验，围绕 OpenPet 11-GIF（16 向凝视 + 气泡吐槽 + 策略胶囊）、L0–L3 共玩、L2 透明涂鸦指引与已实测通过的北京单 Key `Qwen-Realtime` 持续迭代。
     - **底层执行层（游戏自控 + 办公可选外挂）**：游戏高频通道继续复用灵爪现有 `MuMuIpcDriver`（11.8ms 抓帧 / 0.19ms 急停）与 DPI V2 `PrintWindow + SendInput + WM_INPUT` 底座（定向吸收 Freefall 拖拽急停回退起点与 DeskDive 3 像素防自截屏自检 / `MotionRing` 抗抖）；后续常规日常办公 Computer Use 可选以独立外部进程挂载已签名 `deskdive.exe mcp --headless`，不重复造办公轮子。
     - **专精游戏卡带层（严格物理隔离于 `core/` 与 `windows_desktop/`）**：
       - **短期目标 1**：落地 `packages/brain/lingpaw/cartridges/doudizhu/`（本地确定性 CV/模板读盘 + 读取顶部游戏自带记牌器 + 本地规则/DP 博弈求解器 + 防反选点击执行 + `小小月薪喵` 实时伴随解说），目标智力碾压普通人类且毫秒级零失误操作；
       - **短期目标 2**：紧接激活已有 85% 代码的 `packages/brain/lingpaw/cartridges/jcc_s19/`（Step 2 2 分钟 MuMu 物理冒烟 → Step 3 吃鸡闭环与桌宠策略胶囊融合）。
  2. **保持零游戏词隔离红线**：`packages/brain/lingpaw/core/` 与 `packages/brain/lingpaw/cartridges/windows_desktop/` 保持 100% 零游戏词隔离，所有斗地主与金铲铲专属感知/策略严格封装在各自卡带目录内。

## ADR-013：v4.0 纯通用零样本统一推理主脑、四层本地伙伴记忆、`Ctrl+F12` 纯按键急停与右下角紧凑桌宠
- **状态**：`Proposed`（2026-12-24，经 Owner 4 轮 `/grill-me` 拍板定稿并完成 **Claude Code `max` 独立源码交叉复审 6 P0 / 11 P1 / 9 P2 全量闭环**，升版至 [`../plans/phase3-v4-general-agent-memory-stage-plan.md`](../plans/phase3-v4-general-agent-memory-stage-plan.md) `v4.0-final`；默认推理档位、视觉帧数、限流参数及终局原子结算已由下方 `ADR-014` 及 `v4.2 Wave 1`（2026-12-25）进一步校准修订；待成对真机验收后转 `Accepted`）
- **修订与替代关系**：**`Supersedes ADR-012`；`Amends ADR-007`（主热键 `Ctrl+Shift+F12 -> Ctrl+F12` 与 manual 源清单）；`Amends ADR-010 clause 4`（取消物理租约默认强切 `strict` 鼠标位移接管，改为纯按键急停 + 租约围栏）；`Amends ADR-011 clause 1 & 4`（退役滞后异步战术副脑 `AsyncStrategicAdvisor` 收敛为单统一强推理主脑，取消物理租约自动切 `strict`）**。
- **背景**：复盘证实，此前通用桌面 Agent 在实机博弈中表现受限并非因为缺少游戏硬编码规则，而是被工程实现人为束缚了智力与交互：默认跑浅思考 `reasoning_effort="auto"` 且 `max_tokens=2000` 截断推理链、上下文观察/思考被硬截断至 `105`/`140` 字符、滞后异步副脑 `AsyncStrategicAdvisor` 导致前后脑割裂、工具箱缺少局部高清放大/全套桌面输入/分层记忆/自主联网检索、`PhysicalInputLease` 强切 `strict` 导致宿主机动鼠标即误中断、`PAYMENT_HARD_STOP_PATTERN` 裸词 `购买` 误杀游戏内虚拟币操作、以及 Electron 控制条默认居中遮挡游戏。
- **决策**：
  1. **彻底回归纯通用零样本智能体（替代 `ADR-012`）**：删除未提交的 `packages/brain/lingpaw/cartridges/doudizhu/` 硬编码 `vision.py`/`solver.py`，不再为任何特定游戏编写规则求解器或像素模板；按载体抽象统一 `ScreenTransport`（含 `bind_target(window_id)` 与完整 `WindowGeometry`）：`WindowsDesktopTransport` 与从 `jcc_s19/` 完整迁出 `mumu_ipc`+`mumu_probe` 辅助函数的纯通用 `MuMuEmulatorTransport`，既有 `jcc_s19/` 规则代码先冻结归档，待通用 Agent 跑通金铲铲后再清理。
  2. **统一强推理多模态主脑与锁定模型边界**：锁定可用主力模型为 `auto/kimi-k3.2-flash`（默认）与 `auto/deepseek-v4.1-flash`，v4.0 原默认 `reasoning_effort="medium"`（允许 `none`/`low`/`medium`/`high`，**Pydantic 配置与 CLI 硬禁 `"max"` 与 `"auto"`**；**`v4.1.1`/`v4.2 Wave 1` 现行默认已收敛为单脑 `auto/kimi-k3.2-flash` + `reasoning_effort="low"`、`agent_visual_history_frames=1`，活跃回合自动升档与 `IdlePonderer` 均为默认 `False` opt-in，详见 `ADR-014`**）、`max_tokens=4096`、`agent_llm_timeout_s=45.0`；退役滞后异步战术副脑 `AsyncStrategicAdvisor`，收敛为单主脑双层工具环（内环临时消息 + 纯文本 `role:"tool"` + 紧随临时 `user` `zoom_inspect` 全局刻度放大图 + 4 轮/60s 强制收敛），保留零成本 `VisualIdleGate`、局部对照与 `1280_unpadded` 标尺，取消 105/140 字符硬截断，并先过 Phase A.0 `<=6` 次网关兼容探针。
  3. **四层本地优先伙伴记忆（参考 Hermes / OpenClaw / TencentDB-Agent-Memory）**：原生零 Docker 100% MIT 实现落盘至 `~/.lingpaw/memory/`（支持 `LINGPAW_MEMORY_DIR` 覆盖：L0 工作上下文 + 压缩前自动 Flush + `compact_strict`；L1 每日/对局日志 + SQLite WAL FTS5 `trigram` 短语转义与 1–2 字 `LIKE` 兜底；L2 启动冻结 `MEMORY.md` + 模型自维护应用 `wiki/*.md` + 按需加载 `skills/*/SKILL.md`；L3 经 Windows 尾随空格/ADS/symlink 防御严格只读的 `SOUL.md` + 自动脱敏维护的 `USER.md`），并抽象 `MemoryBackend` 接口预留未来可选对接外部 `TencentDB-Agent-Memory` Proxy。
  4. **模型自主决定的双通道联网与会话临时隔离浏览器**：共享 `core/runtime/win32_job.py`（`KILL_ON_JOB_CLOSE`）；默认经本机 `magpie mcp search`（`2MiB` limit、`stderr=DEVNULL`、`asyncio.Lock` 串行匹配 JSON-RPC `id`、15s 超时强杀重建）或可选 `AnySearch` HTTP 兜底静默检索并经 `UntrustedWebSanitizer` 清洗；模型需要图文浏览时可按需拉起**每会话独立临时隔离 profile** 的 Edge/Chrome 窗，并在 `TaskScopeGrantManager` 登记会话级辅助 `(hwnd, pid)` 白名单（校验隔离 `--user-data-dir` 命令行、会话末统一销毁清理，绝不触碰用户日常浏览器）。
  5. **单一热键守卫 + `Ctrl+F12` `<50ms` 全链路急停 + 取消鼠标移动中断 + 真钱硬停统一**：`ws_server` v3 强制单一 `StopSignal` 与单一 `NativeInputGuard`（消除双 guard 抢占热键），`main()` 走 `create_v3_app(..., manage_runtime_lifecycle=True)`；主热键改为 **`Ctrl+F12`**（回退 `Ctrl+Alt+Pause`，双失败 fail-closed）；`PhysicalInputLeaseManager` 默认 `escalate_to_strict=False`（不启 `strict_guard` 线程与 `0.30s` 尾窗，彻底取消物理鼠标移动中断）；在途 LLM HTTP、搜索子进程、隔离浏览器与 `ScreenTransport.release_all()` 全量挂载 `stop_signal` 回调实现 `<50ms` 取消释放（**`v4.2 Wave 1` 补强**：`CoreSafetyRuntime.complete_grant_session(grant_id, reason)` 原子结算单局授权并同步解除 watchdog/守卫，执行线程取消经 `asyncio.shield` 排空，详见 `ADR-014`）；原生窗口批末实施含首步漂移检测的智能光标礼让；统一 `REAL_MONEY_PAYMENT_HARD_STOP_PATTERN` 接入 `DesktopSafetyGuard` 与 `UnifiedGeneralAgent` 硬停（保留 `立即购买`/`收银台`/`¥`/`元` 等真实资金 CTA、同步扩展否定句清洗、不匹配裸词 `购买` 放行游戏内虚拟币）。
  6. **右下角紧凑折叠桌宠与 `/v2/control` 非阻塞端到端联动**：`apps/desktop-stage` 默认锚定主屏工作区右下角（`~148×164` 紧凑萌宠，`no-drag` 点击区 + 独立拖拽柄），按当前所在屏 `workArea` 钉住右下角向左上展开并原子持久化 `~/.lingpaw/stage-prefs.json`；`V3RuntimeBundle` 维护单一 `GeneralAgentRunner` 任务槽，`/v2/control` `user_text_command` 仅非阻塞 `create_task` 调度，保持 `2.5s` 心跳与 `<50ms` STOP 零阻塞。

## ADR-014：v4.1 神经符号通用视觉 Grounding、常驻计算沙箱、自沉淀 Skill 算子与超低时延双轨调度（含 `v4.2 Wave 1` 校准）
- **状态**：`Proposed (Amended by v4.2 Wave 1, 2026-12-25)`（2026-12-24；**`Amends ADR-013`**，基于 3 轮 `/grill-me` 对齐、Phase 0 离线回放横评实测 [`../research/reports/v41-latency-iq-benchmark.md`](../research/reports/v41-latency-iq-benchmark.md) 及 2026-12-25 远程 Codex 架构复审 [`../memory/handoffs/2026-12-25-v4.1.4-codex-remote-architecture-review.md`](../memory/handoffs/2026-12-25-v4.1.4-codex-remote-architecture-review.md) 与 [`../plans/phase4-v42-p0-baseline-plan.md`](../plans/phase4-v42-p0-baseline-plan.md) 校准；待全仓双跑门禁与成对真机复测通过后随 `ADR-013` 一并评估转 `Accepted`）
- **背景**：v4.0 真机复盘暴露单步端到端耗时 `7 ~ 11 s`、裸坐标在重叠动态条带/密集网格上偏移 `20 ~ 60` 单位、已抬起选中项反选（`DB-02`）、对手回合 `17% ~ 38%` 步数空转调用 VLM、纯语言推理与时延死锁，以及批内每击 `>= 340 ms` 叠加逐击全屏截图消耗 `2.2 ~ 2.8 s`。Phase 0 24 次离线真实网关横评进一步实证：`auto/deepseek-v4.1-flash` 在本机网关仅 `reasoning_effort="none"` 稳定关思考（Mean `1,857 ms` / P50 `1,921 ms` / 质量 `0.883` / `0` 超时；`low` 档则触发 `584 ~ 5,783` reasoning tok 且 `2/9` 触发 `45 s` 超时），而 `auto/kimi-k3.2-flash` 在 `medium` 档以 `4,316 ms`（`12/12` HTTP 200、缓存命中 `41% ~ 99%`）在两道高难局面取得满分 `1.000`。
- **决策**：
  1. **零游戏词通用视觉 Grounding 层（`core/vision_cache/scene_grounding.py`）**：
     - 落地 3 个纯通用 OpenCV/OCR 组件并输出 `ScenePerceptionPacket` + 极简高对比 SoM 标号图（`render_som_frame`，`1280` 无留白画布）：`GridLatticeDetector` 自动识别规则 `>= 5×5` 2D 网格交点（`A1..O15`，兼容分段中隙网格与 2 类占有聚类）、`StripAndControlDetector` 自动切片重叠条带安全暴露中心（`S1..SN`，带顶部基线抬起选中态 `raised` 判定）与显著交互按钮（`B1..BN` + `action_bar` 标记）、`LocalOcrBridge` 引入 Apache-2.0 依赖 `rapidocr-onnxruntime`（绝不提交模型权重进仓库，缺失/初始化失败自动平滑降级为纯 OpenCV，并支持热回合 `ocr_mode="roi"` 仅对检测框裁剪做 `rec` 提速）；
     - `act(steps)` 支持按 `mark="S14"` / `grid="H8"` 符号化确定性查表直点（保留裸 `x, y` 兜底，未知标号安全报错不误点 `(0,0)`），严格维持 `core/` 与 `windows_desktop/` 零游戏词防火墙（`rg` 0 命中）。
  2. **常驻 `Win32JobObject` 纯计算沙箱与自沉淀 Skill 算子（`core/compute/` + `core/memory/`）**：
     - 落地静态 AST 白名单审计器 `ast_policy.py`（仅放行 15 个纯计算标准库模块 + `collections.abc`、`<= 24,000` 字符、严禁 IO/网络/反射/危险 dunder/`str.format` 动态遍历/3 参 `type()`/`make_dataclass`/超大幂与移位炸弹）与隔离常驻子进程 `worker_proc.py`（`python -I`、无密钥最小环境、净化 `__builtins__` 与只读模块代理、有界 stdout/异常/16KB JSON 返回、按 `code_sha256` 缓存编译模块，实测热调用 **P50 `0.183 ms` / P95 `0.334 ms`**）；
     - `WarmComputeSandbox` 复用 `Win32JobObject`（`KILL_ON_JOB_CLOSE` + `256 MB` `JobMemoryLimit`），支持 `150 ms` 算子 / `1500 ms` 计算硬超时自动强杀重建与 `StopSignal` 回调 **`2.20 ms`（`< 50 ms`）零孤儿强杀**；
     - 记忆层在保持 `SOUL.md` 严格只读与 Windows 路径/ADS/保留名/symlink/junction 防御不变的前提下，扩展 `~/.lingpaw/memory/skills/<slug>/analyzer.{py,json}`（Token 级脱敏保 Python 语法，禁止 `write_doc` 绕过自测门禁直接激活）；`SkillAnalyzerRuntime` 实现 `save_and_verify`（100% 自测通过才落盘启用）、`< 30 ms` 自动预跑注入 `[LOCAL_SKILL_ANALYSIS]`（`<= 1200 chars`）、手工改磁盘文件 AST 复检热生效与连续 `>= 2` 次异常自动标 `degraded` 触发自愈。
  3. **Phase 0 + 真机实战校准的超低时延主循环、Turn-Ready 零空转门控与强哈希等待窗预思考**：
     - 快轨 `UnifiedGeneralAgent` 原按 Phase 0 离线基准试切 `auto/deepseek-v4.1-flash (none)`，但随后 49 步真机实战（`task-388`）实证 `reasoning_tokens=0` 在连续动态博弈中会出现手牌计数幻觉、违规组合与误点非动作控件（而 DeepSeek `low`/`medium` 在本机网关触发 `12 ~ 45 s` 超时）；因此在 **`v4.1.1` 校准**中将默认前台快轨切回 **`auto/kimi-k3.2-flash` + `reasoning_effort="low"`**（单帧 SoM + `slim` 工具热步 `~3.3 s`、`50 ~ 100` reasoning tok 稳定保智商；保留 `auto/deepseek-v4.1-flash` 显式切换并自动分流 `"none"`）、维持 **`visual_history_frames=1`**（辅以本地 `ScenePerceptionPacket.diff_against(prev)`）及对局热回合精简 6 工具集 `V41_SLIM_TOOLS`（去除因任务目标含“笔记/memory”导致 49/49 步锁死 `full` 模式的正则误判；仅首步/异常/结算大厅切回 `V41_FULL_TOOLS`），叠加 `max_inner_tool_rounds=2`、连续 2 次 `target_occluded` 自动熔断停机及 `inner_notes` 脱敏错误摘要透出；
     - 同步加固 `scene_grounding.py`（谐波约数基频步降防次谐波碎切、主下带优先保抬起态基线、相位对齐缺口桥接、绑定条带上沿的 `action_bar` 过滤与竖排角标 90° 旋转 ROI OCR 兜底）；
     - 新增 `TurnReadyWaitSpec` / `run_turn_ready_wait`（纯本地 `< 15 ms` `control_signature` + 振荡掩码落定唤醒 + 静态结算页 `static_fallback_s` 兜底，叠加动作后自动落定 `post_act_settle` 消除动画过渡帧与对手回合空转 LLM）；
     - **在线生成式慢脑与自动升档退回默认 `False` opt-in（`v4.2 Wave 1`，2026-12-25）**：原 `v4.1.2` 曾恢复带截图的只读 `IdlePonderer`（`auto/kimi-k3.2-flash` + `medium`）并允许 `45 s` 跨回合复用 `[STRATEGIC_SLOW_BRAIN]`；经远程 Codex 全量复审（P0-1/P0-2/P0-3：动作前后时间线混帧、45s 过期策略污染、主慢脑并发撞击网关及提示词强制服从）后，**`v4.2 Wave 1` 将 `agent_enable_idle_ponder` 与 `agent_enable_deep_turn_escalation` 默认退回 `False`（opt-in）**，收敛为 **单脑 `auto/kimi-k3.2-flash (low)` 基线 + 共享单飞 `_gateway_lock`**（在 `_run_cancellable(asyncio.wait_for(...))` 内部获取，覆盖主脑 `_post_llm` 与可选 `ponderer` 的 `infer_fn`/`_call_http`）。同时**移除跨回合 `45 s` 策略复用**（`_active_strategy`/`has_fresh_strategy`）：即便显式启用 `agent_enable_idle_ponder=True`，`consume_fresh`/`consume_or_reuse_strategy` 亦改为原子单次消费，严格校验 TTL + 非空 `scene_hash` + 双侧均 `>=0` 时的 `strip_count`（任意失配丢弃整条便签），`finish_reason=="length"` 与空白文本返回 `None`，`history_tail[-3200:]` 保留最新回合，`[PONDER_NOTE]` 严标非约束参考（区别于本地确定性 `[LOCAL_SKILL_ANALYSIS]`），`post_act_settle` 重跑 `after_frame` 接地确保同源时间线。
     - **门控与残局条带加固（`v4.2 Wave 1`）**：`idle_gate.py` 新增 `frame_motion_cells`（阈值 `>= 8.0` 屏蔽微闪）修复 `A -> 静态 B` 死等 `10s`，且探针异常（返回 `None`）绝不触发 `controls_absent_static`；`scene_grounding.py` 新增线程安全 `_LastStripHint`（仅完整 `ground()` 更新、`detect_strip_only()` 只读、连续 2 次空/超时/变分辨率即失效）、1–2 项残局跟踪与保守冷启动 2 项检测（高度 `>= 0.14*h` 排除短胶囊按钮、底边对齐容差 `<= 0.045*h`）；`P1-6`（统一快慢探针 `control_signature` 区域）显式暂缓以守住 `<15/25ms` 预算。
  4. **修订批内多选限流、消除等待 TOCTOU 与单局原子结算（含 `v4.2 Wave 1`）**：
     - 将 `RollingActionRateLimiter` 默认参数由 `<= 3 normal actions / 1000 ms（>= 340 ms）` 修订为 **`<= 6 normal actions / 1000 ms（>= 160 ms）`**（同步更新 `AGENTS.md` §3），并移除 `_execute_act_batch_sync` 中普通连点之间的冗余全屏截屏（仅 `click_if_unchanged` 及批末最后一击前抓参考帧以保持 `DualStageDeltaResult` 精确）；单批上限 `<= 14`、单消费者串行队列、`Ctrl+F12` `< 50 ms` 无条件急停、幂等 `release_all()` 与真钱/UAC 硬停红线全部维持不变。
     - **`v4.2 Wave 1` 限流与 `hover` 加固（P0-6）**：拆分 `RollingActionRateLimiter.wait_until_ready(stop_signal)`（锁外/租约外可中断等待，不记账）与 `try_commit_slot(stop_signal)`（派发前原子核验并记账；保留 `acquire_slot()` 兼容入口）；`WindowsDesktopTransport` 等待后重验 `stop`/`session`/`hwnd`/`_bind_epoch`/`grant_id`、键盘前台窗口与同一 `(hwnd, px, py)` 的遮挡检查（消除 `1000` 边界错位）；**`hover()` 改为 `use_rate_limit=True` 纳入限流**；`LiveGeneralAgentRunner` 跨命令持有单一 `_shared_rate_limiter` 同时注入桌面与 MuMu 两条传输链路。
     - **`v4.2 Wave 1` 原子结算与屏蔽线程排空（P0-4/P0-5）**：`CoreSafetyRuntime.complete_grant_session(grant_id, reason)` 在生命周期锁内仅撤销匹配 `grant_id` 并同步解除 `heartbeat_watchdog`/`input_guard`/`strict_guard`（防 2.5s 幽灵 `heartbeat_timeout` 且不误撤新授权、不触发 `StopSignal`）；`UnifiedGeneralAgent` 首等待即 `await asyncio.shield(exec_task)`，取消时锁外触发停机、`release_all()` 并循环排空执行线程；`V3RuntimeBundle` 维护 `_active_runner_session`、防二次 cancel、仅在 `finally` 释放前发唯一终态 `task_progress`；`ws_server.py` 对齐 `current_phase()`、终态清 `thought_pill`/取消确认项并在关机时先停任务排空再停运行时。
