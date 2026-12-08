"""
Device API – what the Android companion app talks to.

Runs as its own small Flask app on an HTTPS-only port (default 5443) that is
reachable on your Wi-Fi. The dashboard runs separately on 127.0.0.1:5000, so
other devices on the network can never open the dashboard; they can only use
these authenticated endpoints.

Flow used by the phone:
  GET  /api/device/hello                      server name (used to show the certificate fingerprint)
  POST /api/device/pair                       6-digit code -> device token
  POST /api/device/heartbeat                  status in, waiting command out
  POST /api/device/sync/start                 start a sync (commanded or from the phone)
  POST /api/device/sync/<id>/manifest         photo metadata pages -> which photos are needed
  POST /api/device/sync/<id>/thumbnail/<mid>  small preview for "Select Individual Photos"
  POST /api/device/sync/<id>/upload/init      announce a photo (sha256 + size) -> upload id / skip
  PUT  /api/device/upload/<uid>?offset=N      send a chunk (resumable)
  POST /api/device/upload/<uid>/complete      verify checksum, store photo
  POST /api/device/sync/<id>/failed           phone could not read a photo
  POST /api/device/sync/<id>/finish           sync done -> automatic scan
  POST /api/device/unpair                     phone disconnects itself
"""
from functools import wraps

from flask import Flask, g, jsonify, request
from werkzeug.exceptions import HTTPException

import database
import library
import security

API_VERSION = 1
MAX_CHUNK = 4 * 1024 * 1024

device_app = Flask("device_api")
device_app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024


def error(message, status=400, **extra):
    return jsonify({"ok": False, "error": message, **extra}), status


def require_device(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        header = request.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return error("Missing device token", 401)
        token = header[7:].strip()
        device = database.query_one("SELECT * FROM devices WHERE token_hash = ? AND is_active = 1",
                                    (security.hash_token(token),))
        if not device or not security.tokens_match(token, device["token_hash"]):
            return error("This phone is not paired (or was disconnected). Pair it again.", 401)
        g.device = device
        return view(*args, **kwargs)
    return wrapped


def body():
    return request.get_json(silent=True) or {}


@device_app.errorhandler(413)
def too_large(_):
    return error("Request too large", 413)


@device_app.errorhandler(404)
def not_found(_):
    return error("Not found", 404)


@device_app.errorhandler(Exception)
def crashed(exc):
    if isinstance(exc, HTTPException):
        return error(exc.description, exc.code)
    database.log_event("device", f"Device API error: {exc}", "error")
    return error("Server error: " + str(exc), 500)


@device_app.get("/api/device/hello")
def hello():
    return jsonify({"ok": True, "server": "Smart AI Photo Cleaner", "api_version": API_VERSION})


@device_app.post("/api/device/pair")
def pair():
    data = body()
    code = str(data.get("code", "")).strip()
    token = security.new_token()
    with database.transaction() as db:
        ok, message = security.consume_pairing_code(code, db)
        if not ok:
            database.log_event("device", f"Pairing attempt from {request.remote_addr} rejected: {message}",
                               "warning", db=db)
            # the failed attempt must be saved, so commit instead of raising
            response = error(message, 403)
        else:
            device_id = library.new_device(data.get("device_name"), data.get("model"), data.get("android_version"),
                                           data.get("app_version"), security.hash_token(token), db)
            database.log_event("device", f"Paired {data.get('device_name') or data.get('model') or 'a phone'} "
                                         f"({request.remote_addr}).", db=db)
            response = jsonify({"ok": True, "device_id": device_id, "token": token,
                                "server": "Smart AI Photo Cleaner", "api_version": API_VERSION})
    return response


@device_app.post("/api/device/heartbeat")
@require_device
def heartbeat():
    return jsonify({"ok": True, **library.heartbeat(g.device, body(), request.remote_addr)})


@device_app.post("/api/device/sync/start")
@require_device
def sync_start():
    data = body()
    try:
        result = library.begin_sync(g.device, data.get("sync_id"), data.get("mode", "new"))
    except (LookupError, ValueError) as exc:
        return error(str(exc), 404 if isinstance(exc, LookupError) else 400)
    return jsonify({"ok": True, **result})


@device_app.post("/api/device/sync/<int:sync_id>/manifest")
@require_device
def manifest(sync_id):
    data = body()
    photos = data.get("photos")
    if not isinstance(photos, list) or len(photos) > 1000:
        return error("photos must be a list of at most 1000 items per page")
    try:
        result = library.process_manifest(g.device, sync_id, photos, bool(data.get("last_page", True)))
    except LookupError as exc:
        return error(str(exc), 404)
    return jsonify({"ok": True, **result})


@device_app.post("/api/device/sync/<int:sync_id>/thumbnail/<media_id>")
@require_device
def thumbnail(sync_id, media_id):
    try:
        library.save_thumbnail(g.device, media_id, request.get_data())
    except LookupError as exc:
        return error(str(exc), 404)
    except ValueError as exc:
        return error(str(exc))
    return jsonify({"ok": True})


@device_app.post("/api/device/sync/<int:sync_id>/upload/init")
@require_device
def upload_init(sync_id):
    data = body()
    if "media_id" not in data:
        return error("media_id is required")
    try:
        result = library.upload_init(g.device, sync_id, data)
    except LookupError as exc:
        return error(str(exc), 404)
    except ValueError as exc:
        return error(str(exc))
    return jsonify({"ok": True, **result})


@device_app.put("/api/device/upload/<upload_id>")
@require_device
def upload_chunk(upload_id):
    try:
        offset = int(request.args.get("offset", "-1"))
    except ValueError:
        return error("offset must be a number")
    data = request.get_data()
    if not data or len(data) > MAX_CHUNK:
        return error(f"Chunk must be 1 byte to {MAX_CHUNK // 1024 // 1024} MB")
    try:
        ok, received = library.upload_chunk(g.device, upload_id, offset, data)
    except LookupError as exc:
        return error(str(exc), 404)
    except ValueError as exc:
        return error(str(exc))
    if not ok:
        # the phone resumes from the offset the PC really has
        return error("Offset mismatch", 409, offset=received)
    return jsonify({"ok": True, "offset": received})


@device_app.post("/api/device/upload/<upload_id>/complete")
@require_device
def upload_complete(upload_id):
    try:
        result = library.upload_complete(g.device, upload_id)
    except LookupError as exc:
        return error(str(exc), 404)
    status = 200 if result.get("ok") else 422
    return jsonify(result), status


@device_app.post("/api/device/sync/<int:sync_id>/failed")
@require_device
def photo_failed(sync_id):
    data = body()
    library.report_failure(g.device, sync_id, data.get("media_id"), data.get("error", "unknown error"))
    return jsonify({"ok": True})


@device_app.post("/api/device/sync/<int:sync_id>/finish")
@require_device
def finish(sync_id):
    try:
        result = library.finish_sync(g.device, sync_id, body().get("error"))
    except LookupError as exc:
        return error(str(exc), 404)
    return jsonify({"ok": True, **result})


@device_app.post("/api/device/unpair")
@require_device
def unpair():
    library.revoke_device(g.device["id"])
    return jsonify({"ok": True})
