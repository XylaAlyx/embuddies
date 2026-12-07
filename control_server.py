"""Serve the S100 control panel and its legacy Windows launcher."""

import argparse
import hmac
import json
import signal
import subprocess
import sys
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address, ip_network
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

PANEL_HOST = "127.0.0.1:8789"
LAN_PANEL_HOST = "192.168.127.10:8789"
DEMO_SUBNET = ip_network("192.168.127.0/24")
BOARD_HOST = "192.168.127.10:8794"
DESKTOP_ON_BOARD = "192.168.127.11"
OPERATOR_URL = "http://192.168.127.10:8793/operator"
READ_ROUTES = {"/control/status", "/control/face-state"}
ACTION_ROUTES = {"/control/rehearse", "/control/start", "/control/stop", "/control/reset", "/control/advance", "/control/open-teach", "/control/open-all", "/control/from-mouse", "/control/grip-open", "/control/grip-close", "/control/only-cups", "/control/push-ball", "/control/cups-and-push", "/control/cup-mode-stack", "/control/cup-mode-direct"}


class BoardRuns:
    def __init__(self):
        from intro import Arm, assert_idle, joint_error

        self.arm = Arm("http://127.0.0.1:8771")
        self.assert_idle = assert_idle
        self.joint_error = joint_error
        self.lock = threading.Lock()
        self.process = None
        self.mode = None
        self.line = ""
        self.exit_code = None
        self.sleep_after_reset = False
        self.cup_reveal_mode = "stack"
        self.teach_recording = False
        self.teach_stop = threading.Event()
        self.teach_thread = None
        self.teach_samples = []
        self.teach_path = Path.home() / "arm_catcher" / "laptop_open_teach.json" 
        self.opener = build_opener(ProxyHandler({}))

    def arm_state(self):
        try:
            status = self.arm.status()
            self.assert_idle(status)
            error_deg = self.joint_error(status["joints_deg"], [0] * 6)
            if error_deg > 2.0:
                return False, True, f"偏离零位最多 {error_deg:.1f}°。点击「复位」归零。"
        except (OSError, RuntimeError, ValueError, KeyError) as error:
            return False, False, str(error)
        return True, True, "六轴归零，机械臂待命。"

    def status(self):
        with self.lock:
            running = self.process is not None
            result = {"running": running, "mode": self.mode, "message": self.line, "exitCode": self.exit_code}
        if running:
            ready, can_reset = False, False
            arm_message = "机械臂正在复位。" if result["mode"] == "reset" else "演示正在运行。"
        else:
            ready, can_reset, arm_message = self.arm_state()
        gate = None
        if running and result["mode"] == "live":
            _, operator = self.screen_operator()
            gate = operator.get("gate")
        saved_pts = 0
        if self.teach_path.is_file():
            try:
                saved_pts = len(json.loads(self.teach_path.read_text(encoding="utf-8")).get("points", []))
            except Exception:
                pass
        with self.lock:
            teach_state = {"recording": self.teach_recording, "samples": len(self.teach_samples), "savedPoints": saved_pts}
        throw_active = False
        throw_status = ""
        try:
            ast = self.arm.status()
            throw_active = bool(ast.get("throw_active", False))
            throw_status = str(ast.get("throw_status", "") or "")
        except Exception:
            pass
        with self.lock:
            cup_mode = self.cup_reveal_mode
        return {**result, "ready": ready, "canReset": can_reset, "armMessage": arm_message, "next": gate, "openTeach": teach_state, "throwActive": throw_active, "throwStatus": throw_status, "cupRevealMode": cup_mode}

    def set_cup_mode(self, mode):
        mode = "direct" if mode == "direct" else "stack"
        with self.lock:
            self.cup_reveal_mode = mode
            label = "已切换揭杯模式：先叠空杯再拿有球杯" if mode == "stack" else "已切换揭杯模式：直接拿有球杯"
            self.line = label
        try:
            req = Request(
                "http://127.0.0.1:8765/api/control",
                data=json.dumps({"action": "arm_stack_mode", "enabled": mode == "stack"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.opener.open(req, timeout=2.0):
                pass
        except Exception:
            pass
        return 200, {"cupRevealMode": mode, "message": label}

    def face_state(self):
        with self.lock:
            return {"sleepy": self.sleep_after_reset}


    def _downsample_teach(self, samples):
        """强制保留初始点与终点，中间按关节变化 >= 12° 或夹爪变化 >= 10mm 抽取若干关键点。"""
        if len(samples) <= 2:
            return list(samples)
        picked = [samples[0]]
        last = samples[0]
        for s in samples[1:-1]:
            dq = max(abs(a - b) for a, b in zip(s["joints_deg"], last["joints_deg"]))
            dg = abs((s.get("gripper_gap_mm") or 0.0) - (last.get("gripper_gap_mm") or 0.0))
            if s.get("force") or dq >= 12.0 or dg >= 10.0:
                picked.append(s)
                last = s
        # 如果最后选中的中间点离终点太近（< 3° 且夹爪差 < 4mm），用终点替换它，否则直接追加终点
        end = samples[-1]
        if len(picked) > 1:
            dq_end = max(abs(a - b) for a, b in zip(end["joints_deg"], picked[-1]["joints_deg"]))
            dg_end = abs((end.get("gripper_gap_mm") or 0.0) - (picked[-1].get("gripper_gap_mm") or 0.0))
            if dq_end < 3.0 and dg_end < 4.0:
                picked[-1] = end
            else:
                picked.append(end)
        else:
            picked.append(end)
        # 若点数超过 12 个，保持首尾不变对中间点均匀抽稀到 10 个中间点
        if len(picked) > 12:
            mid = picked[1:-1]
            step = (len(mid) - 1) / 9.0
            picked = [picked[0]] + [mid[int(round(i * step))] for i in range(10)] + [picked[-1]]
        return picked

    def _capture_sample(self):
        st = self.arm.status()
        q = [round(float(x), 2) for x in st["joints_deg"]]
        gap = round(float(st.get("gripper_gap_mm") or 0.0), 1)
        return {"joints_deg": q, "gripper_gap_mm": gap}

    def _teach_loop(self):
        import time as _time
        while not self.teach_stop.is_set():
            try:
                sample = self._capture_sample()
                with self.lock:
                    self.teach_samples.append(sample)
            except Exception:
                pass
            self.teach_stop.wait(0.10)

    def set_gripper(self, gap_mm):
        with self.lock:
            if self.process is not None:
                return 409, {"message": "演示运行中，请先停止再手动控制夹爪。"}
            recording = self.teach_recording
        try:
            self.arm.request("/api/action", {"action": "set_gripper_gap", "gap_mm": float(gap_mm)})
            if recording:
                sample = self._capture_sample()
                sample["gripper_gap_mm"] = round(float(gap_mm), 1)
                sample["force"] = True
                with self.lock:
                    self.teach_samples.append(sample)
            label = "已张开夹爪 (80 mm)" if gap_mm >= 40 else "已闭合夹爪 (5 mm)"
            if recording:
                label += "，已记入示教轨迹。"
            with self.lock:
                self.line = label
            return 200, {"message": label}
        except Exception as exc:
            return 500, {"message": f"夹爪控制失败：{exc}"}

    def push_ball(self):
        with self.lock:
            if self.process is not None or self.teach_recording:
                return 409, {"message": "请先停止当前演示或示教。"}
        try:
            try:
                self.arm.request("/api/action", {"action": "set_camera_controls", "controls": {"exposure_time_absolute": 245}})
            except Exception:
                pass
            resp = self.arm.request("/api/action", {"action": "toggle_throw"})
            msg = (resp.get("message") if isinstance(resp, dict) else None) or "已触发推球进白区"
            return 200, {"message": msg}
        except Exception as error:
            return 502, {"message": f"推球失败: {error}"}

    def toggle_open_teach(self):
        with self.lock:
            if self.process is not None:
                return 409, {"message": "请先停止当前演示再进行翻盖示教。"}
            currently_recording = self.teach_recording

        if not currently_recording:
            try:
                first_sample = self._capture_sample()
                self.arm.request("/api/action", {"action": "set_drag", "enabled": True})
            except Exception as exc:
                return 500, {"message": f"开启翻盖示教失败：{exc}"}
            with self.lock:
                self.teach_recording = True
                self.teach_samples = [first_sample]
                self.teach_stop.clear()
                self.line = "翻盖示教记录中：请手动掰动机械臂完成翻盖，结束后再点一次按钮。"
                t = threading.Thread(target=self._teach_loop, daemon=True)
                self.teach_thread = t
                t.start()
            return 200, {"recording": True, "message": self.line}
        else:
            self.teach_stop.set()
            t = self.teach_thread
            if t is not None:
                t.join(timeout=1.5)
            try:
                last_sample = self._capture_sample()
            except Exception:
                last_sample = None
            try:
                self.arm.request("/api/action", {"action": "set_drag", "enabled": False})
            except Exception:
                pass
            with self.lock:
                self.teach_recording = False
                self.teach_thread = None
                if last_sample is not None:
                    self.teach_samples.append(last_sample)
                raw = list(self.teach_samples)
            if len(raw) < 2:
                with self.lock:
                    self.line = "翻盖示教采样点不足，未保存。"
                return 400, {"recording": False, "message": self.line}
            key_pts = self._downsample_teach(raw)
            payload = {"points": key_pts, "raw_samples": len(raw)}
            self.teach_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + chr(10), encoding="utf-8")
            with self.lock:
                self.line = f"翻盖示教已保存：共 {len(key_pts)} 个关键点（含初始点与终点，原始采样 {len(raw)} 帧）。"
                msg = self.line
            return 200, {"recording": False, "savedPoints": len(key_pts), "message": msg}

    def start(self, mode):
        with self.lock:
            if self.teach_recording:
                return 409, {"message": "正在翻盖示教中，请先点击结束示教。"}
            if self.process is not None:
                return 409, {"message": "请先停止当前演示或等待复位完成。"}
            is_open = mode.startswith("open-")
            if mode in ("live", "reset", "from-mouse", "only-cups", "cups-and-push") or is_open:
                ready, can_reset, message = self.arm_state()
                if not (can_reset if (mode in ("reset", "from-mouse", "only-cups", "cups-and-push") or is_open) else ready):
                    return 409, {"message": message}
            if is_open:
                target = mode.split("-", 1)[1]
                script_path = Path.home() / "arm_catcher" / "laptop_open.py"
                flags = ["--execute"]
                line_msg = "正在执行示教翻盖轨迹。"
                self.mode = mode
                self.sleep_after_reset = False
                self.line = line_msg
                self.exit_code = None
                process = subprocess.Popen([sys.executable, "-u", str(script_path), *flags],
                                           cwd=str(script_path.parent),
                                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                           text=True, encoding="utf-8", errors="replace")
                self.process = process
                threading.Thread(target=self.watch, args=(process,), daemon=True).start()
                return 202, {"running": True, "mode": self.mode, "message": self.line}
            scripts = {"live": ("show.py", "--execute"), "from-mouse": ("show.py", "--execute", "--from-mouse"), "only-cups": ("show.py", "--execute", "--only-cups"), "cups-and-push": ("show.py", "--execute", "--cups-and-push"), "rehearsal": ("show.py", "--screen-only"),
                       "reset": ("reset.py",)}
            script, *flags = scripts[mode]
            if mode != "reset":
                flags.extend(("--screen-client", DESKTOP_ON_BOARD, "--screen-origin", "http://" + LAN_PANEL_HOST,
                              "--operator-panel", "--cup-mode", self.cup_reveal_mode))
            self.mode = mode
            if mode in ("live", "reset", "from-mouse", "only-cups", "cups-and-push"):
                self.sleep_after_reset = False
            self.line = "正在等待机械臂归零。" if mode == "reset" else "正在启动，等待演示页连接。"
            self.exit_code = None
            process = subprocess.Popen([sys.executable, "-u", str(Path(__file__).with_name(script)), *flags],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       text=True, encoding="utf-8", errors="replace")
            self.process = process
            threading.Thread(target=self.watch, args=(process,), daemon=True).start()
            return 202, {"running": True, "mode": self.mode, "message": self.line}

    def screen_operator(self, gate_id=None):
        request = Request(OPERATOR_URL, method="GET" if gate_id is None else "POST")
        if gate_id is not None:
            request.add_header("X-RDK-Advance", gate_id)
        try:
            with self.opener.open(request, timeout=0.7) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            if error.headers.get_content_type() == "application/json":
                return error.code, json.load(error)
        except (OSError, ValueError):
            pass
        return 503, {"message": "演示画面暂未连接。"}

    def advance(self, gate_id):
        with self.lock:
            if self.process is None or self.mode != "live":
                return 409, {"message": "当前没有需要确认的演出步骤。"}
        if not gate_id or len(gate_id) != 32 or any(ch not in "0123456789abcdef" for ch in gate_id):
            return 409, {"message": "当前步骤已变化，请刷新后重试。"}
        return self.screen_operator(gate_id)

    def watch(self, process):
        with process.stdout:
            for line in process.stdout:
                if line.strip():
                    with self.lock:
                        self.line = line.strip()[:240]
        code = process.wait()
        with self.lock:
            self.exit_code = code
            self.process = None
            if code == 0:
                if self.mode == "reset":
                    self.sleep_after_reset = True
                    self.line = "六轴已归零，待机表情已设为睡眠。"
                else:
                    self.line = "演示已结束。"
            elif code in (-signal.SIGINT, 130):
                self.line = "复位已停止。" if self.mode == "reset" else "演示已停止。"

    def stop(self):
        with self.lock:
            if self.process is None:
                return 200, {"running": False, "message": "当前没有演示在运行。"}
            if self.process.poll() is None:
                self.process.send_signal(signal.SIGINT)
            self.line = "正在停止复位。" if self.mode == "reset" else "正在停止演示。"
            return 202, {"running": True, "message": self.line}


def control_get(handler, runs, path):
    data = runs.status() if path == "/control/status" else runs.face_state()
    reply_json(handler, 200, data)


def control_post(handler, runs, path):
    modes = {"/control/start": "live", "/control/rehearse": "rehearsal", "/control/reset": "reset", "/control/open-all": "open-all", "/control/from-mouse": "from-mouse", "/control/only-cups": "only-cups", "/control/cups-and-push": "cups-and-push"}
    if path == "/control/stop":
        result = runs.stop()
    elif path == "/control/open-teach":
        result = runs.toggle_open_teach()
    elif path == "/control/grip-open":
        result = runs.set_gripper(80.0)
    elif path == "/control/grip-close":
        result = runs.set_gripper(5.0)
    elif path == "/control/push-ball":
        result = runs.push_ball()
    elif path == "/control/cup-mode-stack":
        result = runs.set_cup_mode("stack")
    elif path == "/control/cup-mode-direct":
        result = runs.set_cup_mode("direct")
    elif path == "/control/advance":
        result = runs.advance(handler.headers.get("X-RDK-Advance"))
    else:
        result = runs.start(modes[path])
    reply_json(handler, *result)


def board_handler(runs, token):
    class Handler(SimpleHTTPRequestHandler):
        def authorized(self):
            return (self.client_address[0] == DESKTOP_ON_BOARD and self.headers.get("Host") == BOARD_HOST
                    and hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token))

        def do_GET(self):
            if not self.authorized():
                self.send_error(403)
            elif self.path in READ_ROUTES:
                control_get(self, runs, self.path)
            else:
                self.send_error(404)

        def do_POST(self):
            if not self.authorized():
                self.send_error(403)
                return
            if self.path in ACTION_ROUTES:
                control_post(self, runs, self.path)
            else:
                self.send_error(404)

        do_HEAD = do_GET

        def log_message(self, *_args):
            pass

    return Handler


def lan_handler(root, runs):
    origin = "http://" + LAN_PANEL_HOST

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def allowed(self):
            return (self.headers.get("Host") == LAN_PANEL_HOST
                    and ip_address(self.client_address[0]) in DEMO_SUBNET)

        def send_head(self):
            path = self.path.split("?", 1)[0]
            if not self.allowed():
                self.send_error(403)
            elif path in READ_ROUTES:
                control_get(self, runs, path)
            else:
                if path in ("/control", "/control/"):
                    self.path = "/control.html"
                return super().send_head()
            return None

        def do_POST(self):
            if (not self.allowed() or self.headers.get("Origin") != origin
                    or self.headers.get("X-RDK-Control") != "1"):
                reply_json(self, 403, {"message": "请从 S100 演出总控页面发起操作。"})
            elif self.path in ACTION_ROUTES:
                control_post(self, runs, self.path)
            else:
                self.send_error(404)

        def log_message(self, *_args):
            pass

    return Handler


def desktop_handler(root, token):
    opener = build_opener(ProxyHandler({}))

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def send_head(self):
            if self.headers.get("Host") != PANEL_HOST:
                self.send_error(403)
            elif self.path in READ_ROUTES:
                self.proxy()
            elif self.path in ("/show", "/show/", "/?show=1"):
                self.redirect("/?show=1")
            elif self.path.split("?", 1)[0] in ("/control", "/control/"):
                self.redirect("/control/")
            else:
                return super().send_head()
            return None

        def redirect(self, path):
            self.send_response(302)
            self.send_header("Location", "http://" + LAN_PANEL_HOST + path)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            if (self.headers.get("Host") != PANEL_HOST or self.headers.get("Origin") != "http://" + PANEL_HOST
                    or self.headers.get("X-RDK-Control") != "1"):
                self.send_error(403)
            elif self.path in ACTION_ROUTES:
                self.proxy()
            else:
                self.send_error(404)

        def proxy(self):
            request = Request("http://" + BOARD_HOST + self.path, method=self.command,
                              headers={"Authorization": "Bearer " + token})
            if self.path == "/control/advance" and self.headers.get("X-RDK-Advance"):
                request.add_header("X-RDK-Advance", self.headers["X-RDK-Advance"])
            try:
                with opener.open(request, timeout=4) as response:
                    reply_json(self, response.status, json.load(response))
            except HTTPError as error:
                if error.headers.get_content_type() == "application/json":
                    reply_json(self, error.code, json.load(error))
                else:
                    reply_json(self, error.code, {"message": "S100 启动接口拒绝请求。"})
            except (URLError, TimeoutError, OSError, ValueError):
                reply_json(self, 503, {"message": "无法连接 S100 演示启动器，请检查网线。"})

        def log_message(self, *_args):
            pass

    return Handler


def reply_json(handler, status, data):
    content = json.dumps(data, ensure_ascii=False).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(content)))
    handler.end_headers()
    if handler.command != "HEAD":
        try:
            handler.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--board", action="store_true")
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--site-root", type=Path, help="S100 LAN panel and audience assets")
    args = parser.parse_args()
    token = args.token_file.read_text(encoding="ascii").strip()
    if len(token) < 32:
        parser.error("launcher token is missing or too short")
    if args.board:
        runs = BoardRuns()
        address = ("192.168.127.10", 8794)
        handler = board_handler(runs, token)
    else:
        runs = None
        address = ("127.0.0.1", 8789)
        handler = desktop_handler(Path(__file__).resolve().parents[1] / "digua-agent", token)

    with ThreadingHTTPServer(address, handler) as server:
        if args.board and args.site_root:
            if not (args.site_root / "control.html").is_file():
                parser.error("--site-root must contain control.html")
            with ThreadingHTTPServer(("192.168.127.10", 8789), lan_handler(args.site_root, runs)) as lan:
                thread = threading.Thread(target=lan.serve_forever, daemon=True)
                thread.start()
                print(f"RDK demo control on http://{LAN_PANEL_HOST}/control/", flush=True)
                try:
                    serve(server, address, runs)
                finally:
                    lan.shutdown()
                    thread.join()
        else:
            serve(server, address, runs)


def serve(server, address, runs):
    print(f"RDK demo control on http://{address[0]}:{address[1]}/control/", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if runs is not None:
            runs.stop()


if __name__ == "__main__":
    main()
