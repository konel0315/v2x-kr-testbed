"""장치 쪽 인증서 준비: OpenSCMS(IEEE 1609.2.1)에서 등록인증서 → 응용인증서를 받고, 신뢰 목록으로 검증기를 만든다.

실제 장치처럼
  - 루트 인증서는 장치에 미리 넣어 둔다(출고 시 설치). 여기서는 OpenSCMS가 만든 루트 인증서 파일을
    처음 한 번 ee-data/trust/root.cert 로 복사해 둔다.
  - 중간 CA(ICA, ACA) 인증서는 RA에서 받아 루트로 서명을 확인한 뒤에만 믿는다.
"""
import os
import time

from common import psid, scms_client, sec1609 as S

# 장치 이름 → (장치 종류, 요청할 PSID). RA는 장치 종류별로 허용된 PSID만 발급한다.
# SCMS의 단말 종류는 OBE(차량·휴대 단말)와 RSE(노변·인프라) 두 가지라서,
# 보행자 스마트폰은 OBE(obu)로, 교통센터는 인프라(rsu)로 등록한다.
DEVICES = {
    "OBU-01": ("obu", [psid.BSM]),
    "OBU-02": ("obu", [psid.BSM]),
    "PED-01": ("obu", [psid.PSM]),                  # 보행자 스마트폰 (V2P)
    "RSU-01": ("rsu", [psid.SPAT, psid.MAP]),
    "TMC-01": ("rsu", [psid.TIM]),                  # 교통센터 (V2N)
}

OPENSCMS_DIR = os.environ.get("OPENSCMS_DIR", os.path.expanduser("~/openscms/OpenSCMS"))
TRUST_DIR = os.path.join(scms_client.DATA_DIR, "trust")
CRL_FILE = os.path.join(TRUST_DIR, "crl.txt")      # 폐기된 인증서 번호 목록 (T-07, scripts/scms_admin.py가 관리)
SCMS_CRL_FILE = os.path.join(TRUST_DIR, "scms_crl.json")   # OpenSCMS가 발행한 CRL (X-03, common/crl_sync.py가 받음)
# X-06: 가명 인증서를 쓰는 장치(차량·보행자)와 묶음 크기, 교체 주기
PSEUDONYM_DEVICES = ("OBU-01", "OBU-02", "PED-01")
PSEUDONYM_POOL = int(os.environ.get("V2X_PSEUDONYM_POOL", 20))          # 주당 20장 (팀 결정 X-06)
PSEUDONYM_ROTATE_S = float(os.environ.get("V2X_PSEUDONYM_ROTATE_S", 300))  # 5분마다 교체 (팀 정책)
RENEW_BEFORE_S = 24 * 3600                         # 만료 하루 전부터 새로 받는다 (T-04)
WARN_BEFORE_S = 2 * 24 * 3600                      # 만료 이틀 전부터 경고한다 (T-04)


def check_runtime():
    """O-01: 서비스는 관리자(root) 권한 없이 실행한다. T-09: 비밀키 파일은 나만 읽을 수 있어야 한다."""
    if hasattr(os, "geteuid") and os.geteuid() == 0 and os.environ.get("V2X_ALLOW_ROOT") != "1":
        raise RuntimeError("root(관리자)로 실행하지 마세요. 일반 사용자로 실행해야 합니다 (최소 권한).")
    bad = []
    for d, _, files in os.walk(scms_client.DATA_DIR):
        for f in files:
            if f.endswith(".key"):
                path = os.path.join(d, f)
                if os.stat(path).st_mode & 0o077:
                    os.chmod(path, 0o600)
                    bad.append(path)
    return bad


def _root():
    """장치에 설치된 루트 인증서 (없으면 OpenSCMS 폴더에서 한 번 복사)"""
    path = os.path.join(TRUST_DIR, "root.cert")
    if not os.path.exists(path):
        src = os.path.join(OPENSCMS_DIR, "certs", "rootca", "rootcaCertificate.coer")
        if not os.path.exists(src):
            raise RuntimeError(f"루트 인증서가 없습니다: {src} (OpenSCMS 설치 1-5 단계를 확인하세요)")
        os.makedirs(TRUST_DIR, exist_ok=True)
        with open(src, "rb") as f, open(path, "wb") as g:
            g.write(f.read())
    with open(path, "rb") as f:
        root = S.Cert(f.read())
    if root.role != "root" or not root.signed_by(None):
        raise RuntimeError("루트 인증서가 올바르지 않습니다")
    return root


def trust_store(device="RSU-01"):
    """루트 + RA에서 받은 중간 CA(ICA, ACA)로 검증기를 만든다.
    device의 응용인증서 발급 사슬을 RA에서 받아, 루트부터 차례로 서명을 확인한 것만 믿는다."""
    store = scms_client.Store(device)
    if not store.has("app.cert"):
        raise RuntimeError(f"{device} 인증서가 아직 없습니다. 먼저 python3 scripts/provision.py 를 실행하세요.")
    return _verifier(store.read("app.cert"))


def _verifier(leaf):
    root = _root()
    inter = []
    for c in reversed(scms_client.fetch_chain(leaf)):    # 루트 쪽부터 차례로 확인
        cert = S.Cert(c)
        if cert.hashed_id8 == root.hashed_id8:
            continue
        issuer = root if cert.issuer[1] == root.hashed_id8 else next(
            (i for i in inter if i.hashed_id8 == cert.issuer[1]), None)
        if issuer is None or not cert.is_ca or not cert.signed_by(issuer):
            raise RuntimeError(f"RA에서 받은 CA 인증서를 믿을 수 없습니다: {cert}")
        inter.append(cert)
    return S.Verifier(root, inter, revocation_file=CRL_FILE, scms_crl_file=SCMS_CRL_FILE)


class Identity:
    """한 장치의 키와 응용인증서 (OpenSCMS에서 발급)"""

    def __init__(self, name):
        if name not in DEVICES:
            raise ValueError(f"등록되지 않은 장치 이름: {name}")
        device_type, psids = DEVICES[name]
        self.name = name
        for path in check_runtime():
            print(f"[{name}] 경고: 비밀키 파일 권한이 넓어서 600(나만 읽기)으로 고침: {path}")
        r = scms_client.provision(name, device_type, psids, log=print)
        self.key = r["app_key"]
        self.cert = S.Cert(r["app_cert"])
        missing = [hex(p) for p in psids if p not in self.cert.psids]
        if missing:
            raise RuntimeError(f"[{name}] 응용인증서에 PSID {missing} 권한이 없습니다. "
                               "OpenSCMS 수정본(openscms-patch)이 적용됐는지 확인하세요.")
        self.verifier = _verifier(r["app_cert"])
        # X-06: 가명 인증서 묶음 (provision.py가 미리 받아 둔 것). 없으면 기본 인증서 한 장으로 동작
        self.pool = [(S.Cert(c), k) for c, k in scms_client.load_pool(name)] if name in PSEUDONYM_DEVICES else []
        self.pool = [(c, k) for c, k in self.pool if all(p in c.psids for p in psids)] or [(self.cert, self.key)]
        self.pool_index = next((i for i, (c, _) in enumerate(self.pool) if c.coer == self.cert.coer), 0)
        self.rotated_at = time.monotonic()

    def rotate(self):
        """X-06·P-01: 다음 가명 인증서로 바꾼다. 바뀌면 True (호출한 쪽은 임시 ID도 함께 바꾼다)"""
        self.rotated_at = time.monotonic()
        if len(self.pool) < 2:
            return False
        self.pool_index = (self.pool_index + 1) % len(self.pool)
        self.cert, self.key = self.pool[self.pool_index]
        return True

    def rotate_due(self):
        return self.name in PSEUDONYM_DEVICES and time.monotonic() - self.rotated_at >= PSEUDONYM_ROTATE_S

    def sign(self, payload, p):
        return S.sign_data(payload, p, self.key, self.cert)

    def expires_in(self):
        """응용인증서가 만료까지 남은 초 (T-04)"""
        return self.cert.end - time.time()

    def expiry_warning(self):
        """만료가 다가오면 경고 문장, 아니면 None (T-04)"""
        left = self.expires_in()
        if left < WARN_BEFORE_S:
            return (f"[{self.name}] 경고: 응용인증서가 {left / 3600:.1f}시간 뒤 만료됩니다. "
                    "python3 scripts/provision.py 로 새로 받으세요.")
        return None
