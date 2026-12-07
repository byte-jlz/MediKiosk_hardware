"""Offline QR login on the kiosk (panel item 4: "user authentication on the Edge").

Two parts, used by two programs:

  check_login()   edge_service.py: the kiosk screen asks "who is this QR code?" over MQTT and the
                  Pi answers from its OWN patient list (SQLite patients_cache). Works without internet.

  PatientSync     sync_worker.py: every 60 s, download the patients that changed in the cloud since
                  the last sync (GET /api/kiosk/patients?since=...) and save them in patients_cache.
                  No internet = keep the old list and try again later. It never empties the list.

The QR code is never stored on the Pi: only its SHA-256 hash, made exactly like the backend's qr_hash().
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
    """The kiosk screen asks the CLOUD first (online login) and tells the edge what it answered:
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
        return f"the cloud refused a code: {n} saved patient(s) with it turned off" if n else None
    return "ignored a cloud answer without ok true/false"


def qr_hash(value):
    """SHA-256 (hex) of the normalized QR code. MUST give the same result as the backend's qr_hash()."""
    return hashlib.sha256(normalize_qr(value).encode("utf-8")).hexdigest()


def check_login(conn, qr_value):
    """Decide a QR login from the local patient list, and write it to auth_log.
    Returns {"ok": True, "patient": {"id", "name"}} or {"ok": False, "reason": ...} where reason is
      not_ready     the kiosk has never received the patient list (no sync yet)
      bad_request   empty or unreadable code
      unknown_code  no patient has this QR code (or it was replaced by a new one)
      inactive      the patient was deactivated or deleted in the cloud"""
    if not normalize_qr(qr_value):
        result, patient = "bad_request", None
    elif edge_db.patient_count(conn) == 0:
        result, patient = "not_ready", None
    else:
        patient = edge_db.find_patient_by_hash(conn, qr_hash(qr_value))
        result = "unknown_code" if patient is None else ("ok" if patient["active"] else "inactive")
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


def fetch_changes(api, since):
    """One GET /api/kiosk/patients?since=... -> the reply as a dict. Raises on any problem."""
    q = f"?{urllib.parse.urlencode({'since': since})}" if since else ""
    req = urllib.request.Request(f"{api['url']}/api/kiosk/patients{q}", headers={
        "X-Kiosk-Id": api["kiosk_id"], "X-Kiosk-Key": api["key"], "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=api["timeout_s"]) as res:
            body = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise SyncRefused(f"the cloud refused this kiosk's key (HTTP {e.code}) - check MEDIKIOSK_KIOSK_KEY in sync.env")
        if e.code >= 500:
            raise CloudUnavailable(f"HTTP {e.code}")
        raise SyncRefused(f"the cloud answered HTTP {e.code}")
    except ValueError:
        raise SyncRefused("the cloud's answer is not JSON")
    if not isinstance(body, dict) or not isinstance(body.get("patients", []), list) \
            or not isinstance(body.get("deleted", []), list):
        raise SyncRefused("the cloud's answer is not in the expected shape (patients / deleted lists)")
    return body


def sync_once(conn, api):
    """Download and save the changes since the last sync. Returns (updated, deactivated)."""
    since = edge_db.get_meta(conn, edge_db.LAST_PATIENT_SYNC)
    body = fetch_changes(api, since)
    return edge_db.apply_patient_sync(conn, body.get("patients", []), body.get("deleted", []), body.get("server_time"))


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
        log(f"patient list sync every {self.api['interval_s']:.0f} s from {self.api['url']}")
        was_ok = None
        while not self.stop_event.is_set():
            try:
                up, gone = sync_once(conn, self.api)
                if up or gone or was_ok is not True:
                    log(f"patient list up to date ({edge_db.patient_count(conn)} on this kiosk; "
                        f"{up} new/changed, {gone} deactivated)")
                was_ok = True
            except SyncRefused as e:
                if was_ok is not False:                     # say it once, not every minute
                    log(f"patient sync refused: {e}")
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
