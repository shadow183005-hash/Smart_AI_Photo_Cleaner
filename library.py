"""
Smart Gallery Sync – the photo library service.

Everything the phone API, the dashboard and the scheduler need goes through here:

  sync     request_sync, heartbeat, begin_sync, process_manifest, upload_init,
           upload_chunk, upload_complete, finish_sync, expire_stale_syncs
  library  request_selected, remove_local, stats, results, history
  scanning submit_scan / scan_pending (runs on a background worker thread)

Rules that keep the library safe:
  * A photo is identified by (device, MediaStore id) and by its SHA-256, so the same
    picture is never downloaded or analysed twice.
  * Nothing on the phone is ever deleted. "Remove" on the PC only removes the PC's
    copy, after the user confirms, and the photo is then never re-downloaded.
"""
import os
import re
import secrets
import shutil
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import cv2

import database
import engine
from database import now_iso, parse_iso

GALLERY_DIR = os.path.join(database.DATA_DIR, "gallery")
THUMB_DIR = os.path.join(database.DATA_DIR, "thumbs")
TEMP_DIR = os.path.join(database.DATA_DIR, "incoming")

MAX_PHOTO_BYTES = 200 * 1024 * 1024
MAX_THUMB_BYTES = 512 * 1024
ONLINE_SECONDS = 90                 # phone counts as connected if seen this recently
REQUEST_EXPIRY_MINUTES = 60         # a sync request the phone never picked up
RUNNING_TIMEOUT_MINUTES = 15        # a running sync with no activity
THUMBS_PER_MANIFEST_PAGE = 300

SYNCABLE = ("available", "requested", "failed", "modified")
MODE_RANK = {"selected": 0, "new": 1, "all": 2}

_progress_lock = threading.Lock()
_progress = {"phase": "idle", "done": 0, "total": 0, "message": "Idle"}
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="photo-scan")
_scan_lock = threading.Lock()
_scan_queued = False


# ------------------------------------------------------------------ helpers
def _utcnow():
    return datetime.now(timezone.utc)


def set_progress(phase, done=0, total=0, message=""):
    with _progress_lock:
        _progress.update(phase=phase, done=done, total=total, message=message)


def get_progress():
    with _progress_lock:
        return dict(_progress)


def safe_filename(name):
    name = os.path.basename(name or "photo")
    name = re.sub(r"[^A-Za-z0-9._ -]+", "_", name).strip(" .") or "photo"
    return name[:120]


def is_online(device):
    seen = parse_iso(device.get("last_seen"))
    return bool(seen and (_utcnow() - seen).total_seconds() <= ONLINE_SECONDS)


def abs_data_path(rel):
    return os.path.join(database.DATA_DIR, rel) if rel else None


def make_thumbnail(src_path, photo_id):
    """Small JPEG for the dashboard, made on the PC from the synced original."""
    try:
        data = open(src_path, "rb").read()
        img = cv2.imdecode(engine.np.frombuffer(data, engine.np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        scale = 320 / max(h, w)
        if scale < 1:
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        os.makedirs(THUMB_DIR, exist_ok=True)
        rel = os.path.join("thumbs", f"{photo_id}.jpg")
        cv2.imwrite(abs_data_path(rel), img, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return rel
    except Exception:
        return None


# ------------------------------------------------------------------ sync requests (PC side)
def request_sync(mode, trigger, device_id=None):
    """
    Ask paired phones to sync. The phone picks the command up on its next heartbeat
    (every ~20 s while the companion app's sync service runs).
    Returns a list of sync run ids.
    """
    devices = database.query("SELECT * FROM devices WHERE is_active = 1" +
                             (" AND id = ?" if device_id else ""), (device_id,) if device_id else ())
    if not devices:
        database.log_event("sync", "Sync requested but no Android device is paired yet.", "warning")
        return []
    run_ids = []
    with database.transaction() as db:
        for d in devices:
            pending = None
            if d["pending_sync_id"]:
                pending = db.execute("SELECT * FROM sync_runs WHERE id = ? AND status = 'requested'",
                                     (d["pending_sync_id"],)).fetchone()
            if pending:
                # already waiting: widen the request if needed (selected < new < all)
                if MODE_RANK[mode] > MODE_RANK[pending["mode"]]:
                    db.execute("UPDATE sync_runs SET mode = ? WHERE id = ?", (mode, pending["id"]))
                    db.execute("UPDATE devices SET pending_command = ? WHERE id = ?", (mode, d["id"]))
                run_ids.append(pending["id"])
                continue
            cur = db.execute(
                "INSERT INTO sync_runs (device_id, mode, trigger, status, requested_at, last_activity_at) "
                "VALUES (?, ?, ?, 'requested', ?, ?)", (d["id"], mode, trigger, now_iso(), now_iso()))
            db.execute("UPDATE devices SET pending_command = ?, pending_sync_id = ? WHERE id = ?",
                       (mode, cur.lastrowid, d["id"]))
            run_ids.append(cur.lastrowid)
            state = "connected" if is_online(d) else "offline – it will sync when it reconnects"
            database.log_event("sync", f"{trigger.capitalize()} sync ({mode}) requested for {d['name']} ({state}).", db=db)
    return run_ids


def request_selected(photo_ids):
    """Dashboard 'Select Individual Photos': fetch these specific photos from the phone."""
    if not photo_ids:
        return 0
    marks = ",".join("?" * len(photo_ids))
    rows = database.query(
        f"SELECT id, device_id FROM photos WHERE id IN ({marks}) AND sync_status IN "
        "('available', 'failed', 'modified', 'requested')", tuple(photo_ids))
    if not rows:
        return 0
    with database.transaction() as db:
        db.execute(f"UPDATE photos SET sync_status = 'requested' WHERE id IN ({','.join('?' * len(rows))})",
                   tuple(r["id"] for r in rows))
    for dev in {r["device_id"] for r in rows}:
        request_sync("selected", "manual", dev)
    return len(rows)


# ------------------------------------------------------------------ phone API
def heartbeat(device, info, ip):
    """Phone check-in. Stores its status and returns any waiting command."""
    with database.transaction() as db:
        db.execute(
            "UPDATE devices SET last_seen = ?, last_ip = ?, permission_status = ?, network = ?, "
            "phone_photo_count = ?, app_version = COALESCE(?, app_version) WHERE id = ?",
            (now_iso(), ip, info.get("permission", "unknown"), info.get("network", "unknown"),
             int(info.get("photo_count") or 0), info.get("app_version"), device["id"]))
    settings = database.get_settings()
    command = None
    if device["pending_sync_id"]:
        run = database.query_one("SELECT * FROM sync_runs WHERE id = ? AND status = 'requested'",
                                 (device["pending_sync_id"],))
        if run:
            command = {"sync_id": run["id"], "mode": run["mode"]}
            if run["mode"] == "selected":
                command["media_ids"] = [r["media_id"] for r in database.query(
                    "SELECT media_id FROM photos WHERE device_id = ? AND sync_status = 'requested'",
                    (device["id"],))]
    return {
        "command": command,
        "poll_seconds": 20 if settings["auto_sync"] == "1" else 60,
        "wifi_only": settings["wifi_only"] == "1",
        "auto_sync": settings["auto_sync"] == "1",
        "frequency": settings["scan_frequency"],
        "server_time": now_iso(),
    }


def begin_sync(device, sync_id=None, mode="new", media_ids=None):
    """Phone starts a sync: either the commanded one (sync_id) or its own (button / picker)."""
    with database.transaction() as db:
        if sync_id:
            run = db.execute("SELECT * FROM sync_runs WHERE id = ? AND device_id = ?",
                             (sync_id, device["id"])).fetchone()
            if not run:
                raise LookupError("Unknown sync id")
            db.execute("UPDATE sync_runs SET status = 'running', started_at = COALESCE(started_at, ?), "
                       "last_activity_at = ? WHERE id = ?", (now_iso(), now_iso(), sync_id))
            mode = run["mode"]
        else:
            if mode not in MODE_RANK:
                raise ValueError("mode must be new, all or selected")
            cur = db.execute(
                "INSERT INTO sync_runs (device_id, mode, trigger, status, requested_at, started_at, last_activity_at) "
                "VALUES (?, ?, 'device', 'running', ?, ?, ?)", (device["id"], mode, now_iso(), now_iso(), now_iso()))
            sync_id = cur.lastrowid
        db.execute("UPDATE devices SET pending_command = NULL, pending_sync_id = NULL "
                   "WHERE id = ? AND pending_sync_id = ?", (device["id"], sync_id))
    set_progress("syncing", 0, 0, f"Syncing with {device['name']}…")
    return {"sync_id": sync_id, "mode": mode}


def _get_run(device, sync_id):
    run = database.query_one("SELECT * FROM sync_runs WHERE id = ? AND device_id = ?", (sync_id, device["id"]))
    if not run:
        raise LookupError("Unknown sync id")
    return run


def _upsert_photo(db, device_id, p, ts, sync_id=None):
    """Insert or update one photo's metadata. Returns (row, is_new, is_modified)."""
    media_id = str(p["media_id"])
    row = db.execute("SELECT * FROM photos WHERE device_id = ? AND media_id = ?", (device_id, media_id)).fetchone()
    fields = (safe_filename(p.get("filename")), p.get("mime_type"), _int(p.get("size")), _int(p.get("width")),
              _int(p.get("height")), _int(p.get("date_added")), _int(p.get("date_modified")), p.get("content_uri"))
    if row is None:
        db.execute(
            "INSERT INTO photos (device_id, media_id, filename, mime_type, size_bytes, width, height, date_added, "
            "date_modified, content_uri, first_seen_at, last_seen_at, last_seen_sync) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (device_id, media_id) + fields + (ts, ts, sync_id))
        row = db.execute("SELECT * FROM photos WHERE device_id = ? AND media_id = ?", (device_id, media_id)).fetchone()
        return row, True, False
    modified = (row["sync_status"] == "synced" and
                ((fields[6] and row["date_modified"] and fields[6] != row["date_modified"]) or
                 (fields[2] and row["size_bytes"] and fields[2] != row["size_bytes"])))
    status = row["sync_status"]
    if modified:
        status = "modified"
    elif status == "deleted_on_device":
        status = "synced" if row["local_path"] and os.path.exists(abs_data_path(row["local_path"])) else "available"
    db.execute(
        "UPDATE photos SET filename=?, mime_type=?, size_bytes=?, width=COALESCE(?, width), height=COALESCE(?, height), "
        "date_added=?, date_modified=?, content_uri=?, last_seen_at=?, sync_status=?, "
        "last_seen_sync=COALESCE(?, last_seen_sync) WHERE id=?",
        fields + (ts, status, sync_id, row["id"]))
    row = db.execute("SELECT * FROM photos WHERE id = ?", (row["id"],)).fetchone()
    return row, False, bool(modified)


def _int(v):
    try:
        return int(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def process_manifest(device, sync_id, photos, last_page):
    """
    The phone sends the metadata of every photo it is allowed to read (in pages).
    Returns which photos the PC still needs, and which need a preview thumbnail.
    """
    run = _get_run(device, sync_id)
    mode = run["mode"]
    baseline = parse_iso(device["new_photo_baseline"]).timestamp()
    ts = now_iso()
    need_upload, need_thumb = [], []
    new_count = modified_count = 0
    with database.transaction() as db:
        for p in photos:
            if "media_id" not in p:
                continue
            row, is_new, is_mod = _upsert_photo(db, device["id"], p, ts, sync_id)
            new_count += is_new
            modified_count += is_mod
            status = row["sync_status"]
            if status in SYNCABLE:
                wanted = (mode == "all" or status in ("requested", "modified", "failed")
                          or (mode == "new" and (row["date_added"] or 0) >= baseline))
                if wanted and mode != "selected":
                    need_upload.append(row["media_id"])
                if not row["thumb_path"] and len(need_thumb) < THUMBS_PER_MANIFEST_PAGE:
                    need_thumb.append(row["media_id"])
        deleted = 0
        if last_page and mode in ("new", "all"):
            # every photo the phone still has was stamped with this sync id above; the rest are gone from the phone
            cur = db.execute(
                "UPDATE photos SET sync_status = 'deleted_on_device' WHERE device_id = ? "
                "AND (last_seen_sync IS NULL OR last_seen_sync != ?) "
                "AND sync_status NOT IN ('deleted_on_device', 'removed_locally')", (device["id"], sync_id))
            deleted = cur.rowcount
        db.execute(
            "UPDATE sync_runs SET photos_offered = photos_offered + ?, photos_needed = photos_needed + ?, "
            "photos_modified = photos_modified + ?, photos_deleted = photos_deleted + ?, last_activity_at = ? "
            "WHERE id = ?", (len(photos), len(need_upload), modified_count, deleted, ts, sync_id))
        if new_count:
            database.log_event("sync", f"{device['name']}: {new_count} new photo(s) detected on the phone.", db=db)
        if deleted:
            database.log_event("sync", f"{device['name']}: {deleted} photo(s) are no longer on the phone "
                                       "(deleted there or access removed). PC copies were kept.", "warning", db=db)
    run = _get_run(device, sync_id)
    set_progress("syncing", run["photos_uploaded"] + run["photos_skipped"], run["photos_needed"],
                 f"{run['photos_needed']} photo(s) to transfer from {device['name']}")
    return {"need_upload": need_upload, "need_thumbnail": need_thumb, "deleted": deleted}


def save_thumbnail(device, media_id, data):
    if len(data) > MAX_THUMB_BYTES or engine.decode_gray(data) is None:
        raise ValueError("Thumbnail is not a valid small image")
    row = database.query_one("SELECT id FROM photos WHERE device_id = ? AND media_id = ?", (device["id"], str(media_id)))
    if not row:
        raise LookupError("Unknown photo")
    os.makedirs(THUMB_DIR, exist_ok=True)
    rel = os.path.join("thumbs", f"{row['id']}.jpg")
    with open(abs_data_path(rel), "wb") as f:
        f.write(data)
    with database.transaction() as db:
        db.execute("UPDATE photos SET thumb_path = ? WHERE id = ?", (rel, row["id"]))


def upload_init(device, sync_id, meta):
    """
    Start (or resume) the transfer of one photo. The phone sends its SHA-256 first, so a
    picture the PC already has is linked instead of being transferred again.
    """
    _get_run(device, sync_id)
    sha = str(meta.get("sha256", "")).lower()
    size = _int(meta.get("size"))
    if not re.fullmatch(r"[0-9a-f]{64}", sha) or not size or size <= 0:
        raise ValueError("sha256 and size are required")
    if size > MAX_PHOTO_BYTES:
        raise ValueError("Photo is larger than 200 MB")
    ts = now_iso()
    with database.transaction() as db:
        row, _, _ = _upsert_photo(db, device["id"], meta, ts)
        if row["sync_status"] == "removed_locally":
            db.execute("UPDATE sync_runs SET photos_skipped = photos_skipped + 1 WHERE id = ?", (sync_id,))
            return {"skip": True, "reason": "removed_from_pc_library"}
        # 1. this exact photo is already on the PC
        if row["sync_status"] == "synced" and row["sha256"] == sha:
            db.execute("UPDATE sync_runs SET photos_skipped = photos_skipped + 1, last_activity_at = ? WHERE id = ?",
                       (ts, sync_id))
            return {"skip": True, "reason": "already_synced"}
        # 2. identical content already stored for another photo -> link, no transfer
        twin = db.execute("SELECT local_path FROM photos WHERE sha256 = ? AND local_path IS NOT NULL "
                          "AND sync_status IN ('synced', 'deleted_on_device') LIMIT 1", (sha,)).fetchone()
        if twin and os.path.exists(abs_data_path(twin["local_path"])):
            thumb = row["thumb_path"] or make_thumbnail(abs_data_path(twin["local_path"]), row["id"])
            db.execute("UPDATE photos SET sha256 = ?, local_path = ?, thumb_path = ?, sync_status = 'synced', "
                       "scan_status = 'pending', synced_at = ?, last_error = NULL WHERE id = ?",
                       (sha, twin["local_path"], thumb, ts, row["id"]))
            db.execute("UPDATE sync_runs SET photos_skipped = photos_skipped + 1, last_activity_at = ? WHERE id = ?",
                       (ts, sync_id))
            database.log_event("sync", f"{row['filename']}: identical copy already on the PC – linked without "
                                       "downloading again.", db=db)
            return {"skip": True, "reason": "identical_content_linked"}
        # 3. resume an interrupted transfer of the same file
        open_up = db.execute("SELECT * FROM uploads WHERE photo_id = ? AND status = 'open' AND expected_sha256 = ? "
                             "AND expected_size = ?", (row["id"], sha, size)).fetchone()
        if open_up and os.path.exists(open_up["temp_path"]):
            actual = os.path.getsize(open_up["temp_path"])
            db.execute("UPDATE uploads SET received_bytes = ?, sync_id = ?, updated_at = ? WHERE id = ?",
                       (actual, sync_id, ts, open_up["id"]))
            return {"skip": False, "upload_id": open_up["id"], "offset": actual, "resumed": True}
        # 4. new transfer
        os.makedirs(TEMP_DIR, exist_ok=True)
        upload_id = uuid.uuid4().hex
        temp_path = os.path.join(TEMP_DIR, upload_id + ".part")
        open(temp_path, "wb").close()
        db.execute("UPDATE uploads SET status = 'failed' WHERE photo_id = ? AND status = 'open'", (row["id"],))
        db.execute("INSERT INTO uploads (id, device_id, photo_id, sync_id, expected_size, expected_sha256, "
                   "received_bytes, temp_path, status, created_at, updated_at) VALUES (?,?,?,?,?,?,0,?,'open',?,?)",
                   (upload_id, device["id"], row["id"], sync_id, size, sha, temp_path, ts, ts))
    return {"skip": False, "upload_id": upload_id, "offset": 0, "resumed": False}


def _get_upload(device, upload_id):
    up = database.query_one("SELECT * FROM uploads WHERE id = ? AND device_id = ?", (upload_id, device["id"]))
    if not up:
        raise LookupError("Unknown upload")
    return up


def upload_chunk(device, upload_id, offset, data):
    """Append one chunk. Returns (ok, received_bytes); ok=False means the offset was wrong."""
    up = _get_upload(device, upload_id)
    if up["status"] != "open":
        raise ValueError("Upload is not open")
    received = os.path.getsize(up["temp_path"]) if os.path.exists(up["temp_path"]) else 0
    if offset != received:
        return False, received
    if received + len(data) > up["expected_size"]:
        raise ValueError("More data than the announced file size")
    with open(up["temp_path"], "ab") as f:
        f.write(data)
    received += len(data)
    with database.transaction() as db:
        db.execute("UPDATE uploads SET received_bytes = ?, updated_at = ? WHERE id = ?", (received, now_iso(), upload_id))
        if up["sync_id"]:
            db.execute("UPDATE sync_runs SET bytes_received = bytes_received + ?, last_activity_at = ? WHERE id = ?",
                       (len(data), now_iso(), up["sync_id"]))
    return True, received


def upload_complete(device, upload_id):
    """Verify size and SHA-256, then move the photo into the library and queue it for scanning."""
    up = _get_upload(device, upload_id)
    if up["status"] == "complete":
        return {"ok": True, "already_complete": True}
    size = os.path.getsize(up["temp_path"]) if os.path.exists(up["temp_path"]) else -1
    photo = database.query_one("SELECT * FROM photos WHERE id = ?", (up["photo_id"],))
    if size != up["expected_size"]:
        return {"ok": False, "error": f"Incomplete transfer: {size} of {up['expected_size']} bytes", "offset": max(size, 0)}
    actual_sha = engine.sha256_file(up["temp_path"])
    ts = now_iso()
    if actual_sha != up["expected_sha256"]:
        os.remove(up["temp_path"])
        with database.transaction() as db:
            db.execute("UPDATE uploads SET status = 'failed', updated_at = ? WHERE id = ?", (ts, upload_id))
            db.execute("UPDATE photos SET sync_status = 'failed', last_error = 'Checksum mismatch' WHERE id = ?",
                       (photo["id"],))
            if up["sync_id"]:
                db.execute("UPDATE sync_runs SET photos_failed = photos_failed + 1 WHERE id = ?", (up["sync_id"],))
            database.log_event("sync", f"{photo['filename']}: checksum mismatch, the transfer will be retried.",
                               "error", db=db)
        return {"ok": False, "error": "Checksum mismatch – file was corrupted in transfer"}

    when = datetime.fromtimestamp(photo["date_added"] or _utcnow().timestamp(), timezone.utc)
    rel_dir = os.path.join("gallery", device["id"][:8], f"{when:%Y}", f"{when:%m}")
    os.makedirs(abs_data_path(rel_dir), exist_ok=True)
    rel_path = os.path.join(rel_dir, f"{photo['id']}_v{photo['version']}_{safe_filename(photo['filename'])}")
    shutil.move(up["temp_path"], abs_data_path(rel_path))
    old_path = photo["local_path"]
    thumb = make_thumbnail(abs_data_path(rel_path), photo["id"]) or photo["thumb_path"]
    with database.transaction() as db:
        version = photo["version"] + (1 if photo["sync_status"] == "modified" else 0)
        db.execute("UPDATE photos SET sha256 = ?, local_path = ?, thumb_path = ?, sync_status = 'synced', "
                   "scan_status = 'pending', synced_at = ?, version = ?, last_error = NULL WHERE id = ?",
                   (actual_sha, rel_path, thumb, ts, version, photo["id"]))
        if photo["sync_status"] == "modified":
            # the old version's results no longer apply
            db.execute("DELETE FROM photo_matches WHERE photo_a = ? OR photo_b = ?", (photo["id"], photo["id"]))
            db.execute("DELETE FROM photo_quality WHERE photo_id = ?", (photo["id"],))
        db.execute("UPDATE uploads SET status = 'complete', received_bytes = ?, updated_at = ? WHERE id = ?",
                   (size, ts, upload_id))
        if up["sync_id"]:
            db.execute("UPDATE sync_runs SET photos_uploaded = photos_uploaded + 1, last_activity_at = ? WHERE id = ?",
                       (ts, up["sync_id"]))
    if old_path and old_path != rel_path:
        _delete_file_if_unused(old_path)
    if up["sync_id"]:
        run = database.query_one("SELECT * FROM sync_runs WHERE id = ?", (up["sync_id"],))
        set_progress("syncing", run["photos_uploaded"] + run["photos_skipped"] + run["photos_failed"],
                     run["photos_needed"], f"Received {photo['filename']}")
    return {"ok": True, "photo_id": photo["id"]}


def report_failure(device, sync_id, media_id, error):
    """The phone could not read or send a photo (e.g. permission revoked, file vanished)."""
    with database.transaction() as db:
        db.execute("UPDATE photos SET sync_status = 'failed', last_error = ? WHERE device_id = ? AND media_id = ? "
                   "AND sync_status != 'removed_locally'", (str(error)[:300], device["id"], str(media_id)))
        db.execute("UPDATE sync_runs SET photos_failed = photos_failed + 1, last_activity_at = ? WHERE id = ?",
                   (now_iso(), sync_id))
        database.log_event("sync", f"{device['name']}: photo {media_id} failed – {error}", "error", db=db)


def finish_sync(device, sync_id, error=None):
    run = _get_run(device, sync_id)
    if run["status"] not in ("running", "requested"):
        return {"status": run["status"]}
    if error:
        status = "failed"
    elif run["photos_failed"]:
        status = "partial"
    else:
        status = "success"
    ts = now_iso()
    with database.transaction() as db:
        db.execute("UPDATE sync_runs SET status = ?, finished_at = ?, error = ?, last_activity_at = ? WHERE id = ?",
                   (status, ts, error, ts, sync_id))
        if status in ("success", "partial"):
            database.set_settings({"last_successful_sync_at": ts}, db=db)
        if run["mode"] == "selected":
            # anything still "requested" was not delivered this time
            db.execute("UPDATE photos SET sync_status = 'available' WHERE device_id = ? AND sync_status = 'requested'",
                       (device["id"],))
        msg = (f"Sync with {device['name']} {status}: {run['photos_uploaded']} downloaded, "
               f"{run['photos_skipped']} already on PC, {run['photos_failed']} failed.")
        database.log_event("sync", msg + (f" Error: {error}" if error else ""),
                           "error" if status == "failed" else ("warning" if status == "partial" else "info"), db=db)
    set_progress("idle", 0, 0, "Sync finished")
    if database.get_setting("auto_scan_after_sync") == "1" and status != "failed":
        submit_scan("after_sync")
    return {"status": status}


def expire_stale_syncs():
    """Called by the scheduler: close syncs the phone never picked up or abandoned midway."""
    now = _utcnow()
    for run in database.query("SELECT * FROM sync_runs WHERE status IN ('requested', 'running')"):
        last = parse_iso(run["last_activity_at"] or run["requested_at"])
        if run["status"] == "requested" and now - last > timedelta(minutes=REQUEST_EXPIRY_MINUTES):
            new_status, msg = "skipped", "The phone did not connect within an hour, so this sync was skipped."
        elif run["status"] == "running" and now - last > timedelta(minutes=RUNNING_TIMEOUT_MINUTES):
            new_status, msg = "timeout", "The phone stopped responding during the sync (disconnected?)."
        else:
            continue
        with database.transaction() as db:
            db.execute("UPDATE sync_runs SET status = ?, finished_at = ?, error = ? WHERE id = ?",
                       (new_status, now_iso(), msg, run["id"]))
            db.execute("UPDATE devices SET pending_command = NULL, pending_sync_id = NULL WHERE pending_sync_id = ?",
                       (run["id"],))
            database.log_event("sync", f"Sync #{run['id']}: {msg}", "warning", db=db)
        if get_progress()["phase"] == "syncing":
            set_progress("idle", 0, 0, msg)


# ------------------------------------------------------------------ scanning
def submit_scan(trigger):
    """Queue a library scan on the background worker (never blocks the web server)."""
    global _scan_queued
    with _scan_lock:
        if _scan_queued:
            return False
        _scan_queued = True
    _worker.submit(_run_scan, trigger)
    return True


def _run_scan(trigger):
    global _scan_queued
    try:
        scan_pending(trigger)
    except Exception as exc:  # never let the worker die silently
        database.log_event("scan", f"Scan crashed: {exc}", "error")
        set_progress("idle", 0, 0, f"Scan failed: {exc}")
    finally:
        with _scan_lock:
            _scan_queued = False


def scan_pending(trigger="manual"):
    """
    Analyse every synced photo that has not been scanned yet, using the existing
    engine (SHA-256, pHash + Hamming distance, Laplacian blur, brightness/contrast/resolution)
    and the SQLite hash cache.
    """
    settings = database.get_settings()
    threshold = int(float(settings["similarity_threshold"]))
    pending = database.query("SELECT * FROM photos WHERE sync_status = 'synced' AND scan_status = 'pending' "
                             "ORDER BY id")
    with database.transaction() as db:
        scan_id = db.execute("INSERT INTO scan_runs (trigger, started_at, status) VALUES (?, ?, 'running')",
                             (trigger, now_iso())).lastrowid
    if not pending:
        with database.transaction() as db:
            db.execute("UPDATE scan_runs SET status = 'success', finished_at = ? WHERE id = ?", (now_iso(), scan_id))
        set_progress("idle", 0, 0, "Nothing new to scan")
        return {"scan_id": scan_id, "scanned": 0}

    # already-scanned photos to compare against (loaded once)
    known = database.query(
        "SELECT p.id, p.sha256, a.phash FROM photos p JOIN photo_analysis a ON a.sha256 = p.sha256 "
        "WHERE p.scan_status = 'scanned' AND p.sync_status IN ('synced', 'deleted_on_device')")
    counts = {"scanned": 0, "cache": 0, "dup": 0, "sim": 0, "blur": 0, "lowq": 0}
    set_progress("scanning", 0, len(pending), "Scanning new photos…")

    for i, photo in enumerate(pending, 1):
        try:
            path = abs_data_path(photo["local_path"])
            data = open(path, "rb").read()
            sha, analysis, hit = engine.analyze_with_cache(data, photo["sha256"])
            if analysis is None:
                raise ValueError("Not a readable image")
            counts["cache"] += hit
            flags = engine.quality_flags(analysis, settings)
            exact = [k["id"] for k in known if k["sha256"] == sha and k["id"] != photo["id"]]
            similar = engine.find_similar(
                analysis["phash"], [(k["id"], k["phash"]) for k in known if k["sha256"] != sha and k["phash"]],
                threshold)
            ts = now_iso()
            with database.transaction() as db:
                db.execute("INSERT OR REPLACE INTO photo_quality (photo_id, is_blurry, is_dark, is_bright, "
                           "is_low_contrast, is_low_res, is_large, scan_id, evaluated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                           (photo["id"],) + tuple(int(flags[k]) for k in
                           ("is_blurry", "is_dark", "is_bright", "is_low_contrast", "is_low_res", "is_large"))
                           + (scan_id, ts))
                for other in exact:
                    a, b = sorted((photo["id"], other))
                    db.execute("INSERT OR IGNORE INTO photo_matches (photo_a, photo_b, match_type, distance, scan_id, "
                               "detected_at) VALUES (?, ?, 'exact', 0, ?, ?)", (a, b, scan_id, ts))
                for other, dist in similar:
                    a, b = sorted((photo["id"], other))
                    db.execute("INSERT OR IGNORE INTO photo_matches (photo_a, photo_b, match_type, distance, scan_id, "
                               "detected_at) VALUES (?, ?, 'similar', ?, ?, ?)", (a, b, dist, scan_id, ts))
                db.execute("UPDATE photos SET scan_status = 'scanned', scanned_at = ?, width = COALESCE(width, ?), "
                           "height = COALESCE(height, ?), last_error = NULL WHERE id = ?",
                           (ts, analysis["width"], analysis["height"], photo["id"]))
            known.append({"id": photo["id"], "sha256": sha, "phash": analysis["phash"]})
            counts["scanned"] += 1
            counts["dup"] += len(exact)
            counts["sim"] += len(similar)
            counts["blur"] += flags["is_blurry"]
            counts["lowq"] += any(flags[k] for k in ("is_dark", "is_bright", "is_low_contrast", "is_low_res"))
        except Exception as exc:
            with database.transaction() as db:
                db.execute("UPDATE photos SET scan_status = 'error', last_error = ? WHERE id = ?",
                           (str(exc)[:300], photo["id"]))
                database.log_event("scan", f"{photo['filename']}: could not be scanned – {exc}", "error", db=db)
        set_progress("scanning", i, len(pending), f"Scanned {i} of {len(pending)}")

    with database.transaction() as db:
        db.execute("UPDATE scan_runs SET status = 'success', finished_at = ?, photos_scanned = ?, cache_hits = ?, "
                   "duplicates_found = ?, similar_found = ?, blurry_found = ?, low_quality_found = ? WHERE id = ?",
                   (now_iso(), counts["scanned"], counts["cache"], counts["dup"], counts["sim"], counts["blur"],
                    counts["lowq"], scan_id))
        database.log_event("scan", f"Scan #{scan_id} ({trigger}): {counts['scanned']} photo(s) scanned, "
                                   f"{counts['dup']} exact duplicate(s), {counts['sim']} similar pair(s), "
                                   f"{counts['blur']} blurry.", db=db)
    set_progress("idle", 0, 0, f"Scan finished – {counts['scanned']} photo(s)")
    return {"scan_id": scan_id, **counts}


# ------------------------------------------------------------------ library management
def _delete_file_if_unused(rel_path):
    still_used = database.query_one("SELECT 1 FROM photos WHERE local_path = ? AND sync_status = 'synced'", (rel_path,))
    path = abs_data_path(rel_path)
    if not still_used and path and os.path.exists(path):
        os.remove(path)


def remove_local(photo_ids):
    """
    Remove the PC's copy of photos (the dashboard asks the user to confirm first).
    The phone's original is never touched, and the photo will not be downloaded again.
    """
    removed = 0
    for pid in photo_ids:
        photo = database.query_one("SELECT * FROM photos WHERE id = ?", (pid,))
        if not photo or photo["sync_status"] == "removed_locally":
            continue
        with database.transaction() as db:
            db.execute("UPDATE photos SET sync_status = 'removed_locally', scan_status = 'not_synced' WHERE id = ?",
                       (pid,))
            db.execute("DELETE FROM photo_matches WHERE photo_a = ? OR photo_b = ?", (pid, pid))
            db.execute("DELETE FROM photo_quality WHERE photo_id = ?", (pid,))
            database.log_event("sync", f"Removed the PC copy of {photo['filename']} (the phone's photo was not touched).",
                               db=db)
        if photo["local_path"]:
            _delete_file_if_unused(photo["local_path"])
        removed += 1
    return removed


def device_view(d):
    return {
        "id": d["id"], "name": d["name"], "model": d["model"], "android_version": d["android_version"],
        "app_version": d["app_version"], "paired_at": d["paired_at"], "last_seen": d["last_seen"],
        "last_ip": d["last_ip"], "online": is_online(d), "permission": d["permission_status"],
        "network": d["network"], "phone_photo_count": d["phone_photo_count"],
        "pending_command": d["pending_command"],
    }


def stats():
    s = database.get_settings()
    one = database.query_one
    counts = one(
        "SELECT SUM(sync_status = 'synced') AS synced, SUM(sync_status IN ('available','requested','failed','modified')) "
        "AS not_synced, SUM(sync_status = 'modified') AS modified, SUM(sync_status = 'deleted_on_device') AS deleted, "
        "SUM(sync_status = 'synced' AND scan_status = 'pending') AS pending_scans, "
        "SUM(scan_status = 'error') AS scan_errors, COUNT(*) AS known FROM photos")
    baseline_new = one(
        "SELECT COUNT(*) AS n FROM photos p JOIN devices d ON d.id = p.device_id "
        "WHERE p.sync_status IN ('available','requested','failed') AND p.date_added >= "
        "CAST(strftime('%s', d.new_photo_baseline) AS INTEGER)")
    storage = one("SELECT COALESCE(SUM(size_bytes), 0) AS b FROM (SELECT DISTINCT local_path, size_bytes FROM photos "
                  "WHERE sync_status = 'synced')")
    findings = one(
        "SELECT (SELECT COUNT(*) FROM photo_matches WHERE match_type='exact') AS exact, "
        "(SELECT COUNT(*) FROM photo_matches WHERE match_type='similar') AS similar, "
        "(SELECT COUNT(*) FROM photo_quality q JOIN photos p ON p.id=q.photo_id WHERE q.is_blurry=1 "
        " AND p.sync_status='synced') AS blurry, "
        "(SELECT COUNT(*) FROM photo_quality q JOIN photos p ON p.id=q.photo_id WHERE (q.is_dark OR q.is_bright OR "
        " q.is_low_contrast OR q.is_low_res) AND p.sync_status='synced') AS low_quality, "
        "(SELECT COUNT(*) FROM photo_quality q JOIN photos p ON p.id=q.photo_id WHERE (q.is_blurry OR q.is_dark OR "
        " q.is_bright OR q.is_low_contrast OR q.is_low_res) AND p.sync_status='synced') AS flagged")
    return {
        "synced": counts["synced"] or 0, "not_synced": counts["not_synced"] or 0,
        "new_detected": baseline_new["n"] or 0, "modified": counts["modified"] or 0,
        "deleted_on_device": counts["deleted"] or 0, "pending_scans": counts["pending_scans"] or 0,
        "scan_errors": counts["scan_errors"] or 0, "known": counts["known"] or 0,
        "storage_mb": round(storage["b"] / 1024 / 1024, 2), **findings,
        "auto_sync": s["auto_sync"] == "1", "frequency": s["scan_frequency"],
        "last_sync": s["last_successful_sync_at"] or None, "next_run": s["next_run_at"] or None,
        "last_run": s["last_run_at"] or None,
        "devices": [device_view(d) for d in database.query("SELECT * FROM devices WHERE is_active = 1 "
                                                            "ORDER BY paired_at")],
        "progress": get_progress(),
        "active_sync": database.query_one("SELECT * FROM sync_runs WHERE status IN ('requested','running') "
                                          "ORDER BY id DESC LIMIT 1"),
    }


def _photo_brief(p):
    return {"id": p["id"], "filename": p["filename"], "size": p["size_bytes"], "width": p["width"],
            "height": p["height"], "date_added": p["date_added"], "sync_status": p["sync_status"],
            "scan_status": p["scan_status"], "has_thumb": bool(p["thumb_path"]), "error": p["last_error"]}


def results(limit=120):
    exact_groups = database.query(
        "SELECT sha256, GROUP_CONCAT(id) AS ids, COUNT(*) AS n FROM photos "
        "WHERE sync_status = 'synced' AND scan_status = 'scanned' AND sha256 IS NOT NULL "
        "GROUP BY sha256 HAVING n > 1 ORDER BY n DESC LIMIT ?", (limit,))
    ids = {int(i) for g in exact_groups for i in g["ids"].split(",")}
    similar = database.query(
        "SELECT m.photo_a, m.photo_b, m.distance FROM photo_matches m "
        "JOIN photos a ON a.id = m.photo_a JOIN photos b ON b.id = m.photo_b "
        "WHERE m.match_type = 'similar' AND a.sync_status = 'synced' AND b.sync_status = 'synced' "
        "ORDER BY m.distance, m.id DESC LIMIT ?", (limit,))
    ids |= {s["photo_a"] for s in similar} | {s["photo_b"] for s in similar}
    quality = database.query(
        "SELECT q.*, a.blur_variance, a.brightness, a.contrast FROM photo_quality q JOIN photos p ON p.id = q.photo_id "
        "LEFT JOIN photo_analysis a ON a.sha256 = p.sha256 WHERE p.sync_status = 'synced' AND "
        "(q.is_blurry OR q.is_dark OR q.is_bright OR q.is_low_contrast OR q.is_low_res) "
        "ORDER BY q.is_blurry DESC, a.blur_variance LIMIT ?", (limit,))
    ids |= {q["photo_id"] for q in quality}
    photos = {}
    if ids:
        marks = ",".join("?" * len(ids))
        photos = {p["id"]: _photo_brief(p) for p in database.query(f"SELECT * FROM photos WHERE id IN ({marks})",
                                                                    tuple(ids))}
    return {
        "exact_groups": [{"sha256": g["sha256"], "photos": [photos[int(i)] for i in g["ids"].split(",")]}
                         for g in exact_groups],
        "similar_pairs": [{"a": photos[s["photo_a"]], "b": photos[s["photo_b"]], "distance": s["distance"]}
                          for s in similar],
        "quality": [{"photo": photos[q["photo_id"]],
                     "issues": [label for key, label in (("is_blurry", "Blurry"), ("is_dark", "Too dark"),
                                                         ("is_bright", "Too bright"), ("is_low_contrast", "Low contrast"),
                                                         ("is_low_res", "Low resolution")) if q[key]],
                     "blur": round(q["blur_variance"] or 0, 1), "brightness": round(q["brightness"] or 0, 1),
                     "contrast": round(q["contrast"] or 0, 1)} for q in quality],
    }


def available_photos(limit=500):
    """Photos the phone has that are not on the PC yet – for 'Select Individual Photos'."""
    rows = database.query(
        "SELECT * FROM photos WHERE sync_status IN ('available', 'failed', 'modified', 'requested') "
        "ORDER BY date_added DESC LIMIT ?", (limit,))
    return [_photo_brief(r) for r in rows]


def history():
    return {
        "syncs": database.query(
            "SELECT s.*, d.name AS device_name FROM sync_runs s LEFT JOIN devices d ON d.id = s.device_id "
            "ORDER BY s.id DESC LIMIT 25"),
        "scans": database.query("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 25"),
        "events": database.query("SELECT * FROM event_log ORDER BY id DESC LIMIT 60"),
    }


def new_device(name, model, android_version, app_version, token_hash, db):
    device_id = str(uuid.uuid4())
    ts = now_iso()
    db.execute("INSERT INTO devices (id, name, model, android_version, app_version, token_hash, paired_at, "
               "new_photo_baseline, last_seen) VALUES (?,?,?,?,?,?,?,?,?)",
               (device_id, (name or model or "Android phone")[:60], (model or "")[:60], (android_version or "")[:20],
                (app_version or "")[:20], token_hash, ts, ts, ts))
    return device_id


def revoke_device(device_id):
    with database.transaction() as db:
        d = db.execute("SELECT name FROM devices WHERE id = ?", (device_id,)).fetchone()
        if not d:
            return False
        # keep the photos and history; just stop the phone from connecting
        db.execute("UPDATE devices SET is_active = 0, token_hash = ? WHERE id = ?",
                   ("revoked-" + secrets.token_hex(16), device_id))
        db.execute("UPDATE sync_runs SET status = 'skipped', finished_at = ?, error = 'Device disconnected' "
                   "WHERE device_id = ? AND status IN ('requested', 'running')", (now_iso(), device_id))
        database.log_event("device", f"{d['name']} was disconnected from the PC. Its synced photos were kept.", db=db)
    return True
