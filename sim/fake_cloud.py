"""
fake_cloud.py - a stand-in for the cloud backend's patient list, for the LAPTOP SIMULATION only.

The kiosk checks QR logins on the edge, from its own patient list, which sync_worker.py downloads
from the cloud (GET /api/kiosk/patients?since=...). Until the real backend has that endpoint, this
script plays the cloud on this laptop, with a few demo patients you can change while the kiosk runs.

    python sim\\fake_cloud.py            (start_sim.ps1 -FakeCloud opens it for you)

Commands (type them in this window):
    list                 every patient, their QR code to type on the kiosk, and their status
    add <name>           register a new patient (they can log in after the next sync, <= 60 s)
    deactivate <name>    the account is turned off -> the kiosk refuses the code after the next sync
    activate <name>      turn it back on
    delete <name>        delete the patient -> refused after the next sync
    newqr <name>         give the patient a new QR code -> the old code stops working
    offline / online     pretend the internet is down / back (logins keep working from the kiosk's list)
    help, quit

It also answers the kiosk's ONLINE QR login (POST /api/patient/login-qr), like the real backend:
200 with the patient, or 401 for an unknown / deactivated code. 'offline' stops both answers, so the
kiosk falls back to its own saved list - that's the offline login test.

It only answers this laptop (127.0.0.1) and only the simulation's key. Nothing is saved: every start
begins with the same demo patients. The real backend is never contacted.

    python sim\\fake_cloud.py --from-mongo     (start_sim.ps1 -FromMongo)

REAL patients instead of the demo ones, READ-ONLY from MongoDB (see mongo_patients.py): your phone's
real QR code works on the simulated kiosk. Nothing is ever written to MongoDB, so the patient commands
are off - change patients in the staff console. 'list' and 'offline' / 'online' still work. With no
internet, the kiosk can't sync, but logins keep working from the list it already downloaded.
"""
import hashlib, json, secrets, sys, threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = 8799
KEY = "sim-kiosk-key"          # start_sim.ps1 gives the Sender this same key

lock = threading.Lock()
patients = {}                  # id -> {id, first_name, code, active, updated_at}
deleted = {}                   # id -> deleted_at
online = True
mongo_db = None                # set by --from-mongo: read the real patients (read-only) instead
mongo_seen = {}                # --from-mongo: id -> first name, every patient read so far (to notice deletions)
mongo_last = []                # --from-mongo: the last list read


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def qr_hash(code):
    """Same rule as the backend's qr_hash() and edge/patient_auth.py."""
    text = code.strip()
    if text.upper().startswith("MEDIKIOSK:"):
        text = text[len("MEDIKIOSK:"):].strip()
    return hashlib.sha256(text.lower().encode()).hexdigest()


def put(name, code=None, active=True, pid=None):
    with lock:
        pid = pid or f"PAT-SIM-{name.upper()}"
        p = patients.get(pid, {"id": pid, "first_name": name.capitalize()})
        p.update(code=code or p.get("code") or secrets.token_hex(18), active=active, updated_at=now())
        patients[pid] = p
        deleted.pop(pid, None)
        return p


def find(name):
    name = name.strip().lower()
    for p in patients.values():
        if p["first_name"].lower() == name or p["id"].lower() == name:
            return p
    print(f"  no patient called '{name}' - type 'list'")
    return None


# Easy codes to type for the demo patients (36 characters each, like real codes)
put("Juan", "1" * 36)
put("Ana", "2" * 36)
put("Pedro", "3" * 36)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if not online:                          # "no internet": drop the connection without an answer
            self.close_connection = True
            self.connection.close()
            return
        u = urlparse(self.path)
        if u.path.rstrip("/") != "/api/kiosk/patients":
            self.send_response(404); self.end_headers(); return
        if self.headers.get("X-Kiosk-Key") != KEY:
            print(f"\n  [cloud] refused kiosk {self.headers.get('X-Kiosk-Id')}: wrong key\n> ", end="", flush=True)
            self.send_response(401); self.end_headers(); return
        since = parse_qs(u.query).get("since", [None])[0]
        if mongo_db is not None:
            return self.answer_from_mongo()
        with lock:
            server_time = now()                 # read BEFORE choosing what to send (no change can be missed)
            out = [{"id": p["id"], "first_name": p["first_name"], "qr_hash": qr_hash(p["code"]),
                    "active": p["active"], "updated_at": p["updated_at"]}
                   for p in patients.values() if not since or p["updated_at"] >= since]
            gone = [{"id": i, "deleted_at": t} for i, t in deleted.items() if not since or t >= since]
        if out or gone or not since:
            what = "the whole list" if not since else f"{len(out)} changed, {len(gone)} deleted"
            print(f"\n  [cloud] kiosk {self.headers.get('X-Kiosk-Id')} synced: {what}\n> ", end="", flush=True)
        self.send_json({"server_time": server_time, "patients": out, "deleted": gone})

    def do_POST(self):
        """The kiosk's online QR login, answered like the real backend (POST /api/patient/login-qr)."""
        if not online:                          # "no internet": the kiosk must fall back to its own list
            self.close_connection = True
            self.connection.close()
            return
        if urlparse(self.path).path.rstrip("/") != "/api/patient/login-qr":
            self.send_response(404); self.end_headers(); return
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        except ValueError:
            body = {}
        h = qr_hash(str(body.get("qrToken") or ""))
        with lock:
            if mongo_db is not None:
                match = [{"id": p["id"], "first_name": p["first_name"], "active": p["active"]}
                         for p in mongo_last if p["qr_hash"] == h]
            else:
                match = [p for p in patients.values() if qr_hash(p["code"]) == h]
        p = match[0] if match else None
        if not p or not p["active"]:
            print("\n  [cloud] online QR login REFUSED (401)\n> ", end="", flush=True)
            data = json.dumps({"detail": "This QR code is not valid"}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers(); self.wfile.write(data); return
        print(f"\n  [cloud] online QR login OK: {p['first_name']} ({p['id']})\n> ", end="", flush=True)
        self.send_json({"token": "sim-token", "patient": {"id": p["id"], "firstName": p["first_name"], "lastName": ""}})

    def answer_from_mongo(self):
        """The whole real list every time (READ-ONLY find). MongoDB unreachable = answer like no internet."""
        import mongo_patients
        global mongo_last
        server_time = now()
        try:
            out = mongo_patients.read_all(mongo_db)
        except Exception as e:
            print(f"\n  [cloud] MongoDB unreachable ({type(e).__name__}) - the kiosk keeps its saved list\n> ",
                  end="", flush=True)
            self.close_connection = True
            self.connection.close()
            return
        with lock:
            ids = {p["id"] for p in out}
            gone = [{"id": i, "deleted_at": server_time} for i in mongo_seen if i not in ids]
            for p in out:
                mongo_seen[p["id"]] = p["first_name"]
            mongo_last = out
        print(f"\n  [cloud] kiosk {self.headers.get('X-Kiosk-Id')} synced: {len(out)} real patient(s) from MongoDB "
              f"({sum(p['active'] for p in out)} active){f', {len(gone)} no longer there' if gone else ''}\n> ",
              end="", flush=True)
        self.send_json({"server_time": server_time, "patients": out, "deleted": gone})

    def send_json(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def show_list():
    if mongo_db is not None:
        print(f"  REAL patients from MongoDB (read-only), as of the kiosk's last sync: {len(mongo_last)}")
        for p in mongo_last:
            print(f"  {p['first_name'] or '(no first name)':<20} {'active' if p['active'] else 'INACTIVE'}")
        print("  Log in with the QR code from the MediKiosk phone app.")
        print(f"  cloud is {'ONLINE' if online else 'OFFLINE (no internet)'}")
        return
    print(f"  {'patient':<10} {'type this code on the kiosk':<40} status")
    for p in patients.values():
        print(f"  {p['first_name']:<10} {p['code']:<40} {'active' if p['active'] else 'DEACTIVATED'}")
    for i in deleted:
        print(f"  {i:<10} {'(deleted)':<40} DELETED")
    print(f"  cloud is {'ONLINE' if online else 'OFFLINE (no internet)'}")


def main():
    global online, mongo_db
    if "--from-mongo" in sys.argv:
        import mongo_patients
        print("REAL PATIENTS, READ-ONLY from MongoDB (nothing is ever written to it).")
        try:
            mongo_db = mongo_patients.connect()
        except Exception as e:
            sys.exit(f"cannot open MongoDB ({type(e).__name__}: {e}).\nThe FIRST sync needs internet: connect, "
                     "start again, wait for 'synced', THEN turn the internet off.")
        try:
            first = mongo_patients.read_all(mongo_db)
            print(f"MongoDB OK: {len(first)} patient(s) with a QR code.\n")
        except Exception as e:
            print(f"MongoDB not reachable yet ({type(e).__name__}: {e}) - will try again at each kiosk sync.\n")
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit(f"port {PORT} is already in use - is another fake_cloud.py running?")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"FAKE CLOUD for the simulation - http://127.0.0.1:{PORT}/api/kiosk/patients")
    print("The kiosk downloads changes every 60 s. Type 'help' for the commands.\n")
    show_list()
    while True:
        try:
            line = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        cmd, _, arg = line.partition(" ")
        cmd = cmd.lower()
        if cmd in ("quit", "exit"):
            break
        elif cmd == "list":
            show_list()
        elif mongo_db is not None and cmd in ("add", "deactivate", "activate", "delete", "newqr"):
            print("  read-only: real patients are never changed from here - use the staff console")
        elif cmd == "add" and arg:
            p = put(arg.strip())
            print(f"  added {p['first_name']} - code {p['code']} (can log in after the next sync)")
        elif cmd in ("deactivate", "activate") and arg:
            p = find(arg)
            if p:
                put(p["first_name"], active=(cmd == "activate"), pid=p["id"])
                print(f"  {p['first_name']} {cmd}d (the kiosk learns it at the next sync)")
        elif cmd == "delete" and arg:
            p = find(arg)
            if p:
                with lock:
                    patients.pop(p["id"]); deleted[p["id"]] = now()
                print(f"  {p['first_name']} deleted (refused at the kiosk after the next sync)")
        elif cmd == "newqr" and arg:
            p = find(arg)
            if p:
                old = p["code"]
                p = put(p["first_name"], code=secrets.token_hex(18), active=p["active"], pid=p["id"])
                print(f"  {p['first_name']}: new code {p['code']} (old {old[:6]}... stops working after the next sync)")
        elif cmd == "offline":
            online = False; print("  cloud OFFLINE - no sync and no online login: the kiosk uses its saved list")
        elif cmd == "online":
            online = True; print("  cloud ONLINE - the kiosk gets every change at its next sync")
        elif cmd:
            print(__doc__.split("Commands (type them in this window):")[1].split("It only answers")[0].rstrip())
    server.shutdown()


if __name__ == "__main__":
    main()
