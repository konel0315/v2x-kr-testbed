"""RSU 수신 게이트웨이: 가상 무선에서 받은 BSM(차량)·PSM(보행자)을 IEEE 1609.2로 검증하고,
통과한 것만 J2735 MessageFrame으로 꺼내 V2X-Hub MessageReceiver(UDP 26789)로 넘긴다.
(V2X-Hub는 서명을 검증하지 않으므로 이 게이트웨이가 앞에서 걸러야 한다.)

검증: 1 서명  2 권한(PSID)  3 유효기간(+ 시간창·재전송)  4 발급 체인(+ 폐기 목록).
그다음 내용 검사: 형식이 끝까지 맞는지(M-01), 값 범위(M-02), 물리적 타당성(M-03: 속도, 거리, 순간이동).
실패하면 버리고 기록한다. 처리 중 예상 못 한 오류가 나도 멈추지 않는다(S-06).
사용법: python3 rsu-gateway/gateway.py
"""
import argparse
import os
import socket
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common import crl_sync, guard, j2735, psid, scms_client, sec1609, wsmp  # noqa: E402
from common.identity import check_runtime, trust_store  # noqa: E402
from common.radio import Radio  # noqa: E402
from common.v2xlog import V2XLog  # noqa: E402

RSU_POS = (37.40000, 127.11000)       # RSU 설치 위치 = 교차로 중심 (sumo/intersection.nod.xml)


def handle(wsm, verifier, plaus, log, out, dest, count, rejected):
    """받은 WSM 하나 처리"""
    t0 = time.perf_counter()
    try:
        p, data = wsmp.decode(wsm)
    except ValueError:
        rejected["BAD_WSMP"] = rejected.get("BAD_WSMP", 0) + 1
        log.write("UNKNOWN", "?", "DROP", "BAD_WSMP", decode_status="INVALID", t_start=t0)
        return
    if p not in (psid.BSM, psid.PSM):
        return                                   # RSU가 받을 메시지는 BSM(차량)·PSM(보행자)
    mtype, signer = psid.NAMES[p], "?"
    try:
        if not sec1609.is_spdu(data):
            raise sec1609.VerifyError(1, "UNSIGNED")
        data, cert = verifier.verify(data, p, channel="V2X")
        auth, signer = "VALID", cert.name
    except sec1609.VerifyError as e:
        rejected[e.reason] = rejected.get(e.reason, 0) + 1
        log.write(mtype, signer, "REJECT", e.reason, auth_status="INVALID",
                  fail_step=e.step, t_start=t0)
        return
    try:
        name, value = j2735.decode(data)
        if name not in ("BasicSafetyMessage", "PersonalSafetyMessage") or \
                (name == "BasicSafetyMessage") != (p == psid.BSM):
            raise guard.Reject("WRONG_MESSAGE_TYPE", "value")       # PSID와 내용 종류가 다름
        if name == "BasicSafetyMessage":
            c = value["coreData"]
            plaus.position("BSM", signer, c["lat"], c["long"], c["speed"], c["heading"], verifier.last_gen_time)
        else:
            pos = value["position"]
            plaus.position("PSM", signer, pos["lat"], pos["long"], value["speed"], value["heading"],
                           verifier.last_gen_time)
    except ValueError:
        rejected["DECODE_FAIL"] = rejected.get("DECODE_FAIL", 0) + 1
        log.write(mtype, signer, "DROP", "DECODE_FAIL", auth_status=auth,
                  decode_status="INVALID", t_start=t0)
        return
    except guard.Reject as e:
        rejected[e.reason] = rejected.get(e.reason, 0) + 1
        log.write(mtype, signer, "REJECT", e.reason, auth_status=auth, fail_step=e.step, t_start=t0)
        return
    out.sendto(data, dest)                      # V2X-Hub에는 J2735 MessageFrame만
    log.write(mtype, signer, "ACCEPT", auth_status=auth, t_start=t0)
    key = f"{mtype} {signer[:8]}"
    count[key] = count.get(key, 0) + 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--v2xhub", default="127.0.0.1:26789", help="V2X-Hub MessageReceiver")
    args = ap.parse_args()
    check_runtime()                                           # O-01 최소 권한, T-09 키 파일 권한
    host, port = args.v2xhub.split(":")
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    radio = Radio("RSU-01-gateway")
    log = V2XLog("RSU-01-gateway")
    verifier = trust_store()                                  # SCMS 신뢰 목록 = 루트·ICA·ACA
    print(f"[gateway] 가상 무선 수신 -> 1609.2 검증 -> V2X-Hub {args.v2xhub}")

    plaus = guard.Plausibility(here=RSU_POS)
    log.event("START", f"RSU 수신 게이트웨이 시작, 신뢰 목록 {len(verifier.ca)}개")
    # X-03·X-04: 시작할 때와 그 뒤 24시간마다 OpenSCMS에서 CRL·신뢰 목록을 받는다
    sync = crl_sync.CrlSync(verifier, log, scms_client.Store("RSU-01").read("app.cert"))

    count, rejected, last_report = {}, {}, time.monotonic()
    while True:
        sync.tick()
        log.revocation = crl_sync.revocation_label(verifier)
        wsm = radio.recv(timeout=1.0)
        if wsm is not None:
            try:
                handle(wsm, verifier, plaus, log, out, (host, int(port)), count, rejected)
            except Exception as e:                   # S-06: 어떤 입력에도 멈추지 않는다
                rejected["INTERNAL_ERROR"] = rejected.get("INTERNAL_ERROR", 0) + 1
                log.event("INTERNAL_ERROR", f"{type(e).__name__}: {e}"[:200], level="ERROR")
        if time.monotonic() - last_report > 5:
            print(f"[gateway] V2X-Hub로 전달: {count}" + (f", 거부: {rejected}" if rejected else ""))
            last_report = time.monotonic()

if __name__ == "__main__":
    main()
