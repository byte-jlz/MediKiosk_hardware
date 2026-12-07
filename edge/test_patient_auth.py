"""Tests for the offline QR login (patient_auth.py, panel item 4). Runs on Windows and on the Pi.

    python test_patient_auth.py

Parts 1-3 need nothing else. Part 4 (the real edge_service.py and sync_worker.py over MQTT) needs
mosquitto installed; it is skipped with a note if it isn't. A stand-in for the cloud's
GET /api/kiosk/patients runs inside this script, so no internet or real backend is needed.
"""
import json, os, shutil, socket, subprocess, sys, tempfile, threading, time, urllib.error, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import edge_db
import patient_auth as pa

RESULTS = []
TMP = Path(tempfile.mkdtemp(prefix="medikiosk_auth_test_"))
KEY = "test-kiosk-key"


def check(name, ok, detail=""):
    RESULTS.append(bool(ok)); print(("PASS  " if ok else "FAIL  ") + name + (f"  [{detail}]" if detail else ""))


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def wait_for(fn, timeout=20):
    t = time.time()
    while time.time() - t < timeout:
        if fn(): return True
        time.sleep(0.2)
    return False


# ---------------------------------------------------------------- stand-in cloud backend
class Cloud:
    """GET /api/kiosk/patients?since=... with X-Kiosk-Id / X-Kiosk-Key, like the real one will be."""
    def __init__(self):
        self.patients, self.deleted, self.requests = {}, {}, []
        self.clock = 1000            # fake server time, goes up by 1 per change
        self.down = False

    def tick(self):
        self.clock += 1; return f"T{self.clock:06d}"

    def put(self, pid, name, code, active=True):
        self.patients[pid] = {"id": pid, "first_name": name, "qr_hash": pa.qr_hash(code), "active": active,
                              "updated_at": self.tick()}

    def delete(self, pid):
        self.patients.pop(pid, None); self.deleted[pid] = self.tick()

    def wipe(self):                  # the cloud came back empty (e.g. restarted without its data)
        self.patients, self.deleted = {}, {}


CLOUD = Cloud()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_GET(self):
        u = urlparse(self.path)
        if CLOUD.down or u.path != "/api/kiosk/patients":
            self.send_response(503 if CLOUD.down else 404); self.end_headers(); return
        since = parse_qs(u.query).get("since", [None])[0]
        CLOUD.requests.append({"since": since, "kiosk": self.headers.get("X-Kiosk-Id")})
        if self.headers.get("X-Kiosk-Key") != KEY:
            self.send_response(401); self.end_headers(); return
        body = {"server_time": CLOUD.tick(),          # "now" on the server, later than every change so far
                "patients": [p for p in CLOUD.patients.values() if not since or p["updated_at"] >= since],
                "deleted": [{"id": i, "deleted_at": t} for i, t in CLOUD.deleted.items() if not since or t >= since]}
        data = json.dumps(body).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)


HTTP_PORT = free_port()
server = ThreadingHTTPServer(("127.0.0.1", HTTP_PORT), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
API = {"url": f"http://127.0.0.1:{HTTP_PORT}", "key": KEY, "kiosk_id": "K-TEST", "interval_s": 1, "timeout_s": 3}

JUAN = "MEDIKIOSK:" + "3fa9" * 9            # 36 hex characters, like the real codes
ANA = "MEDIKIOSK:" + "b7c1" * 9
procs = []

try:
    # ---- 1. the QR hash ----
    raw = "3fa9" * 9
    check("hash ignores the MEDIKIOSK: prefix, upper case and spaces",
          pa.qr_hash(JUAN) == pa.qr_hash(raw) == pa.qr_hash("  medikiosk:" + raw.upper() + " "))
    import hashlib
    check("hash is plain SHA-256 of the lower-case code (must match the backend's qr_hash())",
          pa.qr_hash(JUAN) == hashlib.sha256(raw.encode()).hexdigest())

    # ---- 2. login from the local list ----
    conn = edge_db.connect(str(TMP / "unit.db"))
    check("before any sync: 'not_ready'", pa.check_login(conn, JUAN) == {"ok": False, "reason": "not_ready"})
    edge_db.apply_patient_sync(conn, [{"id": "PAT-1", "first_name": "Juan", "qr_hash": pa.qr_hash(JUAN), "active": True}],
                               [], "T1")
    out = pa.check_login(conn, JUAN)
    check("valid QR code logs in with the right patient", out == {"ok": True, "patient": {"id": "PAT-1", "name": "Juan"}}, str(out))
    check("unknown QR code is refused", pa.check_login(conn, ANA) == {"ok": False, "reason": "unknown_code"})
    check("empty QR code is refused", pa.check_login(conn, "  ") == {"ok": False, "reason": "bad_request"})
    edge_db.apply_patient_sync(conn, [{"id": "PAT-1", "first_name": "Juan", "qr_hash": pa.qr_hash(JUAN), "active": False}],
                               [], "T2")
    check("deactivated patient is refused", pa.check_login(conn, JUAN) == {"ok": False, "reason": "inactive"})
    log_rows = [dict(r) for r in conn.execute("SELECT result, patient_id FROM auth_log ORDER BY log_id")]
    check("every attempt is in auth_log", [r["result"] for r in log_rows] ==
          ["not_ready", "ok", "unknown_code", "bad_request", "inactive"], str([r["result"] for r in log_rows]))
    dump = "\n".join(" ".join(map(str, r)) for t in ("auth_log", "patients_cache") for r in conn.execute(f"SELECT * FROM {t}"))
    check("the QR code itself is never stored on the Pi", raw not in dump.lower())
    conn.close()

    # ---- 3. cloud -> Pi sync ----
    conn = edge_db.connect(str(TMP / "sync.db"))
    CLOUD.put("PAT-1", "Juan", JUAN); CLOUD.put("PAT-2", "Ana", ANA)
    up, gone = pa.sync_once(conn, API)
    check("first sync downloads the whole list", (up, gone) == (2, 0) and CLOUD.requests[-1]["since"] is None,
          f"updated {up}, since={CLOUD.requests[-1]['since']}")
    check("the kiosk id is sent with the request", CLOUD.requests[-1]["kiosk"] == "K-TEST")
    check("synced patient can log in", pa.check_login(conn, ANA)["ok"])
    saved = edge_db.get_meta(conn, edge_db.LAST_PATIENT_SYNC)
    up, gone = pa.sync_once(conn, API)
    check("next sync asks only for changes since the last one", saved and CLOUD.requests[-1]["since"] == saved and up == 0,
          f"since={CLOUD.requests[-1]['since']}, updated {up}")
    NEW = "MEDIKIOSK:" + "9e0d" * 9
    CLOUD.put("PAT-1", "Juan", NEW)               # the admin gave Juan a new QR code
    up, _ = pa.sync_once(conn, API)
    check("new QR code: only that patient is downloaded", up == 1)
    check("new QR code: old code refused, new code works",
          pa.check_login(conn, JUAN)["reason"] == "unknown_code" and pa.check_login(conn, NEW)["ok"])
    CLOUD.delete("PAT-2"); pa.sync_once(conn, API)
    check("patient deleted in the cloud is refused after a sync", pa.check_login(conn, ANA) == {"ok": False, "reason": "inactive"})
    CLOUD.put("PAT-3", "Maria", "MEDIKIOSK:" + "11aa" * 9); pa.sync_once(conn, API)
    check("patient registered in the cloud can log in after a sync", pa.check_login(conn, "MEDIKIOSK:" + "11aa" * 9)["ok"])
    before = edge_db.patient_count(conn)
    CLOUD.wipe(); pa.sync_once(conn, API)
    check("an empty reply from the cloud does not wipe the list", edge_db.patient_count(conn) == before and pa.check_login(conn, NEW)["ok"])
    CLOUD.down = True
    try: pa.sync_once(conn, API); check("cloud down (HTTP 503): reported as temporary", False)
    except pa.CloudUnavailable: check("cloud down (HTTP 503): reported as temporary", True)
    check("cloud down: logins still work from the saved list", pa.check_login(conn, NEW)["ok"])
    CLOUD.down = False
    try: pa.sync_once(conn, dict(API, key="wrong")); check("wrong kiosk key is reported clearly", False)
    except pa.SyncRefused as e: check("wrong kiosk key is reported clearly", "key" in str(e), str(e))
    dead = dict(API, url=f"http://127.0.0.1:{free_port()}")
    try: pa.sync_once(conn, dead); check("no internet: sync fails without changing anything", False)
    except (urllib.error.URLError, OSError): check("no internet: sync fails without changing anything", edge_db.patient_count(conn) == before)
    conn.close()

    # ---- 3b. online login remembered for offline login (auth/remember) ----
    conn = edge_db.connect(str(TMP / "remember.db"))
    MARIA = "MEDIKIOSK:" + "5e5e" * 9
    line = pa.remember_cloud_answer(conn, {"ok": True, "qrToken": MARIA, "patient": {"id": "P-00007", "name": "Maria"}})
    check("online login is saved for offline login (even with no list synced yet)",
          pa.check_login(conn, MARIA) == {"ok": True, "patient": {"id": "P-00007", "name": "Maria"}}, str(line))
    check("remembering does not touch the 'last sync' time (the list sync still gets everything)",
          edge_db.get_meta(conn, edge_db.LAST_PATIENT_SYNC) is None)
    dump = json.dumps([dict(r) for r in conn.execute("SELECT * FROM patients_cache")])
    check("remembered: only a hash of the code is stored", ("5e5e" * 9) not in dump.lower())
    check("a cloud answer without a code changes nothing",
          "ignored" in pa.remember_cloud_answer(conn, {"ok": True, "patient": {"id": "P-X"}}) and edge_db.patient_count(conn) == 1)
    check("a cloud answer without a patient id changes nothing",
          "ignored" in pa.remember_cloud_answer(conn, {"ok": True, "qrToken": ANA}) and edge_db.patient_count(conn) == 1)
    check("cloud refused a code nobody here has: nothing to do",
          pa.remember_cloud_answer(conn, {"ok": False, "qrToken": ANA}) is None)
    pa.remember_cloud_answer(conn, {"ok": False, "qrToken": MARIA})
    check("cloud refused a saved code (deactivated / new QR): refused offline too",
          pa.check_login(conn, MARIA) == {"ok": False, "reason": "inactive"})
    pa.remember_cloud_answer(conn, {"ok": True, "qrToken": MARIA, "patient": {"id": "P-00007", "name": "Maria"}})
    check("accepted online again (reactivated): works offline again", pa.check_login(conn, MARIA)["ok"])
    edge_db.apply_patient_sync(conn, [{"id": "P-00007", "first_name": "Maria", "qr_hash": pa.qr_hash(MARIA), "active": False}], [], "T9")
    check("the regular list sync still has the last word", pa.check_login(conn, MARIA) == {"ok": False, "reason": "inactive"})
    conn.close()

    # ---- 4. the real programs over MQTT ----
    mosq = shutil.which("mosquitto") or next((p for p in [r"C:\Program Files\mosquitto\mosquitto.exe"] if os.path.exists(p)), None)
    if not mosq:
        print("SKIP  part 4: mosquitto is not installed")
    else:
        import paho.mqtt.client as mqtt
        mport = free_port()
        (TMP / "mosq.conf").write_text(f"listener {mport} 127.0.0.1\nallow_anonymous true\n")
        procs.append(subprocess.Popen([mosq, "-c", str(TMP / "mosq.conf")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        time.sleep(1)
        cfg = json.load(open(HERE / "edge_config.example.json"))
        cfg.update(kiosk_id="K-TEST", base_dir=str(HERE), db_path=str(TMP / "edge.db"), patient_sync_interval_s=1, api_timeout_s=3)
        cfg["local_broker"].update(host="127.0.0.1", port=mport)
        cfg["broker"].update(host="127.0.0.1", port=mport)
        (TMP / "cfg.json").write_text(json.dumps(cfg))
        CLOUD.put("PAT-9", "Pedro", "MEDIKIOSK:" + "c0de" * 9)
        env = dict(os.environ, MEDIKIOSK_API_URL=API["url"] + "/api/", MEDIKIOSK_KIOSK_KEY=KEY, PYTHONUNBUFFERED="1")
        env.pop("MEDIKIOSK_BROKER_HOST", None); env.pop("MEDIKIOSK_BROKER_PORT", None)
        logs = {n: open(TMP / f"{n}.log", "w") for n in ("edge", "sync")}
        procs.append(subprocess.Popen([sys.executable, "sync_worker.py", str(TMP / "cfg.json")], cwd=HERE, env=env,
                                      stdout=logs["sync"], stderr=subprocess.STDOUT))
        procs.append(subprocess.Popen([sys.executable, "edge_service.py", str(TMP / "cfg.json")], cwd=HERE, env=env,
                                      stdout=logs["edge"], stderr=subprocess.STDOUT))

        def count():
            try:
                c = edge_db.connect(cfg["db_path"]); n = edge_db.patient_count(c); c.close(); return n
            except Exception:
                return 0
        # (part 3 wiped the stand-in cloud on purpose, so only Pedro is in it now)
        check("sync_worker.py downloads the patient list in the background", wait_for(lambda: count() == 1, 30), f"{count()} patients")

        replies = {}
        cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"test-{uuid.uuid4().hex[:6]}")
        cl.on_message = lambda c, u, m: replies.__setitem__(json.loads(m.payload)["reqId"], json.loads(m.payload))
        cl.on_connect = lambda c, u, f, rc, p: c.subscribe("medikiosk/K-TEST/auth/res", qos=0)
        cl.connect("127.0.0.1", mport); cl.loop_start(); time.sleep(4)     # let edge_service load the model and subscribe

        def ask(code, ts=None):
            rid = uuid.uuid4().hex[:8]
            cl.publish("medikiosk/K-TEST/auth/req", json.dumps({"reqId": rid, "qrToken": code, "ts": ts or time.time() * 1000}))
            wait_for(lambda: rid in replies, 8)
            return replies.get(rid)
        r = ask("MEDIKIOSK:" + "c0de" * 9)
        check("MQTT login: valid code -> ok with the patient's name", r and r["ok"] and r["patient"] == {"id": "PAT-9", "name": "Pedro"}, str(r))
        r = ask("MEDIKIOSK:" + "dead" * 9)
        check("MQTT login: unknown code -> refused", r and r.get("reason") == "unknown_code", str(r))
        r = ask("MEDIKIOSK:" + "c0de" * 9, ts=(time.time() - 60) * 1000)
        check("MQTT login: an old request (kiosk already gave up) gets no answer", r is None, str(r))
        CLOUD.down = True; time.sleep(2)
        r = ask("MEDIKIOSK:" + "c0de" * 9)
        check("MQTT login: still works while the cloud is unreachable", r and r["ok"], str(r))
        LIZA = "MEDIKIOSK:" + "1a2b" * 9
        cl.publish("medikiosk/K-TEST/auth/remember",
                   json.dumps({"ok": True, "qrToken": LIZA, "patient": {"id": "P-00042", "name": "Liza"}}), qos=1)
        time.sleep(1.5)
        r = ask(LIZA)
        check("MQTT: a patient the cloud accepted online then logs in offline", r and r["ok"] and r["patient"]["id"] == "P-00042", str(r))
        cl.publish("medikiosk/K-TEST/auth/remember", json.dumps({"ok": False, "qrToken": LIZA}), qos=1)
        time.sleep(1.5)
        r = ask(LIZA)
        check("MQTT: a code the cloud refused is refused offline too", r and r.get("reason") == "inactive", str(r))
        CLOUD.down = False
        cl.loop_stop(); cl.disconnect()
        for f in logs.values(): f.close()
        if not all(RESULTS):
            for n in logs: print(f"\n--- {n} log ---\n" + (TMP / f"{n}.log").read_text()[-1500:])
finally:
    for p in procs:
        try: p.terminate(); p.wait(timeout=10)
        except Exception: pass
    server.shutdown()
    shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} checks passed")
    sys.exit(0 if all(RESULTS) else 1)
