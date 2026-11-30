"""받은 메시지 방어 (기반 요구사항 S-06, S-07, AV-01, AV-02, M-01~M-05).

서명 검증(sec1609)의 앞뒤에서 쓰는 검사들을 모았다.
  - 크기 상한과 해석 시간 상한        AV-02  (해석하기 전에 버린다)
  - 해석기(pycrate) 무한 반복 버그 막기 M-05  (아래 _fix_pycrate)
  - 시간창과 재전송 기록              S-07   (예전 메시지를 다시 보내면 거부)
  - 늦게 온 옛 메시지 거부            M-04   (같은 보낸 쪽의 더 새 메시지를 이미 받았으면)
  - 보낸 쪽별 속도 제한·잠시 차단     AV-01  (한 곳에서 쏟아부어도 다른 차 메시지는 처리)
  - 값 범위·물리적 타당성             M-02, M-03 (BSM·PSM 위치·속도, SPaT 신호 충돌)

값은 환경 변수로 바꿀 수 있다 (시험해서 정할 값은 '팀 결정'이라고 표시).
"""
import collections
import contextlib
import hashlib
import os
import signal
import threading
import time

from common import geo


def _env(name, default):
    return float(os.environ.get(name, default))


MAX_WSM = int(_env("V2X_MAX_WSM", 1400))          # 메시지 하나 최대 바이트 (WSMP 최대 길이 기준, AV-02)
DECODE_BUDGET = _env("V2X_DECODE_BUDGET", 0.05)   # 해석 시간 상한 초 (AV-02, 팀 결정)
FRESH_PAST = _env("V2X_FRESH_PAST", 2.0)          # 생성 시각이 지금보다 이만큼 넘게 지났으면 거부 (S-07, 팀 결정)
FRESH_FUTURE = _env("V2X_FRESH_FUTURE", 0.5)      # 미래 시각 허용 (시계 차이)
RATE_PER_SENDER = _env("V2X_RATE", 20)            # 보낸 쪽 하나당 초당 메시지 상한 (BSM 10 Hz의 2배, AV-01)
BAD_LIMIT = int(_env("V2X_BAD_LIMIT", 20))        # 같은 보낸 쪽이 이만큼 검증에 실패하면
BLOCK_SECONDS = _env("V2X_BLOCK_S", 10)           # 이 시간 동안 검증 없이 버린다


class Reject(Exception):
    """검사 실패: reason은 로그에 남기는 이유 코드"""

    def __init__(self, reason, step="check"):
        super().__init__(reason)
        self.reason = reason
        self.step = step


# ---------------------------------------------------------------- M-05: 해석기 버그 막기
def _fix_pycrate():
    """pycrate의 fullname()은 부모를 따라 올라가며 이름을 모은다. 재귀 구조(1609.2 메시지 안의
    1609.2 메시지)에서 모르는 확장 태그를 만나면 부모 고리가 생겨 끝없이 돌며 메모리를 다 쓴다.
    엉터리 패킷 하나로 프로세스가 죽는 원인이었다. 고리를 만나면 멈추게 고친다."""
    from pycrate_asn1rt import asnobj

    if getattr(asnobj.ASN1Obj.fullname, "_v2x_fixed", False):
        return

    def fullname(self):
        name, obj, seen = [self._name], self, {id(self)}
        while obj._parent is not None and id(obj._parent) not in seen and len(name) < 64:
            obj = obj._parent
            seen.add(id(obj))
            name.append(obj._name)
        return ".".join(reversed(name))

    fullname._v2x_fixed = True
    asnobj.ASN1Obj.fullname = fullname


_fix_pycrate()


# ---------------------------------------------------------------- AV-02: 크기·시간 상한
def check_size(buf):
    if len(buf) > MAX_WSM:
        raise Reject("TOO_LARGE", "format")


@contextlib.contextmanager
def time_budget(seconds=DECODE_BUDGET):
    """seconds 안에 끝나지 않으면 Reject('DECODE_TIMEOUT'). 메인 스레드에서만 동작한다
    (다른 스레드에서는 크기 상한과 해석기 수정만으로 막는다)."""
    if threading.current_thread() is not threading.main_thread() or seconds <= 0:
        yield
        return

    def _alarm(signum, frame):
        raise Reject("DECODE_TIMEOUT", "format")

    old = signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


# ---------------------------------------------------------------- AV-01: 보낸 쪽별 속도 제한·차단
class SenderLimiter:
    """보낸 쪽(서명 인증서 번호)마다 초당 상한을 두고, 검증 실패가 쌓이면 잠시 차단한다.
    서명 계산(비싼 작업) 전에 확인하므로, 한 곳이 쏟아부어도 다른 보낸 쪽 처리는 계속된다."""

    def __init__(self, rate=RATE_PER_SENDER, bad_limit=BAD_LIMIT, block_s=BLOCK_SECONDS):
        self.rate, self.bad_limit, self.block_s = rate, bad_limit, block_s
        self.tokens = {}          # 보낸 쪽 -> (남은 개수, 마지막 시각)
        self.bad = collections.Counter()
        self.blocked = {}         # 보낸 쪽 -> 차단 끝 시각

    def admit(self, sender):
        now = time.monotonic()
        until = self.blocked.get(sender)
        if until is not None:
            if now < until:
                raise Reject("SENDER_BLOCKED", "rate")
            del self.blocked[sender]
            self.bad[sender] = 0
        tok, last = self.tokens.get(sender, (self.rate, now))
        tok = min(self.rate, tok + (now - last) * self.rate)
        if tok < 1:
            self.tokens[sender] = (tok, now)
            raise Reject("RATE_LIMIT", "rate")
        self.tokens[sender] = (tok - 1, now)
        if len(self.tokens) > 10000:                 # 기록이 끝없이 커지지 않게 (AV-02)
            self.tokens.clear()

    def failed(self, sender):
        self.bad[sender] += 1
        if self.bad[sender] >= self.bad_limit:
            self.blocked[sender] = time.monotonic() + self.block_s
            return True
        return False


# ---------------------------------------------------------------- S-07, M-04: 시간창·재전송·순서
class Freshness:
    """생성 시각 시간창 + 이미 받은 서명 기록(재전송) + 보낸 쪽별 최신 시각(늦게 온 옛 정보)."""

    def __init__(self, past=FRESH_PAST, future=FRESH_FUTURE):
        self.past, self.future = past, future
        self.seen = collections.OrderedDict()      # (경로, 서명 해시) -> 생성 시각
        self.latest = {}                           # (보낸 쪽, PSID) -> 가장 최근 생성 시각

    def check(self, gen_time, signature_bytes, sender, psid, channel="", now=None):
        now = time.time() if now is None else now
        if gen_time < now - self.past or gen_time > now + self.future:
            raise Reject("STALE_MESSAGE", 3)
        key = (channel, hashlib.sha256(signature_bytes).digest()[:16])
        if key in self.seen:
            raise Reject("REPLAY", 3)
        last = self.latest.get((sender, psid))
        if last is not None and gen_time < last:
            raise Reject("OUT_OF_ORDER", 3)
        self.seen[key] = gen_time
        self.latest[(sender, psid)] = gen_time
        while self.seen and next(iter(self.seen.values())) < now - self.past - 1:
            self.seen.popitem(last=False)          # 시간창 밖 기록은 지운다 (AV-02: 메모리 상한)
        if len(self.latest) > 10000:
            self.latest.clear()


# ---------------------------------------------------------------- M-02, M-03: 값 범위·물리적 타당성
LAT_UNAVAILABLE, LON_UNAVAILABLE = 900000001, 1800000001
SPEED_UNAVAILABLE, HEADING_UNAVAILABLE = 8191, 28800
MAX_SPEED = {"BSM": 70.0, "PSM": 15.0}       # m/s: 차 252 km/h, 보행자·자전거 54 km/h (팀 결정)
MAX_RANGE_M = _env("V2X_MAX_RANGE", 2000)     # 직접통신으로 받을 수 없는 먼 거리 (팀 결정)
JUMP_MARGIN_M = 5.0                           # GPS 오차 여유


class Plausibility:
    """같은 보낸 쪽의 이전 위치와 비교해 순간이동 같은 '물리적으로 말이 안 되는' 값을 거른다."""

    def __init__(self, here=None):
        self.here = here                           # (위도, 경도): 받는 장치 위치 (RSU 고정 위치 등)
        self.prev = {}                             # 보낸 쪽 -> (위도, 경도, 속도, 생성 시각)

    def position(self, kind, sender, lat_raw, lon_raw, speed_raw, heading_raw, gen_time):
        """BSM coreData / PSM 값(원래 단위)을 확인. 이상하면 Reject. 정상이면 (위도, 경도, 속도 m/s|None)"""
        # M-02: '값 없음' 표시를 실제 값으로 쓰지 않는다
        if lat_raw == LAT_UNAVAILABLE or lon_raw == LON_UNAVAILABLE:
            raise Reject("NO_POSITION", "value")
        if not (-900000000 <= lat_raw <= 900000000 and -1799999999 <= lon_raw <= 1800000000):
            raise Reject("BAD_VALUE", "value")
        if not 0 <= heading_raw <= HEADING_UNAVAILABLE:
            raise Reject("BAD_VALUE", "value")
        speed = None if speed_raw == SPEED_UNAVAILABLE else speed_raw * 0.02
        lat, lon = lat_raw / 1e7, lon_raw / 1e7
        # M-03: 물리적으로 말이 되는가
        if speed is not None and speed > MAX_SPEED[kind]:
            raise Reject("IMPLAUSIBLE_SPEED", "value")
        if self.here and geo.distance_m(self.here[0], self.here[1], lat, lon) > MAX_RANGE_M:
            raise Reject("OUT_OF_RANGE", "value")
        p = self.prev.get(sender)
        if p is not None and gen_time > p[3]:
            dt = gen_time - p[3]
            vmax = max(p[2] or MAX_SPEED[kind], speed or 0.0, 1.0)
            if dt < 5 and geo.distance_m(p[0], p[1], lat, lon) > vmax * dt * 1.5 + JUMP_MARGIN_M:
                raise Reject("IMPLAUSIBLE_JUMP", "value")
        self.prev[sender] = (lat, lon, speed, gen_time)
        if len(self.prev) > 10000:
            self.prev.clear()
        return lat, lon, speed


# 동시에 초록이면 안 되는 신호 그룹 (서→동 2, 남→북 4, 동→서 6, 북→남 8: 동서와 남북)
CONFLICTS = {(2, 4), (2, 8), (6, 4), (6, 8)}
GREEN_STATES = {"permissive-Movement-Allowed", "protected-Movement-Allowed"}


def check_spat(states, conflicts=CONFLICTS):
    """states: {신호 그룹: (eventState, minEndTime)}. 서로 충돌하는 방향이 동시에 초록이면 Reject (M-03, N-05)."""
    green = {sg for sg, (ev, _) in states.items() if ev in GREEN_STATES}
    for a, b in conflicts:
        if a in green and b in green:
            raise Reject("CONFLICTING_GREEN", "value")
    for sg, (_, end) in states.items():
        if end is not None and not 0 <= end <= 36001:      # TimeMark 범위 (M-02)
            raise Reject("BAD_VALUE", "value")
    return green
