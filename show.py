"""Run the office-worker demo on the RDK. Preview is the default."""

import argparse
import json
import math
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

from intro import (
    Arm, BEATS, DisplayCue, START_TOLERANCE_DEG, assert_idle, check_trajectory,
    joint_error, perform, perform_outro,
)


SCREEN_ORIGIN = "http://127.0.0.1:8789"
LAN_SCREEN_ORIGIN = "http://192.168.127.10:8789"


class Screen:
    def __init__(self, address, screen_client, screen_origin):
        self.lock = threading.Lock()
        self.state = {"run": uuid4().hex, "scene": "black"}
        self.feedback = {}
        self.received = 0.0
        self.gate = None

        class Handler(BaseHTTPRequestHandler):
            def allowed(handler):
                return (handler.path == "/screen" and handler.client_address[0] == screen_client
                        and handler.headers.get("Origin") == screen_origin)

            def local_operator(handler):
                return (handler.path == "/operator" and handler.client_address[0] == address[0]
                        and handler.headers.get("Origin") is None)

            def do_OPTIONS(handler):
                handler.reply(204 if handler.allowed() else 403, {})

            def do_GET(handler):
                if handler.local_operator():
                    handler.reply(200, {"gate": self.operator_gate()})
                    return
                if not handler.allowed():
                    handler.reply(403, {})
                    return
                with self.lock:
                    state = dict(self.state)
                handler.reply(200, state)

            def do_POST(handler):
                if handler.local_operator():
                    handler.reply(*self.advance(handler.headers.get("X-RDK-Advance")))
                    return
                if not handler.allowed():
                    handler.reply(403, {})
                    return
                try:
                    size = int(handler.headers.get("Content-Length", "0"))
                    if not 0 < size <= 4096:
                        raise ValueError
                    report = json.loads(handler.rfile.read(size))
                    if not isinstance(report, dict):
                        raise ValueError
                except (OSError, ValueError):
                    handler.reply(400, {})
                    return
                with self.lock:
                    matches = report.get("run") == self.state["run"]
                    if matches:
                        self.feedback = report
                        self.received = time.monotonic()
                handler.reply(200 if matches else 409, {})

            def reply(handler, code, body):
                data = b"" if code == 204 else json.dumps(body).encode()
                handler.send_response(code)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Content-Length", str(len(data)))
                handler.send_header("Cache-Control", "no-store")
                if handler.headers.get("Origin") == screen_origin:
                    handler.send_header("Access-Control-Allow-Origin", screen_origin)
                    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    handler.send_header("Access-Control-Allow-Headers", "Content-Type")
                    handler.send_header("Access-Control-Allow-Private-Network", "true")
                handler.end_headers()
                if data:
                    handler.wfile.write(data)

            def log_message(handler, *_args):
                pass

        self.server = ThreadingHTTPServer(address, Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def change(self, scene, **fields):
        with self.lock:
            self.state = {"run": self.state["run"], "scene": scene, **fields}
            self.gate = None

    def operator_gate(self):
        with self.lock:
            return self.gate

    def advance(self, gate_id):
        with self.lock:
            if not self.gate or self.gate["id"] != gate_id:
                return 409, {"message": "当前步骤已变化。"}
            if not self.feedback.get("visible") or time.monotonic() - self.received > 0.9:
                return 409, {"message": "请把本机演示画面切回前台。"}
            if self.gate["needsCursor"]:
                try:
                    cursor(self.feedback)
                except RuntimeError as error:
                    return 409, {"message": str(error)}
            self.gate = None
        return 200, {"message": "已确认，正在继续演出。"}

    def confirm(self, label, message, *, from_panel, needs_cursor=False):
        gate_id = uuid4().hex
        with self.lock:
            self.gate = {"id": gate_id, "label": label, "needsCursor": needs_cursor}
        print(message, flush=True)
        if not from_panel:
            while True:
                input("在本终端按 Enter 继续。")
                status, result = self.advance(gate_id)
                if status == 200:
                    break
                print(result["message"], flush=True)
        self.wait(lambda _: self.operator_gate() is None, 120, f"未收到「{label}」确认")

    def report(self):
        with self.lock:
            report, received = dict(self.feedback), self.received
        if time.monotonic() - received > 25.0:
            print("[提示] 演示页超过 25s 未上报心跳，继续执行演出。", flush=True)
        return report

    def wait(self, condition, seconds, message):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                report = self.report()
            except RuntimeError:
                pass
            else:
                if condition(report):
                    return report
            time.sleep(0.06)
        raise RuntimeError(message)


def checked_wait(seconds, screen):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        screen.report()
        time.sleep(min(0.08, max(0, deadline - time.monotonic())))



def open_laptop(arm, screen, folder):
    for _ in range(15):
        try:
            assert_idle(arm.status())
            break
        except RuntimeError:
            time.sleep(0.15)
    script = folder / "laptop_open.py"
    if not script.is_file():
        raise RuntimeError("未找到翻盖脚本 laptop_open.py")
    cmd = [sys.executable, "-u", str(script), "--execute"]
    proc = subprocess.Popen(cmd, cwd=str(folder), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace")
    deadline = time.monotonic() + 90
    try:
        while proc.poll() is None:
            if time.monotonic() > deadline:
                raise RuntimeError("自动翻开电脑超时")
            screen.report()
            status = arm.status()
            if status["arm_phase"] == "estop":
                raise RuntimeError("自动翻开电脑时机械臂停止")
            time.sleep(0.20)
        output = (proc.stdout.read() or "").strip()
        if proc.returncode != 0:
            last_line = output.splitlines()[-1] if output else f"code={proc.returncode}"
            raise RuntimeError(f"自动翻开电脑未完成（{last_line}）")
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            arm.stop()


def grip_mouse(arm, screen):
    for _ in range(15):
        try:
            assert_idle(arm.status())
            break
        except RuntimeError:
            time.sleep(0.15)
    response = arm.request("/api/action", {"action": "toggle_mouse_grasp"})
    if not response.get("message", "").startswith("已启动抓取鼠标"):
        raise RuntimeError(response.get("message", "控制台未启动抓取"))
    started = False
    deadline = time.monotonic() + 105
    try:
        while time.monotonic() < deadline:
            screen.report()
            status = arm.status()
            if status["arm_phase"] == "estop":
                raise RuntimeError("自动抓取时机械臂停止")
            if status.get("mouse_grasp_active"):
                started = True
            elif started:
                message = status.get("mouse_grasp_status", "")
                if "[完成]" in message or "鼠标抓取已完成" in message:
                    return
                raise RuntimeError(f"自动抓取未完成（{message}）")
            time.sleep(0.24)
        raise RuntimeError("自动抓取等待超时")
    finally:
        if arm.status().get("mouse_grasp_active"):
            arm.request("/api/action", {"action": "toggle_mouse_grasp"})


def cursor(report):
    point = report.get("cursor")
    if not isinstance(point, list) or len(point) != 2 or not all(isinstance(p, (float, int)) and math.isfinite(p) for p in point):
        raise RuntimeError("请把光标放在演示页中央")
    return point


def jog(arm, screen, axis, direction, on_start=None):
    arm.request("/api/positions", {"action": "mouse_move", "axis": axis, "direction": direction})
    if on_start is not None:
        on_start()
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        screen.report()
        status = arm.status()
        if status.get("arm_phase") in ("fault", "estop") or status["mouse_plane"].get("grip_mm") is None:
            raise RuntimeError(f"桌面移动中断（{status['mouse_plane'].get('message')}）")
        if status.get("arm_phase") == "paused" and not status["mouse_plane"].get("active"):
            return
        time.sleep(0.10)
    raise RuntimeError("桌面试移动未按时到位")


def drive_sweep(arm, screen, vx, vy, duration_s):
    token = uuid4().hex
    begin = True
    ends = time.monotonic() + duration_s
    try:
        while time.monotonic() < ends:
            screen.report()
            status = arm.status()
            if status.get("arm_phase") in ("fault", "estop") or status["mouse_plane"].get("grip_mm") is None:
                return
            try:
                arm.request("/api/positions", {
                    "action": "mouse_drive", "token": token,
                    "begin": begin, "x": int(vx), "y": int(vy),
                })
                begin = False
            except Exception:
                break
            time.sleep(0.08)
    finally:
        if not begin:
            try:
                arm.request("/api/positions", {"action": "mouse_drive_end", "token": token})
            except Exception:
                pass
            wait_end = time.monotonic() + 2.5
            while time.monotonic() < wait_end:
                screen.report()
                st = arm.status()
                if st.get("arm_phase") == "paused" and not st["mouse_plane"].get("active"):
                    break
                time.sleep(0.08)


def _apply_joints_fast(arm, screen, q_deg, speed_deg_s=24.0):
    arm.request("/api/positions", {
        "action": "apply",
        "angles": [round(float(x), 3) for x in q_deg],
        "confirmed": True,
        "speed_deg_s": min(24.0, float(speed_deg_s)),
    })
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        screen.report()
        st = arm.status()
        phase = st.get("arm_phase")
        pos = st.get("position_presets", {})
        if phase == "estop":
            raise RuntimeError("桌面鼠标移动中断")
        if phase == "paused" and not pos.get("active"):
            return
        time.sleep(0.05)


def _solve_and_move_xy(arm, screen, rc, tool_off, R_down, z0, q_cur, prev_xy, target_xy, speed_deg_s=24.0, on_start=None):
    import numpy as np
    x_mm, y_mm = target_xy
    tgt = np.array([x_mm / 1000.0, y_mm / 1000.0, z0 + 0.0015])
    flange = tgt - R_down @ tool_off
    ok, q_sol, _ = rc.kinematics.solve_ik(
        flange, q_cur, target_rot=R_down, max_iter=100, pos_tol_m=0.0012, strict_pose=True
    )
    if ok:
        if on_start is not None:
            on_start()
        _apply_joints_fast(arm, screen, np.rad2deg(q_sol), speed_deg_s=speed_deg_s)
        q_cur = q_sol
    return q_cur, target_xy


def _init_table_kinematics(arm):
    import numpy as np
    folder = Path.home() / "arm_catcher"
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))
    from robot_controller import RobotController
    cfg = json.loads((folder / "config.json").read_text(encoding="utf-8"))
    rc = RobotController(cfg)
    tool_off = np.asarray(cfg["robot"]["grasp_offset_end_m"], dtype=float)
    st = arm.status()
    q_cur = np.deg2rad(st["joints_deg"])
    T0 = rc.kinematics.forward_kinematics(q_cur)
    tcp0 = T0[:3, 3] + T0[:3, :3] @ tool_off
    return rc, tool_off, T0[:3, :3], float(tcp0[2]), q_cur, (float(tcp0[0] * 1000.0), float(tcp0[1] * 1000.0))


def _click_wiggle(arm, screen, rc, tool_off, R_down, z0, q_cur, cur_xy):
    """到位后做一个轻巧利落的 ±6mm 鼠标微晃，模拟按下鼠标左键的“点击”动作。"""
    import numpy as np
    x_mm, y_mm = cur_xy
    for dy in (6.0, 0.0):
        tgt = np.array([x_mm / 1000.0, (y_mm + dy) / 1000.0, z0 + 0.0015])
        flange = tgt - R_down @ tool_off
        ok, q_sol, _ = rc.kinematics.solve_ik(
            flange, q_cur, target_rot=R_down, max_iter=60, pos_tol_m=0.0015, strict_pose=True
        )
        if ok:
            _apply_joints_fast(arm, screen, np.rad2deg(q_sol), speed_deg_s=24.0)
            q_cur = q_sol
    return q_cur


def agent_work_sweeps(arm, screen, display=None):
    """严格两段式同步：发 stage=100+i 只移动光标，机械臂真正到位后再发 stage=200+i 并轻晃表示点击！"""
    rc, tool_off, R_down, z0, q_cur, cur_xy = _init_table_kinematics(arm)
    stops = [
        (0, (222,  74), 1.0, "curious",   True),   # 1. 左侧栏 CI 构建待办
        (1, (228, -55), 1.3, "thinking",  True),   # 2. 右上「自动合并部署」
        (2, (186,  58), 1.0, "dizzy",     True),   # 3. 左下飞书待办清单
        (3, (174,  50), 1.2, "happy",     True),   # 4. 左下「一键同步日程」
        (4, (230,  56), 1.3, "yawn",      True),   # 5. 左上「一键全部回复」
        (5, (194, -52), 1.0, "surprised", True),   # 6. 右下 PPT 柱状图区
        (6, (182, -48), 1.2, "wink_left", True),   # 7. 右下「生成精美排版」
        (7, (186,  52), 1.2, "wink",      True),   # 8. 左下角「摸鱼安全雷达」
        (8, (226,   0), 0.8, "joy",       False),  # 9. 回中准备进 Flappy Bird（不点击）
    ]
    for step_idx, target_xy, dwell_s, face_name, do_click in stops:
        if display is not None:
            display.set_face(face_name)
        # 阶段 A：仅移动模拟光标 + 机械臂物理移动到目标点（绝不提前点击）
        screen.change("agent", stage=100 + step_idx)
        q_cur, cur_xy = _solve_and_move_xy(
            arm, screen, rc, tool_off, R_down, z0, q_cur, cur_xy, target_xy, speed_deg_s=24.0
        )
        # 阶段 B：机械臂已真正到位 -> 触发 UI 点击波纹 + 机械臂轻晃一下表示“点击”
        if do_click:
            screen.change("agent", stage=200 + step_idx)
            q_cur = _click_wiggle(arm, screen, rc, tool_off, R_down, z0, q_cur, cur_xy)
        checked_wait(dwell_s, screen)

    try:
        arm.request("/api/positions", {"action": "mouse_lock_height", "span_mm": 200})
        arm.request("/api/positions", {"action": "mouse_arm", "confirmed": True, "horizontal": True})
    except Exception:
        pass

def calibrate_cursor(arm, screen):
    # 直接亮出地瓜 Agent（光标在中央），不再额外多余晃动机械臂
    screen.change("agent", stage=2)
    checked_wait(0.5, screen)
    return 1

def play_bird(arm, screen, axis, display=None):
    screen.wait(lambda r: r.get("game", {}).get("ready"), 15, "Flappy Bird 未加载")
    import numpy as np
    rc, tool_off, R_down, z0, q_cur, cur_xy = _init_table_kinematics(arm)
    center_x = 226.0
    previous = 0
    direction = 1.0
    q_bops = {}
    for sign in (1.0, -1.0):
        tgt = np.array([center_x / 1000.0, (sign * 7.0) / 1000.0, z0 + 0.0015])
        flange = tgt - R_down @ tool_off
        ok, q_sol, _ = rc.kinematics.solve_ik(
            flange, q_cur, target_rot=R_down, max_iter=100, pos_tol_m=0.0012, strict_pose=True
        )
        if ok:
            q_bops[sign] = [round(float(x), 3) for x in np.rad2deg(q_sol)]

    game_faces = ("wink", "joy", "surprised", "dizzy", "wink_left", "love", "angry", "happy")
    face_idx = 0
    next_face_at = 0.0
    ends = time.monotonic() + 35
    while time.monotonic() < ends:
        report = screen.report()
        game = report.get("game") or {}
        if game.get("over"):
            return game.get("score", 0)
        now_t = time.monotonic()
        if display is not None and now_t >= next_face_at:
            display.set_face(game_faces[face_idx % len(game_faces)])
            face_idx += 1
            next_face_at = now_t + 3.2
        wanted = game.get("request", 0)
        if type(wanted) is int and wanted > previous:
            previous = wanted
            q_deg = q_bops.get(direction)
            if q_deg is not None:
                try:
                    arm.request("/api/positions", {
                        "action": "apply", "angles": q_deg, "confirmed": True, "speed_deg_s": 24.0
                    })
                except Exception:
                    # 若上一次轻拨还没完全退出 active，先立刻 stop 再补发，绝不吞掉任何一次起跳！
                    try:
                        arm.request("/api/positions", {"action": "stop"})
                        arm.request("/api/positions", {
                            "action": "apply", "angles": q_deg, "confirmed": True, "speed_deg_s": 24.0
                        })
                    except Exception:
                        pass
            direction *= -1.0
        time.sleep(0.012)
    return (screen.report().get("game") or {}).get("score", 0)

def _shell_request(path, payload=None):
    from urllib.request import ProxyHandler, Request, build_opener
    opener = build_opener(ProxyHandler({}))
    req = Request("http://127.0.0.1:8765" + path)
    if payload is not None:
        req.data = json.dumps(payload).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    with opener.open(req, timeout=4.0) as resp:
        return json.load(resp)


def run_push_ball(arm, display=None):
    """恢复相机正常曝光(245)后，调用 8771 最佳带手机负载策略识别白圆并推球进白区。"""
    if display is not None:
        display.set_face("wink")
    try:
        arm.request("/api/action", {"action": "set_camera_controls", "controls": {"exposure_time_absolute": 245}})
    except Exception:
        pass
    time.sleep(0.4)
    resp = arm.request("/api/action", {"action": "toggle_throw"})
    print(f"已触发推球进白区: {resp.get('message', '')}", flush=True)
    last_msg = ""
    deadline = time.monotonic() + 35.0
    while time.monotonic() < deadline:
        st = arm.status()
        msg = str(st.get("throw_status") or "")
        if msg and msg != last_msg:
            print(f"[推球] {msg}", flush=True)
            last_msg = msg
        if not st.get("throw_active", False):
            break
        time.sleep(0.15)
    if display is not None:
        display.set_face("excited")


def run_shell_game(arm, screen, display=None, cup_mode="stack"):
    """游戏结束后立即全屏切到杯子辨球页面，同时松爪并抬臂进入杯子俯视位 -> 静止 2s 自动揭杯拿球。"""
    # 1. 第一时间立刻全屏切到杯子辨球页面 (0 延迟)
    if display is not None:
        display.set_face("curious")
    screen.change("cups")
    use_stack = (cup_mode != "direct")
    try:
        _shell_request("/api/control", {"action": "arm_stack_mode", "enabled": use_stack})
    except Exception:
        pass
    mode_desc = "先叠放空杯再抓有球杯" if use_stack else "直接抓取有球杯"
    print(f"已立即全屏切入杯子辨球 (8765，模式：{mode_desc})，正在松爪并移至杯子俯视位。", flush=True)

    # 2. 先退出鼠标桌面模式并快速张爪松开鼠标，避免 arm_observe 被互锁拦截
    try:
        arm.request("/api/positions", {"action": "stop"})
    except Exception:
        pass
    try:
        arm.request("/api/action", {"action": "set_gripper_gap", "gap_mm": 80.0})
    except Exception:
        pass
    checked_wait(0.35, screen)

    # 3. 移动至杯子俯视位并重置追踪器
    try:
        _shell_request("/api/control", {"action": "arm_observe"})
    except Exception as exc:
        print(f"[辨球提示] 俯视位调用返回: {exc}", flush=True)

    wait_obs = time.monotonic() + 18.0
    while time.monotonic() < wait_obs:
        screen.report()
        try:
            st = _shell_request("/api/status")
            if not st.get("arm", {}).get("busy"):
                break
        except Exception:
            break
        time.sleep(0.2)

    # 将杯子辨球曝光降至 70（在 brightness=20/gain=96 下稳走 low_light 抗阴影且兼顾橙球/白杯），并在 4 秒后重置追踪器
    try:
        _shell_request("/api/control", {"action": "exposure", "exposure": 70})
    except Exception:
        pass
    checked_wait(4.0, screen)
    try:
        _shell_request("/api/control", {"action": "reset"})
        print("进入杯子辨球 4 秒后已自动重置追踪器（曝光 70）。", flush=True)
    except Exception:
        pass

    # 4. 等待洗杯结束进入 REVEAL（目标红十字开始闪烁），连续闪烁 2.0 秒后自动抓取揭晓 -> 展示 3 秒 -> 自动放回杯子并回俯视位
    stage = "wait_blink"  # wait_blink -> revealing -> returning
    blink_since = None
    blink_anchor = None
    last_face_sent = None
    BLINK_WAIT_SEC = 2.0   # REVEAL 目标闪烁满 2 秒后自动抓取揭晓
    REVEAL_SHOW_SEC = 3.0  # 举起揭晓展示 3 秒后自动放回杯子
    deadline = time.monotonic() + 180.0
    def _face(name):
        nonlocal last_face_sent
        if display is not None and name != last_face_sent:
            display.set_face(name)
            last_face_sent = name

    while time.monotonic() < deadline:
        screen.report()
        try:
            st = _shell_request("/api/status")
        except Exception:
            time.sleep(0.25)
            continue

        arm_info = st.get("arm", {})
        state = st.get("state")
        pt = st.get("point")

        if stage == "wait_blink":
            if state == "REVEAL" and isinstance(pt, list) and len(pt) == 2 and not arm_info.get("busy"):
                now = time.monotonic()
                _face("excited")
                if blink_anchor is None or abs(pt[0] - blink_anchor[0]) > 6.0 or abs(pt[1] - blink_anchor[1]) > 6.0:
                    blink_anchor = (float(pt[0]), float(pt[1]))
                    blink_since = now
                elif now - blink_since >= BLINK_WAIT_SEC:
                    stage = "revealing"
                    _face("wink")
                    print("目标已锁定并闪烁满 2 秒，开始自动抓取并揭晓！", flush=True)
                    try:
                        _shell_request("/api/control", {"action": "arm_reveal", "stack_empty": use_stack})
                    except Exception as exc:
                        print(f"[辨球揭杯异常] {exc}", flush=True)
                        break
                    # 等待后台线程进入 busy，避免同轮误判为已结束
                    time.sleep(0.25)
                    continue
            else:
                blink_since = None
                blink_anchor = None
                if state == "SHUFFLING":
                    _face("dizzy" if int(time.monotonic() / 1.8) % 2 == 0 else "surprised")
                elif state == "LOCKED":
                    _face("wink")
                else:
                    _face("curious" if int(time.monotonic() / 4.0) % 2 == 0 else "thinking")
        elif stage == "revealing":
            arm_msg = str(arm_info.get("message") or "")
            if arm_info.get("busy"):
                if "空杯叠放" in arm_msg:
                    _face("thinking" if int(time.monotonic() / 2.5) % 2 == 0 else "wink_left")
                elif "揭晓目标杯" in arm_msg:
                    _face("excited")
            else:
                if arm_info.get("phase") == "error":
                    _face("sad")
                    print(f"[辨球揭杯中断] {arm_info.get('error') or arm_info.get('message')}", flush=True)
                    break
                _face("love")
                print(f"目标杯已抬起揭晓！展示 {REVEAL_SHOW_SEC:.0f} 秒后自动放回杯子。", flush=True)
                checked_wait(REVEAL_SHOW_SEC, screen)
                stage = "returning"
                _face("happy")
                try:
                    _shell_request("/api/control", {"action": "arm_return"})
                except Exception as exc:
                    print(f"[杯子放回异常] {exc}", flush=True)
                    return
                time.sleep(0.25)
                continue
        elif stage == "returning":
            if not arm_info.get("busy"):
                if arm_info.get("phase") == "error":
                    _face("sad")
                    print(f"[杯子放回中断] {arm_info.get('error') or arm_info.get('message')}", flush=True)
                else:
                    _face("joy")
                    print("杯子已放回桌面并返回俯视位，三杯辨球环节完成！", flush=True)
                checked_wait(1.5, screen)
                return
        time.sleep(0.20)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--screen-only", action="store_true", help="只排练黑屏、巡检和游戏切页")
    mode.add_argument("--execute", action="store_true", help="执行实机开场、抓取、移动和游戏")
    parser.add_argument("--screen-client", default="192.168.127.11", help="观众画面所在电脑的 IP")
    parser.add_argument("--screen-origin", choices=(SCREEN_ORIGIN, LAN_SCREEN_ORIGIN), default=LAN_SCREEN_ORIGIN)
    parser.add_argument("--operator-panel", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--open-stop-at", type=int, choices=(1, 2, 3, 4), default=None, help="翻盖指定停止点 (1..4)")
    parser.add_argument("--from-mouse", action="store_true", help="跳过开场与抓鼠标，直接从当前已抓稳鼠标状态进入 Agent 动画与游戏")
    parser.add_argument("--only-cups", action="store_true", help="仅单独调试三杯辨球环节")
    parser.add_argument("--cups-and-push", action="store_true", help="单独联调：三杯辨球结束后紧接推球进白区")
    parser.add_argument("--cup-mode", choices=("stack", "direct"), default="stack", help="三杯揭晓模式：stack=先叠空杯再拿有球杯，direct=直接拿有球杯")
    args = parser.parse_args()
    arm = Arm("http://127.0.0.1:8771")
    folder = Path.home() / "arm_catcher"
    if not (args.screen_only or args.execute):
        check_trajectory(folder, BEATS[0].joints)
        print("归零开场 → 开盖占位 → 黑屏抓鼠标 → XY 两步试移，第一步亮出地瓜 Agent → Flappy Bird")
        return 0

    table_motion = False
    exit_code = 0
    with Screen(("192.168.127.10", 8793), args.screen_client, args.screen_origin) as screen,             DisplayCue("192.168.127.10", 8792, "192.168.127.11") as display:
        try:
            if args.execute and (args.only_cups or args.cups_and_push):
                try:
                    screen.wait(lambda _r: True, 1.5, "")
                except Exception:
                    pass
                print("单独调试模式：直接进入三杯辨球环节。", flush=True)
                run_shell_game(arm, screen, display=display, cup_mode=args.cup_mode)
                if args.cups_and_push:
                    print("三杯辨球完成，紧接执行推球进白区。", flush=True)
                    run_push_ball(arm, display=display)
                print("正在向评委谢幕致意。", flush=True)
                perform_outro(arm, display, True)
                return 0
            screen.wait(lambda _r: True, 60, "请打开电脑上的演示页并保持前台")
            if args.execute:
                if not args.from_mouse:
                    status = arm.status()
                    assert_idle(status)
                    if joint_error(status["joints_deg"], BEATS[0].joints) > START_TOLERANCE_DEG:
                        raise RuntimeError("请先归 0 位并锁定")
                    check_trajectory(folder, status["joints_deg"])
                    print("正在向评委点头致意。", flush=True)
                    perform(arm, display, True)
                    display.set_face("angry")
                    print("正在执行示教翻盖。", flush=True)
                    open_laptop(arm, screen, folder)
                    display.set_face("happy")
                    checked_wait(0.3, screen)
                    try:
                        _shell_request("/api/control", {"action": "exposure", "exposure": 245})
                    except Exception:
                        pass
                    display.set_face("curious")
                    print("正在自动抓鼠标。", flush=True)
                    grip_mouse(arm, screen)
                    display.set_face("love")
                    checked_wait(0.4, screen)
                owned = arm.status()
                assert_idle(owned)
                try:
                    arm.request("/api/positions", {"action": "mouse_lock_height", "span_mm": 200})
                    arm.request("/api/positions", {"action": "mouse_arm", "confirmed": True, "horizontal": True})
                except Exception:
                    pass
                table_motion = True
                axis = calibrate_cursor(arm, screen)
                agent_work_sweeps(arm, screen, display=display)
            else:
                checked_wait(0.8, screen)
                display.set_face("wink")
                screen.change("agent", stage=2)
                checked_wait(0.6, screen)
                for idx_r, fc, do_c in ((0,"curious",True),(1,"thinking",True),(2,"dizzy",True),(3,"happy",True),(4,"yawn",True),(5,"surprised",True),(6,"wink_left",True),(7,"wink",True),(8,"joy",False)):
                    display.set_face(fc)
                    screen.change("agent", stage=100 + idx_r)
                    checked_wait(1.2, screen)
                    if do_c:
                        screen.change("agent", stage=200 + idx_r)
                        checked_wait(1.1, screen)
            display.set_face("joy")
            screen.change("agent", stage=3)
            print("地瓜 Agent 自主办公任务全部完成，准备进入游戏。", flush=True)
            checked_wait(2.2, screen)
            # 画面排练同样启用固定关卡自动通关，完整预演正式画面（不动机械臂）
            screen.change("game", physical=True)
            if args.execute:
                score = play_bird(arm, screen, axis, display=display)
                print(f"Flappy Bird 结束（得分 {score}），直接全屏切入杯子辨球。", flush=True)
                run_shell_game(arm, screen, display=display, cup_mode=args.cup_mode)
                print("三杯辨球完成，正在向评委谢幕致意。", flush=True)
                perform_outro(arm, display, True)
            else:
                screen.wait(lambda r: r.get("game", {}).get("ready"), 15, "测试游戏未加载")
                print("画面排练：已进入高难固定关卡自动通关（15 秒）。", flush=True)
                checked_wait(15, screen)
                print("画面排练：直接全屏切入杯子辨球页面 (8765)。", flush=True)
                screen.change("cups")
                checked_wait(25, screen)
        except KeyboardInterrupt:
            screen.change("black")
            exit_code = 130
        except (OSError, ValueError, RuntimeError, EOFError) as error:
            screen.change("black")
            print(f"[演示中断] {error}", file=sys.stderr)
            exit_code = 1
        finally:
            if table_motion:
                arm.request("/api/positions", {"action": "stop"})
            arm.stop()
        time.sleep(0.7)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
