"""기반 요구사항 보안 점검: 공격 메시지를 직접 만들어 넣고, 막히는지 확인한다.

시뮬레이션(SUMO) 없이 몇십 초 안에 끝난다. OpenSCMS가 켜져 있고 provision.py로 인증서를 받은 뒤 실행한다.
각 줄: [통과/실패] 요구사항 ID  공격 → 기대 결과 (실제 결과)

사용법: python3 scripts/security_check.py
"""
import importlib.util
import os
import random
import socket
import ssl
import sys
import tempfile
import threading
import time

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
os.chdir(ROOT)
os.environ["V2N_TLS_DIR"] = tempfile.mkdtemp(prefix="v2n-tls-")       # 시험용 TLS 폴더 (실제 center/tls는 안 건드림)

from common import clock, guard, j2735, psid, sec1609 as S, v2n, wsmp  # noqa: E402
from common.identity import Identity  # noqa: E402
from common.v2xlog import V2XLog  # noqa: E402

LAT, LON = 37.40000, 127.11000
RESULTS = []


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gateway = _load(os.path.join(ROOT, "rsu-gateway", "gateway.py"), "gateway")
signer = _load(os.path.join(ROOT, "rsu-signer", "signer.py"), "signer")


def check(req, what, expect, got):
    ok = got == expect if not callable(expect) else expect(got)
    RESULTS.append(ok)
    print(f"[{'통과' if ok else '실패'}] {req:6s} {what} → {expect if not callable(expect) else '조건'} (실제: {got})")


def fresh_verifier(base, crl=None):
    """검사마다 새 검증기 (속도 제한·재전송 기록이 서로 섞이지 않게)"""
    inter = [c for h, c in base.ca.items() if h != base.root.hashed_id8]
    return S.Verifier(base.root, inter, revocation_file=crl)


def verify(v, spdu, p=psid.BSM, channel=""):
    try:
        v.verify(spdu, p, channel=channel)
        return "ACCEPT"
    except S.VerifyError as e:
        return e.reason


def bsm(ident, lat=LAT, lon=LON, speed=10.0, gen=None):
    return S.sign_data(j2735.make_bsm(1, b"\x01\x02\x03\x04", lat, lon, speed, 90.0), psid.BSM,
                       ident.key, ident.cert, gen_time=gen)


def gw(v, plaus, wsm):
    """RSU 게이트웨이 처리 함수에 직접 넣고 결과 이유를 돌려준다"""
    log = V2XLog("SECURITY-CHECK")
    out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    count, rejected = {}, {}
    gateway.handle(wsm, v, plaus, log, out, ("127.0.0.1", 9), count, rejected)
    return next(iter(rejected), "ACCEPT" if count else "IGNORED")


def main():
    print("인증서 준비 중 (OpenSCMS)...")
    obu, obu2, ped = Identity("OBU-01"), Identity("OBU-02"), Identity("PED-01")
    base = obu.verifier
    print()

    # ---------------- 서명 검증 (원래 있던 것: 회귀 확인)
    v = fresh_verifier(base)
    check("S-01", "정상 BSM", "ACCEPT", verify(v, bsm(obu)))
    check("S-02", "서명 없는 BSM", "UNSIGNED",
          gw(fresh_verifier(base), guard.Plausibility(), wsmp.encode(psid.BSM, j2735.make_bsm(1, b"abcd", LAT, LON, 1, 0))))
    tampered = bytearray(bsm(obu))
    tampered[-70] ^= 0x01                                  # 서명 대상 안쪽 한 비트 바꿈
    check("S-02", "내용 한 비트 변조", lambda r: r in ("BAD_SIGNATURE", "DECODE_FAIL"), verify(fresh_verifier(base), bytes(tampered)))
    psm_signed_as_bsm = S.sign_data(j2735.make_bsm(1, b"abcd", LAT, LON, 1, 0), psid.BSM, ped.key, ped.cert)
    check("S-03", "보행자 인증서로 BSM 서명", "NO_PERMISSION", verify(fresh_verifier(base), psm_signed_as_bsm))

    # ---------------- S-06, AV-02, M-05: 엉터리 패킷
    v, worst, crashed = fresh_verifier(base), 0.0, 0
    rnd = random.Random(1)
    for i in range(300):
        b = bytes(rnd.getrandbits(8) for _ in range(rnd.randint(0, 300)))
        if i % 2:
            b = b"\x03\x81" + b                              # '서명된 메시지'처럼 앞만 꾸밈
        t = time.perf_counter()
        try:
            v.verify(b, psid.BSM)
        except S.VerifyError:
            pass
        except Exception:                                    # noqa: BLE001
            crashed += 1
        worst = max(worst, time.perf_counter() - t)
    check("S-06", "무작위 패킷 300개: 예상 못 한 오류", 0, crashed)
    check("AV-02", "무작위 패킷 하나 최대 처리 시간(ms) ≤ 100", lambda r: r <= 100, round(worst * 1000, 1))
    check("AV-02", "1400바이트 넘는 패킷", "TOO_LARGE", verify(fresh_verifier(base), b"\x03\x81" + b"\x00" * 2000))
    check("M-01", "WSMP 뒤에 쓰레기 바이트", "BAD_WSMP",
          gw(fresh_verifier(base), guard.Plausibility(), wsmp.encode(psid.BSM, bsm(obu)) + b"\x00\x00"))

    # ---------------- S-07, M-04: 재전송·오래된 메시지·순서
    v, m = fresh_verifier(base), bsm(obu)
    verify(v, m)
    check("S-07", "같은 메시지 다시 보내기(재전송)", "REPLAY", verify(v, m))
    check("S-07", "5초 전에 만든 메시지", "STALE_MESSAGE", verify(fresh_verifier(base), bsm(obu, gen=time.time() - 5)))
    v = fresh_verifier(base)
    verify(v, bsm(obu, gen=time.time()))
    check("M-04", "더 새 메시지 뒤에 도착한 옛 메시지", "OUT_OF_ORDER", verify(v, bsm(obu, gen=time.time() - 1)))
    v = fresh_verifier(base)
    check("S-09", "같은 메시지가 V2X와 V2N 두 경로로 옴(하이브리드)", "ACCEPT",
          (verify(v, m2 := bsm(obu), channel="V2X"), verify(v, m2, channel="V2N"))[1])

    # ---------------- AV-01: 한 보낸 쪽이 쏟아붓기
    v, results = fresh_verifier(base), {}
    t_end = time.time() + 1.0
    msgs = [bsm(obu) for _ in range(200)]
    for mm in msgs:
        r = verify(v, mm)
        results[r] = results.get(r, 0) + 1
        if time.time() > t_end:
            break
    other = verify(v, bsm(obu2))
    check("AV-01", "OBU-01이 1초에 200개 → 상한 넘는 것은 RATE_LIMIT", lambda r: r.get("RATE_LIMIT", 0) > 0, results)
    check("AV-01", "그동안 다른 차(OBU-02) 메시지", "ACCEPT", other)

    # ---------------- T-07: 폐기된 인증서
    crl = os.path.join(tempfile.mkdtemp(), "crl.txt")
    with open(crl, "w") as f:
        f.write(obu.cert.hashed_id8.hex() + "  # 시험\n")
    check("T-07", "폐기 목록에 있는 인증서로 서명", "CERT_REVOKED", verify(fresh_verifier(base, crl), bsm(obu)))
    check("T-07", "폐기 안 된 다른 인증서", "ACCEPT", verify(fresh_verifier(base, crl), bsm(obu2)))

    # ---------------- M-02, M-03: 값 범위·물리적 타당성 (RSU 게이트웨이)
    def gw_bsm(**kw):
        return gw(fresh_verifier(base), guard.Plausibility(here=(LAT, LON)), wsmp.encode(psid.BSM, bsm(obu, **kw)))
    check("M-02", "위치 '값 없음'(위도 90.0000001)", "NO_POSITION", gw_bsm(lat=90.0000001))
    check("M-03", "속도 100 m/s(360 km/h)", "IMPLAUSIBLE_SPEED", gw_bsm(speed=100.0))
    check("M-03", "RSU에서 50 km 떨어진 위치", "OUT_OF_RANGE", gw_bsm(lat=LAT + 0.45))
    v, pl = fresh_verifier(base), guard.Plausibility(here=(LAT, LON))
    gw(v, pl, wsmp.encode(psid.BSM, bsm(obu)))
    check("M-03", "0.1초 만에 500 m 순간이동", "IMPLAUSIBLE_JUMP",
          gw(v, pl, wsmp.encode(psid.BSM, bsm(obu, lat=LAT + 0.0045, gen=time.time() + 0.1))))
    check("M-03", "정상 BSM(게이트웨이 전체 통과)", "ACCEPT", gw_bsm())

    # ---------------- N-05: RSU가 대신 서명하기 전 확인
    red, green = "stop-And-Remain", "protected-Movement-Allowed"
    ok_spat = j2735.make_spat(1, {2: (green, 10), 6: (green, 10), 4: (red, 10), 8: (red, 10)})
    bad_spat = j2735.make_spat(1, {2: (green, 10), 6: (green, 10), 4: (green, 10), 8: (red, 10)})

    def sign_check(src, payload, p=psid.SPAT):
        try:
            signer.check_input(src, p, payload)
            return "SIGN"
        except guard.Reject as e:
            return e.reason
    check("N-05", "정상 SPaT (V2X-Hub에서)", "SIGN", sign_check("172.18.0.2", ok_spat))
    check("N-05", "동서·남북 동시 초록 SPaT", "CONFLICTING_GREEN", sign_check("172.18.0.2", bad_spat))
    check("N-05", "외부 주소(203.0.113.5)에서 온 SPaT", "UNTRUSTED_SOURCE", sign_check("203.0.113.5", ok_spat))
    check("N-05", "다른 교차로(번호 99) SPaT", "UNKNOWN_INTERSECTION",
          sign_check("127.0.0.1", j2735.make_spat(99, {2: (green, 10)})))
    check("N-05", "SPaT 자리에 BSM", "WRONG_MESSAGE_TYPE", sign_check("127.0.0.1", j2735.make_bsm(1, b"abcd", LAT, LON, 1, 0)))

    # ---------------- O-04: 시계 조작
    w = clock.ClockWatch()
    real = time.time
    time.time = lambda: real() + 3.0                         # 벽시계를 3초 앞당김 (시각 조작 흉내)
    try:
        jump = w.check()
    finally:
        time.time = real
    check("O-04", "시계가 3초 갑자기 바뀜 → 감지, SPaT 잠시 중지", True, jump is not None and not w.trusted())

    # ---------------- T-11: 교통센터 TLS 상호 인증
    v2n.ensure_tls()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen()
    port = srv.getsockname()[1]
    ctx = v2n.server_context()

    def serve():
        for _ in range(2):
            c, _ = srv.accept()
            try:
                ctx.wrap_socket(c, server_side=True).recv(1)
            except (OSError, ssl.SSLError):
                pass
            c.close()
    threading.Thread(target=serve, daemon=True).start()

    def connect(name):
        try:
            s = v2n.client_context(name).wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=3),
                                                     server_hostname=v2n.SERVER_NAME)
            s.sendall(b"x")
            s.settimeout(1)
            try:
                s.recv(1)                                # 거부되면 여기서 끊김 알림이 온다 (TLS 1.3)
            except socket.timeout:
                pass
            return "CONNECTED"
        except (OSError, ssl.SSLError) as e:
            return type(e).__name__
    check("T-11", "단말 TLS 인증서 없이 센터 접속", lambda r: r != "CONNECTED", connect(None))
    check("T-11", "단말 TLS 인증서로 센터 접속", "CONNECTED", connect("OBU-01"))

    # ================= 선택 요구사항 (X-01~X-10)
    print()
    print("--- 선택 요구사항 ---")

    def raw_signed(ident, header, sig=None):
        """시험용: 머리말과 서명 종류를 마음대로 정한 SPDU"""
        payload = j2735.make_bsm(1, b"\x01\x02\x03\x04", LAT, LON, 10.0, 90.0)
        tbs = {"payload": {"data": {"protocolVersion": 3, "content": ("unsecuredData", payload)}}, "headerInfo": header}
        S._TBS_DATA.set_val(tbs)
        coer = S._TBS_DATA.to_coer()
        signature = sig or S.X.sign(ident.key, coer, ident.cert.coer)
        S._DATA.set_val({"protocolVersion": 3, "content": ("signedData", {
            "hashId": "sha256", "tbsData": tbs, "signer": ("certificate", [ident.cert.val]), "signature": signature})})
        return S._DATA.to_coer()

    check("X-01", "생성 시각이 없는 BSM", "NO_GENERATION_TIME",
          verify(fresh_verifier(base), raw_signed(obu, {"psid": psid.BSM})))
    good = S.X.sign(obu.key, b"x", obu.cert.coer)
    brainpool = ("ecdsaBrainpoolP256r1Signature", good[1])
    check("X-09", "P-256이 아닌 곡선(brainpool) 서명", "BAD_ALGORITHM",
          verify(fresh_verifier(base), raw_signed(obu, {"psid": psid.BSM, "generationTime": S.time64()}, brainpool)))

    # X-03·X-05: OpenSCMS에서 CRL을 받아 확인하고, 목록의 인증서를 거부
    from common import crl_sync, identity as idmod
    tmpd = tempfile.mkdtemp()
    idmod.SCMS_CRL_FILE = os.path.join(tmpd, "scms_crl.json")              # 시험용 위치 (실제 파일은 안 건드림)
    v = S.Verifier(base.root, [c for h, c in base.ca.items() if h != base.root.hashed_id8],
                   scms_crl_file=idmod.SCMS_CRL_FILE)
    sync = crl_sync.CrlSync(v, V2XLog("SECURITY-CHECK"), obu.cert.coer)
    try:
        n, nxt = sync.fetch()
        got = f"서명 확인 통과, 폐기 {n}건, 다음 발행까지 {(nxt - time.time()) / 3600:.0f}시간"
        ok = True
    except Exception as e:                                       # noqa: BLE001
        got, ok = f"{type(e).__name__}: {e}"[:120], False
    check("X-03", "OpenSCMS CRL 받기·서명 확인", True, ok)
    print(f"         ({got})")
    if ok:
        import json as _json
        d = _json.load(open(idmod.SCMS_CRL_FILE))
        d["ids10"].append(S.X.sha256(obu2.cert.coer)[-10:].hex())          # OBU-02가 CRL에 오른 상황
        _json.dump(d, open(idmod.SCMS_CRL_FILE, "w"))
        v._crl_checked = 0
        check("X-05", "CRL(HashedId10)에 오른 인증서", "CERT_REVOKED", verify(v, bsm(obu2)))
        check("X-05", "CRL에 없는 인증서", "ACCEPT", verify(v, bsm(obu)))
        d["next_crl"] = time.time() - 2 * 3600                              # 다음 발행 시각이 2시간 지남
        _json.dump(d, open(idmod.SCMS_CRL_FILE, "w"))
        v._crl_checked = 0
        check("X-04", "CRL이 오래됨 → 경고하고 계속 전달, 로그에 '불완전'",
              ("INCOMPLETE", "WARNING", "ACCEPT"),
              (crl_sync.revocation_label(v), crl_sync.stale_level(v.crl_state()[1]), verify(v, bsm(obu, gen=time.time()))))

    # X-06: 가명 인증서 묶음과 교체
    if len(obu.pool) >= 2:
        before = obu.cert.hashed_id8
        obu.rotate()
        check("X-06", f"가명 인증서 교체 (묶음 {len(obu.pool)}장)", True,
              obu.cert.hashed_id8 != before and verify(fresh_verifier(base), bsm(obu)) == "ACCEPT")
    else:
        print("[건너뜀] X-06  가명 인증서 묶음이 없음 → python3 scripts/provision.py 로 받은 뒤 다시 실행")

    # X-07: 시각 이상이면 SPaT 중단 (O-04와 같은 장치), X-08: RSU는 보행자 대리 PSM을 서명하지 않음
    check("X-08", "RSU 서명기에 보행자 PSM을 넣음", "WRONG_MESSAGE_TYPE",
          sign_check("127.0.0.1", j2735.make_psm(1, b"abcd", LAT, LON, 1.0, 0.0), psid.PSM))

    print()
    print(f"결과: {sum(RESULTS)}/{len(RESULTS)} 통과")
    sys.exit(0 if all(RESULTS) else 1)


if __name__ == "__main__":
    main()
