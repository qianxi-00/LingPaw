# LingPaw 项目实时状态（STATUS）

> **维护铁律**：每次会话开工第一顺位先读本文件；每完成一个里程碑、新增权威文件或敲定关键决策，必须先更新本文件再结束交接。

- **最后更新**：2026-12-17
- **当前阶段**：`Phase 1 · M0-A 完成（待用户确认后进入 M0-B）`
- **当前活跃分支**：`feat/m0a-readonly-probe`（自 `dev` 检出，待合并前复核提交；远程：`https://github.com/qianxi-00/LingPaw`）
- **目标对局版本与模式**：国服《金铲铲之战》（`com.tencent.jkchess`）**「棱彩音乐盛典」（2026-12-03 开启 / S19 Prismatic Tour）— 匹配 · 标准匹配**
- **阶段目标（MVP 北极星）**：Windows 10/11 + MuMu 模拟器 12 下，在单局显式人工授权前提下，LingPaw 安全受控、低成本独立打完《金铲铲之战》完整对局并挂载基础陪伴/急停舞台。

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

完成 `feat/m0a-readonly-probe` 终验与提交合入 `dev` 后，按安全依赖顺序进入 **M0-B**：

1. **M0-B · 最小安全机制离线验收（下一步）**：从 `dev` 拉新分支，落地五单元线程骨架、Python 独立原生输入监听线程（`WM_INPUT` `hDevice != 0` + 累计位移 `> 6px` / 单次 `Esc` / 任意物理按键）、无锁 `StopSignal`、单消费者原子滚动窗限流器（`<= 3次/1000ms`，`>= 340ms`）与幂等 `IdempotentTouchGuard`，完成 Mock 驱动离线并发压测与 `< 50 ms` 急停验证。
2. **M0-C · 受控空白界面输入与释放验证**：挂载 M0-B 安全机制，在安卓“指针位置/空白画板”受控非游戏界面实测点击、分段拖拽、拖拽中途急停与触点零残留释放，确认最终模拟器驱动实现与抬手冷却需求。
3. **M1 → M4**：依次推进完整安全执行器与 Electron 最小托管条（M1）、固定 `1920×1080` 后开展路径 A 感知与「棱彩音乐盛典」最小静态规则快照（M2）、`TurnDirective`（`reasoning_effort: "none"`）本地刷牌闭环与四态核验离线回放（M3）、首局闭环与连续 5 局独立授权初步稳定性验收（M4A/M4B）。
