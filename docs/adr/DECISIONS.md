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
