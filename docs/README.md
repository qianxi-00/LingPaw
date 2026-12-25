# LingPaw（灵爪）文档导航与多 Agent 协作目录规范

本目录采用 **Agent-First 分层文档架构**，按信息的变更频率与权威职责将文档拆分为 6 个语义子目录，避免跨会话记忆、产品规格、架构决策、实施蓝图、实测报告与协作协议平铺混杂。

---

## 1. 子目录职责与读写路由表

| 子目录 | 核心职责 | 权威文件 | Agent 读写规范 |
| :--- | :--- | :--- | :--- |
| [`memory/`](memory/) | **动态记忆与跨会话交接层**<br>记录当前活跃阶段、阻塞项、最近完成项及跨 Agent 评审/交接归档 | [`memory/STATUS.md`](memory/STATUS.md)<br>[`memory/handoffs/`](memory/handoffs/) | **每次会话开工第一顺位必读 `memory/STATUS.md`；会话结束或里程碑切换前必更**。重大评审或跨工具交接归档至 `memory/handoffs/`。 |
| [`specs/`](specs/) | **产品规格与交互契约层**<br>长期稳定的产品愿景、L0–L3 具身共玩光谱、OpenPet 资产分层规范与 PRD | [`specs/VISION_AND_PRD.md`](specs/VISION_AND_PRD.md) | 设计桌宠交互、覆盖层 UX 或资产兼容格式时读取；涉及安全接管口径变更时须与已批准 ADR 保持同步。 |
| [`adr/`](adr/) | **架构决策记录层（ADR）**<br>记录技术栈选型、模块边界、安全取舍及状态演进（`Accepted` / `Proposed` / `Deferred` / `Superseded`） | [`adr/DECISIONS.md`](adr/DECISIONS.md) | 引入新依赖、更改架构边界或调整合规策略前必读；决策拍板或推翻时只增补/更新状态，不抹除历史背景。 |
| [`plans/`](plans/) | **分阶段工程实施蓝图层**<br>面向具体开发阶段的运行时线程拓扑、子系统契约、里程碑拆解与退出门禁 | [`plans/phase1-mvp-plan.md`](plans/phase1-mvp-plan.md)（`v2.1`） | 编写 `M0-A` 至 `M6` 业务代码与测试前的唯一权威工程蓝图（已归并替代原 `docs/MVP_PLAN.md`）。 |
| [`research/`](research/) | **上游调研与实机评测证据层**<br>存放上游开源代码核验纪要，以及各里程碑探针、延迟与识别率实测报告 | [`research/ecosystem-research.md`](research/ecosystem-research.md)<br>[`research/reports/`](research/reports/) | 对接 `opensky`、模拟器驱动、数据源或模型网关时读取；`M0–M6` 产出的实测基准统一归档至 `research/reports/`。 |
| [`workflow/`](workflow/) | **多 Agent 协作与审查协议层**<br>定义 Alma Herdr 9 人高并行军团、4 套 Harness 并发/思考档位边界与双速异构复审流程 | [`workflow/ALMA_COLLAB_PROTOCOL.md`](workflow/ALMA_COLLAB_PROTOCOL.md) | 在 Alma Herdr 开展跨机/多子代理编排、方案或代码异构复审前必读。 |

---

## 2. 单一真源原则（Single Source of Truth）

1. **禁止在 `docs/` 根目录直接平铺新建零散文档**：新增文档必须按上表职责归入对应子目录。
2. **一处事实只写一处**：
   - 实时进度与当前下一步 → 只维护在 [`memory/STATUS.md`](memory/STATUS.md)；
   - 为什么选 A 不选 B → 只维护在 [`adr/DECISIONS.md`](adr/DECISIONS.md)；
   - 具体怎么分层、怎么验收 → 只维护在 [`plans/phase1-mvp-plan.md`](plans/phase1-mvp-plan.md)；
   - 实机测出来的延迟、准确率与账单 → 只归档在 [`research/reports/`](research/reports/)。
