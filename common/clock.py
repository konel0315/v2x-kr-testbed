"""O-04: RSU 시계 감시.

실제 RSU는 GNSS(주 시간원)와 NTP(보조 시간원)를 비교한다 (KR-RSU ADD-01, CTI 4001 시각 요구사항).
가상 환경에는 GNSS가 없으므로, 벽시계(time.time, 바뀔 수 있음)와 단조 시계(time.monotonic,
되돌릴 수 없음)를 비교한다. 둘의 차이가 갑자기 변하면 누군가 시계를 바꾼 것(시각 조작·스푸핑 흉내)이다.
차이가 MAX_JUMP를 넘으면 이상으로 기록하고, HOLD 초 동안 '시각에 민감한' SPaT 송신을 멈춘다.
"""
import os
import time

MAX_JUMP = float(os.environ.get("V2X_CLOCK_MAX_JUMP", 0.2))   # 200 ms (C-Roads RSP_Req_006과 같은 값)
HOLD = float(os.environ.get("V2X_CLOCK_HOLD", 5.0))


class ClockWatch:
    def __init__(self):
        self.offset = time.time() - time.monotonic()
        self.hold_until = 0.0
        self.last_jump = None

    def check(self):
        """→ None(정상) 또는 바뀐 양(초). 이상이면 HOLD 동안 trusted()가 False."""
        off = time.time() - time.monotonic()
        jump = off - self.offset
        self.offset = off
        if abs(jump) > MAX_JUMP:
            self.hold_until = time.monotonic() + HOLD
            self.last_jump = jump
            return jump
        return None

    def trusted(self):
        return time.monotonic() >= self.hold_until
