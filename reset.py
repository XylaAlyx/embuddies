"""Return the RDK arm to its official zero pose and verify live feedback."""

import sys
import time

from intro import Arm, assert_idle, joint_error

ZERO = (0.0,) * 6
ARRIVAL_DEG = 0.5


def reset_arm(arm):
    status = arm.status()
    assert_idle(status)
    if joint_error(status["joints_deg"], ZERO) <= ARRIVAL_DEG:
        return

    home_started = False
    try:
        response = arm.request("/api/positions", {"action": "home"})
        if response.get("message") != "准备归零":
            raise RuntimeError(response.get("message", "S100 未接受归零指令。"))
        home_started = True
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = arm.status()
            phase = status.get("arm_phase")
            message = status.get("grasp_status", "")
            if phase not in ("paused", "homing") or any(word in message for word in ("未到位", "停止", "失败")):
                raise RuntimeError(f"归零中断（{message or phase}）")
            if (phase == "paused" and status.get("home_active") is False and message == "已确认六轴归零"
                    and joint_error(status["joints_deg"], ZERO) <= ARRIVAL_DEG):
                home_started = False
                return
            time.sleep(0.12)
        raise RuntimeError("没有收到六轴归零到位反馈。")
    finally:
        if home_started:
            status = arm.status()
            if status.get("home_active"):
                arm.request("/api/positions", {"action": "stop"})


def main():
    arm = Arm("http://127.0.0.1:8771")
    try:
        print("正在归零，等待六轴反馈。", flush=True)
        reset_arm(arm)
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError) as error:
        print(f"[复位未完成] {error}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
