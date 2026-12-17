# LingPaw（灵爪）Phase 1 MVP 详细技术架构与实施方案（v2.1 · 二次复核定稿版）

> **版本状态**：`v2.1`（2026-12-17，合并 v2.0 初审修订与二次交叉架构复核 `R01–R17` 全量定稿；作为 `docs/plans/phase1-mvp-plan.md` 唯一权威实施蓝图，归并替代原 `docs/MVP_PLAN.md`）。
> **适用范围**：Windows 10/11 专属 Phase 1 MVP —— 在单局人工显式授权前提下，于 MuMu 模拟器 12 中以可验证、零越权的方式跑通《金铲铲之战》（标准匹配）端到端闭环，并分阶段合入高阶对局能力与透明猫咪桌宠舞台。

---

## 0. 版本演进与评审闭环追踪表（v2.0 → v2.1 / R01–R17）

> 说明：本表全部章节索引均已严格核对并对齐 `v2.1` 真实章节编号（修复 v2.0 残留旧版章节号问题 `R17`）。

| 编号 | 优先级 | 二次复核问题定义 | v2.1 落地方案摘要 | 对应章节 |
| :--- | :---: | :--- | :--- | :--- |
| **R01** | **P0** | AsyncIO 与同步执行/DLL/OCR 线程职责未隔离 | 明确拆分为 **AsyncIO 通信线程**、**独立原生输入监听线程**、**视觉工作线程池**、**异步规划器**与**唯一动作执行线程**五部分，禁止同步阻塞主事件循环 | §3.1 |
| **R02** | **P0** | 多线程并发提交动作时限流器存在竞态突破 | 改为**单消费者串行动作队列**；在唯一消费者内原子完成滚动窗口名额检查与时间戳占用；**安全释放动作独立计数**，绝不被限流器拦截 | §4.2 B |
| **R03** | **P0** | 拖拽全程持锁阻碍急停；触点释放非幂等；绝对化表述 | `stop_event.set()` 与 `session_counter` 递增独立于动作执行流，零等待锁；`IdempotentTouchGuard` 基于 `active_contacts` 幂等释放并捕获/重试 DLL 异常；“零残留”明确为实机验收要求 | §2、§4.2 B |
| **R04** | **P0** | 仅校验 `session_counter` 未校验推理期间画面已变 | 引入 `ActionEnvelope`（含 `frame_id`、`state_revision`、`expected_phase`、`expires_at_monotonic`、`target_identity`），在限流等待结束后、真正触控前做**临门画面状态与目标身份复核** | §4.2 B |
| **R05** | **P0** | Electron 主线程低级钩子易超时被摘，纯轮询易漏采快速位移 | 采用**纵深防御接管**：Python **独立原生输入监听线程**（专用消息泵 `WM_INPUT` Raw Input / 专用轻量钩子）为主，`GetCursorPos` 轮询、UI 急停钮与 `2.5s` 心跳为辅；实机验收端到端 `< 50ms` | §2、§4.3 |
| **R06** | **P0** | M0 执行拖拽/急停早于 M1 安全执行器，存在安全依赖倒置 | 将 M0 拆分为 **`M0-A`（纯只读抓帧/DLL探测/网关测速，零输入）** → **`M0-B`（最小急停/触点守卫/限流离线测试）** → **`M0-C`（挂载最小安全守卫后在受控空白界面测触控与释放）** | §6.1 |
| **R07** | **P0** | `EndScreen -> Lobby` 可直接续排，缺乏单局授权边界 | 确立**单局授权生命周期**：每次人工授权仅签发 1 局令牌，`EndScreen` 返回大厅后立即吊销令牌回到 `Idle`；M4B 连续 5 局亦须每局独立授权触发 | §1.2、§3.3 |
| **R08** | **P1** | 多轮 D 牌逐次请求 LLM 导致延迟与费用偏高，职责边界不清 | 引入 **`TurnDirective`（回合战术意图）**：LLM 每回合常规调用 1–2 次负责阵容方向、海克斯与资源预算；本地规则引擎闭环执行刷牌识卡、合法性校验、反馈确认与异常处理 | §3.2 |
| **R09** | **P1** | M3/M4 已依赖费用/羁绊/装备规则，但知识库排在 M5 | 知识库拆为三阶：**M2–M3 先交付锁定目标赛季的最小静态规则快照 JSON**；M5 交付版本隔离 SQLite 与自动校验；M6 交付外部攻略解析 | §4.5、§6.1 |
| **R10** | **P1** | 动作反馈核验“逻辑或”过宽，不确定时易重复扣费操作 | 升级为**四态核验（`Verified / Rejected / Uncertain / Cancelled`）**；收紧买牌/D牌主证据；遇 `Uncertain` 严禁盲目重发扣费动作，强制重采校准 | §3.2 |
| **R11** | **P1** | 缺特殊弹窗、消耗品、商店收起样本；部分游戏规则未区分赛季 | 将开局机制、锻造器、装备栏消耗品/窃贼手套、商店收起、超人口纳入 M0-A/M2 采样与测试集；超人口禁盲卖核心卡，折线捡球等作为待录屏验证的实验项 | §3.3、§4.4 |
| **R12** | **P1** | M5 压力预算超 `26s` 目标，且侦察 `8s->4s` 窗口塞不下 `4.5s` | 区分组件叠加压力上界与真实流水线 P95；修正动态剪枝阈值：**侦察准入提高至 `t_rem >= 9.5s`、侦察采样限时 `3.5s`、`t_rem <= 6.0s` 强制切回主场**，`<= 4.0s` 冻结常规新动作 | §3.4 B |
| **R13** | **P1** | 20 次请求/50 帧/5 局样本不足以在统计上证明 P95/P99 | 校准验收口径：20 次摸底 + 100–200 次测初步延迟分布；50 帧初测 + 多场景独立标注集正式评测；5 局定为**初步工程稳定性门禁**（逐局披露真实账单均值与最大值），长期积累统计 P95 | §3.4 A、§6.1、§6.3 |
| **R14** | **P2** | M6 外部攻略解析存在间接 Prompt 注入风险 | 引入确定性 `CompGuideSanitizer`：仅提取匹配 `rules_catalog` 的合法英雄/装备/羁绊 ID、等级整数与棋盘枚举坐标，丢弃一切自由文本指令并记录来源溯源元数据 | §4.5 |
| **R15** | **P2** | Electron 本地 GIF `ImageDecoder` 解码缺安全协议与路径沙箱 | 主进程注册只读特权协议 `lingpaw-asset://`，强制 `realpath` 校验根目录白名单（仅限 `pets/local/` 与内置静态资源）、拦截软链越界与 `..` 穿透 | §4.6 |
| **R16** | **P2** | 仓库既有文档口径冲突且平铺混杂 | 规范化拆分为 `docs/{memory,specs,adr,plans,research}`，更新导航索引，修正 `VISION_AND_PRD.md` 双击 Esc，归并移除旧 `MVP_PLAN.md` | §5、§7 |
| **R17** | **P2** | v2.0 `§0` 追踪表残留旧版不存在的章节号 | 全量核对并修正本表及正文所有跨章节交叉引用 | §0 |

---

## 1. 目标定义、已锁定架构边界与单局授权原则

### 1.1 MVP 北极星目标
在 **Windows 10/11** 环境下构建 **LingPaw（灵爪）** 具身 AI 桌宠框架：先以**安全前置、单步可核验、单局受控授权**的方式，在 **MuMu 模拟器 12** 中稳定跑通《金铲铲之战》（标准匹配）完整对局（依次通过首次单局功能闭环与连续 5 局初步工程稳定性门禁），随后分模块实测合入高阶对局能力（完整赛季库校验、法球寻路、选秀提前量、侦察对位）与完整角色舞台（11-GIF 猫咪 16 向视线、L2 战术涂鸦、后台/演示双模搜攻略与长图防注入解析）。

### 1.2 已锁定的核心架构边界（对齐 ADR-001 ~ ADR-008）

| 维度 | 锁定决策 | 工程与合规边界说明 |
| :--- | :--- | :--- |
| **宿主与侧车分层（ADR-004）** | **Python Brain (`uv` + FastAPI/WS) + Electron Windows Stage** | Python 负责模拟器驱动、独立原生输入急停、单消费者执行队列、OCR/CV、规则引擎与 LLM 路由；Electron 负责防截屏自遮挡悬浮窗、UI 急停与 L2 涂鸦；MVP 阶段不引入 Rust 重写 |
| **模拟器控制通道（ADR-005）** | **MuMu 模拟器 12 首选**（默认基准 **`1920×1080` 16:9 / DPI 280**，归一化 ROI 兼容任意 16:9，关闭“应用后台保活”）；具体采用 `ctypes` 动态加载本机 `external_renderer_ipc.dll` 还是 `scrcpy`/`adbutils` 兜底，由 **M0-A / M0-C 实测决定** | 仅在运行时加载用户本机已安装的模拟器组件，严禁将私有 DLL 或 LGPL 二进制打包进 MIT 仓库 |
| **模型与决策分层（ADR-006）** | 本地 `RapidOCR` + 模板匹配负责视觉结构化；同网关双档路由（`FAST_MODEL=deepseek-v4.1-flash` 关思考，`DEEP_MODEL` 开短思考或 `.env` 切强模型）输出 **`TurnDirective` 回合意图**；本地规则引擎闭环执行高频刷牌与核验 | 具体多模态图片透传、原生 `tool_calls` 与延迟分布以 M0-A 网关实测为准；语音陪伴延后至 Phase 2 |
| **急停与接管策略（ADR-007 延后）** | **先严后宽**：M0–M4 严格执行 `AGENTS.md`（**单次 `Esc`、任意物理按键、物理鼠标位移 `> 6px` 立即全局停机还权**） | 分模式后台办公（仅焦点窗口拦截）保持 `Deferred`，延至 M5/M6 单独发起 `ADR-007` 评审 |
| **单局授权边界（ADR-008）** | **单次人工授权仅覆盖 1 局完整对局**（`EndScreen -> Idle` 自动吊销授权令牌） | 严禁无人值守自动续排，契合反商业挂机农场边界与单局受控实验定位 |
| **宠物资产防火墙（ADR-003）** | 本地私有 `xiao-xiao-monthly-salary-meow-gifs.zip` 置于 `.gitignore` 的 `pets/local/`；仓库仅内置原创 MIT/CC0 占位精灵 | 守住核心仓库 100% MIT 纯净性 |

---

## 2. 强制安全与合规红线（代码级硬约束）

> [!CAUTION]
> **以下 6 项硬约束按阶段严格门控：其中第 1–3 项与第 6 项的最小核心必须在 `M0-B`（早于 `M0-C` 首次真实触控输入）落地并通过离线单测；全部 6 项完整形态必须在 `M1`（早于任何游戏界面操作）全部通过验收，任何配置或模型输出均不得绕过：**
> 1. **无锁优先急停与 `< 50ms` 实机接管目标（R03, R05）**：Python 独立原生输入监听线程捕获到**单次 `Esc`**、**任意非本进程标记的物理按键**、或**物理鼠标移动 `> 6px`**（以及 Electron 急停按钮或心跳超时），无需等待任何动作执行锁，直接原子置位 `stop_event` 并递增 `session_counter`；从实际物理输入发生到执行线程停止派发并完成触点释放调用的端到端实机测试验收目标为 **`< 50ms`（P99）**。
> 2. **单消费者原子限流保险丝（R02）**：所有正常语义动作必须进入**唯一串行执行队列**，由单一动作执行线程消费；任意 **1000ms 滚动窗口内最多派发 3 次正常语义动作**，且相邻正常动作起始最小间隔统一为 **`340ms`**（`3 × 340ms = 1020ms > 1000ms`）；**安全清理动作（`touch_up` / `release_all`）独立计数并拥有最高优先级，绝不受限流器拦截**。
> 3. **派发前画面/目标/有效期复核 + 幂等触点释放 + 心跳看门狗（R03, R04）**：限流等待唤醒后、真正下发驱动前，必须原子复核 `session_counter`、动作有效期 `expires_at_monotonic`、当前画面阶段 `expected_phase` 与局部 `target_identity`；`IdempotentTouchGuard` 按 `active_contacts` 集合执行**幂等释放**并处理底层 DLL 返回码/异常/重试；Electron 心跳失联超过 **`2.5s`** 自动触发急停与触点清理。实机压测验收指标为 **急停后新增正常动作 = 0，残留活动触点 = 0**。
> 4. **单局授权令牌机制（R07）**：未持有人工签发的有效单局令牌（`SingleMatchGrant`）时，执行器拒绝在大厅点击开始匹配；对局进入 `EndScreen` 返回大厅或中途触发人工接管停机后，令牌立即作废归回 `Idle`。
> 5. **状态执行白名单（零未知弹窗自由点击）**：
>    | 当前观测界面分类 | 允许的执行权限 |
>    | :--- | :--- |
>    | 已识别的正常对局状态（大厅/匹配确认/开局交互/备战/选秀/海克斯/锻造器/结算） | 仅允许执行当前状态白名单内的确定性语义动作 |
>    | 已标定验证的**已知断线重连弹窗**（固定文案 + 按钮模板双重匹配） | 仅允许执行预置重连确认动作，恢复后强制走 `FullRecalibration` 全量重校准 |
>    | 已标定验证的**已知常规系统提示框**（固定模板） | 仅允许点击预置固定关闭槽位 |
>    | **未知界面 / OCR 异常 / 状态低置信度** | **立即暂停一切操作，转入 `PausedUnknown` 等待人工确认**（VLM 仅允许只读描述画面，**无任何坐标点击权限**） |
>    | **支付 / 点券充值 / 商城购买 / 资产分解 / 账号安全界面** | **强制硬停机（`HardStopped`）**，吊销授权令牌，必须人工复核重置 |
> 6. **密钥脱敏与纯净边界**：网关密钥与 `PADDLE_OCR_API_TOKEN` 仅从 `.env` 读取并挂载全局日志脱敏过滤器；坚持纯用户态标准接口，零内存读取、零内核驱动、零真实对局截图或第三方资产入库。

---

## 3. 系统运行时拓扑、线程职责与核心执行闭环

### 3.1 Python + Electron 五单元线程隔离架构（R01）

为消除“同步 DLL 调用、分段拖拽等待、OCR 推理或 LLM 请求阻塞 WebSocket 收包与急停信号”的设计风险，Python Brain 进程内部严格划分为五个职责隔离的执行单元：

```mermaid
flowchart TB
  subgraph STAGE["Electron Windows Desktop Stage (apps/desktop-stage)"]
    UI_BAR["M1 最小托管控制条 / M6 透明猫咪舞台 + L2 涂鸦\nsetContentProtection(true) | 单局授权钮 | 显式急停钮 | 高危确认框"]
  end

  subgraph BRAIN["Python Brain 进程内五单元隔离拓扑 (packages/brain)"]
    T_WS["1. AsyncIO 通信线程 (主事件循环)\n仅跑 FastAPI Loopback WS / HMAC 握手 / 2.5s 心跳计时\n严禁直接执行同步 DLL、sleep 拖拽或重 CPU 计算"]
    T_IN["2. 独立原生输入监听线程 (Native Input Guard)\n专用 Win32 消息泵 (WM_INPUT Raw Input / 专用轻量钩子)\n辅助 GetCursorPos 采样 | 零 GC/UI 负载"]
    SIG["无锁急停状态原语 (StopSignal & Atomic SessionCounter)\nstop_event.set() + session_counter += 1 (不等待任何执行锁)"]
    T_CV["3. 视觉感知工作线程池 (ThreadPoolExecutor)\n抓帧 RGBA->BGR+翻转 / ChangeGate / RapidOCR / 模板匹配\n原子发布带 frame_id & state_revision 的最新观测快照"]
    T_PLAN["4. 异步规划器 (Async httpx + 规则引擎)\nLLM 生成 TurnDirective / 海克斯决策\n本地规则引擎生成带有效期的 ActionEnvelope"]
    T_EXEC["5. 唯一动作执行线程 (Single Action Executor Thread)\n单消费者串行队列 | 原子滚动窗限流 | 派发前画面&目标复核\n分段可中断触控 | 幂等 IdempotentTouchGuard 释放"]
  end

  MUMU["MuMu 模拟器 12 (1920x1080 16:9)\n动态加载 IPC DLL 或 scrcpy/ADB 驱动"]

  UI_BAR <-->|"ws://127.0.0.1:8765 (1s 心跳)"| T_WS
  T_WS -->|"远端急停 / 心跳超时"| SIG
  T_IN -->|"单次 Esc / 物理按键 / >6px 位移 (进程内直达)"| SIG
  MUMU -->|"原始帧读取"| T_CV
  T_CV -->|"最新 StateSnapshot (state_revision)"| T_PLAN
  T_CV -->|"派发前临门快照复核"| T_EXEC
  T_PLAN -->|"入队 ActionEnvelope"| T_EXEC
  SIG -->|"立即唤醒限流等待 / 中断拖拽 / 清空队列"| T_EXEC
  T_EXEC -->|"唯一写通道: 触控点击/拖拽 + 幂等 touch_up"| MUMU
```

**三大运行时不变量**：
1. **通信不阻塞**：`AsyncIO 通信线程` 不跑任何阻塞同步操作；模型网络请求统一走异步 `httpx.AsyncClient`，OCR 与图像模板计算统一提交至 `视觉感知工作线程池`。
2. **执行单通道**：全进程仅 `唯一动作执行线程` 消费动作队列并调用模拟器触控写接口，从根源消除多线程限流竞态与触点编号冲突。
3. **急停直达**：`独立原生输入监听线程` 捕获物理接管后直接触发 `StopSignal`，无需绕行 Electron 或等待 `AsyncIO` 事件循环调度。

### 3.2 `TurnDirective` 战略/战术分层与四态动作反馈闭环（R08, R10）

#### A. 模型与本地程序的决策职责切分（`TurnDirective` 机制）

| 决策与控制层级 | 负责主体 | 调用频率与职责边界 |
| :--- | :--- | :--- |
| **长期阵容方向、转阵判断、海克斯/锻造器复杂抉择** | **LLM（Fast / Deep 路由）** | 在海克斯/锻造器弹窗、关键阶段节点或连败血量告警时触发 |
| **当前回合资源预算与目标清单（`TurnDirective`）** | **LLM 生成 + 本地规则边界校验** | 每个备战回合初常规调用 **1 次**（局势剧变时最多补 1 次，实际次数由局内事件决定），输出结构化意图：`target_units`、`gold_floor`、`target_level`、`board_plan`、`item_plan`、`pet_comment` |
| **高频商店刷新循环与可执行动作生成** | **本地确定性规则引擎** | 在 `TurnDirective` 约束下本地闭环执行“刷新商店 → `RapidOCR` 识别 5 卡 → 命中目标且满足金币/空位/合星规则即入队买牌”，避免每次按 D 都请求 LLM |
| **动作前置合法性、派发前临门复核与四态结果确认** | **本地感知 + 唯一动作执行线程** | 100% 本地确定性判定，模型输出无权绕过 |
| **倒计时动态剪枝、超时兜底、急停与异常停机** | **本地调度器与安全守卫** | 实时按局内剩余时间裁剪可选任务并兜底保护场上人口 |

#### B. 单步执行与四态反馈核验闭环（Observe → Precondition → Re-verify → Act → 4-State Verify）

执行线程每次取出单个 `ActionEnvelope`，依次执行：**前置条件检查 → 限流等待与派发前画面/目标身份复核 → 触控派发 → 短动画落地重采 → 四态核验**：

| 核验结果 | 判定标准 | 后续恢复策略 |
| :--- | :--- | :--- |
| **`Verified`** | 资源变化与界面目标变化的核心主证据充分吻合 | 提交状态变更至 `BoardTracker`，继续消费下一步动作 |
| **`Rejected`** | 画面稳定后核心证据明确未发生（如金币未变且原槽位卡牌仍在） | 拒绝更新预测状态；清空依赖链，检查满备战席/商店锁定/商店收起等原因后重规划 |
| **`Uncertain`** | 处于合星闪光、特效遮挡或 OCR 低置信度，证据不足以区分成功或失败 | **严禁在 `Uncertain` 下直接重复执行买牌、D 牌、升人口、穿装、选海克斯等消耗资源或不可逆操作**；等待 `150–250ms` 重新抓帧全量校准，连续 2 次仍不确定则中止当前批次或暂停转人工 |
| **`Cancelled`** | 派发前复核发现画面阶段/目标身份已改变（`StaleState`）、动作已过期或用户触发急停 | 安全丢弃未派发动作；若为 `StaleState` 基于最新快照重路由，若为用户接管则立即进入 `Stopped` |

#### 核心语义动作的前置条件、派发前目标身份与 `Verified` 充分证据表

| 语义动作 | 本地 Precondition & 派发前 `target_identity` | `Verified` 充分证据（收紧宽松逻辑或） |
| :--- | :--- | :--- |
| `buy_shop_slot(i)` | 商店处于展开态；第 `i` 槽卡名/费用与 `target_identity` 一致；`gold >= cost`；备战席有空位 **或** 满足当前赛季规则快照定义的自动合星条件 | **金币减少 `cost`**，**且**同时满足以下至少一项：① 第 `i` 槽变为空槽；② 备战席对应棋子增加；③ 同名棋子星级提升（仅见特效闪光但未确认金币与槽位时判 `Uncertain`） |
| `refresh_shop()` | 商店展开；`gold >= 2`（或存在已识别的免费刷新标记） | **金币减少 `2`（或免费刷新标记消失）**，且商店 5 槽卡面刷新 |
| `buy_xp()` | `gold >= 4` 且未达等级上限 | **金币减少 `4`**，且经验值增加或等级 `+1` |
| `move_unit(src, dst)` | `src` 非空且棋子特征匹配；`bench -> board` 空位时须 `board_count < level` | 重采确认 `src` 与 `dst` 占格/棋子特征发生预期转移或互换 |
| `sell_unit(slot)` | `slot` 非空且非受保护核心卡 | 目标槽位变空 **且** 金币增加 `>= 1` |
| `equip_item(item_i, unit_slot)` | `item_i` 确认为**普通散件/普通成装**（过滤拆卸器/重铸器/复制器/锻造器等特殊消耗品）；目标棋子非空、装备未满 3 件且**未携带窃贼手套** | 左侧装备栏 `item_i` 消失或顺移，**且**目标棋子装备栏计数/图标更新 |
| `pick_choice(idx)` | 当前处于已标定的海克斯或锻造器弹窗且未超时 | 选择弹窗关闭并回到备战主界面 |

### 3.3 单局授权生命周期与观测驱动状态机（R07, R11）

```mermaid
stateDiagram-v2
  [*] --> Idle
  Idle --> Authorized : 人工显式授权一局 (签发 SingleMatchGrant)
  Authorized --> Lobby : 观测到大厅界面
  Lobby --> QueueSearching : 消费单局授权点击开始匹配
  QueueSearching --> QueueAccept : 观测到接受对局弹窗
  QueueSearching --> Idle : 匹配取消/超时 (清除授权退回 Idle)
  QueueAccept --> Loading : 点击接受并验证进入加载
  QueueAccept --> QueueSearching : 其他玩家未接受退回队列
  Loading --> StateRouter : 进入局内画面
  Loading --> Disconnected : 加载超时/掉线弹窗

  state "StateRouter (每帧视觉观测驱动路由器)" as StateRouter
  StateRouter --> EncounterOrPortal : 观测到目标赛季开局交互页
  StateRouter --> Carousel : 观测到选秀圆环/屏障
  StateRouter --> AugmentOrAnvil : 观测到海克斯三选一 / 锻造器多选一弹窗
  StateRouter --> PVE_Prep : 观测到备战倒计时 + 野怪回合标识
  StateRouter --> PVP_Prep : 观测到备战倒计时 + 玩家对战标识
  StateRouter --> Combat : 观测到战斗锁盘进行中
  StateRouter --> EndScreen : 观测到结算 / 提前淘汰 / 胜利界面
  StateRouter --> KnownPopup : 命中白名单常规提示框
  StateRouter --> Disconnected : 命中白名单断线重连弹窗
  StateRouter --> PausedUnknown : 未知界面 / 商店收起恢复失败 / 低置信度
  StateRouter --> HardStopped : 命中支付 / 商城 / 分解敏感界面

  EncounterOrPortal --> StateRouter : 完成开局选择 -> 按实测画面路由
  Carousel --> StateRouter : 选秀结束 -> 按实测画面路由
  AugmentOrAnvil --> StateRouter : 完成选择并验证弹窗关闭 -> 按实测画面路由
  PVE_Prep --> StateRouter : 备战结束进入战斗 (含超人口安全撤回检查)
  PVP_Prep --> StateRouter : 备战结束进入战斗 (含动态剪枝与超人口安全撤回检查)
  Combat --> StateRouter : 战斗结束进入下一观测周期

  KnownPopup --> StateRouter : 点击固定关闭位并验证消失
  Disconnected --> FullRecalibration : 执行已知重连确认并观测重返局内
  FullRecalibration --> StateRouter : 清空 BoardTracker 与旧 TurnDirective -> 全量重识

  PausedUnknown --> StateRouter : 人工处理后手动点击恢复本局继续
  EndScreen --> Idle : 点击返回大厅 -> 立即清除本局授权 (严禁自动续排)

  Authorized --> Stopped : 物理鼠键接管 / 单次 Esc / 心跳失联
  Lobby --> Stopped : 物理鼠键接管 / 单次 Esc
  StateRouter --> Stopped : 物理鼠键接管 / 单次 Esc / 心跳失联
  Stopped --> Idle : 人工复核确认后归位
  HardStopped --> [*] : 强制停机待人工安全审计
```

### 3.4 待实测假设清单与 30 秒动态剪枝时间预算（R12, R13）

#### A. 待实测工程假设登记表（Hypotheses Register）

所有未实机测量的数据均标记为 **`[Hypothesis]`**，并按样本规模区分早期冒烟与统计评估：

| 待验证指标 | 初始设计假设 `[Hypothesis]` | 分阶段验证方法与统计口径（R13） |
| :--- | :--- | :--- |
| MuMu 只读抓帧耗时（含 `RGBA→BGR` + 翻转） | 预检 25 帧 1080p 实测 **P50 `5.11 ms` / P95 `6.62 ms`**（`flipped_RGB` 误差 `0.23`）；正式统计待 M0-A 补齐 | **M0-A**：连续只读抓取 200 帧统计完整 P50 / P95 / Max 并归档报告 |
| 物理输入发生至执行停止 + 触点释放端到端耗时 | `< 50 ms`（P99） | **M0-B / M0-C**：注入测试输入事件，统计输入时刻至执行中止及 `touch_up` 完成的时间分布 |
| 长拖拽抬手后连续点击是否需额外冷却间隔 | 待定（实测 `340ms` 起始间隔外是否需额外 `80–120ms` 抬手间隔） | **M0-C**：在受控空白指针界面做“长拖拽紧接单击”对比测试，依实测结果决定是否开启抬手冷却 |
| 本地网关 `deepseek-v4.1-flash` 完整输出耗时 | P50 1.2–2.0 s；初步高分位 `< 3.5 s` | **M0-A**：20 次调用做连通与 Schema 兼容性摸底；**100–200 次调用**评估初步延迟压力分布（TTFT 与完整生成耗时） |
| 路径 A 各字段识别率（商店/数值/弹窗/装备类别） | 商店卡名 `>= 95%`，核心数值 `>= 98%` | **M2**：`>= 50` 帧初始可用性测试；**多场景独立标注样本集（`>= 200` 帧跨多局）**产出正式识别率评估 |
| 单局完整对局网关实际费用 | 单局均值 `< $0.08`，5 局最大值 `Max < $0.15` | **M4B**：逐局列出 5 局每局实际账单、平均值与最大值；长期成本分布待持续积累对局数据后统计 |

#### B. 30 秒备战期时间预算与剩余倒计时动态剪枝条件（R12）

> **预算口径说明**：各子任务高分位耗时直接相加仅代表**极端叠加压力上界（Compound Stress Bound）**，不能等同于整条流水线的真实端到端 P95；真实回合耗时分布以 `Six Clocks` 完整回合日志统计为准。运行时统一按局内实时剩余倒计时 `t_rem` 动态裁剪可选步骤：

| 备战回合子环节 | M4 基础闭环（理想 / 叠加压力上界） | M5 全能力（理想 / 叠加压力上界） | 基于实时剩余秒数 `t_rem` 的动态剪枝规则 |
| :--- | :---: | :---: | :--- |
| 1. 法球拾取（仅掉落回合） | 0.0 s（实验性走位单独评估） | 2.0 s / **3.5 s（硬截断）** | 扫球累计耗时硬上限 `3.5s`，超时立即切回商店与布阵 |
| 2. 回合初观测 + `TurnDirective` LLM 规划 | 1.8 s / 4.0 s | 1.8 s / 4.0 s | 单次请求 `4.0s` 超时即回退本地规则保底 `TurnDirective` |
| 3. 本地规则闭环刷牌/买牌/升级 + 四态核验 | 3.6 s / 5.8 s | 3.8 s / 6.0 s | 免 LLM 往返；**当 `t_rem <= 10.0s` 时停止新发起刷新商店** |
| 4. 拖拽上阵/换位/安全穿装 + 四态核验 | 2.4 s / 4.0 s | 2.4 s / 4.0 s | 最高优先级确保 `board_count == min(level, available_units)` |
| 5. `Uncertain` / 失配重采校准余量（0–1 次） | 0.0 s / 1.5 s | 0.0 s / 1.5 s | 连续 2 次 `Uncertain` 放弃当前可选子步骤 |
| 6. 高威胁 2–3 家侦察 + 对位微调（M5，3-2 后） | 0.0 s | 3.2 s / **4.5 s（3.5s 侦察 + 1.0s 微调）** | **准入条件：主干上阵/穿装已完成且 `t_rem >= 9.5s`**；侦察采样硬限时 `3.5s`，**一旦 `t_rem <= 6.0s` 强制切回己方棋盘**，留 `6.0s -> 4.0s` 完成最多 1 次对位微调 |
| **合计（目标 `<= 26.0s`，留 `4.0s` 锁盘缓冲）** | **7.8 s / 15.3 s** | **13.2 s / 23.5 s** | **当 `t_rem <= 4.0s` 时**：除场上空人口紧急补子外冻结一切新动作派发，确保 `26.0s` 内安全收尾 |

---

## 4. 关键子系统详细设计

### 4.1 协议契约、心跳看门狗与 Six Clocks 动作级埋点 (`protocol/lingpaw-protocol.v1.json`)

- **Loopback 鉴权通信**：`ws://127.0.0.1:8765/v1/session`，启动时由父进程注入 32 字节随机 `LINGPAW_OWNER_TOKEN` 做 HMAC-SHA256 双向握手，JSON Schema 严格校验 `additionalProperties: false`。
- **心跳失联保护**：Electron 每 `1.0s` 发送心跳；Python `AsyncIO 通信线程` 超过 `2.5s` 未收到有效心跳或检测到连接关闭，立即调用无锁 `stop_signal.trigger_stop("heartbeat_timeout")`。
- **Six Clocks 完整动作级日志（`runs/<match_id>.jsonl`）**：每条记录携带 `match_id`、`round_id`、`frame_id`、`state_revision`、`decision_id`、`action_id`、`session_counter`，完整记录观测、推理首字/完成、入队、临门复核、派发始末、四态核验完成时间戳与 `verify_status`。

### 4.2 模拟器驱动探测、无锁急停与单消费者安全执行器（R02, R03, R04）

#### A. MuMu 12 IPC 只读探测与驱动封装 (`drivers/mumu_probe.py` & `mumu_ipc.py`)
对齐已核验的 `MaaFramework` `MuMuPlayerExtras.cpp/.h` 调用约定，分阶段验证：
1. **DLL 查找顺序**：`.env` 的 `MUMU_IPC_DLL_PATH` → `<MuMuInstallDir>/nx_main/sdk/external_renderer_ipc.dll` → `<MuMuInstallDir>/shell/sdk/external_renderer_ipc.dll`。
2. **M0-A 只读函数**：`nemu_connect`、`nemu_disconnect`、`nemu_get_display_id`、`nemu_capture_display`（返回 `0` 表示成功；输出为上下颠倒的 `RGBA` 缓冲区，必须执行 `RGBA -> BGR` 与垂直翻转 `cv2.flip(img, 0)`）。
3. **M0-C 触控函数（须挂载 M0-B 安全守卫后调用）**：`nemu_input_event_finger_touch_down(handle, display_id, contact_1based, x, y)`（滑动轨迹点复用该函数，`contact` 为 1-based）与 `nemu_input_event_finger_touch_up(handle, display_id, contact_1based)`。若本机版本存在兼容异常，切换至统一 `EmulatorDriver` 接口下的 `scrcpy sdk` / `adbutils` 兜底驱动。

#### B. 无锁急停、单消费者队列、临门复核与幂等触点守卫 (`drivers/safety_gate.py`)

```python
@dataclass(frozen=True)
class ActionEnvelope:
    action_id: str
    action: SemanticAction
    expected_session: int
    frame_id: int
    state_revision: int
    expected_phase: MatchPhase
    expires_at_monotonic: float
    target_identity: TargetSignature


class StopSignal:
    """无锁优先急停原语：不与任何驱动 I/O 或分段拖拽共享互斥锁。"""
    def __init__(self) -> None:
        self.event = threading.Event()
        self._counter_lock = threading.Lock()  # 仅保护整数自增（纳秒级）
        self._session_counter = 0

    def trigger_stop(self, reason: str) -> int:
        self.event.set()
        with self._counter_lock:
            self._session_counter += 1
            return self._session_counter


class IdempotentTouchGuard:
    """仅由唯一动作执行线程调用：按 active_contacts 幂等释放，清理动作独立于正常限流计数。"""
    def __init__(self, driver: EmulatorDriver) -> None:
        self._driver = driver
        self._active_contacts: set[int] = set()

    def touch_down_or_move(self, contact: int, x: int, y: int) -> None:
        was_active = contact in self._active_contacts
        rc = self._driver.raw_touch_down(contact, x, y)
        if rc != 0:
            # 首次按下即失败且此前未建立接触时，不将其加入 _active_contacts，避免误触发释放死锁；
            # M0-C 同步实测未按下时调用 touch_up 的真实 DLL 返回码以校准幂等契约。
            if not was_active:
                self._active_contacts.discard(contact)
            raise DriverIoError(f"touch_down failed rc={rc}")
        self._active_contacts.add(contact)

    def touch_up(self, contact: int) -> None:
        if contact not in self._active_contacts:
            return  # 幂等保护：已正常抬起的触点绝不重复发 touch_up
        rc = self._driver.raw_touch_up(contact)
        if rc == 0:
            self._active_contacts.discard(contact)
        else:
            raise DriverIoError(f"touch_up failed rc={rc}")

    def release_all_active(self) -> bool:
        """应急幂等清理：不受限流器拦截，捕获 DLL 异常并重试一次。"""
        all_clean = True
        for contact in list(self._active_contacts):
            for _ in range(2):
                try:
                    if self._driver.raw_touch_up(contact) == 0:
                        self._active_contacts.discard(contact)
                        break
                except Exception:
                    pass
            if contact in self._active_contacts:
                all_clean = False
        return all_clean


class SingleConsumerActionExecutor:
    """全进程唯一动作消费者：单线程原子限流 + 派发前画面/目标/有效期复核。"""
    MAX_ACTIONS_PER_WINDOW: Final[int] = 3
    WINDOW_SECONDS: Final[float] = 1.0
    MIN_INTERVAL_SECONDS: Final[float] = 0.34

    def _consume_one(self, env: ActionEnvelope) -> VerifyStatus:
        # 1. 可被 stop_event 瞬间中断的滚动窗口限流等待
        while True:
            if not self._is_session_and_grant_valid(env):
                return VerifyStatus.CANCELLED
            wait_s = self._compute_rate_slot_wait()
            if wait_s <= 0:
                break
            if self._stop.event.wait(timeout=wait_s):
                return VerifyStatus.CANCELLED

        # 2. 限流等待结束后的临门复核：会话、动作过期时间、最新画面阶段、局部目标身份 (R04)
        if (
            not self._is_session_and_grant_valid(env)
            or time.monotonic() > env.expires_at_monotonic
        ):
            return VerifyStatus.CANCELLED

        latest_snap = self._perception.get_latest_snapshot()
        # 快照新鲜度硬门禁：对扣费/不可逆关键动作，若因 ChangeGate 静止导致快照龄期 > 150ms，
        # 派发前原地补抓 1 帧最新画面（实测 ~5ms）刷新后再执行临门复核，杜绝陈旧快照假通过。
        if env.action.is_resource_or_irreversible and (
            time.monotonic() - latest_snap.captured_at_monotonic > 0.15
        ):
            latest_snap = self._perception.capture_fresh_snapshot()
        if not self._reverify_phase_and_target(env, latest_snap):
            return VerifyStatus.CANCELLED  # 推理/等待期间弹出新窗口或目标卡槽已变，丢弃旧动作

        # 3. 单消费者原子登记正常动作时间戳并分段可中断派发
        self._normal_action_timestamps.append(time.monotonic())
        try:
            self._dispatch_segmented(env, self._touch_guard)
        finally:
            if not self._touch_guard.release_all_active():
                self._enter_fault_stop("touch_release_failed")
        return self._verify_four_state_delta(env)
```

### 4.3 纵深防御输入接管机制（R05）

结合微软官方文档对 `LowLevelMouseProc`（Windows 10 1709+ 允许最大超时 `1000ms`，超时可能被系统静默移除）与 `GetAsyncKeyState`（最低位跨进程不可靠）的技术约束，采用五层协同接管：
1. **独立原生输入监听线程（主接管机制）**：Python 启动不跑任何重逻辑的专用原生消息泵线程，优先使用 **`WM_INPUT`（Raw Input API，`RIDEV_INPUTSINK`）** 捕获物理键鼠原始输入（或在该独立纯消息泵线程内运行微秒级返回的专用低级钩子），彻底消除小于采样周期的快速往返位移漏检与 Electron 渲染阻塞风险。针对 `RAWMOUSE` 相对位移模式（`MOUSE_MOVE_RELATIVE`），须维护累计欧氏位移向量（或结合屏幕锚点求 `hypot(cur - anchor) > 6px`）以防连续小幅微动漏检，并校验 **`RAWINPUTHEADER.hDevice != 0`** 精准区分真实物理硬件输入与未来 M6 前台 `SendInput` 注入事件（`hDevice == 0`，避免自触发误停）。
2. **`GetCursorPos` 轮询（辅助校核）**：作为光标屏幕绝对坐标变化的冗余校验。
3. **Electron 置顶急停按钮**：提供显式 UI 点击停止入口。
4. **WebSocket `2.5s` 心跳看门狗**：覆盖前端崩溃或通信挂死场景。
5. **Python 本地无锁 `StopSignal`**：所有接管源统一汇入同一进程内事件，直接中止当前分段拖拽并触发幂等触点清理。

### 4.4 双路径感知引擎与目标赛季场景划分（R11）

- **路径 A · 稳定界面管线 (`StableUIPipeline`，M2 交付)**：
  - `ChangeGate` + `150ms` 防抖 → `1920×1080`（16:9 归一化）ROI 切片 → `RapidOCR` + 模板匹配，生成带 `state_revision` 的状态快照。
  - **区分确定工程边界与目标赛季实测规则**：
    - 纳入 M0-A 采样与 M2 独立测试集覆盖：目标赛季开局交互页、海克斯三选一、装备锻造器多选一、商店收起/锁定状态、左侧装备栏分类（普通散件/普通成装/窃贼手套/拆卸器与重铸器等特殊消耗品）；
    - 自动合星判定：读取目标赛季规则快照中的版本化升星规则（不硬编码“一星同名卡恰好等于 2”覆盖所有特殊机制）；
    - 超人口（`board_count > level`）恢复：优先退回空余备战席，**严禁未经身份确认自动出售场上或备战席关键棋子**；备战席全满且无法安全撤回时暂停或按低费非核心白名单处理；
    - 野怪法球拾取：将“固定折线走位捡球”列为 M4 可选对比实验项，凭实机录屏拾取率决定是否默认开启，不预先假定高拾取率。
- **路径 B · 动态目标管线 (`DynamicCVPipeline`，M5 逐项评测后启用)**：
  - 直连原始帧流绕过 `150ms` 防抖，分别对法球多帧一致寻路、选秀椭圆透视提前量拦截、高威胁对手快速侦察做离线录屏评测达标后再合入主循环。

### 4.5 三阶渐进式知识库与外部攻略防注入清洗（R09, R14）

1. **第一阶（M2–M3）· 目标赛季最小静态规则快照 (`profiles/jcc_<season>_rules_snapshot.json`)**：
   - 携带完整 `(game, region, season, patch, mode, source, updated_at)` 元数据头，提供经过核对的当季英雄译名/费用/羁绊、合法装备合成配方与装备分类标签，直接支撑 M3 规则引擎与四态核验。
2. **第二阶（M5）· 版本隔离 SQLite 双表与开局一致性校验**：
   - 物理隔离规则真相表 `rules_catalog` 与策略攻略表 `comp_guides`，每局开局抽样商店卡牌核对赛季版本一致性。
3. **第三阶（M6）· 外部攻略解析与 `CompGuideSanitizer` 防注入清洗（R14）**：
   - 外部网页或百度 `PaddleOCR-VL-1.8` 解析一图流产出的内容一律视为不可信数据，必须经过 `CompGuideSanitizer` 白名单结构化提取——仅允许落盘匹配 `rules_catalog` 的合法英雄/装备/羁绊 ID、等级整数（`1..10`）与标准棋盘坐标枚举，剥离全部自由文本并保留 `source_url`、`content_sha256`、`fetched_at` 溯源字段，杜绝间接 Prompt 注入与规则污染。

### 4.6 Electron 桌面舞台与 `lingpaw-asset://` 沙箱资源协议（R15）

- **M1 最小托管控制条**：启用 `setContentProtection(true)` 防截屏自遮挡，提供单局授权按钮、实时状态/阶段显示、手动急停钮与未知/高危确认框。
- **M6 猫咪桌宠舞台、L2 涂鸦与本地资源访问沙箱**：
  - 主进程注册只读 `lingpaw-asset://` 协议供 `ImageDecoder` 解码本地 11 组 `192×208` 透明 GIF（含 16 向极角视线帧）；
  - 强制执行 `fs.realpath` 真实路径解析，校验目标文件必须严格位于允许根目录（`pets/local/` 或内置静态资源目录）之下，拦截 `..` 路径穿越、指向外部的符号链接及非白名单文件后缀。

---

## 5. 规范化仓库与文档目录结构（Agent-First Layout, R16）

```text
F:\ProGram\LingPaw\
├── AGENTS.md                             # 多 Agent 协作总纲、全仓目录地图与安全红线
├── CLAUDE.md                             # Claude Code 入口指针 -> AGENTS.md + docs/memory/STATUS.md
├── GEMINI.md                             # Gemini / AGY 入口指针 -> AGENTS.md + docs/memory/STATUS.md
├── README.md                             # 项目门面、L0–L3 共玩光谱与合规声明
├── .env.example                          # [M0-A 新增] 环境变量模板（绝不含真实密钥）
├── docs/
│   ├── README.md                         # docs/ 五子目录职责与单一真源路由表
│   ├── memory/
│   │   ├── STATUS.md                     # 跨会话实时进度看板（每次开工必读、收工必更）
│   │   └── handoffs/                     # 跨 Agent 关键架构评审与阶段交接归档
│   ├── specs/
│   │   └── VISION_AND_PRD.md             # 产品愿景、OpenPet 四级规范与 PRD（已对齐单次 Esc 与单局授权）
│   ├── adr/
│   │   └── DECISIONS.md                  # 架构决策记录（ADR-001 ~ ADR-008）
│   ├── plans/
│   │   └── phase1-mvp-plan.md            # [本文件 v2.1] Phase 1 唯一权威实施方案
│   └── research/
│       ├── ecosystem-research.md         # OpenSky / MuMu IPC / 生态源码核验纪要
│       └── reports/                      # M0–M6 实测探针、识别率与对局统计报告归档目录
├── protocol/
│   └── lingpaw-protocol.v1.json          # [M1] Brain <-> Stage WebSocket JSON Schema
├── profiles/
│   ├── jcc_16_9.json                     # [M2] 1920x1080 (16:9) 归一化 ROI 槽位表
│   └── jcc_<season>_rules_snapshot.json  # [M2] 锁定赛季最小静态规则快照 (R09)
├── packages/
│   └── brain/                            # [M0-A] Python uv + FastAPI/WS 大脑与驱动侧车
├── apps/
│   └── desktop-stage/                    # [M1] Electron Windows 最小控制条 / M6 桌宠与涂鸦层
└── pets/
    └── local/                            # [Gitignored] 本机私有宠物资产包
```

---

## 6. 重排后的 M0(A/B/C)–M6 里程碑与分层验收矩阵（R06, R13）

### 6.1 里程碑交付顺序与退出门禁

| 阶段 | 核心工作范围（严格消除安全与规则前置依赖倒置） | 量化退出门禁（Exit Gate） |
| :--- | :--- | :--- |
| **M0-A · 纯只读环境与网关探针** | **零输入注入**：核验本机 MuMu 12 DLL 路径与导出符号；测试只读抓帧、`RGBA→BGR` 与垂直翻转（200 帧计时）；采集目标赛季全场景截图（含特殊弹窗/消耗品/收起商店）；验证本地网关 `deepseek-v4.1-flash` 图片透传/`tool_calls`/`thinking`（20 次摸底 + 100–200 次初步延迟压力评估） | 输出 `docs/research/reports/m0a-probe-report.md`；确认抓帧画面正常、网关稳定产出结构化 `TurnDirective`，全程零触控写入 |
| **M0-B · 最小安全机制离线验收** | 实现五单元线程骨架、独立原生输入监听线程（单 `Esc`/按键/`>6px` 鼠标）、无锁 `StopSignal`、单消费者原子滚动窗限流器与幂等 `IdempotentTouchGuard`（对接 Mock 驱动） | 离线并发与取消测试 100% 通过：无竞态突破 `3次/1000ms`（`>=340ms`）；输入触发停止延迟 `< 50ms`；释放清理不被限流拦截 |
| **M0-C · 受控空白界面输入与释放** | 挂载 M0-B 安全机制连接真实模拟器，在**安卓“指针位置/空白画板”受控非游戏界面**验证点击、分段拖拽、拖拽中途急停与幂等释放，并实测长拖拽抬手后是否需额外冷却间隔 | 坐标方向无误；连续急停抽测**急停后新增正常动作 = 0、残留活动触点 = 0**；输出 `m0c-input-safety-report.md` 并敲定驱动实现 |
| **M1 · 完整安全执行器 + 最小托管壳** | `lingpaw-protocol.v1.json` + `ActionEnvelope` 派发前画面/目标身份/有效期复核 + 单局授权令牌控制 + `2.5s` 心跳看门狗 + **Electron 最小托管控制条** + `Six Clocks` 动作级日志 | 强杀 Electron `2.5s` 内 Brain 自动停机并释放触点；模拟推理期弹窗突变，过期动作 100% 在派发前被 `Cancelled(StaleState)` 拦截 |
| **M2 · 路径 A 感知 + 最小赛季规则快照** | `1920×1080`（16:9）ROI 标定 + **目标赛季最小静态规则快照 JSON（`R09`）** + `StableUIPipeline`（阶段、倒计时、金币、血量、等级、商店展开/锁定与 5 卡、占格、海克斯/锻造器、装备精细分类） | 通过 `>= 50` 帧初测后，在 **`>= 200` 帧多场景独立标注测试集**上输出正式精确率/召回率/误检率与单帧延迟报告 |
| **M3 · `TurnDirective` 闭环与离线回放** | 单局授权观测驱动 FSM + `TurnDirective` 战略/本地刷牌战术协同 + 四态反馈核验（`Verified/Rejected/Uncertain/Cancelled`）+ 超人口安全撤回 + `t_rem` 动态剪枝调度器 | 离线状态回放 100% 通过：覆盖买牌失败、`Uncertain` 禁重复扣费、版本化合星、超人口禁盲卖、断线重连校准、未知界面暂停、结算清除单局授权 |
| **M4 · 基础完整对局（双阶验收）** | 联调单局人工授权→大厅匹配→开局交互/买牌/本地闭环 D 牌/升人口/布阵/安全穿装/海克斯与锻造器→结算退回 `Idle` | 依次通过 **阶段 4A（首次完整 1 局功能闭环）** 与 **阶段 4B（连续 5 局每局独立授权初步稳定性门禁）**（见 §6.3） |
| **M5 · 高阶能力分模块实测合入** | 独立开发并逐项录屏评测达标后合入：① SQLite `rules_catalog` 与版本一致性检查 → ② 路径 B 法球寻路 → ③ 选秀椭圆提前量拦截 → ④ `t_rem >= 9.5s` 准入的高威胁对手侦察；按需评审 `ADR-007` | 每个高阶模块单独提交准确率与回合耗时增量报告，确认不破坏 `26.0s` 收尾目标后再启用 |
| **M6 · 完整猫咪桌宠与防注入攻略生态** | `lingpaw-asset://` 沙箱加载 11-GIF 猫咪 + 16 向极角视线 + Alpha 穿透 + 战斗幽灵模式 + L2 战术涂鸦 + 搜攻略 & 百度 `PaddleOCR-VL-1.8` 长图解析 + `CompGuideSanitizer` 白名单清洗入库 | 截屏零自遮挡通过；越界文件访问 100% 拦截；含恶意注入文本的测试攻略图经清洗后零自由文本残留且零修改 `rules_catalog` |

### 6.2 自动化离线测试命令（CI 门禁）

```pwsh
# 1. Python Brain：线程隔离、单消费者限流、临门状态复核、幂等触点释放、四态核验、Sanitizer 防注入与离线回放
cd F:\ProGram\LingPaw\packages\brain
uv run pytest -q
uv run ruff check .
uv run mypy lingpaw

# 2. Electron Desktop Stage：协议 Schema、lingpaw-asset realpath 沙箱拦截、16 向视线极角映射
cd F:\ProGram\LingPaw\apps\desktop-stage
pnpm test
```

### 6.3 M4 首次闭环与连续 5 局初步稳定性验收矩阵（R07, R10, R13）

| 验收指标 | 阶段 4A（首次功能闭环 · 1 局） | 阶段 4B（初步工程稳定性 · 连续 5 局每局独立授权） |
| :--- | :--- | :--- |
| **完赛与单局授权停机** | 1 / 1 局正常结算返回大厅并自动归回 `Idle` | **5 / 5 局**无卡死崩溃，每局结算后 100% 自动清除授权停在 `Idle` |
| **非白名单/未知界面越权点击** | **0** | **0**（遇未知界面全部进入 `PausedUnknown` 等待人工） |
| **急停后新增正常动作** | **0**（主动抽测物理接管） | **0**；同步统计 `Cancelled(StaleState)` 临门拦截次数 |
| **活动触点残留次数** | **0** | **0** |
| **四态核验与防重复扣费** | 100% 动作记录四态结果；`Uncertain` 盲目重发扣费 = **0** | 完整披露四态分布；`Uncertain` 状态下盲目重复扣费次数 = **0** |
| **网关实际 API 账单披露** | 记录首局网关真实账单 | **逐局列出 5 局实际费用、5 局平均值与最大值（目标 `Max < $0.15`）** |
| **备战耗时与空人口防护** | 输出 `Six Clocks` 回合耗时分布 | 输出全量回合耗时统计；动态剪枝正常生效且**零空人口开战** |

---

## 7. 进入 M0-A 前置准备清单与文档同步范围

### 7.1 本机进入 `M0-A` 前需确认就绪的 3 项条件（归并自原 `MVP_PLAN.md`）
1. **MuMu 模拟器 12 与《金铲铲之战》测试环境（已预检就绪 90%）**：
   - 本机 `D:\MuMu`（Android 15.0 / `nx_main`）已实测固定为 **`1920×1080`（16:9 横屏，DPI 280，Vulkan 60 FPS）**、ADB 端口 `127.0.0.1:16384` 通畅、`external_renderer_ipc.dll` 只读抓帧 P50 `5.11 ms`、`com.tencent.jkchess` 已安装；
   - 开跑前只需人工确认已在设置中**关闭“应用后台保活运行”**，并打开《金铲铲之战》完成资源热更新与测试账号登录。
2. **本地模型网关配置（写入本机 `.env`，绝不入库）**：
   - 配置 `LLM_BASE_URL`、`LLM_API_KEY`、`FAST_MODEL=deepseek-v4.1-flash`（及可选 `DEEP_MODEL` / 备用视觉 Key），供 `M0-A` 只读探针验证。
3. **本机私有桌宠素材隔离存放（M6 使用）**：
   - 将 `xiao-xiao-monthly-salary-meow-gifs.zip` 解压至已被 `.gitignore` 忽略的 `F:\ProGram\LingPaw\pets\local\xiao-xiao-monthly-salary-meow\`。

### 7.2 随 v2.1 定稿已同步收敛的仓库文档清单
- [`docs/README.md`](../README.md)：建立 `memory / specs / adr / plans / research` 五子目录规范与单一真源索引；
- [`docs/memory/STATUS.md`](../memory/STATUS.md) & [`docs/memory/handoffs/`](../memory/handoffs/)：同步 `v2.1` 定稿状态与 `R01–R17` 复核归档；
- [`docs/adr/DECISIONS.md`](../adr/DECISIONS.md)：推进 `ADR-004 ~ ADR-006` 状态，新增 `ADR-007`（延后后台办公分模式）与 `ADR-008`（单局授权与派发前临门复核）；
- [`docs/specs/VISION_AND_PRD.md`](../specs/VISION_AND_PRD.md)：统一修正为 M0–M4 单次 `Esc` 急停还权与单局授权边界；
- [`docs/research/ecosystem-research.md`](../research/ecosystem-research.md)：归位一手生态调研并补充 MuMu IPC 源码核验条目。
