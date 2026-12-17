# 架构决策日志（ADR）

记录 LingPaw 的关键技术与产品决策，避免跨会话遗忘背景或重复争论。状态分为：`Accepted`（已定）、`Proposed`（待确认）、`Superseded`（已替代）。

---

## ADR-001：项目命名、公开 MIT 仓库与四分支模型
- **状态**：`Accepted`（2026-12-17）
- **决策**：仓库名为 `qianxi-00/LingPaw`（公开，MIT License）；固定四分支 `main`（对外门面与发布说明）、`dev`（默认开发分支）、`test`（集成测试）、`prod`（生产发布）。
- **依据**：对齐个人 Git 工作流规范，确保 `main` 始终干净可读，所有 Agent 开发活动隔离在 `dev` 及由 `dev` 派生的特性分支上。

## ADR-002：Windows-First 与《金铲铲之战》MVP 北极星
- **状态**：`Accepted`（2026-12-17）
- **决策**：前期只做 Windows 端；将“在安卓模拟器中独立打完一整把《金铲铲之战》”作为首个可量化验证的 MVP 里程碑，优先低成本与快速闭环，暂不并行开发 macOS/Linux 与《炉石传说》适配器。
- **依据**：单点打穿“感知 → 策略 → 拖拽/点击执行 → 完整对局闭环”比同时铺开多游戏、多平台更能快速暴露真实瓶颈。

## ADR-003：MIT 开源许可证防火墙
- **状态**：`Accepted`（2026-12-17）
- **决策**：主仓库坚持 100% MIT 协议。严禁在仓库内打包 Live2D Cubism Core、Spine 运行时、CC-BY-4.0 / AGPL 模型权重（如 OmniParser 默认权重）或未授权美术素材；非 MIT 运行时/工具（如 LGPL-3.0 的 `MaaFramework`）若采用，须严格通过独立动态库/外部进程/插件边界调用。
- **依据**：规避许可证传染和专有 SDK 分发合规风险（详见 [`docs/RESEARCH.md`](RESEARCH.md)）。

---

## ADR-004：前期 MVP 架构分层（Python Sidecar + Electron 桌宠壳 vs 全栈 Electron + Rust）
- **状态**：`Proposed`（待用户确认）
- **背景**：Deep Research 方案规划了 `pnpm` Monorepo + Electron + 自研 Rust `napi-rs` 截屏插件。但实测本机未安装 Rust 工具链，且 MVP 首要目标是在 Windows 安卓模拟器上最快跑通《金铲铲之战》完整对局。
- **推荐方案（MVP 快跑）**：
  - **大脑与游戏引擎（Python `uv` + FastAPI / WebSocket Sidecar）**：负责模拟器抓帧与后台触控、本地 ROI 裁剪 + 中文 OCR（`RapidOCR`）、金铲铲静态数据查表、调用 LLM 网关做策略决策、状态机与安全熔断。
  - **桌宠与标注覆盖层（Electron，借鉴 `opensky` 核心模式）**：负责 `setContentProtection(true)` 透明桌宠窗、Codex Pet / 透明视频渲染、屏幕战术标注层与全局急停热键，通过本地 WebSocket 与 Python Sidecar 通信。
  - **演进路径**：MVP 跑通后，如需打包极简跨平台分发版或全桌面低延迟无黄框捕获，再逐步把通用桌面抓帧下沉为 Rust `napi-rs` 模块并合并进统一打包流程。
- **待确认点**：用户是否认可“Python Sidecar 负责游戏闭环 + Electron 负责桌宠躯壳”的前期混合架构。

## ADR-005：安卓模拟器与后台控制通道选型
- **状态**：`Proposed`（待用户确认）
- **候选对比**：
  1. **MuMu 模拟器 12 + `MaaFramework` (`MuMuExtras` 截图/触控增强) 或 `scrcpy`/`adbutils`（强烈推荐）**：不占用 Windows 物理鼠标，支持精确绝对坐标点击与平滑拖拽，共享内存截屏延迟极低（~10–30ms），且 MuMu 12 官方支持《金铲铲之战》稳定横屏与端游视图。
  2. **OpenSky 原生 Windows `koffi` 前台模拟鼠键**：需要补齐 `drag` 拖拽能力，且会抢占宿主机物理鼠标（35 分钟对局期间电脑难以干别的事）；更适合后续扩展到 PC 原生游戏/桌面操作。
- **待确认点**：用户本机打算安装或已安装哪款模拟器（MuMu 12 / 雷电 9 / 其他）。

## ADR-006：MVP 阶段模型分工策略
- **状态**：`Proposed`（待用户确认）
- **推荐方案（低成本、高准确率）**：
  - **视觉结构化层（本地零成本）**：ROI 切片 + `RapidOCR`（CPU 毫秒级中文 OCR）+ 关键 UI/头像模板匹配，把商店 5 卡、金币、等级、血量、回合、海克斯文字先转成精确结构化 JSON。
  - **主决策大脑 & 情绪嘴替（默认走本地网关 `deepseek-v4.1-flash`）**：输入结构化战局 JSON + 裁剪后的必要画面，成本极低（闲时约 $0.02–$0.05/小时）、速度快；思考开关按场景分流（常规拿牌关思考保速度，海克斯/转阵节点可开短思考或切强模型）。
  - **视觉疑难兜底（按需调用）**：遇到异常弹窗/未知 UI 时，可选调 Gemini API（利用现有 Google $100 赠金）或本地 RTX 4060 8GB 跑 Ollama `qwen3-vl:2b/4b`（4-bit 显存占用 ~3–4GB）。
  - **Google Colab（Ultra）定位**：不用于线上实时推理（跨公网隧道延迟高且不稳定），留作中后期离线批量评测、训练轻量棋子/装备分类器或批量生成 OpenPet 精灵图。
- **待确认点**：本地网关的 `deepseek-v4.1-flash` 是否支持图片输入与原生 `tool_calls`，以及网关内还有哪些备选模型。
