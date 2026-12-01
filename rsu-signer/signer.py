"""RSU 송신 서명기: V2X-Hub ImmediateForward 출력(RSU 4.1 형식, UDP 1516)을 받아
IEEE 1609.2로 서명하고 WSMP로 감싸 가상 무선으로 방송한다.
(V2X-Hub는 서명하지 않으므로 이 서명기가 뒤에서 서명한다.)

인증서는 OpenSCMS(SCMS)에서 받은 RSU-01 응용인증서를 쓴다 (권한 SPaT·MAP).

교통센터가 이미 서명해서 넘긴 메시지(UDP 1517, 예: 공사 안내 TIM)는 다시 서명하지 않는다.
서명을 확인한 뒤 그대로 방송한다 (하이브리드 V2X + V2N: 같은 메시지를 두 경로로).

V2X-Hub ImmediateForward 설정에서 address를 host.docker.internal, port를 1516으로 둔다.

보안 패치(기반 요구사항):
  N-05  대신 서명하기 전에 확인: 보낸 곳(V2X-Hub 컨테이너·내 PC만), 형식, 메시지 종류, 교차로 번호,
        서로 충돌하는 방향의 동시 초록. 하나라도 틀리면 서명하지 않는다.
  O-04  시계 감시: 시계가 갑자기 바뀌면 기록하고 잠시 SPaT 송신을 멈춘다 (MAP은 계속).
  S-08  센터 메시지는 확인한 뒤에만 그대로 방송 (원래 하던 것) + 시간창·재전송 검사.
  T-04  응용인증서 만료가 다가오면 경고.  AV-04  처리 시간 50 ms 초과를 센다.  S-06  어떤 입력에도 멈추지 않음.
사용법: python3 rsu-signer/signer.py
"""
import argparse
import ipaddress
import os
import select
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common import clock, crl_sync, guard, intersection, j2735, psid, sec1609, wsmp  # noqa: E402
from common.identity import Identity, check_runtime  # noqa: E402
from common.radio import Radio  # noqa: E402
from common.v2xlog import V2XLog  # noqa: E402


def parse_rsu41(text):
    """'Key=Value' 줄 묶음 -> dict"""
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


FORWARD_PSIDS = (psid.TIM,)      # 센터가 서명해 넘길 수 있는 메시지
INTERSECTION_IDS = {1}           # 이 RSU가 맡은 교차로 번호 (V2X-Hub SPAT 플러그인 Intersection_Id)
# N-05: 서명을 맡길 수 있는 곳 = 내 PC와 도커 내부망(V2X-Hub 컨테이너). 바꾸려면 V2X_SIGN_FROM="a/b,c/d"
TRUSTED_SOURCES = [ipaddress.ip_network(n) for n in
                   os.environ.get("V2X_SIGN_FROM", "127.0.0.0/8,172.16.0.0/12").split(",")]
EXPECTED = {psid.SPAT: "SPAT", psid.MAP: "MapData"}


def check_input(src_ip, p, payload):
    """N-05: 대신 서명해도 되는 입력인가. 아니면 guard.Reject"""
    if not any(ipaddress.ip_address(src_ip) in n for n in TRUSTED_SOURCES):
        raise guard.Reject("UNTRUSTED_SOURCE", "source")
    try:
        name, value = j2735.decode(payload)
    except ValueError:
        raise guard.Reject("DECODE_FAIL", "format")
    if EXPECTED.get(p) != name:
        raise guard.Reject("WRONG_MESSAGE_TYPE", "value")
    if name == "SPAT":
        for inter in value["intersections"]:
            if inter["id"]["id"] not in INTERSECTION_IDS:
                raise guard.Reject("UNKNOWN_INTERSECTION", "value")
        guard.check_spat(intersection.spat_states(value))          # 서로 충돌하는 방향 동시 초록 금지
    else:
        for inter in value.get("intersections", []):
            if inter["id"]["id"] not in INTERSECTION_IDS:
                raise guard.Reject("UNKNOWN_INTERSECTION", "value")


def forward_signed(fwd, ident, radio, log, count):
    """교통센터가 서명한 WSM: 서명을 확인하고 그대로 방송 (다시 서명하지 않음)"""
    wsm, _ = fwd.recvfrom(65535)
    t0 = time.perf_counter()
    try:
        p, data = wsmp.decode(wsm)
        if p not in FORWARD_PSIDS:
            raise sec1609.VerifyError(2, "NO_PERMISSION")
        _, cert = ident.verifier.verify(data, p, channel="RSU-FWD")
    except ValueError:
        log.write("UNKNOWN", "?", "DROP", "BAD_WSMP", decode_status="INVALID", t_start=t0)
        return
    except sec1609.VerifyError as e:
        log.write("FORWARD", "?", "REJECT", e.reason, auth_status="INVALID", fail_step=e.step, t_start=t0)
        return
    radio.send(wsm)
    mtype = psid.NAMES.get(p, "?") + "(센터)"
    log.write(mtype, cert.name, "FORWARDED", auth_status="VALID", t_start=t0)
    count[mtype] = count.get(mtype, 0) + 1


def sign_one(raw, src_ip, ident, radio, log, count, watch, rejected):
    """V2X-Hub가 넘긴 SPaT·MAP 하나: 확인하고 서명해서 방송"""
    t0 = time.perf_counter()
    msg = parse_rsu41(raw.decode(errors="replace"))
    try:
        p = int(msg["PSID"], 16)
        payload = bytes.fromhex(msg["Payload"])
    except (KeyError, ValueError):
        log.write("UNKNOWN", src_ip, "DROP", "BAD_RSU41", decode_status="INVALID", t_start=t0)
        return
    mtype = msg.get("Type", psid.NAMES.get(p, "?"))
    if mtype == "MAP":
        p = psid.MAP          # ImmediateForward 기본 설정은 MAP도 0x8002라서 바로잡음
    try:
        check_input(src_ip, p, payload)
    except guard.Reject as e:
        rejected[e.reason] = rejected.get(e.reason, 0) + 1
        log.write(mtype, src_ip, "REJECT", e.reason, auth_status="NOT_SIGNED", fail_step=e.step, t_start=t0)
        if e.reason in ("UNTRUSTED_SOURCE", "CONFLICTING_GREEN") and rejected[e.reason] in (1, 10, 100):
            log.event(e.reason, f"서명 거부: {mtype} 보낸 곳 {src_ip} (누적 {rejected[e.reason]})", level="WARNING")
        return
    if p == psid.SPAT and not watch.trusted():
        rejected["CLOCK_UNTRUSTED"] = rejected.get("CLOCK_UNTRUSTED", 0) + 1
        log.write(mtype, "RSU-01", "HOLD", "CLOCK_UNTRUSTED", auth_status="NOT_SIGNED", t_start=t0)
        return                                                      # O-04: 시계를 못 믿으면 SPaT 멈춤
    radio.send(wsmp.encode(p, ident.sign(payload, p)))       # 서명해서 방송
    log.write(mtype, "RSU-01", "SENT", auth_status="SIGNED", t_start=t0)
    count[mtype] = count.get(mtype, 0) + 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", type=int, default=1516, help="ImmediateForward 수신 포트")
    ap.add_argument("--forward", type=int, default=1517, help="교통센터가 서명한 메시지 수신 포트")
    args = ap.parse_args()
    check_runtime()                                           # O-01 최소 권한, T-09 키 파일 권한
    ident = Identity("RSU-01")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("0.0.0.0", args.listen))      # 도커 컨테이너가 보내므로 모든 주소에서 받되, 보낸 곳을 확인한다 (N-05)
    fwd = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    fwd.bind(("127.0.0.1", args.forward))    # 센터 메시지는 내 PC 안에서만 (N-01)
    radio = Radio("RSU-01-signer")
    log = V2XLog("RSU-01-signer")
    watch = clock.ClockWatch()
    print(f"[signer] V2X-Hub ImmediateForward(UDP {args.listen}) -> 확인 -> 1609.2 서명 -> 가상 무선 방송. "
          f"인증서 PSID {[hex(p) for p in ident.cert.psids]}, 유효 {int(ident.cert.end - ident.cert.start)}초")
    log.event("START", f"RSU 서명기 시작, 인증서 {ident.cert.name}, 만료까지 {ident.expires_in() / 3600:.1f}시간")

    count, rejected, last_report, last_cert_check = {}, {}, time.monotonic(), 0.0
    while True:
        ready, _, _ = select.select([sock, fwd], [], [], 0.2)
        log.revocation = crl_sync.revocation_label(ident.verifier)
        jump = watch.check()
        if jump is not None:
            log.event("CLOCK_JUMP", f"시계가 {jump * 1000:+.0f} ms 바뀜. {clock.HOLD:.0f}초 동안 SPaT 송신 중지",
                      level="CRITICAL")
        try:
            if fwd in ready:
                forward_signed(fwd, ident, radio, log, count)
            if sock in ready:
                raw, (src_ip, _) = sock.recvfrom(65535)
                sign_one(raw, src_ip, ident, radio, log, count, watch, rejected)
        except Exception as e:                         # S-06: 어떤 입력에도 멈추지 않는다
            rejected["INTERNAL_ERROR"] = rejected.get("INTERNAL_ERROR", 0) + 1
            log.event("INTERNAL_ERROR", f"{type(e).__name__}: {e}"[:200], level="ERROR")
        if time.monotonic() - last_cert_check > 60:
            last_cert_check = time.monotonic()
            warn = ident.expiry_warning()                                  # T-04
            if warn:
                log.event("CERT_EXPIRING", warn, level="WARNING")
        if time.monotonic() - last_report > 5:
            print(f"[signer] 방송한 메시지: {count}" + (f", 서명 거부: {rejected}" if rejected else "")
                  + (f", 50ms 초과 {log.slow}" if log.slow else ""))
            last_report = time.monotonic()

if __name__ == "__main__":
    main()
