"""
End-to-end test for Smart Gallery Sync.

Starts the real app (dashboard + HTTPS phone API + scheduler) on test ports with a
temporary database, then drives it with the phone simulator through every flow:
pairing and security, new/all/selected sync, duplicate-free transfers, modified and
deleted photos, interrupted + resumed uploads, corrupted uploads, removal with
confirmation, scheduled automatic sync + scan, settings and history.

Run from the project folder:   python tests/test_end_to_end.py
"""
import json, os, shutil, sqlite3, subprocess, sys, tempfile, time, hashlib
import requests, urllib3, cv2, numpy as np
urllib3.disable_warnings()

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(APP, "tools"))
from phone_simulator import Phone, server_fingerprint

WORK = tempfile.mkdtemp(prefix="photo_cleaner_test_")
DATA = os.path.join(WORK, "data"); GAL = os.path.join(WORK, "gallery"); DASH = "http://127.0.0.1:5055"
LOG = os.path.join(WORK, "app.log")


def make_gallery():
    """Test photos: originals, an exact copy, an edited near-duplicate, blurry, dark and tiny shots."""
    os.makedirs(GAL)

    def scene(seed, w=1200, h=900):
        r = np.random.default_rng(seed)
        img = np.full((h, w, 3), r.integers(60, 200, 3), np.uint8)
        for _ in range(25):
            c = tuple(int(x) for x in r.integers(0, 255, 3)); x, y = int(r.integers(0, w)), int(r.integers(0, h))
            if r.random() < .5:
                cv2.circle(img, (x, y), int(r.integers(20, 160)), c, -1)
            else:
                cv2.rectangle(img, (x, y), (x + int(r.integers(30, 300)), y + int(r.integers(30, 300))), c, -1)
        cv2.putText(img, f"scene {seed}", (50, 120), cv2.FONT_HERSHEY_SIMPLEX, 3, (255, 255, 255), 8)
        return img

    for i in range(1, 7):
        cv2.imwrite(f"{GAL}/IMG_{i:04d}.jpg", scene(i), [cv2.IMWRITE_JPEG_QUALITY, 92])
    shutil.copy(f"{GAL}/IMG_0001.jpg", f"{GAL}/IMG_0001_copy.jpg")
    edited = cv2.convertScaleAbs(scene(2), alpha=1.05, beta=6)
    cv2.imwrite(f"{GAL}/IMG_0002_edit.jpg", cv2.resize(edited, (1100, 825)), [cv2.IMWRITE_JPEG_QUALITY, 80])
    cv2.imwrite(f"{GAL}/IMG_blurry.jpg", cv2.GaussianBlur(scene(3), (51, 51), 0))
    cv2.imwrite(f"{GAL}/IMG_dark.jpg", (scene(4) * 0.12).astype(np.uint8))
    cv2.imwrite(f"{GAL}/IMG_tiny.jpg", cv2.resize(scene(5), (320, 240)))
    old = time.time() - 30 * 86400          # taken a month ago = before pairing
    for f in os.listdir(GAL):
        os.utime(os.path.join(GAL, f), (old, old))


make_gallery()
env = dict(os.environ, PHOTO_CLEANER_DATA=DATA, DASHBOARD_PORT="5055", DEVICE_PORT="5444")
proc = subprocess.Popen([sys.executable, "app.py"], cwd=APP, env=env, stdout=open(LOG, "w"),
                        stderr=subprocess.STDOUT)
H = {"X-Requested-With": "PhotoCleaner"}
results = []

def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra and not cond else ""))

def dpost(path, body=None):
    return requests.post(DASH + path, json=body or {}, headers=H, timeout=10)

def status():
    return requests.get(DASH + "/api/sync/status", timeout=10).json()

def wait_idle(timeout=30):
    t = time.time()
    while time.time() - t < timeout:
        s = status()
        if s["progress"]["phase"] == "idle" and s["pending_scans"] == 0:
            return s
        time.sleep(0.5)
    return status()

def db(sql, params=()):
    c = sqlite3.connect(os.path.join(DATA, "photo_cleaner.db")); c.row_factory = sqlite3.Row
    try:
        r = [dict(x) for x in c.execute(sql, params).fetchall()]; c.commit(); return r
    finally:
        c.close()

try:
    for _ in range(60):
        try:
            requests.get(DASH + "/", timeout=1); break
        except Exception:
            time.sleep(0.3)
    time.sleep(1)

    # ---------------------------------------------------------------- original features still work
    files = [("photos", (f, open(os.path.join(GAL, f), "rb"), "image/jpeg")) for f in sorted(os.listdir(GAL))]
    a = requests.post(DASH + "/analyze", files=files).json()
    check("original /analyze still works", a["total"] == 11 and a["duplicates"] == 1, a)
    check("original /analyze finds similar pairs (bug fixed)", a["similar"] >= 2 and len(a["similar_matches"]) == a["similar"], a)
    check("original /analyze finds blurry photo", a["blurry"] >= 1, a)
    check("original dashboard has Smart Gallery Sync link", "/gallery-sync" in requests.get(DASH + "/").text)
    check("gallery sync page loads", requests.get(DASH + "/gallery-sync").status_code == 200)
    check("dashboard POST without app header is refused (CSRF guard)",
          requests.post(DASH + "/api/sync/scan").status_code == 403)

    # ---------------------------------------------------------------- pairing + security
    code = dpost("/api/sync/pairing-code").json()
    fp, _ = server_fingerprint("127.0.0.1", 5444)
    check("device API is HTTPS and fingerprint matches dashboard", fp == code["fingerprint"])
    try:
        requests.get("http://127.0.0.1:5444/api/device/hello", timeout=3); plain = True
    except Exception:
        plain = False
    check("device API refuses plain HTTP", not plain)
    bad = requests.post("https://127.0.0.1:5444/api/device/pair", json={"code": "000000" if code["code"] != "000000" else "111111"}, verify=False)
    check("wrong pairing code rejected", bad.status_code == 403)
    phone, cfg = Phone.pair("127.0.0.1", 5444, code["code"], "Test Pixel", confirm=False)
    check("pairing with correct code works", phone.token and cfg["device_id"])
    again = requests.post("https://127.0.0.1:5444/api/device/pair", json={"code": code["code"]}, verify=False)
    check("pairing code is single-use", again.status_code == 403)
    check("token stored only as hash", not db("SELECT 1 FROM devices WHERE token_hash = ?", (phone.token,))
          and db("SELECT 1 FROM devices WHERE token_hash = ?", (hashlib.sha256(phone.token.encode()).hexdigest(),)))
    r = requests.post("https://127.0.0.1:5444/api/device/heartbeat", json={}, verify=False,
                      headers={"Authorization": "Bearer nope"})
    check("bad token rejected", r.status_code == 401)
    check("dashboard not reachable on the phone port",
          requests.get("https://127.0.0.1:5444/gallery-sync", verify=False).status_code == 404)

    hb = phone.heartbeat(GAL)
    check("heartbeat: no command yet", hb["command"] is None)
    s = status()
    check("dashboard shows phone connected + permission", s["devices"][0]["online"] and s["devices"][0]["permission"] == "full")

    # ---------------------------------------------------------------- 'new' sync right after pairing: nothing new
    dpost("/api/sync/request", {"mode": "new"})
    cmd = phone.heartbeat(GAL)["command"]
    check("Sync Now delivers command to phone", cmd and cmd["mode"] == "new")
    phone.sync(GAL, sync_id=cmd["sync_id"], mode=cmd["mode"], log=lambda *_: None)
    run = db("SELECT * FROM sync_runs WHERE id = ?", (cmd["sync_id"],))[0]
    check("new-photo sync: old photos not downloaded, all registered", run["photos_uploaded"] == 0 and run["photos_offered"] == 11, run)
    check("thumbnails received for selection", len(db("SELECT 1 FROM photos WHERE thumb_path IS NOT NULL")) == 11)

    # ---------------------------------------------------------------- select individual photos
    avail = requests.get(DASH + "/api/sync/available").json()["photos"]
    check("available list for selection", len(avail) == 11)
    pick = [p["id"] for p in avail if p["filename"] in ("IMG_0006.jpg", "IMG_0004.jpg")]
    check("select request accepted", dpost("/api/sync/select", {"photo_ids": pick}).json()["requested"] == 2)
    cmd = phone.heartbeat(GAL)["command"]
    check("phone receives selected media ids", cmd["mode"] == "selected" and len(cmd["media_ids"]) == 2, cmd)
    phone.sync(GAL, sync_id=cmd["sync_id"], mode=cmd["mode"], media_ids=cmd["media_ids"], log=lambda *_: None)
    synced = {r["filename"] for r in db("SELECT filename FROM photos WHERE sync_status = 'synced'")}
    check("only the 2 selected photos synced", synced == {"IMG_0006.jpg", "IMG_0004.jpg"}, synced)
    s = wait_idle()
    check("auto scan after sync", s["pending_scans"] == 0 and db("SELECT COUNT(*) n FROM photos WHERE scan_status='scanned'")[0]["n"] == 2)

    # ---------------------------------------------------------------- sync all
    dpost("/api/sync/request", {"mode": "all"})
    cmd = phone.heartbeat(GAL)["command"]
    phone.sync(GAL, sync_id=cmd["sync_id"], mode=cmd["mode"], log=lambda *_: None)
    run = db("SELECT * FROM sync_runs WHERE id = ?", (cmd["sync_id"],))[0]
    check("sync all: 9 remaining photos handled", run["photos_needed"] == 9, run)
    check("identical copy linked, not downloaded twice", run["photos_skipped"] == 1 and run["photos_uploaded"] == 8, run)
    s = wait_idle()
    res = requests.get(DASH + "/api/sync/results").json()
    names = lambda ps: sorted(p["filename"] for p in ps)
    check("exact duplicate group found", any(names(g["photos"]) == ["IMG_0001.jpg", "IMG_0001_copy.jpg"] for g in res["exact_groups"]), res["exact_groups"])
    pairs = [sorted([p["a"]["filename"], p["b"]["filename"]]) for p in res["similar_pairs"]]
    check("similar pair found (edited copy)", ["IMG_0002.jpg", "IMG_0002_edit.jpg"] in pairs, pairs)
    issues = {q["photo"]["filename"]: q["issues"] for q in res["quality"]}
    check("blurry photo flagged", "Blurry" in issues.get("IMG_blurry.jpg", []), issues)
    check("dark photo flagged", "Too dark" in issues.get("IMG_dark.jpg", []), issues)
    check("low resolution flagged", "Low resolution" in issues.get("IMG_tiny.jpg", []), issues)
    check("hash cache used (copy analysed once)", len(db("SELECT 1 FROM photo_analysis")) == 10 + 0 or len(db("SELECT 1 FROM photo_analysis")) == 10)
    check("thumbnail served", requests.get(DASH + f"/gallery/thumb/{avail[0]['id']}").status_code == 200)

    # ---------------------------------------------------------------- repeat: nothing downloaded again
    dpost("/api/sync/request", {"mode": "all"})
    cmd = phone.heartbeat(GAL)["command"]
    phone.sync(GAL, sync_id=cmd["sync_id"], mode=cmd["mode"], log=lambda *_: None)
    run = db("SELECT * FROM sync_runs WHERE id = ?", (cmd["sync_id"],))[0]
    check("second full sync downloads nothing", run["photos_needed"] == 0 and run["bytes_received"] == 0, run)

    # ---------------------------------------------------------------- new photo, modified photo, deleted photo
    img = cv2.imread(os.path.join(GAL, "IMG_0006.jpg"))
    cv2.imwrite(os.path.join(GAL, "IMG_NEW.jpg"), cv2.flip(img, 1))
    cv2.imwrite(os.path.join(GAL, "IMG_0003.jpg"), cv2.putText(cv2.imread(os.path.join(GAL, "IMG_0003.jpg")), "edited", (50, 500), 0, 4, (0, 0, 255), 6))
    shutil.move(os.path.join(GAL, "IMG_0005.jpg"), os.path.join(WORK, "IMG_0005.jpg"))
    dpost("/api/sync/request", {"mode": "new"})
    cmd = phone.heartbeat(GAL)["command"]
    phone.sync(GAL, sync_id=cmd["sync_id"], mode=cmd["mode"], log=lambda *_: None)
    run = db("SELECT * FROM sync_runs WHERE id = ?", (cmd["sync_id"],))[0]
    check("new photo + modified photo downloaded", run["photos_uploaded"] == 2 and run["photos_modified"] == 1, run)
    check("deleted photo detected, PC copy kept", run["photos_deleted"] == 1 and
          db("SELECT sync_status, local_path FROM photos WHERE filename = 'IMG_0005.jpg'")[0]["sync_status"] == "deleted_on_device"
          and os.path.exists(os.path.join(DATA, db("SELECT local_path FROM photos WHERE filename='IMG_0005.jpg'")[0]["local_path"])))
    check("modified photo version bumped", db("SELECT version FROM photos WHERE filename='IMG_0003.jpg'")[0]["version"] == 2)
    wait_idle()

    # ---------------------------------------------------------------- interrupted transfer resumes
    noise = np.random.default_rng(1).integers(0, 255, (1400, 1400, 3), np.uint8)
    cv2.imwrite(os.path.join(GAL, "IMG_BIG.png"), noise)
    size = os.path.getsize(os.path.join(GAL, "IMG_BIG.png"))
    sid = phone.sync(GAL, mode="new", log=lambda *_: None, stop_after_bytes=2 * 1024 * 1024)
    up = db("SELECT * FROM uploads WHERE status = 'open'")
    check("interrupted upload kept partial data", up and up[0]["received_bytes"] == 2 * 1024 * 1024, up)
    phone.sync(GAL, mode="new", log=lambda *_: None)
    last = db("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1")[0]
    check("resumed upload completed without resending (only rest sent)",
          last["photos_uploaded"] == 1 and last["bytes_received"] == size - 2 * 1024 * 1024, (last, size))
    big = db("SELECT * FROM photos WHERE filename='IMG_BIG.png'")[0]
    check("resumed file checksum verified", big["sync_status"] == "synced" and
          hashlib.sha256(open(os.path.join(DATA, big["local_path"]), "rb").read()).hexdigest() == hashlib.sha256(open(os.path.join(GAL, "IMG_BIG.png"), "rb").read()).hexdigest())

    # ---------------------------------------------------------------- corrupted transfer + offset mismatch
    sid = phone.post("/sync/start", {"mode": "selected"}).json()["sync_id"]
    init = phone.post(f"/sync/{sid}/upload/init", {"media_id": "fake1", "filename": "x.jpg", "size": 5, "sha256": "0" * 64}).json()
    r = phone.call("PUT", f"/upload/{init['upload_id']}?offset=3", data=b"abc")
    check("wrong offset answered with 409 + real offset", r.status_code == 409 and r.json()["offset"] == 0)
    phone.call("PUT", f"/upload/{init['upload_id']}?offset=0", data=b"hello")
    r = phone.post(f"/upload/{init['upload_id']}/complete")
    check("corrupted transfer rejected by checksum", r.status_code == 422 and "Checksum" in r.json()["error"])
    phone.post(f"/sync/{sid}/finish", {})

    # ---------------------------------------------------------------- remove PC copy (needs confirmation), never re-downloaded
    pid = db("SELECT id FROM photos WHERE filename='IMG_0001_copy.jpg'")[0]["id"]
    check("removal without confirmation refused", dpost("/api/sync/remove", {"photo_ids": [pid]}).status_code == 400)
    check("removal with confirmation works", dpost("/api/sync/remove", {"photo_ids": [pid], "confirm": True}).json()["removed"] == 1)
    check("shared file kept for the remaining twin", os.path.exists(os.path.join(DATA, db("SELECT local_path FROM photos WHERE filename='IMG_0001.jpg'")[0]["local_path"])))
    check("phone gallery untouched", os.path.exists(os.path.join(GAL, "IMG_0001_copy.jpg")))
    dpost("/api/sync/request", {"mode": "all"})
    cmd = phone.heartbeat(GAL)["command"]
    phone.sync(GAL, sync_id=cmd["sync_id"], mode=cmd["mode"], log=lambda *_: None)
    check("removed photo not downloaded again", db("SELECT sync_status FROM photos WHERE id=?", (pid,))[0]["sync_status"] == "removed_locally"
          and db("SELECT photos_needed FROM sync_runs WHERE id=?", (cmd["sync_id"],))[0]["photos_needed"] == 0)

    # ---------------------------------------------------------------- scheduled automatic sync + scan
    r = dpost("/api/sync/settings", {"auto_sync": True, "scan_frequency": "5m"}).json()
    nxt = status()["next_run"]
    check("schedule set: next run ~5 min ahead", nxt and 280 < (time.mktime(time.strptime(nxt[:19], "%Y-%m-%dT%H:%M:%S")) - time.mktime(time.gmtime())) < 320, nxt)
    check("heartbeat tells phone auto sync is on (faster polling)", phone.heartbeat(GAL)["poll_seconds"] == 20)
    cv2.imwrite(os.path.join(GAL, "IMG_SCHEDULED.jpg"), cv2.flip(img, 0))
    db("UPDATE settings SET value = '2000-01-01T00:00:00+00:00' WHERE key = 'next_run_at'")
    cmd = None
    for _ in range(20):
        time.sleep(1)
        cmd = phone.heartbeat(GAL)["command"]
        if cmd: break
    check("scheduler fired and commanded the phone", cmd and cmd["mode"] == "new")
    phone.sync(GAL, sync_id=cmd["sync_id"], mode=cmd["mode"], log=lambda *_: None)
    s = wait_idle()
    sched = db("SELECT * FROM sync_runs WHERE id=?", (cmd["sync_id"],))[0]
    check("scheduled sync fetched the new photo", sched["trigger"] == "schedule" and sched["photos_uploaded"] == 1, sched)
    check("scheduled photo scanned automatically", db("SELECT scan_status FROM photos WHERE filename='IMG_SCHEDULED.jpg'")[0]["scan_status"] == "scanned")
    check("next run rescheduled into the future", s["next_run"] > "2001")
    for f in ["30m", "1h", "6h", "12h", "24h", "weekly", "manual"]:
        assert dpost("/api/sync/settings", {"scan_frequency": f}).ok
    check("all frequencies accepted", dpost("/api/sync/settings", {"scan_frequency": "2m"}).status_code == 400)
    check("manual frequency clears next run", status()["next_run"] is None)

    # ---------------------------------------------------------------- settings + rescan
    dpost("/api/sync/settings", {"blur_threshold": 5000})
    dpost("/api/sync/rescan")
    s = wait_idle()
    check("rescan with stricter blur setting flags more photos", s["blurry"] > 1, s["blurry"])
    hist = requests.get(DASH + "/api/sync/history").json()
    check("history recorded", len(hist["syncs"]) >= 8 and len(hist["scans"]) >= 3 and hist["events"])
    check("cache hits on rescan", hist["scans"][0]["cache_hits"] == hist["scans"][0]["photos_scanned"], hist["scans"][0])

    # ---------------------------------------------------------------- disconnect
    devid = cfg["device_id"]
    dpost(f"/api/sync/device/{devid}/revoke")
    r = phone.post("/heartbeat", {})
    check("disconnected phone is locked out", r.status_code == 401)
finally:
    proc.terminate(); proc.wait(5)

passed = sum(ok for _, ok in results)
print(f"\n{passed}/{len(results)} checks passed")
print("Errors in app log:", [l for l in open(LOG) if 'Traceback' in l or 'Error' in l][:5])
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(0 if passed == len(results) else 1)
