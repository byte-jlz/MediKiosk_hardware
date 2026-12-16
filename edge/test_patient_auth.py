"""Tests for the offline QR login (patient_auth.py, panel item 4). Runs on Windows and on the Pi.

    python test_patient_auth.py

Parts 1-3 need nothing else. Part 4 (the real edge_service.py and sync_worker.py over MQTT) needs
mosquitto installed; it is skipped with a note if it isn't. A stand-in for the cloud's
POST /api/kiosk/patients/check runs inside this script, so no internet or real backend is needed.
"""
import json, os, shutil, socket, subprocess, sys, tempfile, threading, time, urllib.error, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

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
    """POST /api/kiosk/patients/check with X-Kiosk-Id / X-Kiosk-Key, like the real one."""
    def __init__(self):
        self.patients, self.requests = {}, []
        self.sign_ins = {}
        self.down, self.garbled = False, False

    def put(self, pid, name, code, active=True):
        self.patients[pid] = {"id": pid, "first_name": name, "qr_hash": pa.qr_hash(code), "active": active}

    def delete(self, pid):
        self.patients.pop(pid, None)


CLOUD = Cloud()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        path = urlparse(self.path).path
        if CLOUD.down or path not in ("/api/kiosk/patients/check", "/api/kiosk/sign-ins"):
            self.send_response(503 if CLOUD.down else 404); self.end_headers(); return
        if path == "/api/kiosk/sign-ins":
            if self.headers.get("X-Kiosk-Key") != KEY:
                self.send_response(401); self.end_headers(); return
            CLOUD.sign_ins.update({e["id"]: e for e in body["events"]})
            data = json.dumps({"detail": "?"} if CLOUD.garbled else {"received": [e["id"] for e in body["events"]]}).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data); return
        CLOUD.requests.append({"hashes": body.get("hashes"), "kiosk": self.headers.get("X-Kiosk-Id")})
        if self.headers.get("X-Kiosk-Key") != KEY:
            self.send_response(401); self.end_headers(); return
        valid = [{"qr_hash": p["qr_hash"], "id": p["id"], "first_name": p["first_name"]}
                 for p in CLOUD.patients.values() if p["active"] and p["qr_hash"] in body["hashes"]]
        data = json.dumps({"detail": "?"} if CLOUD.garbled else {"server_time": "T1", "valid": valid}).encode()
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

    # ---- 2. login from the patients saved on this kiosk ----
    conn = edge_db.connect(str(TMP / "unit.db"))
    check("nothing saved yet: unknown code", pa.check_login(conn, JUAN) == {"ok": False, "reason": "unknown_code"})
    line = pa.remember_cloud_answer(conn, {"ok": True, "qrToken": JUAN, "patient": {"id": "PAT-1", "name": "Juan"}})
    out = pa.check_login(conn, JUAN)
    check("after one online login the code works from the Pi", out == {"ok": True, "patient": {"id": "PAT-1", "name": "Juan"}}, str(line))
    check("someone who never signed in here is not on this kiosk", pa.check_login(conn, ANA) == {"ok": False, "reason": "unknown_code"})
    check("empty QR code is refused", pa.check_login(conn, "  ") == {"ok": False, "reason": "bad_request"})
    log_rows = [r["result"] for r in conn.execute("SELECT result FROM auth_log ORDER BY log_id")]
    check("every attempt is in auth_log", log_rows == ["unknown_code", "ok", "unknown_code", "bad_request"], str(log_rows))
    dump = "\n".join(" ".join(map(str, r)) for t in ("auth_log", "patients_cache") for r in conn.execute(f"SELECT * FROM {t}"))
    check("the QR code itself is never stored on the Pi", raw not in dump.lower())
    conn.execute("INSERT INTO auth_log(at, result) VALUES(?, 'ok')", (edge_db.utc_now(-31 * 86400),))
    before = conn.execute("SELECT COUNT(*) FROM auth_log").fetchone()[0]
    edge_db.purge(conn)
    check("sign-in records older than 30 days are cleaned up, newer ones stay",
          conn.execute("SELECT COUNT(*) FROM auth_log").fetchone()[0] == before - 1)
    check("a cloud answer without a code changes nothing",
          "ignored" in pa.remember_cloud_answer(conn, {"ok": True, "patient": {"id": "P-X"}}) and edge_db.patient_count(conn) == 1)
    check("a cloud answer without a patient id changes nothing",
          "ignored" in pa.remember_cloud_answer(conn, {"ok": True, "qrToken": ANA}) and edge_db.patient_count(conn) == 1)
    check("cloud refused a code nobody here has: nothing to do", pa.remember_cloud_answer(conn, {"ok": False, "qrToken": ANA}) is None)
    NEWER = "MEDIKIOSK:" + "77ff" * 9
    pa.remember_cloud_answer(conn, {"ok": True, "qrToken": NEWER, "patient": {"id": "PAT-1", "name": "Juan"}})
    check("signing in with a new code replaces the old one",
          pa.check_login(conn, NEWER)["ok"] and not pa.check_login(conn, JUAN)["ok"] and edge_db.patient_count(conn) == 1)
    pa.remember_cloud_answer(conn, {"ok": False, "qrToken": NEWER})
    check("a code the cloud refused is erased from the Pi", edge_db.patient_count(conn) == 0 and not pa.check_login(conn, NEWER)["ok"])
    conn.close()

    # ---- 3. the Pi checks its saved codes with the cloud ----
    conn = edge_db.connect(str(TMP / "sync.db"))
    CLOUD.put("PAT-1", "Juan", JUAN); CLOUD.put("PAT-2", "Ana", ANA); CLOUD.put("PAT-3", "Maria", "MEDIKIOSK:" + "11aa" * 9)
    check("nothing saved: the check still runs and downloads nobody",
          pa.sync_once(conn, API) == (0, 0) and CLOUD.requests[-1]["hashes"] == [] and edge_db.patient_count(conn) == 0)
    for pid, name, code in (("PAT-1", "Juan", JUAN), ("PAT-2", "Ana", ANA)):
        pa.remember_cloud_answer(conn, {"ok": True, "qrToken": code, "patient": {"id": pid, "name": name}})
    check("valid codes are kept", pa.sync_once(conn, API) == (2, 0) and pa.check_login(conn, ANA)["ok"])
    check("only this kiosk's own codes are sent", sorted(CLOUD.requests[-1]["hashes"]) == sorted([pa.qr_hash(JUAN), pa.qr_hash(ANA)]))
    check("the kiosk id is sent with the request", CLOUD.requests[-1]["kiosk"] == "K-TEST")
    CLOUD.put("PAT-1", "Juanito", JUAN); pa.sync_once(conn, API)
    check("a changed first name is refreshed", pa.check_login(conn, JUAN)["patient"]["name"] == "Juanito")
    CLOUD.put("PAT-1", "Juan", "MEDIKIOSK:" + "9e0d" * 9)          # the staff gave Juan a new QR code
    check("a replaced code is erased", pa.sync_once(conn, API) == (2, 1) and not pa.check_login(conn, JUAN)["ok"])
    CLOUD.delete("PAT-2"); pa.sync_once(conn, API)
    check("a deleted patient is erased, name and all", edge_db.patient_count(conn) == 0)
    pa.remember_cloud_answer(conn, {"ok": True, "qrToken": ANA, "patient": {"id": "PAT-2", "name": "Ana"}})
    CLOUD.put("PAT-2", "Ana", ANA, active=False); pa.sync_once(conn, API)
    check("a deactivated patient is erased", edge_db.patient_count(conn) == 0)
    pa.remember_cloud_answer(conn, {"ok": True, "qrToken": ANA, "patient": {"id": "PAT-2", "name": "Ana"}})

    def fails(name, api, kinds, text=""):
        try:
            pa.sync_once(conn, api); check(name, False)
        except kinds as e:
            check(name, text in str(e) and pa.check_login(conn, ANA)["ok"], str(e))     # and nothing was erased

    CLOUD.down = True
    fails("cloud down (HTTP 503): nothing is erased", API, pa.CloudUnavailable)
    CLOUD.down = False
    CLOUD.garbled = True
    fails("a strange reply erases nothing", API, pa.SyncRefused, "valid")
    CLOUD.garbled = False
    fails("wrong kiosk key is reported clearly", dict(API, key="wrong"), pa.SyncRefused, "key")
    fails("no internet: nothing is erased", dict(API, url=f"http://127.0.0.1:{free_port()}"), (urllib.error.URLError, OSError))
    sent = len(CLOUD.requests)
    fails("plain http to another machine is refused before anything is sent",
          dict(API, url="http://192.168.1.50:8000"), pa.SyncRefused, "https")
    check("https is accepted, http only for this machine",
          pa.safe_url("https://x.onrender.com") and pa.safe_url("http://localhost:8000") and not pa.safe_url("http://x.onrender.com")
          and not pa.safe_url("") and len(CLOUD.requests) == sent)
    conn.close()

    # ---- 3c. the sign-in outbox ----
    conn = edge_db.connect(str(TMP / "outbox.db"))
    CLOUD.sign_ins.clear()
    pa.remember_cloud_answer(conn, {"ok": True, "qrToken": JUAN, "patient": {"id": "PAT-1", "name": "Juan"}})
    pa.check_login(conn, JUAN); pa.check_login(conn, ANA); pa.check_login(conn, JUAN)
    waiting = edge_db.unsent_sign_ins(conn)
    check("only successful sign-ins wait in the outbox, each with its own ID",
          [w["patient_id"] for w in waiting] == ["PAT-1", "PAT-1"] and waiting[0]["id"] != waiting[1]["id"], str(waiting))
    for label, setup, kind in (("no internet", "down", pa.CloudUnavailable), ("a strange reply", "garbled", pa.SyncRefused)):
        setattr(CLOUD, setup, True)
        try: pa.send_sign_ins(conn, API); check(f"{label}: records stay in the outbox", False)
        except kind: check(f"{label}: records stay in the outbox", len(edge_db.unsent_sign_ins(conn)) == 2)
        setattr(CLOUD, setup, False)
    conn.execute("UPDATE auth_log SET at=? WHERE event_id=?", (edge_db.utc_now(-40 * 86400), waiting[0]["id"]))
    edge_db.purge(conn)
    check("an old record that was never sent is not deleted", len(edge_db.unsent_sign_ins(conn)) == 2)
    check("back online: everything is sent, with the original times",
          pa.send_sign_ins(conn, API) == 2 and CLOUD.sign_ins[waiting[0]["id"]]["at"] < waiting[0]["at"] and not edge_db.unsent_sign_ins(conn))
    check("nothing is sent twice", pa.send_sign_ins(conn, API) == 0 and len(CLOUD.sign_ins) == 2)
    edge_db.purge(conn)
    check("once sent, old records are cleaned up", conn.execute("SELECT COUNT(*) FROM auth_log WHERE event_id IS NOT NULL").fetchone()[0] == 1)
    conn.close()

    old_db = str(TMP / "old.db")                      # a database made before the outbox columns existed
    import sqlite3
    raw_conn = sqlite3.connect(old_db)
    raw_conn.execute("CREATE TABLE auth_log (log_id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, result TEXT NOT NULL, patient_id TEXT)")
    raw_conn.execute("INSERT INTO auth_log(at, result, patient_id) VALUES('2026-01-01T00:00:00Z','ok','PAT-1')"); raw_conn.commit(); raw_conn.close()
    conn = edge_db.connect(old_db)
    edge_db.log_auth(conn, "ok", "PAT-2")
    check("an older database is upgraded and keeps working", [w["patient_id"] for w in edge_db.unsent_sign_ins(conn)] == ["PAT-2"])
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
        PEDRO = "MEDIKIOSK:" + "c0de" * 9
        CLOUD.put("PAT-9", "Pedro", PEDRO)
        c = edge_db.connect(cfg["db_path"])
        edge_db.remember_patient(c, "PAT-9", "Old name", pa.qr_hash(PEDRO))      # signed in here before
        c.close()
        env = dict(os.environ, MEDIKIOSK_API_URL=API["url"] + "/api/", MEDIKIOSK_KIOSK_KEY=KEY, PYTHONUNBUFFERED="1")
        env.pop("MEDIKIOSK_BROKER_HOST", None); env.pop("MEDIKIOSK_BROKER_PORT", None)
        logs = {n: open(TMP / f"{n}.log", "w") for n in ("edge", "sync")}
        procs.append(subprocess.Popen([sys.executable, "sync_worker.py", str(TMP / "cfg.json")], cwd=HERE, env=env,
                                      stdout=logs["sync"], stderr=subprocess.STDOUT))
        procs.append(subprocess.Popen([sys.executable, "edge_service.py", str(TMP / "cfg.json")], cwd=HERE, env=env,
                                      stdout=logs["edge"], stderr=subprocess.STDOUT))

        def name():
            try:
                c = edge_db.connect(cfg["db_path"]); r = edge_db.find_patient_by_hash(c, pa.qr_hash(PEDRO)); c.close()
                return r and r["display_name"]
            except Exception:
                return None
        check("sync_worker.py checks the saved patients in the background", wait_for(lambda: name() == "Pedro", 30), str(name()))

        replies, ready = {}, threading.Event()

        def on_message(c, u, m):
            d = json.loads(m.payload)
            if m.topic.endswith("/edge/status"):
                if d.get("online"): ready.set()
            else:
                replies[d["reqId"]] = d
        cl = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"test-{uuid.uuid4().hex[:6]}")
        cl.on_message = on_message
        cl.on_connect = lambda c, u, f, rc, p: c.subscribe([("medikiosk/K-TEST/auth/res", 0), ("medikiosk/K-TEST/edge/status", 1)])
        cl.connect("127.0.0.1", mport); cl.loop_start()
        ready.wait(60); time.sleep(0.5)          # edge_service says "online" once it has loaded the model and subscribed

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
        check("MQTT: a code the cloud refused is refused offline too", r and r.get("reason") == "unknown_code", str(r))
        CLOUD.sign_ins.clear()
        CLOUD.delete("PAT-9"); CLOUD.down = False
        check("sync_worker.py sends the sign-ins made while offline once the cloud is back",
              wait_for(lambda: {"PAT-9", "P-00042"} <= {e["patient_id"] for e in CLOUD.sign_ins.values()}, 30), str(len(CLOUD.sign_ins)))
        check("sync_worker.py erases a deleted patient once the cloud is back", wait_for(lambda: name() is None, 30), str(name()))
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
