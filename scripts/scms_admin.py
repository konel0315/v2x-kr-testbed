"""SCMS 운영자 도구: 문제 장치를 폐기·차단한다 (T-07, T-08, T-12).

실제 SCMS에서는 이상 행동 보고 → 오용 판정 기관(MA)이 판단 → 인증서 폐기 목록(CRL) 배포 +
등록 차단(새 인증서 발급 거부) 순서로 처리한다. OpenSCMS는 등록 차단(장치 상태 Blocked)은 있지만
MA와 CRL 항목 추가는 아직 구현되어 있지 않다(ma/src/endpoint.rs의 TODO).
그래서 이 도구가 운영자 역할을 대신한다.

  revoke  장치   : ① 그 장치의 응용인증서 번호를 폐기 목록(ee-data/trust/crl.txt)에 넣는다 → 모든 장치가 1초 안에
                    그 인증서로 서명한 메시지를 거부(CERT_REVOKED)  ② OpenSCMS에 장치 차단 요청 → 새 인증서 발급 거부
  restore 장치   : 위 두 가지를 되돌린다
  list           : 폐기 목록과 장치 상태를 보여 준다

사용법: python3 scripts/scms_admin.py revoke OBU-02 | restore OBU-02 | list
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from common import identity, scms_client, scms_crypto as X  # noqa: E402


def _crl():
    try:
        with open(identity.CRL_FILE) as f:
            return [line.rstrip("\n") for line in f]
    except FileNotFoundError:
        return []


def _write_crl(lines):
    os.makedirs(identity.TRUST_DIR, exist_ok=True)
    tmp = identity.CRL_FILE + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    os.replace(tmp, identity.CRL_FILE)          # 한 번에 바꿔서 읽는 쪽이 반쯤 쓴 파일을 보지 않게


def _cert_id(name):
    st = scms_client.Store(name)
    if not st.has("app.cert"):
        raise SystemExit(f"{name}의 응용인증서가 없습니다.")
    return X.sha256(st.read("app.cert"))[-8:].hex()


def _set_status(name, status):
    st = scms_client.Store(name)
    if not st.has("registration.json"):
        return f"{name}: 등록 정보 없음"
    cid = json.loads(st.read("registration.json"))["canonicalId"]
    body = json.dumps({"canonicalId": cid, "status": status}).encode()
    try:
        code, resp, _ = scms_client._http("PATCH", f"{scms_client.RA_URL}/dcms/device/na", body,
                                          ctype="application/json")
    except scms_client.ScmsError as e:
        return f"OpenSCMS 연결 실패: {e}"
    return f"OpenSCMS 장치 상태 → {status} (HTTP {code} {resp[:60].decode(errors='replace')})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["revoke", "restore", "list"])
    ap.add_argument("device", nargs="?", help="장치 이름 (예: OBU-02)")
    args = ap.parse_args()
    lines = _crl()

    if args.action == "list":
        print(f"폐기 목록 {identity.CRL_FILE}:")
        print("\n".join("  " + x for x in lines) or "  (비어 있음)")
        return
    if args.device not in identity.DEVICES:
        raise SystemExit(f"장치 이름을 확인하세요: {list(identity.DEVICES)}")
    cid = _cert_id(args.device)
    if args.action == "revoke":
        if not any(x.startswith(cid) for x in lines):
            lines.append(f"{cid}  # {args.device} {time.strftime('%Y-%m-%d %H:%M:%S')} 폐기")
            _write_crl(lines)
        print(f"[폐기] {args.device} 인증서 {cid} 를 폐기 목록에 넣었습니다. 1초 안에 모든 장치가 거부합니다.")
        print("[차단] " + _set_status(args.device, "blocked"))
    else:
        _write_crl([x for x in lines if not x.startswith(cid)])
        print(f"[복구] {args.device} 인증서 {cid} 를 폐기 목록에서 뺐습니다.")
        print("[복구] " + _set_status(args.device, "enrolled"))


if __name__ == "__main__":
    main()
