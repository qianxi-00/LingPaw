# LingPaw 项目实时状态（STATUS）

> **维护铁律**：每次会话开工第一顺位先读本文件；每完成一个里程碑、新增权威文件或敲定关键决策，必须先更新本文件再结束交接。

- **最后更新**：2026-12-17
- **当前阶段**：`Phase 0 收官 → 准备进入 Phase 1 (M0-A 纯只读环境与网关探针)`（暂未编写业务代码）
- **当前活跃分支**：`dev`（远程：`https://github.com/qianxi-00/LingPaw`）
- **阶段目标（MVP 北极星）**：Windows 10/11 + MuMu 模拟器 12 下，在单局显式人工授权前提下，LingPaw 安全受控、低成本独立打完《金铲铲之战》完整对局并挂载基础陪伴/急停舞台。

---

## 已完成（Phase 0）

- [x] 完成 Phase 1 MVP 实施方案 **`v2.1` 二次复核定稿与 4 项终审收口**（落盘 [`docs/plans/phase1-mvp-plan.md`](../plans/phase1-mvp-plan.md)，闭环全部 `R01–R17` 评审项并补齐 1080p 实测对齐、临门 `<= 150ms` 快照新鲜度门禁、`IdempotentTouchGuard` 首按失败边界及 `WM_INPUT` 累计位移/`hDevice != 0` 判据）
- [x] 完成本机 `D:\MuMu`（Android 15.0 / `nx_main`）只读预检：ADB `127.0.0.1:16384` 连通、`1920×1080`（DPI 280 / Vulkan 60 FPS）、`com.tencent.jkchess` 已装、`D:\MuMu\nx_main\sdk\external_renderer_ipc.dll` 导出表与 25 帧 1080p 抓帧（P50 `5.11 ms` / P95 `6.62 ms`、`flipped_RGB` 误差 `0.23`）全部验证通过
- [x] 完成 `docs/` 面向多 Agent 协作的**五子目录规范化重构**（`memory/`、`specs/`、`adr/`、`plans/`、`research/`，详见 [`docs/README.md`](../README.md)），同步对齐 [`DECISIONS.md`](../adr/DECISIONS.md)（ADR-001～008）与 [`VISION_AND_PRD.md`](../specs/VISION_AND_PRD.md)（统一单次 `Esc` 与单局授权口径）
- [x] 复核外部方案 v2.0 及补充评审（静态，未实机验证）。v2 已补单键还权、未知界面停机和逐步反馈。下一步先做 M0-A 只读探测；首次触控前（M0-B）验证独立急停、过期/画面变更动作拒绝和幂等触点释放。M2–M3 具备目标版本最小静态规则快照，M4 每局独立授权（纪要归档于 [`handoffs/2026-12-17-v2.1-review-closure.md`](handoffs/2026-12-17-v2.1-review-closure.md)）
- [x] 读取并消化 Gemini Deep Research 技术规划报告（原文档：`1j8Zs-v-83mmZGBiwtJzRDLcDk4TRd8RWJVldzpeHMs0`）
- [x] 深入调研 `saadkamal/opensky`（v0.8.0）源码结构、Windows 驱动、多模型网关与成本基准
- [x] 实测核验关联开源生态（`MaaFramework` `MuMuPlayerExtras`、`scrcpy`、`moeru-ai/airi`、`gregario/tft-oracle`、`OmniParser`、`sherpa-onnx`、`Kokoro-82M`、`CosyVoice`）并纠正原报告 5 处工程细节偏差
- [x] 盘点本机硬件与开发工具链（Windows / RTX 4060 8GB / 32GB RAM / `node` / `pnpm` / `uv` / `ffmpeg` / `docker` / `colab`）
- [x] 创建 GitHub 公开仓库 `qianxi-00/LingPaw` 并初始化 `main`、`dev`、`test`、`prod` 四分支

---

## 启动 M0-A 前本机环境就绪检查（3 项）

架构路线（ADR-004 Python+Electron、ADR-005 MuMu 12 首选、ADR-006 模型与 `TurnDirective` 分层、ADR-008 单局授权）已完成方案级拍板，具体底层驱动与网关指标统一交给 **M0-A 只读实验数据**验证。开跑 `M0-A` 前请确认本机就绪：

1. **MuMu 模拟器 12 与测试号（基础环境已预检通过）**：本机 `D:\MuMu` 已锁定 **`1920×1080`（16:9 横屏，DPI 280）** 且已开启 ADB（`127.0.0.1:16384`）并装好《金铲铲之战》；启动前人工确认已**关闭“应用后台保活运行”**并完成游戏内热更新与测试账号登录，明确目标验证赛季与模式。
2. **本地 `.env` 网关凭证（不入库）**：备好 `LLM_BASE_URL`、`LLM_API_KEY` 与 `FAST_MODEL=deepseek-v4.1-flash`（及可选备用视觉模型 Key）。
3. **本机根目录入口同步**：已完成旧 `docs/*.md` 平铺文件清理并更新根目录 `AGENTS.md` / `CLAUDE.md` / `GEMINI.md` 指向新 `docs/memory/STATUS.md`。

---

## 下一步执行计划（按 [`docs/plans/phase1-mvp-plan.md`](../plans/phase1-mvp-plan.md) §6 推进）

从 `dev` 检出 `feat/m0a-readonly-probe` 分支，严格按安全依赖顺序停止空泛架构争论、转入实机数据验证：

1. **M0-A · 纯只读环境与网关探针（零输入注入）**：核对本机 MuMu IPC DLL 路径与导出符号；测试 200 帧只读抓帧、`RGBA→BGR` 与垂直翻转耗时；采集目标赛季全场景样本图；对本地网关做 20 次功能兼容摸底 + 100–200 次初步延迟分布测试，产出 `docs/research/reports/m0a-probe-report.md`。
2. **M0-B · 最小安全机制离线验收**：落地五单元线程隔离、Python 独立原生输入监听线程（单 `Esc`/按键/`>6px` 鼠标）、无锁 `StopSignal`、单消费者串行限流器与幂等 `IdempotentTouchGuard`，完成离线并发压测。
3. **M0-C · 受控空白界面输入与释放验证**：挂载 M0-B 安全机制，在安卓“指针位置/空白画板”受控界面实测点击、拖拽中途急停与触点零残留释放，确认最终模拟器驱动选型。
4. **M1 → M4**：依次推进完整安全执行器与 Electron 最小托管条（M1）、路径 A 感知与目标赛季最小静态规则快照（M2）、`TurnDirective` 本地刷牌闭环与四态核验离线回放（M3）、首局闭环与连续 5 局独立授权初步稳定性验收（M4A/M4B）。
