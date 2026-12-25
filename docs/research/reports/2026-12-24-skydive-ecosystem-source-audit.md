# 上游 Windows 开源 Skydive 生态源码级核验报告（2026-12-24）

> 本文档记录 2026-12-24 对 4 款主流 Windows 开源 Skydive 类项目 **当日最新源码** 的逐行只读审计结论（全部结论均核对自真实源代码行号，不采信 README 宣传口径），为 LingPaw（灵爪）`ADR-012` 架构收口提供一手工程依据。

---

## 1. 审计对象与版本基线

| 项目 | GitHub 仓库 | 审计版本 / Commit | 协议 | Stars（2026-12-24） | 技术栈 |
| :--- | :--- | :--- | :--- | ---: | :--- |
| **Opensky** | `saadkamal/opensky` | `v0.9.12` (`20b21ac1`) | MIT | 7,917 | Node 22 + Electron 45 + `koffi` + C# UIA Helper |
| **DeskDive** | `lymvista/DeskDive` | `v0.5.0` (`0baa3fe`) | MIT / Apache-2.0 | 5,934 | 纯 Rust（签名 Win64 `.exe` 14.41 MiB）+ MCP |
| **Open Skydive** | `Valen-Team/open-skydive` | `v0.6.4` (`6d3e44b`) | Apache-2.0 | 678 | Node ESM + Electron 45 + `koffi` + `sherpa-onnx-node` |
| **Freefall** | `walidboulanouar/freefall` | `v0.3.1` (`88520b2`) | MIT | 41,888 | Python Brain + macOS Swift / Rust CLI（Windows Preview） |

---

## 2. Windows 真实能力源码核验对比

| 维度 | Opensky (`v0.9.12`) | DeskDive (`v0.5.0`) | Open Skydive (`v0.6.4`) | Freefall (`v0.3.1`) |
| :--- | :--- | :--- | :--- | :--- |
| **Windows 活抓实现** | 桌面 `getDisplayMedia`；CLI 每次拉 `powershell.exe` (~1s/帧) | **GDI `BitBlt`**（WGC 仅用于 MP4 录像，`gdi.rs:144-177`） | Electron `desktopCapturer`；MCP 独立态拉 `powershell` | Python `mss` 全屏；Rust `WinCapture` WGC 仅 1fps |
| **防自截屏机制** | `setContentProtection(true)` + `GetWindowDisplayAffinity` 验证 + Win10 隐藏兜底 | `WDA_EXCLUDEFROMCAPTURE` + **3 像素正向回读实证** + `DwmFlush` 兜底 | `setContentProtection(true)` + `24ms` 隐藏覆盖层 | 仅 macOS Swift；Windows 零 GUI/Overlay |
| **拖拽 (`drag`)** | **完全缺失**（`commands.js:250-265` 无 drag/mouse_down） | 60 Hz 平滑插值 `SendInput`（`driver.rs:463-510`） | 14ms 步进 Smoothstep `SendInput`（`control.mjs:1004-1068`） | Python 8 步 146ms；**Rust 0 步瞬移且 Background 不发 `WM_MOUSEMOVE`** |
| **虚拟指针 / 接管** | 仍通过 `SetCursorPos + ClipCursor` 锁物理鼠标；**Windows 动鼠标不急停** | 物理鼠标 `SendInput`；`WH_MOUSE_LL/KB_LL` + `MotionRing(250ms/6px)` `2.57ms` 急停 | 借用归还物理鼠标；16ms 轮询（无 Hook），默认 `moveTakeover: false` | Python/Rust `WH_MOUSE_LL` + 2×Esc；**Rust `--mode drive` 源码硬禁** |
| **单轮多步与动态画布** | `guard.js:617` 限 **1 轮 1 击**；动画光效触发 `lively()` 暂停；`One window only` 禁点画布 | 原生 `tool_calls` + `finish_on_success`；`chat.rs:149` **不发 system prompt**；`RepeatGuard=4` 且 `"购买"/"确认"` 触发人工审核 | `oneInteraction` 限 **1 轮 1 击**；`watchPlanning()` 变化 `>3%/8%` 强杀推理；`valen-4b` 双脑为控件否决器 | **MIT 流式逐行执行 + `StreamGuard`**；但每次像素点击过外部 LLM `Decider`；`_replan_watch` 遇动画误触发 |
| **Headless / MCP 可嵌入性** | **不可用**：Windows CLI 打开 `/dev/tty` 拒一切点击、缺 `focus()` 拒按键 | **可用（仅通用办公）**：`deskdive.exe mcp --headless`（注意 `ProgressGuard` 3 次无变锁死需 Named Pipe 解锁） | **不可用**：无 Headless，Bridge `/v1/act` 强制全部动作逐击人工审批 | **不可黑盒委托**：Rust Windows 未开放 `drive`，`freefall serve` 绑定短任务 Prompt |
| **国产模型 / 语音 / 桌宠** | `CustomGateway` 关流式无思考控制；**无 TTS、无桌宠** | 仅 96×96 静态 PNG 肤（拒 GIF/APNG）；Qwen Omni 强要 Workspace ID | 百炼 Qwen Live **拒绝单 Key**；无桌宠；**亮点：离线中文 `sherpa-onnx` + `EchoGuard`** | `DeepSeekProvider` 强锁 `NORM1000` + `thinking=disabled`；Qwen 标注 `UNTESTED`；Windows 零桌宠 |

---

## 3. 核心架构裁决（指导 `ADR-012`）

1. **禁止将游戏控制权黑盒外包给上述 4 家通用办公项目**：4 家项目均针对静态 UIA 办公界面设计，在动态非 UIA 游戏画布上均撞死于「无拖拽 / 1 轮 1 击 / 动画触发 `StalePlan` / 拦截重复点击或中文“购买” / 缺少 MuMu 后台 IPC」；灵爪现有 `MuMuIpcDriver`（11.8ms 抓帧 / 0.19ms 急停）、DPI V2 抓窗、OpenPet 双窗桌宠与北京单 Key `Qwen-Realtime` 底座在游戏与陪伴场景全面占优。
2. **精准吸收 4 家可复用精华（严守 MIT 防火墙）**：
   - 借鉴 **Freefall（MIT）**：拖拽急停时先将鼠标拖回起点再抬手防误卖/错放；流式逐行执行思想；DeepSeek `NORM1000` 规律；
   - 借鉴 **DeskDive（MIT/Apache-2.0）**：`WDA_EXCLUDEFROMCAPTURE` 3 像素自检、`MotionRing` 250ms/6px 抗抖接管、`finish_on_success` 省尾轮 RTT；后续通用日常办公 Computer Use 可直接以外部进程方式挂载其免编译签名 `deskdive.exe mcp --headless`；
   - 借鉴 **Opensky（MIT）**：Electron `"pop-up-menu"` 置顶层与防自截屏校验；
   - 借鉴 **Open Skydive（Apache-2.0 思路参考）**：离线中文 `sherpa-onnx` + `EchoGuard` 防回声设计。
3. **回归「桌宠陪伴 + 专精游戏卡带」主线**：
   - 不再强求轻量 Flash VLM（`deepseek-v4.1-flash` / `kimi-k3.2-flash`）纯靠裸视觉硬扛离散博弈；
   - **短期目标 1（腾讯斗地主）**：新建 `cartridges/doudizhu/`（本地 CV/模板确定性读盘 + 读取顶部自带记牌器 + 确定性规则/DP 博弈求解器 + 防反选快速出牌 + `小小月薪喵` 伴随解说与 L2 标牌），实现智力碾压与毫秒级零失误执行；
   - **短期目标 2（MuMu 金铲铲 S19）**：直接推进已有 85% 代码且 173 单测全绿的 `cartridges/jcc_s19/`（Step 2 2 分钟物理冒烟 → Step 3 完整吃鸡首局闭环 + `小小月薪喵` 策略胶囊陪伴）。
