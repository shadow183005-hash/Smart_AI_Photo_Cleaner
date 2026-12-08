"""
Smart AI Photo Cleaner

  http://127.0.0.1:5000/               original dashboard: upload photos and analyse them
  http://127.0.0.1:5000/gallery-sync   Smart Gallery Sync dashboard (phone sync, schedule, results)
  https://<this PC's IP>:5443          encrypted API for the Android companion app (see device_api.py)

Start with:  python app.py
"""
import os
import ssl
import threading

from flask import Flask, abort, jsonify, render_template, request, send_file
from werkzeug.serving import make_server

import database
import engine
import library
import scheduler
import security
from device_api import device_app

DASHBOARD_HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
DASHBOARD_PORT = int(os.environ.get("DASHBOARD_PORT", "5000"))
DEVICE_PORT = int(os.environ.get("DEVICE_PORT", "5443"))

app = Flask(__name__)
database.init_db()


# ====================================================================== original features
@app.route("/")
def home():
    return render_template("index.html")


@app.route("/analyze", methods=["POST"])
def analyze():
    """Upload-and-analyse (original feature), now using the shared engine and the hash cache."""
    photos = request.files.getlist("photos")
    settings = database.get_settings()
    blur_limit = float(settings["blur_threshold"])
    large_limit = float(settings["large_file_mb"]) * 1024 * 1024
    similar_limit = int(float(settings["similarity_threshold"]))

    total_photos = len(photos)
    duplicate_count = blurry_count = large_count = 0
    seen_hashes = set()
    image_hashes = []
    total_size = 0

    for photo_index, photo in enumerate(photos):
        image_bytes = photo.read()
        if not image_bytes:
            continue
        file_size = len(image_bytes)
        total_size += file_size

        # Detect large images
        if file_size > large_limit:
            large_count += 1

        # Detect exact duplicates (SHA-256)
        sha256 = engine.sha256_bytes(image_bytes)
        if sha256 in seen_hashes:
            duplicate_count += 1
        else:
            seen_hashes.add(sha256)

        # Blur + perceptual hash (cached in SQLite by SHA-256)
        _, analysis, _ = engine.analyze_with_cache(image_bytes, sha256)
        if analysis is None:
            continue
        if analysis["blur_variance"] < blur_limit:
            blurry_count += 1
        image_hashes.append({"hash": engine.hex_to_phash(analysis["phash"]), "sha256": sha256,
                             "index": photo_index})

    # Detect similar photos (each pair checked once)
    similar_matches = []
    for i in range(len(image_hashes)):
        for j in range(i + 1, len(image_hashes)):
            first, second = image_hashes[i], image_hashes[j]
            if first["sha256"] == second["sha256"]:
                continue                      # exact duplicates are counted above
            difference = engine.compare_hashes(first["hash"], second["hash"])
            if difference <= similar_limit:
                similar_matches.append({"first": first["index"], "second": second["index"],
                                        "difference": int(difference)})

    return jsonify({
        "total": total_photos,
        "duplicates": duplicate_count,
        "similar": len(similar_matches),
        "similar_matches": similar_matches,
        "blurry": blurry_count,
        "large": large_count,
        "storage": round(total_size / (1024 * 1024), 2),
    })


# ====================================================================== Smart Gallery Sync
@app.before_request
def protect_dashboard_api():
    # The dashboard only listens on 127.0.0.1. The custom header also stops other websites
    # open in your browser from triggering actions here (they cannot send it cross-site).
    if request.method == "POST" and request.path.startswith("/api/sync/"):
        if request.headers.get("X-Requested-With") != "PhotoCleaner":
            abort(403)


@app.route("/gallery-sync")
def gallery_sync():
    return render_template("gallery_sync.html", frequencies=scheduler.FREQUENCY_LABELS)


def connection_info():
    security.ensure_certificate()
    code = security.active_pairing_code()
    return {
        "addresses": security.lan_ip_addresses(),
        "port": DEVICE_PORT,
        "fingerprint": security.certificate_fingerprint(),
        "pairing_code": code["code"] if code else None,
        "pairing_expires": code["expires_at"] if code else None,
    }


@app.get("/api/sync/status")
def sync_status():
    return jsonify({**library.stats(), "connection": connection_info(),
                    "settings": database.get_settings()})


@app.post("/api/sync/pairing-code")
def new_pairing_code():
    code, expires = security.create_pairing_code()
    database.log_event("device", "New pairing code created on the dashboard.")
    return jsonify({"ok": True, "code": code, "expires_at": expires, **connection_info()})


@app.post("/api/sync/request")
def sync_request():
    mode = (request.get_json(silent=True) or {}).get("mode", "new")
    if mode not in ("new", "all"):
        return jsonify({"ok": False, "error": "mode must be new or all"}), 400
    runs = library.request_sync(mode, "manual")
    if not runs:
        return jsonify({"ok": False, "error": "No Android device is paired yet."}), 409
    return jsonify({"ok": True, "sync_ids": runs})


@app.post("/api/sync/scan")
def scan_now():
    queued = library.submit_scan("manual")
    return jsonify({"ok": True, "queued": queued})


@app.post("/api/sync/rescan")
def rescan_all():
    """Re-check every synced photo with the current scan settings (fast: uses the hash cache)."""
    with database.transaction() as db:
        db.execute("DELETE FROM photo_matches")
        db.execute("DELETE FROM photo_quality")
        n = db.execute("UPDATE photos SET scan_status = 'pending' WHERE sync_status = 'synced'").rowcount
    library.submit_scan("manual")
    return jsonify({"ok": True, "photos": n})


@app.get("/api/sync/available")
def available():
    return jsonify({"photos": library.available_photos()})


@app.post("/api/sync/select")
def select_photos():
    ids = [int(i) for i in (request.get_json(silent=True) or {}).get("photo_ids", []) if str(i).isdigit()]
    n = library.request_selected(ids)
    return jsonify({"ok": n > 0, "requested": n})


@app.post("/api/sync/settings")
def save_settings():
    data = request.get_json(silent=True) or {}
    allowed_bool = ("auto_sync", "auto_scan_after_sync", "wifi_only")
    numeric = {"similarity_threshold": (0, 64), "blur_threshold": (1, 5000), "large_file_mb": (0.1, 500),
               "dark_threshold": (0, 255), "bright_threshold": (0, 255), "low_contrast_threshold": (0, 128),
               "min_megapixels": (0.01, 200)}
    values = {}
    for key in allowed_bool:
        if key in data:
            values[key] = "1" if data[key] in (True, 1, "1", "true", "on") else "0"
    if "scan_frequency" in data:
        if data["scan_frequency"] not in scheduler.FREQUENCIES:
            return jsonify({"ok": False, "error": "Unknown frequency"}), 400
        values["scan_frequency"] = data["scan_frequency"]
    if "auto_sync_scope" in data:
        values["auto_sync_scope"] = "all" if data["auto_sync_scope"] == "all" else "new"
    for key, (low, high) in numeric.items():
        if key in data:
            try:
                number = float(data[key])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": f"{key} must be a number"}), 400
            if not low <= number <= high:
                return jsonify({"ok": False, "error": f"{key} must be between {low} and {high}"}), 400
            values[key] = str(number)
    database.set_settings(values)
    if {"auto_sync", "scan_frequency"} & values.keys():
        scheduler.reschedule()
        s = database.get_settings()
        state = ("ON – " + scheduler.FREQUENCY_LABELS[s["scan_frequency"]].lower()) if s["auto_sync"] == "1" else "OFF"
        database.log_event("settings", f"Automatic sync is {state}.")
    return jsonify({"ok": True, "settings": database.get_settings()})


@app.get("/api/sync/results")
def sync_results():
    return jsonify(library.results())


@app.get("/api/sync/history")
def sync_history():
    return jsonify(library.history())


@app.post("/api/sync/remove")
def remove_photos():
    data = request.get_json(silent=True) or {}
    if data.get("confirm") is not True:
        return jsonify({"ok": False, "error": "Removal must be confirmed by the user."}), 400
    ids = [int(i) for i in data.get("photo_ids", []) if str(i).isdigit()]
    return jsonify({"ok": True, "removed": library.remove_local(ids)})


@app.post("/api/sync/device/<device_id>/revoke")
def revoke(device_id):
    return jsonify({"ok": library.revoke_device(device_id)})


@app.get("/gallery/thumb/<int:photo_id>")
def photo_thumb(photo_id):
    row = database.query_one("SELECT thumb_path FROM photos WHERE id = ?", (photo_id,))
    path = library.abs_data_path(row["thumb_path"]) if row and row["thumb_path"] else None
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype="image/jpeg", max_age=3600)


@app.get("/gallery/photo/<int:photo_id>")
def photo_full(photo_id):
    row = database.query_one("SELECT local_path, mime_type FROM photos WHERE id = ? AND sync_status = 'synced'",
                             (photo_id,))
    path = library.abs_data_path(row["local_path"]) if row and row["local_path"] else None
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path, mimetype=row["mime_type"] or "image/jpeg")


# ====================================================================== background services
_services_started = False


def start_background_services():
    """HTTPS device server + scheduler, each on its own thread so the web UI never freezes."""
    global _services_started
    if _services_started:
        return
    _services_started = True
    cert, key = security.ensure_certificate()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    try:
        server = make_server("0.0.0.0", DEVICE_PORT, device_app, threaded=True, ssl_context=context)
        threading.Thread(target=server.serve_forever, name="device-api", daemon=True).start()
        print(f" * Phone sync server: https://{security.lan_ip_addresses()[0]}:{DEVICE_PORT} (TLS)")
        print(f" * Certificate fingerprint: {security.certificate_fingerprint()}")
    except (OSError, SystemExit) as exc:      # werkzeug calls sys.exit() when the port is taken
        message = (f"Phone sync server could not start on port {DEVICE_PORT} (port already in use). "
                   "Is the app already running? You can pick another port with: set DEVICE_PORT=5444")
        print(" ! " + message)
        database.log_event("device", message, "error")
    scheduler.Scheduler().start()


if __name__ == "__main__":
    start_background_services()
    print(f" * Dashboard: http://{DASHBOARD_HOST}:{DASHBOARD_PORT}/  (Smart Gallery Sync: /gallery-sync)")
    # use_reloader=False: the reloader would start the sync server and scheduler twice
    app.run(host=DASHBOARD_HOST, port=DASHBOARD_PORT, debug=False, use_reloader=False, threaded=True)
