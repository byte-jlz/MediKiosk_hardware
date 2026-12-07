"""
mongo_patients.py - READ-ONLY access to the real patients in MongoDB, for the laptop simulation.

Used by fake_cloud.py --from-mongo, so a REAL patient's QR code (from the phone app) works on the
simulated kiosk before the backend has GET /api/kiosk/patients.

READ-ONLY, on purpose:
  - the only MongoDB operations in this file are find() and list_collection_names() (both read);
    there is no insert, update, replace or delete anywhere
  - only these fields are asked for: the id, the first name, the QR hash and the status fields.
    Never qr_enc, email, birthday, password or any medical data
  - for the strongest guarantee, use a MongoDB user with only the built-in "read" role
    (Atlas -> Database Access): then MongoDB itself refuses any write

Check the field names once (prints NAMES and types only, never values), in PowerShell:
    $s = Read-Host 'MongoDB connection string' -AsSecureString; $env:MONGO_URI = [System.Net.NetworkCredential]::new('', $s).Password; .\\venv\\Scripts\\python.exe sim\\mongo_patients.py; Remove-Item Env:MONGO_URI

The connection string comes from $env:MONGO_URI (or a hidden prompt) and is never saved.
"""
import getpass, os, sys

COLLECTION = "patients"
# the field names the backend might use; only these are read (projection)
ID_FIELDS = ("id", "patient_id", "patientId")
NAME_FIELDS = ("first_name", "firstName")
HASH_FIELDS = ("qr_hash", "qrHash")
STATUS_FIELDS = ("active", "is_active", "isActive", "status")
TIME_FIELDS = ("updated_at", "updatedAt")
PROJECTION = {f: 1 for f in ("_id",) + ID_FIELDS + NAME_FIELDS + HASH_FIELDS + STATUS_FIELDS + TIME_FIELDS}
INACTIVE_STATUS = {"archived", "inactive", "deactivated", "disabled", "deleted", "suspended"}


def connect():
    """-> the database, read through a client with short timeouts (no internet = a quick error, not a hang)."""
    try:
        from pymongo import MongoClient
    except ImportError:
        sys.exit("pymongo is not installed:  venv\\Scripts\\python.exe -m pip install pymongo")
    uri = os.environ.get("MONGO_URI") or getpass.getpass("MongoDB connection string (hidden, not saved): ").strip()
    if not uri:
        sys.exit("no connection string given. Pasting into this hidden prompt doesn't work in every terminal -\n"
                 "use the PowerShell prompt instead (it accepts paste, hidden, not saved):\n"
                 "  $s = Read-Host 'MongoDB connection string' -AsSecureString; "
                 "$env:MONGO_URI = [System.Net.NetworkCredential]::new('', $s).Password; "
                 ".\\venv\\Scripts\\python.exe sim\\mongo_patients.py; Remove-Item Env:MONGO_URI")
    name = os.environ.get("MONGO_DB") or input("Database name [db-test]: ").strip() or "db-test"
    client = MongoClient(uri, appname="medikiosk-sim-readonly", serverSelectionTimeoutMS=5000,
                         connectTimeoutMS=5000, socketTimeoutMS=10000, retryWrites=False)
    return client[name]


def _first(doc, fields):
    for f in fields:
        if doc.get(f) not in (None, ""):
            return doc[f]
    return None


def to_kiosk(doc):
    """One MongoDB patient -> the shape GET /api/kiosk/patients sends (or None if it has no QR hash)."""
    qr = _first(doc, HASH_FIELDS)
    if not qr:
        return None
    status = _first(doc, STATUS_FIELDS)
    if isinstance(status, bool):
        active = status
    elif isinstance(status, str):
        active = status.strip().lower() not in INACTIVE_STATUS
    else:
        active = True
    upd = _first(doc, TIME_FIELDS)
    return {"id": str(_first(doc, ID_FIELDS) or doc["_id"]), "first_name": str(_first(doc, NAME_FIELDS) or ""),
            "qr_hash": str(qr).strip().lower(), "active": active,
            "updated_at": upd.isoformat() if hasattr(upd, "isoformat") else (str(upd) if upd else None)}


def read_all(db):
    """Every patient that has a QR hash, in the kiosk's shape. Read-only (find)."""
    out = []
    for doc in db[COLLECTION].find({}, PROJECTION):
        p = to_kiosk(doc)
        if p:
            out.append(p)
    return out


def show_fields(db):
    """Field NAMES and value TYPES of the patients (never the values), to match this file to the backend."""
    print(f"collections: {sorted(db.list_collection_names())}")
    n, fields = 0, {}
    for doc in db[COLLECTION].find({}).limit(50):
        n += 1
        for k, v in doc.items():
            fields.setdefault(k, set()).add(type(v).__name__)
    print(f"'{COLLECTION}': looked at {n} document(s); fields (name: type):")
    for k in sorted(fields):
        print(f"  {k}: {', '.join(sorted(fields[k]))}")
    pats = read_all(db)
    print(f"\nusable for QR login: {len(pats)} patient(s) with a QR hash, "
          f"{sum(p['active'] for p in pats)} active")
    if pats:
        ok_hash = all(len(p["qr_hash"]) == 64 and all(c in "0123456789abcdef" for c in p["qr_hash"]) for p in pats)
        print(f"QR hashes look like SHA-256 hex (64 characters): {'yes' if ok_hash else 'NO - check how the backend hashes'}")


if __name__ == "__main__":
    show_fields(connect())
