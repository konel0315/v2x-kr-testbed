"""X-03·X-04: RSU가 OpenSCMS에서 CRL(폐기 목록)과 신뢰 목록을 주기적으로 받는다.

  X-03  24시간마다 RA에서 CRL을 받아 확인(서명자가 루트까지 이어지는지, 서명, PSID)한 뒤
        ee-data/trust/scms_crl.json 에 저장한다. 같은 PC의 모든 장치(RSU, OBU, 센터)는 이 파일을 1초마다 다시 읽어
        목록의 인증서(HashedId10)로 서명한 메시지를 거부한다(CERT_REVOKED, X-05).
        같은 때 중간 기관(ICA·ACA) 인증서도 다시 받아 신뢰 목록을 새로 고친다.
  X-04  CRL의 '다음 발행 시각(nextCrl)'이 지났는데 새 CRL을 못 받으면: 전달은 계속하되(가용성 우선)
        경고를 기록하고, 메시지 로그에 '폐기 확인 불완전'을 표시하고, 늦어질수록 경고 단계를 올린다.
        (지난 시간 < 1일: WARNING, < 7일: ERROR, 그 이상: CRITICAL)

받기에 실패하면 1시간 뒤 다시 시도한다 (CTI 4001: 발행 직전에는 매일 시도).
"""
import json
import os
import time

from common import identity, scms_client

REFRESH_S = float(os.environ.get("V2X_CRL_REFRESH_S", 86400))    # 매일 (팀 결정 X-03)
RETRY_S = float(os.environ.get("V2X_CRL_RETRY_S", 3600))
CRL_SERIES = 1                                                    # OpenSCMS가 쓰는 CRL 시리즈
EPOCH_2004 = 1072915200


def stale_level(late_s):
    """X-04: 다음 발행 시각에서 얼마나 지났나 → 경고 단계"""
    if late_s <= 0:
        return None
    if late_s < 86400:
        return "WARNING"
    if late_s < 7 * 86400:
        return "ERROR"
    return "CRITICAL"


class CrlSync:
    def __init__(self, verifier, log, leaf_cert_coer, ra_url=None):
        self.verifier, self.log, self.leaf = verifier, log, leaf_cert_coer
        self.ra_url = ra_url or scms_client.RA_URL
        self.next_try = 0.0
        self.level = None                  # 지금 알린 경고 단계 (단계가 바뀔 때만 다시 알림)
        self.last_check = 0.0

    def fetch(self):
        """CRL 한 번 받기 → 폐기된 인증서 수. 실패하면 예외"""
        ra = scms_client.fetch_ra_cert(self.ra_url)
        craca = scms_client.hid8(ra).hex()
        st, body, h = scms_client._http("GET", f"{self.ra_url}/v3/crl?craca={craca}&crlSeries={CRL_SERIES}")
        scms_client._ok(st, body, h, "CRL 받기")
        c = self.verifier.check_crl(body)
        kind, spec = c["typeSpecific"]
        if kind not in ("fullHashCrl", "deltaHashCrl"):
            raise scms_client.ScmsError(f"지원하지 않는 CRL 종류: {kind}")
        ids = sorted(e["id"].hex() for e in spec["entries"])
        rec = {"fetched_at": time.time(), "issue": c["issueDate"] + EPOCH_2004,
               "next_crl": c["nextCrl"] + EPOCH_2004, "craca": c["crlCraca"].hex(),
               "series": c["crlSeries"], "serial": spec.get("crlSerial"), "ids10": ids}
        os.makedirs(identity.TRUST_DIR, exist_ok=True)
        tmp = identity.SCMS_CRL_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(rec, f)
        os.replace(tmp, identity.SCMS_CRL_FILE)
        self.verifier._crl_checked = 0.0          # 바로 다시 읽게 한다
        # 신뢰 목록(중간 기관 인증서)도 새로 고친다
        fresh = identity._verifier(self.leaf)
        self.verifier.ca.update(fresh.ca)
        if self.verifier.crl_psid_quirk and not getattr(self, "_quirk_logged", False):
            self._quirk_logged = True
            self.log.event("CRL_PSID_QUIRK", "OpenSCMS CRL이 보안 관리 PSID(0x23)로 서명됨 (알려진 OpenSCMS 버그, "
                                            "서명 자체는 확인함)", level="WARNING")
        return len(ids), rec["next_crl"]

    def tick(self):
        """메인 루프에서 자주 불러도 된다. 할 때가 됐을 때만 일한다."""
        now = time.time()
        if now >= self.next_try:
            try:
                n, nxt = self.fetch()
                self.next_try = now + REFRESH_S
                self.log.event("CRL_UPDATED", f"OpenSCMS CRL 받음: 폐기 {n}건, 다음 발행 "
                                              f"{time.strftime('%m-%d %H:%M', time.localtime(nxt))}")
            except Exception as e:                     # noqa: BLE001 (받기 실패로 RSU가 멈추면 안 된다)
                self.next_try = now + RETRY_S
                self.log.event("CRL_FETCH_FAILED", f"{type(e).__name__}: {e}"[:200], level="WARNING")
        if now - self.last_check >= 60:
            self.last_check = now
            state, late = self.verifier.crl_state(now)
            level = stale_level(late) if state == "STALE" else None
            if level != self.level:
                if level:
                    self.log.event("CRL_STALE", f"CRL 다음 발행 시각이 {late / 3600:.1f}시간 지남. "
                                                "전달은 계속하고 '폐기 확인 불완전'으로 표시", level=level)
                elif self.level:
                    self.log.event("CRL_FRESH", "새 CRL을 받아 폐기 확인이 다시 완전해짐")
                self.level = level
        return self.level


def revocation_label(verifier):
    """X-04: 메시지 로그에 남길 폐기 확인 상태"""
    state, _ = verifier.crl_state()
    return {"OK": "COMPLETE", "STALE": "INCOMPLETE", "NONE": "NO_CRL"}[state]
