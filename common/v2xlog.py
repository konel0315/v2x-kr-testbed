"""공통 로그 형식 (계획서 7절): 메시지마다 JSON 한 줄.

O-03 보안 사건 기록: 시작·종료, 출처 거부, 차단, 시계 이상, 내부 오류 같은 사건은
logs/security.jsonl 에 모은다 (모든 프로그램이 같은 파일에 한 줄씩 덧붙인다).
기록에는 위치·비밀키 같은 민감 정보를 넣지 않는다. 보낸 쪽은 인증서 번호(익명)로만 남긴다.
"""
import atexit
import json
import os
import time
import uuid
from datetime import datetime, timezone

LOG_DIR = "logs"
SECURITY_LOG = os.path.join(LOG_DIR, "security.jsonl")
SLOW_MS = 50.0          # AV-04: 받은 메시지를 이보다 오래 처리하면 SLOW로 표시


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class V2XLog:
    def __init__(self, node, path=None):
        self.node = node
        self.path = path or os.path.join(LOG_DIR, f"{node}.jsonl")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.f = open(self.path, "a", buffering=1)
        self.sec = open(SECURITY_LOG, "a", buffering=1)
        self.slow = 0
        self.revocation = None   # X-04: 폐기 확인 상태 (COMPLETE / INCOMPLETE / NO_CRL), 받는 프로그램이 정함
        atexit.register(lambda: self.event("STOP", "프로그램 종료"))

    def write(self, msg_type, sender, decision, reason="NONE", auth_status="NOT_CHECKED",
              fail_step=None, decode_status="VALID", t_start=None):
        ms = round((time.perf_counter() - t_start) * 1000, 3) if t_start else None
        if ms is not None and ms > SLOW_MS:
            self.slow += 1
        rec = {
            "traffic": {"message_id": uuid.uuid4().hex[:12], "message_type": msg_type,
                        "sender_id": sender, "received_at": _now()},
            "auth": {"auth_status": auth_status, "fail_step": fail_step},
            "checks": {"decode_status": decode_status, "semantic_status": "NOT_CHECKED"},
            "result": {"decision": decision, "reason": reason},
            "meta": {"processing_time_ms": ms, "slow": bool(ms and ms > SLOW_MS),
                     "node": self.node, "process_state": "RUNNING"},
        }
        if self.revocation:
            rec["auth"]["revocation_check"] = self.revocation
        self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def event(self, kind, detail="", level="INFO"):
        """보안 사건 한 줄 (O-03). level: INFO / WARNING / ERROR / CRITICAL"""
        rec = {"time": _now(), "node": self.node, "level": level, "event": kind, "detail": detail}
        try:
            self.sec.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except ValueError:
            return                                 # 종료 중 파일이 이미 닫힘
        if level in ("WARNING", "ERROR", "CRITICAL"):
            print(f"[{self.node}] {level} {kind}: {detail}", flush=True)
