"""Run the RoboFace and arm opening from the RDK. Preview is the default."""

import argparse
import json
import math
import sys
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4


@dataclass(frozen=True)
class Beat:
    title: str
    face: str
    joints: tuple[float, ...]
    seconds: float
    speed_deg_s: float = 8.0


BEATS = (
    Beat("零位待命", "sleepy", (0, 0, 0, 0, 0, 0), 0.3),
    Beat("先起身抬头", "surprised", (0, 15, -25, 0, 0, 0), 0.9, speed_deg_s=24.0),
    Beat("转向评委", "wink", (-60, 15, -25, 0, 0, 0), 1.1, speed_deg_s=24.0),
    Beat("朝评委点头", "joy", (-60, 15, -25, 28, 0, 0), 0.9, speed_deg_s=24.0),
    Beat("抬头致意", "love", (-60, 15, -25, -4, 0, 0), 0.7, speed_deg_s=24.0),
    Beat("高处转回工位方向", "curious", (0, 15, -25, 0, 0, 0), 1.1, speed_deg_s=24.0),
)
OUTRO_BEATS = (
    Beat("谢幕起身抬头", "happy", (0, 15, -25, 0, 0, 0), 0.9, speed_deg_s=22.0),
    Beat("转向评委谢幕", "wink", (-60, 15, -25, 0, 0, 0), 1.1, speed_deg_s=24.0),
    Beat("朝评委点头致谢", "joy", (-60, 15, -25, 28, 0, 0), 1.0, speed_deg_s=24.0),
    Beat("抬头比心致意", "love", (-60, 15, -25, -4, 0, 0), 1.2, speed_deg_s=24.0),
    Beat("转回正中待命", "happy", (0, 15, -25, 0, 0, 0), 0.9, speed_deg_s=24.0),
)
START_TOLERANCE_DEG = 2.0
MIN_JAW_HEIGHT_MM = 85.0


class Arm:
    def __init__(self, url):
        self.url = url.rstrip("/")
        self.opener = build_opener(ProxyHandler({}))
        self.pending = False

    def request(self, path, body=None):
        last_err = None
        for attempt in range(3):
            try:
                request = Request(self.url + path)
                if body is not None:
                    request.data = json.dumps(body).encode()
                    request.add_header("Content-Type", "application/json")
                    request.add_header("Origin", self.url)
                with self.opener.open(request, timeout=3.5) as response:
                    result = json.load(response)
                if result.get("ok") is False:
                    raise RuntimeError(result.get("message", "姿态接口拒绝操作"))
                return result
            except OSError as exc:
                last_err = exc
                time.sleep(0.15)
        raise last_err

    def status(self):
        return self.request("/api/status")

    def move(self, beat, previous):
        status = self.status()
        assert_idle(status)
        if joint_error(status["joints_deg"], previous) > 4.5:
            raise RuntimeError("两段之间的机械臂姿态发生变化")
        displacement = joint_error(status["joints_deg"], beat.joints)
        if displacement <= 0.5:
            return
        self.pending = True
        self.request("/api/positions", {
            "action": "apply", "angles": beat.joints, "confirmed": True,
            "speed_deg_s": beat.speed_deg_s,
        })
        deadline = time.monotonic() + displacement / beat.speed_deg_s + 3.5
        while time.monotonic() < deadline:
            status = self.status()
            phase = status.get("arm_phase")
            pos = status.get("position_presets", {})
            message = pos.get("message", "")
            if phase == "estop":
                raise RuntimeError(f"{beat.title}中断（急停）")
            if phase == "paused" and not pos.get("active"):
                if joint_error(status["joints_deg"], beat.joints) <= 3.5 or message == "已到位":
                    self.pending = False
                    return
            time.sleep(0.12)
        raise RuntimeError(f"{beat.title}未反馈到位")

    def stop(self):
        if self.pending:
            self.request("/api/positions", {"action": "stop"})
            self.pending = False


class DisplayCue:
    """Serve one cue at a time and wait for a RoboFace bridge to acknowledge it."""

    def __init__(self, bind_address, port, viewer_bridge_ip):
        self.lock = threading.Lock()
        self.cue = {}
        self.ack = None

        class Handler(BaseHTTPRequestHandler):
            def do_GET(handler):
                if not handler.allowed():
                    return
                with self.lock:
                    result = dict(self.cue)
                handler.reply(200, result)

            def do_POST(handler):
                if not handler.allowed():
                    return
                try:
                    size = int(handler.headers.get("Content-Length", "0"))
                    if not 0 < size <= 128:
                        raise ValueError
                    message = json.loads(handler.rfile.read(size))
                    cue_id = message.get("id")
                except (ValueError, TypeError, AttributeError):
                    handler.reply(400, {})
                    return
                with self.lock:
                    matched = bool(cue_id and cue_id == self.cue.get("id"))
                    if matched:
                        self.ack.set()
                handler.reply(200 if matched else 409, {})

            def allowed(handler):
                ip = handler.client_address[0]
                if not (ip in (bind_address, viewer_bridge_ip, "127.0.0.1") or ip.startswith("192.168.127.")):
                    handler.reply(403, {})
                    return False
                if handler.path != "/cue":
                    handler.reply(404, {})
                    return False
                return True

            def reply(handler, code, data):
                payload = json.dumps(data).encode()
                handler.send_response(code)
                handler.send_header("Content-Type", "application/json")
                handler.send_header("Cache-Control", "no-store")
                handler.send_header("Content-Length", str(len(payload)))
                handler.end_headers()
                handler.wfile.write(payload)

            def log_message(handler, *_args):
                pass

        self.server = ThreadingHTTPServer((bind_address, port), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def set_face(self, name):
        with self.lock:
            self.ack = threading.Event()
            self.cue = {"id": uuid4().hex, "name": name}

    def show(self, name):
        with self.lock:
            self.ack = threading.Event()
            self.cue = {"id": uuid4().hex, "name": name}
        started = time.monotonic()
        if not self.ack.wait(0.8):
            return -1
        return round((time.monotonic() - started) * 1000)


def joint_error(actual, goal):
    if len(actual) != 6 or any(not math.isfinite(value) for value in actual):
        raise ValueError("关节反馈无效")
    return max(abs(a - b) for a, b in zip(actual, goal))


def assert_idle(status):
    other_modes = ("teach_active", "drag_mode", "follow_enabled", "catch_armed", "mouse_grasp_active",
                   "grasp_active", "home_active", "throw_active")
    mouse = status.get("mouse_plane", {})
    if (not status.get("real_arm") or status.get("arm_phase") != "paused"
            or any(status.get(mode) for mode in other_modes)
            or mouse.get("active") or mouse.get("drive_active") or status.get("position_presets", {}).get("active")):
        raise RuntimeError("请先锁定机械臂并停止其他动作")


def check_trajectory(arm_directory, start):
    sys.path.insert(0, str(arm_directory))
    import numpy as np
    from robot_controller import RobotController

    config = json.loads((arm_directory / "config.json").read_text(encoding="utf-8"))
    model = RobotController(config["robot"]).kinematics
    if not model.using_urdf:
        raise RuntimeError("找不到鹿明 URDF")
    if any(j.urdf_limits_rad is None or not j.urdf_limits_rad[0] <= 0 <= j.urdf_limits_rad[1]
           for j in model.joints):
        raise RuntimeError("官方 URDF 的关节范围不包含六轴零位")
    limits = np.asarray(model.joint_limits_deg())
    offset = np.asarray(config["robot"]["grasp_offset_end_m"])
    half_gap = float(config["catcher"].get("gripper_max_opening_mm", 80)) / 2000
    jaw_points = np.array([offset, offset + [0, half_gap, 0], offset - [0, half_gap, 0]])
    previous = np.asarray(start)
    for index, beat in enumerate(BEATS):
        goal = np.asarray(beat.joints) if index else previous
        # The first beat holds the official home pose. Its J3 is outside the normal motion soft limits.
        if index and (np.any(goal < limits[:, 0]) or np.any(goal > limits[:, 1])):
            raise RuntimeError(f"{beat.title}超出软限位")
        path = np.linspace(previous, goal, 101)
        transforms = np.asarray([model.forward_kinematics(np.deg2rad(point)) for point in path])
        jaw_path = transforms[:, :3, 3, None] + transforms[:, :3, :3] @ jaw_points.T
        lowest = float(jaw_path[:, 2, :].min() * 1000)
        if lowest < MIN_JAW_HEIGHT_MM:
            raise RuntimeError(f"{beat.title}的指尖模型最低点 {lowest:.1f} mm 低于开场预检高度")
        print(f"{beat.title} · {beat.face} · 约 {beat.seconds:.1f} s · 段内指尖模型最低 Z {lowest:.1f} mm", flush=True)
        previous = goal
    end = (jaw_path[-1, :, 0] * 1000).round(1).tolist()
    print(f"终点末端 XYZ {end} mm（基座坐标）", flush=True)


def perform(arm, display, execute):
    previous = BEATS[0].joints
    for index, beat in enumerate(BEATS):
        elapsed_ms = display.show(beat.face)
        print(f"{beat.title} · 手机确认 {elapsed_ms} ms", flush=True)
        started = time.monotonic()
        if execute and index > 0:
            arm.move(beat, previous)
            previous = beat.joints
        time.sleep(max(0.3, beat.seconds - (time.monotonic() - started)))


def perform_outro(arm, display, execute):
    """Ending judge greeting mirroring the opening bow/nod sequence."""
    previous = None
    if execute:
        try:
            arm.request("/api/positions", {"action": "stop"})
        except Exception:
            pass
        status = arm.status()
        assert_idle(status)
        previous = tuple(float(x) for x in status["joints_deg"])
    for beat in OUTRO_BEATS:
        elapsed_ms = display.show(beat.face) if display is not None else -1
        print(f"[谢幕] {beat.title} · 手机确认 {elapsed_ms} ms", flush=True)
        started = time.monotonic()
        if execute:
            arm.move(beat, previous)
            previous = beat.joints
        time.sleep(max(0.3, beat.seconds - (time.monotonic() - started)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--face-only", action="store_true", help="只在手机上预演表情")
    mode.add_argument("--execute", action="store_true", help="执行实机关节动作")
    parser.add_argument("--arm-url", default="http://127.0.0.1:8771")
    parser.add_argument("--arm-directory", type=Path, default=Path.home() / "arm_catcher")
    parser.add_argument("--bind", default="192.168.127.10")
    parser.add_argument("--port", type=int, default=8792)
    parser.add_argument("--bridge-ip", default="192.168.127.11")
    args = parser.parse_args()
    arm = Arm(args.arm_url)
    try:
        if args.execute:
            status = arm.status()
            assert_idle(status)
            start = status["joints_deg"]
            if joint_error(start, BEATS[0].joints) > START_TOLERANCE_DEG:
                raise RuntimeError("请先用控制台归 0 位并锁定，开场从六轴零位开始")
        else:
            start = BEATS[0].joints
        check_trajectory(args.arm_directory, start)
        if args.face_only or args.execute:
            with DisplayCue(args.bind, args.port, args.bridge_ip) as display:
                try:
                    perform(arm, display, args.execute)
                finally:
                    arm.stop()
            print("开场完成，进入开盖或拿鼠标前的俯视准备位" if args.execute else "手机表情预演完成")
        else:
            print("轨迹预检通过。使用 --face-only 测表情，使用 --execute 才执行实机动作。")
        return 0
    except KeyboardInterrupt:
        print("开场已中断", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError) as error:
        print(f"[开场停止] {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
