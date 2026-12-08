"""
Phone simulator – behaves like the Android companion app, using a folder of images as the "gallery".

Use it to test or demo Smart Gallery Sync without a phone, or to check the PC side
when the Android app has a problem. It uses exactly the same secure protocol:
certificate pinning, pairing code, token, manifest, resumable chunked uploads.

  1. Start the app:            python app.py
  2. On /gallery-sync click "Connect Android Device" and note the code.
  3. Pair:                     python tools/phone_simulator.py pair --host 127.0.0.1 --code 123456
  4. Act as the phone:         python tools/phone_simulator.py run --gallery "C:/Users/you/Pictures/test"
     (keeps checking in like the real app; use the dashboard's Sync / schedule buttons)
     or sync once yourself:    python tools/phone_simulator.py sync --gallery ... --mode all
"""
import argparse
import hashlib
import json
import os
import socket
import ssl
import sys
import time

import requests
import urllib3
from requests.adapters import HTTPAdapter

CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "phone_simulator.json")
IMAGE_EXT = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic")
CHUNK = 1024 * 1024
MANIFEST_PAGE = 500


def server_fingerprint(host, port):
    """Fetch the PC's certificate without trusting it, and return (fingerprint, pem)."""
    pem = ssl.get_server_certificate((host, port))
    der = ssl.PEM_cert_to_DER_cert(pem)
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2)), pem


class PinnedAdapter(HTTPAdapter):
    """Accept only the server certificate whose SHA-256 fingerprint was confirmed when pairing."""

    def __init__(self, fingerprint):
        self.fingerprint = fingerprint.replace(":", "").lower()
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        kwargs["assert_fingerprint"] = self.fingerprint
        kwargs["cert_reqs"] = "CERT_NONE"   # trust comes from the pinned fingerprint, not a CA
        return super().init_poolmanager(*args, **kwargs)


class Phone:
    def __init__(self, host, port, token=None, fingerprint=None, pem=None, name="Simulated phone"):
        self.base = f"https://{host}:{port}/api/device"
        self.host, self.port = host, port
        self.token, self.fingerprint, self.name = token, fingerprint, name
        self.session = requests.Session()
        self.session.trust_env = False      # direct Wi-Fi connection: ignore proxy / CA-bundle env settings
        if fingerprint:
            # pin: every connection must present exactly the certificate confirmed at pairing time
            self.session.verify = False
            self.session.mount("https://", PinnedAdapter(fingerprint))
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"

    # ---------------------------------------------------------------- http
    def call(self, method, path, retries=3, **kw):
        for attempt in range(retries):
            try:
                r = self.session.request(method, self.base + path, timeout=30, **kw)
                if r.status_code >= 500 and attempt < retries - 1:
                    time.sleep(1 + attempt)
                    continue
                return r
            except requests.ConnectionError:
                if attempt == retries - 1:
                    raise
                time.sleep(1 + attempt)

    def post(self, path, payload=None, **kw):
        return self.call("POST", path, json=payload if payload is not None else {}, **kw)

    # ---------------------------------------------------------------- pairing
    @classmethod
    def pair(cls, host, port, code, name, confirm=True):
        fingerprint, pem = server_fingerprint(host, port)
        print(f"PC certificate fingerprint:\n  {fingerprint}")
        if confirm and input("Does it match the fingerprint on the PC dashboard? [y/N] ").strip().lower() != "y":
            raise SystemExit("Pairing cancelled.")
        phone = cls(host, port, fingerprint=fingerprint, pem=pem, name=name)
        r = phone.post("/pair", {"code": code, "device_name": name, "model": "Simulator",
                                 "android_version": "14", "app_version": "sim-1.0"})
        data = r.json()
        if not data.get("ok"):
            raise SystemExit("Pairing failed: " + data.get("error", r.text))
        phone.token = data["token"]
        phone.session.headers["Authorization"] = f"Bearer {phone.token}"
        return phone, {"host": host, "port": port, "token": phone.token, "fingerprint": fingerprint,
                       "pem": pem, "name": name, "device_id": data["device_id"]}

    # ---------------------------------------------------------------- gallery
    @staticmethod
    def gallery(folder):
        photos = []
        for root, _, files in os.walk(folder):
            for f in sorted(files):
                if not f.lower().endswith(IMAGE_EXT):
                    continue
                path = os.path.join(root, f)
                st = os.stat(path)
                media_id = hashlib.md5(os.path.relpath(path, folder).encode()).hexdigest()[:12]
                photos.append({"media_id": media_id, "filename": f, "mime_type": "image/jpeg",
                               "size": st.st_size, "date_added": int(st.st_mtime), "date_modified": int(st.st_mtime),
                               "content_uri": f"content://media/external/images/media/{media_id}", "_path": path})
        return photos

    # ---------------------------------------------------------------- protocol
    def heartbeat(self, folder):
        r = self.post("/heartbeat", {"permission": "full", "network": "wifi",
                                     "photo_count": len(self.gallery(folder)), "app_version": "sim-1.0"})
        r.raise_for_status()
        return r.json()

    def sync(self, folder, sync_id=None, mode="new", media_ids=None, log=print, stop_after_bytes=None):
        photos = self.gallery(folder)
        by_id = {p["media_id"]: p for p in photos}
        start = self.post("/sync/start", {"sync_id": sync_id, "mode": mode}).json()
        if not start.get("ok"):
            raise RuntimeError(start.get("error"))
        sync_id, mode = start["sync_id"], start["mode"]
        log(f"Sync #{sync_id} ({mode}) started – {len(photos)} photos in gallery")
        needed = list(media_ids or [])
        if mode != "selected":
            public = [{k: v for k, v in p.items() if not k.startswith("_")} for p in photos]
            pages = [public[i:i + MANIFEST_PAGE] for i in range(0, len(public), MANIFEST_PAGE)] or [[]]
            for i, page in enumerate(pages):
                res = self.post(f"/sync/{sync_id}/manifest", {"photos": page, "last_page": i == len(pages) - 1}).json()
                needed += res["need_upload"]
                for mid in res["need_thumbnail"]:
                    self.send_thumbnail(sync_id, by_id[mid])
        log(f"PC needs {len(needed)} photo(s)")
        sent = 0
        for mid in needed:
            p = by_id.get(mid)
            if not p:
                self.post(f"/sync/{sync_id}/failed", {"media_id": mid, "error": "Photo no longer on phone"})
                continue
            result = self.upload(sync_id, p, stop_after_bytes=stop_after_bytes)
            if result == "interrupted":
                log("Transfer interrupted on purpose (test) – not finishing this sync")
                return sync_id
            sent += result == "sent"
        res = self.post(f"/sync/{sync_id}/finish", {}).json()
        log(f"Sync #{sync_id} finished: {res.get('status')} ({sent} sent)")
        return sync_id

    def send_thumbnail(self, sync_id, photo):
        try:
            import cv2
            img = cv2.imread(photo["_path"])
            if img is None:
                return
            h, w = img.shape[:2]
            s = 256 / max(h, w)
            img = cv2.resize(img, (max(1, int(w * s)), max(1, int(h * s))))
            ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 70])
            if ok:
                self.call("POST", f"/sync/{sync_id}/thumbnail/{photo['media_id']}", data=buf.tobytes(),
                          headers={"Content-Type": "image/jpeg"})
        except ImportError:
            pass

    def upload(self, sync_id, photo, stop_after_bytes=None):
        data = open(photo["_path"], "rb").read()
        meta = {k: v for k, v in photo.items() if not k.startswith("_")}
        meta["sha256"] = hashlib.sha256(data).hexdigest()
        meta["size"] = len(data)
        init = self.post(f"/sync/{sync_id}/upload/init", meta).json()
        if not init.get("ok"):
            self.post(f"/sync/{sync_id}/failed", {"media_id": photo["media_id"], "error": init.get("error")})
            return "failed"
        if init["skip"]:
            return "skipped"
        upload_id, offset = init["upload_id"], init["offset"]
        while offset < len(data):
            if stop_after_bytes is not None and offset >= stop_after_bytes:
                return "interrupted"
            chunk = data[offset:offset + CHUNK]
            r = self.call("PUT", f"/upload/{upload_id}?offset={offset}", data=chunk,
                          headers={"Content-Type": "application/octet-stream"})
            body = r.json()
            if r.status_code == 409:          # PC has a different amount – resume from there
                offset = body["offset"]
                continue
            if not body.get("ok"):
                self.post(f"/sync/{sync_id}/failed", {"media_id": photo["media_id"], "error": body.get("error")})
                return "failed"
            offset = body["offset"]
        done = self.post(f"/upload/{upload_id}/complete").json()
        if not done.get("ok"):
            self.post(f"/sync/{sync_id}/failed", {"media_id": photo["media_id"], "error": done.get("error")})
            return "failed"
        return "sent"


def load_phone():
    if not os.path.exists(CONFIG):
        raise SystemExit("Not paired yet. Run: python tools/phone_simulator.py pair --host <PC IP> --code <code>")
    cfg = json.load(open(CONFIG))
    return Phone(cfg["host"], cfg["port"], cfg["token"], cfg["fingerprint"], cfg["pem"], cfg["name"])


def main():
    urllib3.disable_warnings()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pair")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=5443)
    p.add_argument("--code", required=True)
    p.add_argument("--name", default=socket.gethostname() + " (simulator)")
    p.add_argument("--yes", action="store_true", help="skip the fingerprint question")
    r = sub.add_parser("run")
    r.add_argument("--gallery", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--gallery", required=True)
    s.add_argument("--mode", choices=["new", "all"], default="new")
    args = ap.parse_args()

    if args.cmd == "pair":
        _, cfg = Phone.pair(args.host, args.port, args.code, args.name, confirm=not args.yes)
        json.dump(cfg, open(CONFIG, "w"), indent=2)
        print("Paired ✓  Settings saved to", CONFIG)
    elif args.cmd == "sync":
        load_phone().sync(args.gallery, mode=args.mode)
    elif args.cmd == "run":
        phone = load_phone()
        print("Simulated phone running – Ctrl+C to stop.")
        while True:
            try:
                hb = phone.heartbeat(args.gallery)
                cmd = hb.get("command")
                if cmd:
                    phone.sync(args.gallery, sync_id=cmd["sync_id"], mode=cmd["mode"], media_ids=cmd.get("media_ids"))
                time.sleep(hb.get("poll_seconds", 20))
            except requests.ConnectionError:
                print("PC not reachable – retrying in 15 s")
                time.sleep(15)
            except KeyboardInterrupt:
                sys.exit(0)


if __name__ == "__main__":
    main()
