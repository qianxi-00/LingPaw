# LingPaw（灵爪）

> **An embodied AI desktop pet built on OpenSky — watches your screen, chats by your side, and lends a paw in turn-based games.**  
> 基于 OpenSky 的具身 AI 桌宠——看得懂屏幕、陪你碎碎念，还能伸出爪子帮你打牌下棋。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
![Platform: Windows](https://img.shields.io/badge/Platform-Windows%20First-0078D6.svg)
![Status: Planning & Research](https://img.shields.io/badge/Status-Phase%200%20Planning-orange.svg)

---

## 为什么做 LingPaw？

现有的桌面 AI 交互处于割裂状态：商业游戏陪玩“有嘴没手”，通用桌面控制 Agent（如 `saadkamal/opensky`）“有手没魂”，开源桌宠则缺少稳定的低延迟视觉感知与游戏操作闭环。

**LingPaw（灵爪）** 尝试把三者合而为一：
- **具身形象**：常驻桌面的透明桌宠舞台，防截屏自遮挡、像素级鼠标穿透，兼容 Codex Pet 图集、透明视频状态包（如“大肥鱼”模式）与 3D VRM。
- **低成本实时感知**：放弃昂贵的 1 FPS 云端全时视频流，改用“本地帧差分门控 + ROI 切片/轻量 OCR + 快慢双脑路由”。
- **可切换的四级共玩光谱（L0–L3）**：
  - **L0 静默萌宠态**：零截屏、零录音，纯粹桌面陪伴。
  - **L1 观战嘴替态**：看懂局势，情绪播报与吐槽，绝不碰键鼠。
  - **L2 战术指路态**：屏幕透明覆盖层实时画圈、连线与标注，把操作权留给人类。
  - **L3 授权托管态**：单局显式授权下的人机共玩/回合制代操，支持模拟器后台触控，物理鼠标移动 >6px、按键或单次 `Esc` 立即还权。

## 文档导航（Agent-First Docs）

完整的架构决策、详细实施方案（`v2.1`）与实时状态已按职责规范化归档于 [`docs/`](docs/README.md)：

- **实时状态看板**：[`docs/memory/STATUS.md`](docs/memory/STATUS.md)
- **Phase 1 MVP 权威实施方案（v2.1）**：[`docs/plans/phase1-mvp-plan.md`](docs/plans/phase1-mvp-plan.md)
- **架构决策记录（ADR-001 ~ ADR-008）**：[`docs/adr/DECISIONS.md`](docs/adr/DECISIONS.md)
- **产品愿景与 PRD**：[`docs/specs/VISION_AND_PRD.md`](docs/specs/VISION_AND_PRD.md)
- **上游源码与生态核验**：[`docs/research/ecosystem-research.md`](docs/research/ecosystem-research.md)

## 当前阶段（Phase 0 · 前置调研与架构规划）

本项目当前处于 **Phase 0（前置调研与方案设计）**，正在 `dev` 分支完善架构文档与前期准备清单。

- **首个核心验证目标（MVP）**：在 **Windows** 端 + 安卓模拟器环境下，让 LingPaw 能够独立感知局势并完成一整局《金铲铲之战》的对局操作与陪伴交互。
- **分支约定**：
  - `main`：对外门面、README 与正式版本说明
  - `dev`：日常开发与文档维护默认分支
  - `test`：集成测试与回归验证分支
  - `prod`：生产发布分支

## 合规与安全边界

LingPaw 定位为**开源具身桌面伙伴、无障碍辅助与回合制/单机人机共玩研究框架**：
- 严禁涉足 FPS / MOBA 等实时强对抗竞技游戏的自动瞄准、连招外挂或商业挂机农场。
- 坚持纯用户态透明接口与模拟器标准调试协议，绝不修改游戏内存、绝不引入内核驱动或硬件伪装。
- 驱动层内置人类回合制频率保险丝（APM 上限）、物理键鼠随时接管还权，以及涉及高风险界面（支付、删除、分解等）的强制人工确认。

## 致谢与生态参考

- [`walidboulanouar/freefall`](https://github.com/walidboulanouar/freefall)（MIT）—— Python Brain、强 Schema 本地协议、`ChangeGate` 与 `Six Clocks` 动作级延迟追踪设计参考
- [`saadkamal/opensky`](https://github.com/saadkamal/opensky)（MIT）—— Electron Windows 桌面透明覆盖层、安全接管与多模型驱动底座灵感来源
- [`moeru-ai/airi`](https://github.com/moeru-ai/airi)（MIT）—— 开源桌宠桌面端架构参考
- [`Genymobile/scrcpy`](https://github.com/Genymobile/scrcpy)（Apache-2.0） / [`MaaXYZ/MaaFramework`](https://github.com/MaaXYZ/MaaFramework)（LGPL-3.0）—— 安卓模拟器低延迟画面捕获与触控生态参考

## License

Released under the [MIT License](LICENSE).
