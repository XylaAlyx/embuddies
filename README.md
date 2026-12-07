# embuddy打工仔 · 基于 RDK S100 的具身桌面机械臂伙伴

> **DDC 2026 地瓜机器人黑客松 · 创意交互赛道作品**  
> 一个有实体、有表情、会帮你干活还会偷偷摸鱼的 6DoF 具身桌面「打工仔」。

---

## 公开仓库范围

本仓库公开现场 All-in-One 演示的总控代码。现场运行环境为 RDK S100 和 Python 3.10。

| 本仓库文件 | 用途 |
| :--- | :--- |
| `show.py` | 串联开场、翻盖、抓鼠标、前端互动、三杯辨球和谢幕 |
| `control_server.py` | 启动和停止演示，提供网页控制接口 |
| `intro.py` / `reset.py` | 开场动作、表情联动和归零 |

实机运行还需部署机械臂服务（`arm_catcher`，端口 8771）、三杯视觉服务（`shell_game_vision`，端口 8765）和演示网页（`digua-agent`），并准备本机的相机标定、示教点和控制令牌。机械臂服务使用 `fastouch_sdk` 0.1.7。下文的目录和命令记录了完整项目的开发与演示环境，其中 `demo_worker`、测试、仿真和配套资源在此次公开范围之外。

---

## 1. 项目简介

面向每天对着电脑的打工族与桌搭爱好者，解决传统 AI 助手仅停留在屏幕内、缺乏物理交互与情绪陪伴的痛点。项目基于 **地瓜机器人 RDK S100** 与 **鹿明 Lumos Touch（StarTouch）六自由度机械臂**，结合现场 3D 打印的手机表情屏支架，打造了一个能真实操作桌面物品、具备拟人化神态与多端互动能力的具身桌面伙伴 **embuddy打工仔**。

### 核心能力一览
- **拟人化表情与多端剧场**：机械臂搭载横屏手机作为「脸部表情屏」，联动电脑主屏、导播台与评委互动手柄，演绎完整「打工人的一天」。
- **自动翻开笔记本电脑**：通过重力补偿拖拽示教记录关键轨迹点，一键平滑掀开笔记本并自动回标准姿态。
- **AprilTag 视觉抓鼠标 & 物理控鼠**：腕部单目相机识别鼠标顶面 AprilTag，基于桌面射线求交精瞄抓取实体鼠标，并真实拖动鼠标操作电脑与启动「地瓜 Agent OS」。
- **物理控鼠摸鱼打游戏 & 老板键装乖**：实时预测打砖块（Breakout）/ Flappy Bird 状态并驱动机械臂拖鼠实战；支持一键「🚨 老板来了」秒切认真办公状态，并可邀请评委扫码/连线同玩。
- **桌面高精度视觉抓球**：完成 9×6 棋盘格相机内参标定（重投影误差 `0.7842 px`）与 Eye-in-Hand 手眼标定，支持桌面单目射线求交定位、正上方二次精瞄、下探中段实时 XY 闭环纠偏及滚球防误触机制。
- **MuJoCo 动力学仿真与策略训练**：基于官方 FastTouchV3 URDF 扩展含 3D 打印手机负载惯量的仿真模型，验证 30 cm 空中穿环投球（120 个留出环位通过 109 次）与地面击球滚球穿环策略。

---

## 2. 硬件配置与 3D 打印结构件

| 类别 | 配置说明 |
| :--- | :--- |
| **边缘主控平台** | 地瓜机器人 **RDK S100**（128 TOPS，板载 `can0` @ 1 Mbps） |
| **执行机构** | 鹿明 **Lumos Touch（StarTouch）** 6DoF 机械臂 + TypeLJ 两指夹爪 |
| **视觉传感器** | Eye-in-Hand 腕部 USB 单目相机 |
| **交互终端** | 横屏手机（表情屏 `/face`）+ 笔记本电脑（主舞台 `/stage` & 导播台 `/director`）+ 评委手机（互动手柄 `/judge`） |
| **现场 3D 打印件** | SolidWorks 现场建模打印：`手机壳.STL`、`手机夹子的蜘蛛.STL`、`地瓜拓展版蜘蛛.STL`、`电脑夹子.STL` |

---

## 3. 系统架构

```mermaid
flowchart LR
    subgraph S100["地瓜 RDK S100 (192.168.127.10)"]
        CAM["腕部 USB 相机"] --> VIS["单目视觉感知管线<br/>HSV+RANSAC / AprilTag / 射线求交"]
        VIS --> FSM["抓取与伺服状态机<br/>(grasp_execution / mouse_grasp)"]
        FSM --> CTRL["50Hz 运动控制与运动学<br/>(main.py :8771 / startouch_sdk)"]
        CTRL -- "CAN0 (1Mbps)" --> ARM["Lumos Touch 6DoF 机械臂 + 夹爪"]
    end

    subgraph HOST["上位机总编排 (demo_worker :8899)"]
        ORCH["8幕剧情编排器 & 姿态库<br/>(server.py / poses.json)"]
        GAME["打砖块物理控鼠闭环<br/>(breakout_arm_game.py :8788)"]
        AGENT["地瓜 Agent OS 工作台<br/>(digua_agent_ui)"]
    end

    ORCH -- "HTTP 控制 API" --> CTRL
    GAME -- "mouse_drive 实时拖鼠" --> CTRL
    ORCH -- "SSE 实时同步" --> FACE["手机表情屏 (/face)"]
    ORCH -- "SSE 实时同步" --> STAGE["电脑主屏舞台 (/stage)"]
    ORCH -- "SSE 实时同步" --> DIR["导播示教台 (/director)"]
    JUDGE["评委互动手柄 (/judge)"] -- "实时交互输入" --> ORCH
```

---

## 4. 8 幕「打工人」创意交互流程

1. **打工人睡觉**：机械臂低垂休眠，表情屏进入 `Zzz…` 状态。
2. **突然惊醒**：突然抬头惊醒，担心打卡迟到。
3. **叹气打开电脑**：拟人化叹气后执行掀盖轨迹，物理翻开笔记本电脑。
4. **抓鼠标开「地瓜 Agent」**：视觉识别抓取实体鼠标并点击启动「地瓜 Agent OS」。
5. **装模做样搬砖**：机械臂规律滑动鼠标，Agent 后台自动处理周报邮件、CI 测试、日程同步与 PPT 排版。
6. **偷瞄四周准备摸鱼**：左右转头观察工位环境，确认安全。
7. **物理控鼠摸鱼打游戏**：机械臂真实拖动实体鼠标玩打砖块 / Flappy Bird 闭环实战。
8. **邀请评委一起玩 & 老板键**：挥手邀请评委接入 `/judge` 同屏互动；触发 `🚨 老板来了` 立即秒切办公界面装乖。

---

## 5. 目录结构

| 文件 / 目录 | 说明 |
| :--- | :--- |
| `main.py` | RDK S100 主服务入口：50 Hz 机械臂控制线程、视觉管线、HTTP 控制 API（`:8771`） |
| `robot_controller.py` | Lumos Touch (`startouch_sdk`) 封装、官方 URDF 正逆运动学、关节安全限位、重力补偿接口 |
| `grasp_execution.py` | 桌面抓取状态机（精瞄、低通 XY 纠偏、滚球等待/跟随、`grasp_logs/` 自动日志） |
| `ball_detector.py` / `coordinate_transform.py` | HSV + RANSAC 圆拟合 + 卡尔曼跟踪、单目桌面射线求交 3D 定位与位姿 SLERP 插值 |
| `camera_calibration.py` / `handeye_calibration.py` / `handeye_control.py` | 9×6 棋盘格内参标定、Eye-in-Hand 手眼标定及专用 Web 标定控制台（`:8772`） |
| `laptop_open.py` | 笔记本自动翻盖脚本（支持重力补偿示教轨迹回放） |
| `mouse_grasp.py` | AprilTag 实体鼠标视觉定位、自动抓取与标准物理控鼠归位脚本 |
| `breakout_arm_game.py` | 机械臂物理拖动实体鼠标玩打砖块闭环系统（`:8788`） |
| `demo_worker/` | 多端联动总编排服务（`:8899`，含 `/face`、`/stage`、`/director`、`/judge`） |
| `digua_agent_ui/` | 「地瓜 Agent OS」自主办公模拟工作台前端 |
| `arm_throw.py` / `arm_hoops.py` / `ground_strike.py` / `phone_payload_urdf.py` | MuJoCo 物理仿真（含手机负载惯量建模）、30cm 穿环投球与地面滚球击球策略 |
| `tests/test_catcher_system.py` | 15 项自动化单元测试与端到端合成视频管线回归测试 |
| `config.rdk.json` | RDK S100 实机已验证标定参数与俯视位配置快照 |
| `AGENT_HANDOVER.md` | 面向队友与 AI Coding Agent 的实机交接指南与安全红线文档 |
| `rollup_banner/` | 80×200 cm 现场展位易拉宝源码与成品图 |

---

## 6. 快速复现与运行指南

### 6.1 RDK S100 端启动机械臂主服务
确认机械臂已稳固固定且 `can0`（1 Mbps）正常上线后，在 RDK S100 上启动核心控制与视觉服务：

```bash
cd /home/sunrise/arm_catcher
nohup python3 -u /home/sunrise/arm_catcher/main.py \
  --mode grasp --web-port 8771 --headless --execute \
  --config /home/sunrise/arm_catcher/config.json \
  >/home/sunrise/arm_catcher/grasp.log 2>&1 </dev/null &
```

### 6.2 上位机启动多端联动「打工人」总编排
在连接 RDK S100（默认 `192.168.127.10`）的笔记本上运行：

```bash
cd demo_worker
python server.py --panel-url http://192.168.127.10:8771 --port 8899 --execute
```

启动后分别打开：
- **导播与示教台**：`http://127.0.0.1:8899/director`
- **电脑主屏舞台**：`http://127.0.0.1:8899/stage`
- **手机表情屏（同局域网/热点）**：`http://<本机局域网IP>:8899/face`
- **评委互动手柄**：`http://<本机局域网IP>:8899/judge`

### 6.3 独立实机功能调用
```bash
# 1. 自动翻开笔记本电脑
python laptop_open.py

# 2. AprilTag 视觉抓取实体鼠标并归位至控鼠位姿
python mouse_grasp.py --home-first

# 3. 启动机械臂物理控鼠标打砖块游戏（访问 http://127.0.0.1:8788/）
python breakout_arm_game.py

# 4. 启动本地手眼标定与重力补偿拖拽专用控制台（访问 http://127.0.0.1:8772/）
python handeye_control.py --upstream http://127.0.0.1:8771 --port 8772
```

### 6.4 自动化回归测试
```bash
python -m pytest tests/test_catcher_system.py -q
# 预期结果：15 passed
```

### 6.5 MuJoCo 穿环投球仿真评估
```bash
python arm_hoops.py --eval-only \
  --resume models/lumos-throw/air_hoop_policy.npz \
  --results runs/teammate-demo \
  --ring-diameter-cm 30 --target 1.50 0.20 0.80 --video
```

---

## 7. 实机安全注意事项

1. **重启 CAN 服务前务必托扶或确认稳固支撑**：`startouch_sdk` 重连瞬间电机可能短暂失去保持力。
2. **保护已标定参数**：切勿直接用本地默认 `config.json` 覆盖 RDK S100 上的 `/home/sunrise/arm_catcher/config.json`（实机快照已备份于 `config.rdk.json`）。
3. **关节限位保护**：系统已通过 `SAFE_JOINT_LIMITS_DEG` 限制各轴运动范围，避免 J5 接近 `±90°` 奇异区。

---

## 8. AI Native 实践说明

- **运行时智能闭环**：腕部单目视觉检测与射线求交 3D 定位、滚球状态机自适应决策、MuJoCo 强化学习/策略优化、游戏落点预测与地瓜 Agent 工作台联动。
- **开发联调提效**：通过 `AGENT_HANDOVER.md` 规范人机与多 Agent 交接，结合 `grasp_logs/` 逐帧位姿日志实现“日志诊断 → 代码修复 → 15 项 pytest 回归 → 实机部署”的高效迭代闭环。
