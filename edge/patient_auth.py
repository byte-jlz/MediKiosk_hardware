"""Offline QR login on the kiosk (panel item 4: "user authentication on the Edge").

Two parts, used by two programs:

  check_login()   edge_service.py: the kiosk screen asks "who is this QR code?" over MQTT and the
                  Pi answers from the patients saved on it (SQLite patients_cache). Works without internet.
                  A patient is saved after their first online login on this kiosk.

  PatientSync     sync_worker.py: every 60 s, ask the cloud whether the saved codes still work
                  (POST /api/kiosk/patients/check) and erase the ones that don't. Only this kiosk's own
                  patients are ever sent or received. No internet = keep them and try again later.
                  It also sends the kiosk's own sign-in records (an outbox in auth_log) to the cloud's audit log.

The QR code is never stored on the Pi: only its SHA-256 hash, made exactly like the backend's qr_hash().
The address must be https (plain http is accepted only for testing on this same machine).
"""
import hashlib, json, os, threading, time, urllib.error, urllib.parse, urllib.request

import edge_db

QR_PREFIX = "MEDIKIOSK:"


def log(msg):
    print(f"{time.strftime('%H:%M:%S')} [patients] {msg}", flush=True)


# ---------------------------------------------------------------- login
def normalize_qr(value):
    """'MEDIKIOSK:3FA9...' -> '3fa9...' (same rule as the kiosk screen's patientQr.js and the backend)."""
    text = str(value or "").strip()
    if text.upper().startswith(QR_PREFIX):
        text = text[len(QR_PREFIX):].strip()
    return text.lower()


def remember_cloud_answer(conn, msg):
    """The kiosk screen passes on what the CLOUD answered about a QR code (a first-time login, or the
    background check after the Pi already signed the patient in):
        {"ok": true,  "qrToken": ..., "patient": {"id", "name"}}  -> keep that patient for offline login
        {"ok": false, "qrToken": ...}                              -> the cloud refused the code: turn it off here
    Returns a short line for the log (never the code itself), or None when nothing changed."""
    if not isinstance(msg, dict) or not normalize_qr(msg.get("qrToken")):
        return "ignored a cloud answer without a QR code"
    h = qr_hash(msg.get("qrToken"))
    if msg.get("ok") is True:
        p = msg.get("patient") if isinstance(msg.get("patient"), dict) else {}
        pid = str(p.get("id") or "").strip()
        if not pid:
            return "ignored a cloud answer without a patient id"
        edge_db.remember_patient(conn, pid, str(p.get("name") or "")[:60], h)
        return f"online login {pid}: saved on this kiosk for offline login"
    if msg.get("ok") is False:
        n = edge_db.forget_qr(conn, h)
        return f"the cloud refused a code: {n} saved patient(s) with it erased" if n else None
    return "ignored a cloud answer without ok true/false"


def qr_hash(value):
    """SHA-256 (hex) of the normalized QR code. MUST give the same result as the backend's qr_hash()."""
    return hashlib.sha256(normalize_qr(value).encode("utf-8")).hexdigest()


def check_login(conn, qr_value):
    """Decide a QR login from the patients saved on this kiosk, and write it to auth_log.
    Returns {"ok": True, "patient": {"id", "name"}} or {"ok": False, "reason": ...} where reason is
      bad_request   empty or unreadable code
      unknown_code  not saved on this kiosk (never signed in here, or the code stopped working)"""
    if not normalize_qr(qr_value):
        result, patient = "bad_request", None
    else:
        patient = edge_db.find_patient_by_hash(conn, qr_hash(qr_value))
        result = "unknown_code" if patient is None else "ok"
    edge_db.log_auth(conn, result, patient["patient_id"] if patient else None)
    if result == "ok":
        return {"ok": True, "patient": {"id": patient["patient_id"], "name": patient["display_name"]}}
    return {"ok": False, "reason": result}


# ---------------------------------------------------------------- cloud -> Pi sync
def api_settings(cfg):
    """Where the patient list comes from. The key is a secret, so it comes from the environment
    (/etc/medikiosk/sync.env on the Pi), never from a file in git."""
    url = (os.environ.get("MEDIKIOSK_API_URL") or cfg.get("api_url") or "").strip().rstrip("/")
    if url.endswith("/api"):
        url = url[:-4]
    return {
        "url": url,
        "key": os.environ.get("MEDIKIOSK_KIOSK_KEY") or "",
        "kiosk_id": cfg["kiosk_id"],
        "interval_s": float(cfg.get("patient_sync_interval_s", 60)),
        "timeout_s": float(cfg.get("api_timeout_s", 30)),    # Render's free plan can take ~30 s to wake up
    }


class SyncRefused(Exception):
    """The cloud answered, but refused (wrong key) or sent something we can't use. Not a network problem."""


class CloudUnavailable(Exception):
    """The cloud is down or still waking up (HTTP 5xx). Temporary, like no internet."""


LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
BATCH = 1000                  # the most codes the backend accepts in one request


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: it could carry the kiosk key to another (unprotected) address."""
    def redirect_request(self, *a, **k):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def safe_url(url):
    """https, or http only to this same machine (testing). The request carries the kiosk's secret key."""
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" or (u.scheme == "http" and u.hostname in LOCAL_HOSTS)


def post_cloud(api, path, payload):
    """One POST to the backend with this kiosk's key -> the reply as a dict. Raises on any problem."""
    if not safe_url(api["url"]):
        raise SyncRefused("MEDIKIOSK_API_URL must start with https:// - the kiosk key is not sent over an unprotected address")
    req = urllib.request.Request(f"{api['url']}{path}", method="POST", data=json.dumps(payload).encode(), headers={
        "X-Kiosk-Id": api["kiosk_id"], "X-Kiosk-Key": api["key"], "Content-Type": "application/json", "Accept": "application/json"})
    try:
        with _OPENER.open(req, timeout=api["timeout_s"]) as res:
            body = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise SyncRefused(f"the cloud refused this kiosk's key (HTTP {e.code}) - check MEDIKIOSK_KIOSK_KEY in sync.env")
        if e.code >= 500:
            raise CloudUnavailable(f"HTTP {e.code}")
        raise SyncRefused(f"the cloud answered HTTP {e.code}")
    except ValueError:
        raise SyncRefused("the cloud's answer is not JSON")
    if not isinstance(body, dict):
        raise SyncRefused("the cloud's answer is not in the expected shape")
    return body


def ask_cloud(api, hashes):
    """POST /api/kiosk/patients/check."""
    body = post_cloud(api, "/api/kiosk/patients/check", {"hashes": hashes})
    if not isinstance(body.get("valid"), list):                            # never erase on a strange answer
        raise SyncRefused("the cloud's answer is not in the expected shape (a 'valid' list)")
    return body


def send_sign_ins(conn, api):
    """Empty the sign-in outbox into the cloud's audit log (POST /api/kiosk/sign-ins). A record is marked sent
    only when the cloud lists its ID as received; otherwise it stays and is sent again. Returns how many were sent."""
    total = 0
    while True:
        events = edge_db.unsent_sign_ins(conn)
        if not events:
            return total
        got = post_cloud(api, "/api/kiosk/sign-ins", {"events": events}).get("received")
        if not isinstance(got, list):
            raise SyncRefused("the cloud's answer is not in the expected shape (a 'received' list)")
        n = edge_db.mark_sign_ins_sent(conn, [e["id"] for e in events if e["id"] in got])
        total += n
        if n < len(events):                                                # not all taken: try the rest next time
            return total


def sync_once(conn, api):
    """Check every saved code with the cloud and erase the ones that stopped working. Returns (checked, erased).
    It asks even with nothing saved, so a wrong key or address is noticed straight away."""
    saved = edge_db.saved_hashes(conn)
    removed = 0
    for i in range(0, len(saved) or 1, BATCH):
        asked = saved[i:i + BATCH]
        body = ask_cloud(api, asked)
        removed += edge_db.apply_patient_check(conn, asked, body["valid"], body.get("server_time"))
    return len(saved), removed


class PatientSync(threading.Thread):
    """Background thread in sync_worker.py. Has its OWN SQLite connection (SQLite connections must not be
    shared between threads), and never blocks the outbox sender: a slow cloud only delays this thread."""

    def __init__(self, cfg):
        super().__init__(name="patient-sync", daemon=True)
        self.api = api_settings(cfg)
        self.db_path = cfg["db_path"]
        self.stop_event = threading.Event()

    def enabled(self):
        return bool(self.api["url"] and self.api["key"])

    def run(self):
        conn = edge_db.connect(self.db_path)
        log(f"checking saved patients every {self.api['interval_s']:.0f} s with {self.api['url']}")
        was_ok = None
        while not self.stop_event.is_set():
            try:
                checked, gone = sync_once(conn, self.api)
                if gone or was_ok is not True:
                    log(f"saved patients are up to date ({checked} checked, {gone} no longer valid and erased)")
                sent = send_sign_ins(conn, self.api)
                if sent:
                    log(f"sent {sent} sign-in record(s) to the cloud's audit log")
                was_ok = True
            except SyncRefused as e:
                if was_ok is not False:                     # say it once, not every minute
                    log(f"patient check refused: {e}")
                was_ok = False
            except (CloudUnavailable, urllib.error.URLError, OSError, TimeoutError) as e:
                if was_ok is not False:                     # say it once, not every minute
                    log(f"cannot reach the cloud ({getattr(e, 'reason', e)}) - logins use the saved list "
                        f"({edge_db.patient_count(conn)} patients); retrying every {self.api['interval_s']:.0f} s")
                was_ok = False
            except Exception as e:                          # a bug must not stop the outbox sender
                log(f"patient sync error: {type(e).__name__}: {e}"); was_ok = False
            self.stop_event.wait(self.api["interval_s"])
        conn.close()
