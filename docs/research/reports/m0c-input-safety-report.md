# LingPaw Phase 1 · M0-C 受控非游戏界面触控与急停释放实测报告

- **报告日期**：2026-12-17
- **代码分支**：`feat/m0c-controlled-touch`（自 `dev` `2c313d3` 检出）
- **实测环境**：Windows 10/11 + MuMu 模拟器 12（`D:\MuMu`，Android 15.0 / `instance_index = 0` / `display_id = 0` / ADB `127.0.0.1:16384`）
- **实测驱动与安全栈**：`MuMuIpcDriver`（`D:\MuMu\nx_main\sdk\external_renderer_ipc.dll`）挂载完整 M0-B 安全栈（`StopSignal` + Win32 `WM_INPUT` `NativeInputGuard` + `SingleMatchGrantManager` + `IdempotentTouchGuard` + `SingleConsumerActionExecutor`）
- **合规与安全声明**：
  - 全部实机触控测试均严格执行**前台应用硬守卫（Fail-Closed）**：通过 `adb shell am start -a android.intent.action.MAIN -c android.intent.category.HOME`（零 `adb shell input`）切换至非游戏桌面 `app.lawnchair` 后执行，每次实验前重复校验前台非 `com.tencent.jkchess` 及任何商店/支付/游戏包名。
  - 实验期间开启安卓系统 `pointer_location = 1` 做像素级视觉十字准星校验，`finally` 块无条件恢复 `pointer_location = 0` 并已通过独立 ADB 复核确认。
  - 本报告已完全脱敏，不含任何密钥或 Token；原始探针 JSON 与调试帧均保留于 `.gitignore` 忽略的 `captures/m0c/` 目录（`captures/m0c/m0c_probe_result.json`）。

---

## 1. 实测结论总览（对照 `phase1-mvp-plan.md` §2、§3.4 A、§4.2、§6.1）

| M0-C 退出门禁项 | 目标口径 | 本次实测结果 | 状态 |
| :--- | :--- | :--- | :---: |
| **前台安全守卫与受控表面** | 严禁在《金铲铲之战》/商店/支付前台触控；`pointer_location` 测后恢复 `0` | 前台确认 `app.lawnchair`（`1920×1092` 无图标壁纸区）；测后 `pointer_location = 0` | **通过** |
| **实验 (a)：未按下 `touch_up` DLL 契约** | 实测未按下时 `nemu_input_event_finger_touch_up` 真实返回码以校准 `IdempotentTouchGuard` | `rc = 0`（耗时 `0.0763 ms`），DLL 原生对未按下触点幂等返回 `0` | **通过** |
| **实验 (b)：3 点非对称点击与坐标方向** | 覆盖左/中/右与不同高度，确认横屏正向坐标无翻转与触点零残留 | 3/3 命中误差均 **`[1, 1] px`**，抬手后十字线 100% 清除，残留触点 **`0`** | **通过** |
| **实验 (c)：12 步分段拖拽连续性** | 验证复用 `finger_touch_down` 的连续拖拽轨迹与抬手释放 | 13 次 `touch_down` + 1 次 `touch_up` 全返回 `0`；中点/终点误差均 **`[1, 1] px`**，残留触点 **`0`** | **通过** |
| **实验 (d)：拖拽中途急停压测（5 轮）** | 急停到 `touch_up` 延迟 `< 50 ms`；急停后新增正常动作 `= 0`；残留触点 `= 0`；排队动作 100% `CANCELLED` | **Min `0.1516 ms` / P50 `0.1875 ms` / Max `0.3120 ms`**；新增正常动作 **`0`**；残留触点 **`0`**；排队 `10/10 CANCELLED` | **通过** |
| **实验 (e)：长拖拽后紧接单击冷却验证** | 对比 `0 ms` vs `100 ms` 额外抬手冷却，确认是否丢点或坐标漂移（§3.4 A） | `0 ms`（均值间隔 `0.1888 ms`）与 `100 ms`（均值 `100.5366 ms`）均 **`3/3` 命中且误差 `[1, 1] px`**，无需额外冷却 | **通过** |
| **ADR-005 模拟器驱动最终拍板** | 基于实测确定 Phase 1 主驱动实现 | **确认 `MuMuIpcDriver` 为主驱动**；`scrcpy`/`adbutils` 仅保留兜底预案 | **已敲定** |

---

## 2. 挂载安全栈与受控表面配置

- **IPC 连接信息**：`dll_path = D:\MuMu\nx_main\sdk\external_renderer_ipc.dll`、`connect_path_used = D:\MuMu`、`instance_index = 0`、`display_id = 0`。
- **受控界面与无图标坐标挑选**：
  - 实测分辨率：`1920×1092`（与 M0-A 记录的 MuMu 窗口 `+12 px` 漂移一致，M2 ROI 标定前锁定固定 `1920×1080 / DPI 280`）；
  - 梯度能量扫描自动避开顶部广告卡、推荐挂件、应用图标与底部 Dock，选定 3 组非对称空壁纸坐标：`Tap 1 (307, 805)`、`Tap 2 (844, 845)`、`Tap 3 (1780, 447)`，水平拖拽轨 `(384, 781) -> (1190, 781)`（长度 `806 px`），长拖拽后单击点 `(1780, 447)`。
- **M0-B 安全栈运行核验**：
  - `StopSignal`：无锁急停已挂载；
  - `NativeInputGuard`：独立 Win32 `WM_INPUT` + `GetCursorPos` 消息泵线程实机运行（`thread_ident = 43704`）；（注：联调期间宿主机一次真实物理鼠标移动被 `NativeInputGuard` 当场拦截并触发 `cursor_poll_move` 急停，直接取消排队点击并安全恢复 `pointer_location = 0`，现场验证了真实物理接管链路有效）；
  - `SingleConsumerActionExecutor`：唯一动作消费线程运行（`thread_ident = 24688`）；
  - `IdempotentTouchGuard`：全程执行 `21` 次清理调用，`0` 次重试失败。

---

## 3. 五项 M0-C 实测数据明细（对应 `captures/m0c/m0c_probe_result.json`）

### 3.1 实验 (a)：未按下触点 `touch_up` DLL 返回码契约标定

| 触点编号（1-based） | 调用接口 | DLL 返回码 `rc` | 耗时 (ms) | 契约结论 |
| :---: | :--- | :---: | :---: | :--- |
| `1` | `nemu_input_event_finger_touch_up(handle, 0, 1)` | **`0`** | `0.0763` | 未按下时调用仍返回 `0`（原生幂等安全）；`IdempotentTouchGuard` 仍维持 `active_contacts` 精确追踪以杜绝多余调用与异常漏放 |

### 3.2 实验 (b)：3 组非对称点击与坐标方向校验

| 序号 | 目标坐标 `(x, y)` | `pointer_location` 检出坐标 | 像素误差 `(dx, dy)` | 十字线覆盖率 `(col, row)` | 顶栏变化均值 | 抬手后十字线清除 | 执行状态 & DLL `rc` | 残留触点 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- | :---: |
| 1 | `(307, 805)` | `(306, 804)` | **`(1, 1)`** | `1.0000 / 1.0000` | `6.4180` | **是** (`0.0029 / 0.0010`) | `verified` / `[0, 0]` | **`0`** |
| 2 | `(844, 845)` | `(843, 844)` | **`(1, 1)`** | `1.0000 / 1.0000` | `0.8070` | **是** (`0.0029 / 0.0016`) | `verified` / `[0, 0]` | **`0`** |
| 3 | `(1780, 447)` | `(1779, 446)` | **`(1, 1)`** | `1.0000 / 1.0000` | `0.8084` | **是** (`0.0029 / 0.0010`) | `verified` / `[0, 0]` | **`0`** |

- **坐标方向确认**：`nemu_input_event_finger_touch_down` 直接接收**正向横屏像素坐标 `(x, y)`**（DLL 内部根据 `rotation: 90` 自动转换为面板原始坐标 `x_point = height - y, y_point = x`），上层无需额外做 90° 旋转或垂直翻转。3 点跨越左下、中下与右上三个象限，全部稳定在 `1 px` 舍入边界内，**正向坐标方向 100% 确认无误**。

### 3.3 实验 (c)：12 步分段水平拖拽与抬手释放校验

- **拖拽轨迹**：`(384, 781) -> (1190, 781)`，共 `12` 步（`step_delay_s = 0.025 s`），共派发 `13` 次 `touch_down` + `1` 次 `touch_up`，全部 DLL 返回码 `rc = 0`，`status = verified`，`cleanup_clean = true`。
- **轨迹连续性与精度**：
  - 第 6 步中点：期望 `(787, 781)`，检出 **`(786, 780)`**，误差 **`(1, 1) px`**；
  - 第 12 步终点：期望 `(1190, 781)`，检出 **`(1189, 780)`**，误差 **`(1, 1) px`**；
  - 抬手后复核：非轨迹区十字线覆盖率降至 `[0.1149, 0.0000]`（`crosshair_cleared_after_up = true`），安卓顶栏恢复 `P: 0 / 1`，**残留活动触点 = `0`**。

### 3.4 实验 (d)：拖拽中途急停连续 5 轮压测

每轮启动 `20` 步拖拽（`step_delay_s = 0.025 s`）并在队列后方预排 `2` 个待消费单击动作；确认第 `4` 次 `touch_down` 已下发至真实 MuMu DLL 后立即触发 `StopSignal.trigger_stop("m0c_simulated_physical_stop")`：

| 轮次 | 急停前已执行步数 | **急停至 `touch_up` 完成延迟 (ms)** | 释放 DLL `rc` | 拖拽终态 / 原因 | 排队动作终态（2 个） | 急停后新增正常动作 | 残留活动触点 |
| :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: |
| Trial 1 | 4 | **`0.1875`** | `0` | `cancelled` / `stopped` | `cancelled`, `cancelled` | **`0`** | **`0`** |
| Trial 2 | 4 | **`0.2175`** | `0` | `cancelled` / `stopped` | `cancelled`, `cancelled` | **`0`** | **`0`** |
| Trial 3 | 4 | **`0.1775`** | `0` | `cancelled` / `stopped` | `cancelled`, `cancelled` | **`0`** | **`0`** |
| Trial 4 | 4 | **`0.3120`** | `0` | `cancelled` / `stopped` | `cancelled`, `cancelled` | **`0`** | **`0`** |
| Trial 5 | 4 | **`0.1516`** | `0` | `cancelled` / `stopped` | `cancelled`, `cancelled` | **`0`** | **`0`** |

- **延迟分布统计（5 轮）**：
  - **Min**: **`0.1516 ms`** | **P50**: **`0.1875 ms`** | **P95**: **`0.2931 ms`** | **P99**: **`0.3082 ms`** | **Max**: **`0.3120 ms`** | **Mean**: **`0.2092 ms`**（远优于 `< 50 ms` 目标超 `160×`）。
- **核心安全不变量**：
  - **急停后新增正常动作总计 = `0`**；
  - **最大残留活动触点 = `0`**；
  - **排队动作取消率 = `10 / 10`（100% `CANCELLED` 且 `dispatched_at = null`）**。

### 3.5 实验 (e)：长拖拽后紧接单击冷却对比（`0 ms` vs `100 ms`）

每轮执行 20 步长拖拽（约 `400 ms`，已超过 `340 ms` 动作起始最小间隔，从而迫使排队单击在拖拽 `touch_up` 完成后立刻触发，仅受 `MuMuIpcDriver.post_drag_cooldown_s` 控制），随后单击远端安全点 `(1780, 447)`：

| 冷却配置 | 轮次 | 抬手至下次按下实测间隔 (ms) | 目标坐标 | 检出坐标 | 误差 `(dx, dy)` | 命中 & 精度结论 | 残留触点 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`post_drag_cooldown_s = 0.0`（`0 ms`）** | Round 1 | `0.1421` | `(1780, 447)` | `(1779, 446)` | `(1, 1)` | 命中且精确 | `0` |
| | Round 2 | `0.1089` | `(1780, 447)` | `(1779, 446)` | `(1, 1)` | 命中且精确 | `0` |
| | Round 3 | `0.3155` | `(1780, 447)` | `(1779, 446)` | `(1, 1)` | 命中且精确 | `0` |
| | **小结** | **均值 `0.1888 ms`** | — | — | **全 `1 px`** | **`3/3` 注册、`3/3` 精确** | **`0`** |
| **`post_drag_cooldown_s = 0.1`（`100 ms`）** | Round 1 | `100.5159` | `(1780, 447)` | `(1779, 446)` | `(1, 1)` | 命中且精确 | `0` |
| | Round 2 | `100.6274` | `(1780, 447)` | `(1779, 446)` | `(1, 1)` | 命中且精确 | `0` |
| | Round 3 | `100.4665` | `(1780, 447)` | `(1779, 446)` | `(1, 1)` | 命中且精确 | `0` |
| | **小结** | **均值 `100.5366 ms`** | — | — | **全 `1 px`** | **`3/3` 注册、`3/3` 精确** | **`0`** |

- **冷却结论（闭环 `§3.4 A` 假设）**：MuMu 12 IPC 通道在长拖拽抬手后 **`0.19 ms`** 立即单击不会出现丢点、吞事件或坐标偏移（`3/3` 精确至 `1 px`）。因此默认保持 **`post_drag_cooldown_s = 0.0`**，同时在 `MuMuIpcDriver` 上保留该校准旋钮供后续 M3/M4 游戏内动画适配按需微调。

---

## 4. 离线质量门禁与 ADR-005 最终决策

### 4.1 离线自动化检查（`packages/brain`）

- `uv run pytest -q`：**101 passed**（含 `tests/test_mumu_ipc.py` 7 项离线用例：假 ctypes DLL 连接/抓帧/1-based 触控/断连/错误路径、`post_drag_cooldown_s` 校准旋钮、前台安全守卫拦截 `com.tencent.jkchess`/商店/支付/未知包与放行白名单、准星检测与空壁纸几何选择）
- `uv run ruff check .`：**All checks passed**
- `uv run mypy lingpaw`：**Success: no issues found in 19 source files**（`strict = true`）

### 4.2 ADR-005 最终驱动拍板与后续衔接

1. **ADR-005 结论**：**正式确认 `MuMuIpcDriver`（运行时动态加载本机 `external_renderer_ipc.dll`，1-based `nemu_input_event_finger_touch_down` / `nemu_input_event_finger_touch_up`）为 Phase 1 MVP 主驱动**。该方案兼具 `~6–12 ms` 后台抓帧、`0.15–0.31 ms` 急停释放、`1 px` 坐标精度、原生幂等 `touch_up` 与零宿主机鼠标占用，`scrcpy` / `adbutils` 无需在 M1–M4 启用，仅作长期兜底预案保留。
2. **进入 M1 前置事项**：M0-A / M0-B / M0-C 三阶前置探针与安全验收已全部闭环，可正式进入 **M1（`lingpaw-protocol.v1.json` + FastAPI/WS + `2.5s` 心跳看门狗 + Electron `setContentProtection(true)` 最小托管条 + `Six Clocks` 日志）**。
