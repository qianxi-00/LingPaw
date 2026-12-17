# 架构决策日志（ADR）

记录 LingPaw 的关键技术与产品决策，避免跨会话遗忘背景或重复争论。状态分为：`Accepted`（已定）、`Proposed`（待确认）、`Deferred`（延后评审）、`Superseded`（已替代）。

---

## ADR-001：项目命名、公开 MIT 仓库与四分支模型
- **状态**：`Accepted`（2026-12-17）
- **决策**：仓库名为 `qianxi-00/LingPaw`（公开，MIT License）；固定四分支 `main`（对外门面与发布说明）、`dev`（默认开发分支）、`test`（集成测试）、`prod`（生产发布）。
- **依据**：对齐个人 Git 工作流规范，确保 `main` 始终干净可读，所有 Agent 开发活动隔离在 `dev` 及由 `dev` 派生的特性分支上。

## ADR-002：Windows-First 与《金铲铲之战》MVP 北极星
- **状态**：`Accepted`（2026-12-17）
- **决策**：前期只做 Windows 10/11 端；将“在安卓模拟器中受控独立打完一整把《金铲铲之战》”作为首个可量化验证的 MVP 里程碑，优先安全可控、低成本与快速闭环，暂不并行开发 macOS/Linux 与《炉石传说》适配器。
- **依据**：单点打穿“感知 → 策略 → 拖拽/点击执行 → 反馈核验 → 完整对局闭环”比同时铺开多游戏、多平台更能快速暴露真实瓶颈。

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

## ADR-007：分模式后台办公接管策略
- **状态**：`Deferred`（2026-12-17，延后至 M5/M6 独立评审）
- **背景**：后台操控模拟器理论上允许用户在其他窗口正常办公，但在安全机制尚未经过多局实战检验前，放宽物理键鼠拦截边界容易掩盖越权与误操作风险。
- **决策**：`M0–M4` 严格采取**先严后宽**策略——执行期间任何单次 `Esc`、任意物理按键或物理鼠标位移 `> 6px` 均立即触发全局急停还权。待 `M4` 基础对局稳定性达标后，在 `M5/M6` 单独评估是否引入“仅模拟器焦点接管 / 后台办公豁免”的分模式开关。

## ADR-008：单局显式人工授权生命周期与派发前临门状态复核
- **状态**：`Accepted`（2026-12-17）
- **决策**：
  1. **单局授权边界**：每次人工授权仅签发覆盖 **1 局** 的 `SingleMatchGrant` 令牌；对局到达 `EndScreen` 返回大厅或中途触发人工接管停机后，立即清除令牌退回 `Idle`，严禁无人值守无限自动续排。
  2. **派发前临门复核（Pre-Dispatch Re-verification）**：单消费者执行队列在滚动限流等待结束后、真正调用触控驱动前，除复核 `session_counter` 外，必须同时校验动作过期时间 `expires_at_monotonic`、最新观测快照阶段 `expected_phase` 与局部 `target_identity`，防止模型推理窗口期内弹出新界面导致过期动作误触。
