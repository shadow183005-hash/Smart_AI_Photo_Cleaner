# Smart AI Photo Cleaner – with Smart Gallery Sync

The original app lets you upload photos in the browser and finds duplicates, similar photos, blurry photos and large files.
**Smart Gallery Sync** extends it: connect your Android phone once, and the app fetches individual gallery photos over
Wi-Fi, detects new, modified and deleted photos, never downloads the same photo twice, and scans new photos automatically
on the schedule you choose.

```
 Android phone                                   Your PC (python app.py)
┌───────────────────────────┐   HTTPS (TLS),   ┌──────────────────────────────────────────────┐
│ Photo Cleaner Sync app    │  pinned cert,    │ device_api.py   :5443  (phones only, Wi-Fi)  │
│  • MediaStore (no folders)│  device token    │   pairing · manifest · resumable uploads     │
│  • foreground sync service│ ───────────────► │ library.py      sync logic + library scanner │
│  • follows PC's schedule  │                  │ engine.py       SHA-256 · pHash · blur · ... │
│  • never deletes photos   │ ◄─────────────── │ scheduler.py    5 min … weekly / manual      │
└───────────────────────────┘   commands       │ database.py     SQLite: data/photo_cleaner.db│
                                               │ app.py          dashboard 127.0.0.1:5000     │
                                               └──────────────────────────────────────────────┘
```

---

## 1. What was added and changed

### Existing files (kept working, nothing removed)

| File | Change |
|---|---|
| `app.py` | Original `/` and `/analyze` routes kept. `/analyze` now uses the shared engine and the hash cache, uses SHA-256 instead of MD5, and reads thresholds from the scan settings. **Bug fixed:** the similar-photo loop had `if difference <= 10` indented outside the inner loop, so most pairs were never checked and a second loop double-counted. Added the Smart Gallery Sync routes and starts the background services. |
| `templates/index.html` | One new sidebar link: **⟳ Smart Gallery Sync**. |
| `static/style.css`, `static/script.js` | Unchanged. |

### New files

| File | Purpose |
|---|---|
| `engine.py` | Your original `get_phash()` and `compare_hashes()` moved here unchanged (so nothing is duplicated), plus SHA-256, Laplacian blur, brightness, contrast, resolution, quality flags and the SQLite hash cache. |
| `database.py` | SQLite schema, settings, event log, transactions, migrations. |
| `library.py` | Sync logic: sync requests, manifest comparison, resumable uploads, duplicate-free transfers, modified/deleted detection, library scanning, results, history. |
| `device_api.py` | HTTPS API used by the Android app (separate Flask app on port 5443). |
| `security.py` | TLS certificate, pairing codes, device tokens. |
| `scheduler.py` | Background scheduler (manual, 5 min, 30 min, 1 h, 6 h, 12 h, 24 h, weekly). |
| `templates/gallery_sync.html`, `static/sync.css`, `static/sync.js` | The **Smart Gallery Sync** page, in the same design as the dashboard. |
| `android-companion/` | Android companion app source (Kotlin). |
| `tools/phone_simulator.py` | Acts like the phone using a folder of images – for demos and testing without a phone. |
| `tests/test_end_to_end.py` | Automated end-to-end test (59 checks). |
| `requirements.txt`, `run.bat`, `.gitignore` | Install list, Windows start script. |

### New dependencies

| Package | Why |
|---|---|
| `cryptography` | Creates the HTTPS certificate that encrypts phone ↔ PC traffic. |
| `requests` | Only for the phone simulator and the tests. |

Flask, OpenCV and NumPy were already used.

Two packages your instructions mentioned were **not** needed:

- **FastAPI:** Flask, which the app already uses, serves the phone API. The instructions said to use FastAPI only if required.
- **APScheduler:** the app needs one repeating job whose next run time is stored in your SQLite database. A small background thread (`scheduler.py`) does exactly that without an extra dependency, survives restarts, and catches up on runs missed while the PC was off.

---

## 2. Database (`data/photo_cleaner.db`)

The original app had no database, so this one SQLite file stores everything. It is created automatically on first start. It runs in WAL mode with foreign keys on. Multi-step changes happen inside transactions, and new columns are added by a small migration step.

| Table | Stores |
|---|---|
| `settings` | Auto sync on/off, scan frequency, what auto sync fetches, Wi-Fi only, scan thresholds, last and next scheduled run, last successful sync |
| `devices` | Paired phones: model, Android version, permission status, network, last seen, waiting command. The token is stored **only as a SHA-256 hash**. |
| `pairing_codes` | 6-digit codes: 10-minute expiry, single use, locked after 5 wrong tries |
| `photos` | One row per gallery photo: MediaStore ID, filename, size, resolution, date added/modified, content URI, SHA-256, PC file path, **sync status** and **scan status**. Unique on (device, media ID); indexed by SHA-256, statuses and date. |
| `photo_analysis` | **Hash cache**: pHash, blur, brightness, contrast and resolution per SHA-256, so a file is never analysed twice |
| `photo_quality` | Blurry / too dark / too bright / low contrast / low resolution / large flags per photo |
| `photo_matches` | Exact duplicate and similar pairs (pHash distance), unique per pair |
| `sync_runs` | Sync history: type, trigger, status, counts (offered, needed, downloaded, already on PC, failed, deleted, modified), bytes, errors, timestamps |
| `uploads` | Transfers in progress, so interrupted uploads can resume |
| `scan_runs` | Scan history: photos scanned, cache hits, duplicates, similar, blurry, low quality |
| `event_log` | Messages and errors shown on the dashboard |

Photo **sync statuses**:

- `available`: on the phone, not on the PC
- `requested`: picked for download
- `synced`: on the PC
- `modified`: changed on the phone, will be downloaded again
- `failed`: the last transfer failed
- `deleted_on_device`: no longer on the phone; the PC copy is kept
- `removed_locally`: the PC copy was removed by you and will never be downloaded again

Synced photos are stored in `data/gallery/<device>/<year>/<month>/` and previews in `data/thumbs/`.

---

## 3. Install and run the PC app (Windows)

```bat
cd C:\Users\HP\Contacts\Desktop\Smart_AI_Photo_Cleaner
venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

The ZIP doesn't include your `venv` folder (it is 80 MB and specific to your PC). Copy your existing `venv` folder into the project, or create a fresh one:

```bat
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

(Or double-click `run.bat`.) You'll see:

```
 * Phone sync server: https://192.168.1.20:5443 (TLS)
 * Certificate fingerprint: 8F:C5:FB:...
 * Dashboard: http://127.0.0.1:5000/  (Smart Gallery Sync: /gallery-sync)
```

- Open **http://127.0.0.1:5000** for the original dashboard, then click **⟳ Smart Gallery Sync** in the sidebar.
- **Windows Firewall:** the first time, Windows asks whether Python may use the network. Tick **Private networks** and click **Allow**. If you missed it, run this once in an *Administrator* Command Prompt:
  ```bat
  netsh advfirewall firewall add rule name="Photo Cleaner Sync" dir=in action=allow protocol=TCP localport=5443 profile=private
  ```
- Your Wi-Fi network must be set to **Private** in Windows (Settings → Network & Internet → Wi-Fi → your network).
- Optional ports: `set DEVICE_PORT=5443` and `set DASHBOARD_PORT=5000` before `python app.py`.

The dashboard only listens on `127.0.0.1`, so other devices on the Wi-Fi cannot open it. Phones can only reach the authenticated HTTPS API on port 5443.

---

## 4. Build and install the Android companion app

Requirements: **Android Studio** (Koala 2024.1 or newer) and a phone with **Android 8.0+**.

1. Open Android Studio → **Open** → choose the `android-companion` folder. Let the Gradle sync finish (the first time it downloads Gradle 8.9 and the Android libraries).
2. On the phone: **Settings → About phone → tap "Build number" 7 times** to enable Developer options. Then **Settings → System → Developer options → USB debugging: ON**.
3. Connect the phone by USB, accept the "Allow USB debugging?" prompt, pick the phone in the device menu at the top of Android Studio, and click **▶ Run**.
   *Or* **Build → Build App Bundle(s) / APK(s) → Build APK(s)**, then copy `app/build/outputs/apk/debug/app-debug.apk` to the phone and open it (allow "install unknown apps").
4. **Battery:** to keep scheduled syncs running, set **Settings → Apps → Photo Cleaner Sync → Battery → Unrestricted** (on Samsung: **Not optimized**).

**No Android Studio? Let GitHub build the APK for you (free):**

1. Create a free account at github.com and click **New repository** (it can be private).
2. On the new repository page, click **uploading an existing file**. Drag in **everything inside** the `Smart_AI_Photo_Cleaner` folder, including the hidden `.github` folder (but not `venv` or `data`). Then click **Commit changes**.
   *Tip:* the `.github` folder is hidden in Windows Explorer. Turn on **View → Show → Hidden items**, or use GitHub Desktop.
3. Open the **Actions** tab. The **Build Android APK** run starts by itself and takes about 5–8 minutes. If it doesn't start, click it, then **Run workflow**.
4. When it shows a green ✓, open the run and download **PhotoCleanerSync-apk** under **Artifacts**. Unzip it to get `app-debug.apk`.
5. Copy `app-debug.apk` to your phone (USB, Google Drive or WhatsApp to yourself), tap it, allow **Install unknown apps** for the app you opened it from, and tap **Install**.

If the run shows a red ✗, open it, copy the error lines from the **Build APK** step, and they will point to the exact problem.

The app is called **Photo Cleaner Sync**. It targets Android 14 (API 34) and supports Android 8 and later.

---

## 5. Connect the phone (once)

1. On the PC, open **Smart Gallery Sync** → **＋ Connect Android Device**. It shows a **6-digit code** (valid 10 minutes), the **PC address** (e.g. `192.168.1.20:5443`) and a **certificate fingerprint**.
2. On the phone, open **Photo Cleaner Sync**, enter the address, port and code, and tap **Connect**.
3. The phone shows the PC's fingerprint. **Check that it matches** the fingerprint on the PC, then tap **It matches**. From now on the phone only talks to that exact PC certificate.
4. Allow photo access when Android asks:
   - **Android 14+:** *Allow all* gives full access. *Select photos* gives access only to the photos you pick, and you can add more later with **Photo access settings**.
   - **Android 13:** *Allow* (photos and videos).
   - **Android 8–12:** *Allow* (storage).
   - **Notifications:** allow them, because the sync service shows a small notification while it runs.
5. The dashboard now shows **Connected to (phone name)**, with network, gallery access and photo count.

---

## 6. Synchronising photos

| On the PC dashboard | What happens |
|---|---|
| **Sync All Photos** | Every permitted photo that isn't on the PC yet is downloaded. |
| **Sync Newly Added Photos** | Only photos added to the phone **after pairing**, plus modified or previously failed ones. The first time, this also sends the PC the list and previews of everything on the phone. |
| **Select Individual Photos** | Shows previews of photos still on the phone. Tick the ones you want and click **Fetch selected photos**. |
| **Sync Now** | Starts a sync right away (new photos, or all if you chose that for automatic sync). |
| **Scan Now** | Scans every synced photo that hasn't been scanned yet. |

On the phone you can also tap **Sync newly added photos**, **Sync all permitted photos** or **Choose individual photos**.

How the app avoids repeated work:

- The phone first sends only **metadata** (MediaStore ID, name, size, resolution, dates, URI). The PC replies with exactly which photos it still needs.
- Before sending a file, the phone sends its **SHA-256**. If the PC already has identical content, even under another name, it links it instead of downloading it again.
- A photo whose date or size changed on the phone is marked **modified** and downloaded again, and its old results are replaced.
- A photo that disappeared from the phone is marked **deleted on phone**. **The PC copy is kept.**
- Transfers use 1 MB chunks. If Wi-Fi drops, the next attempt **resumes from the last byte** the PC received, and each file is **checksum-verified**.
- A phone that goes offline mid-sync is detected. The sync is closed as *timeout* after 15 minutes and continues next time.

**Deletion policy:** nothing on the phone is ever deleted by this system. On the PC, **Remove selected PC copies** asks for confirmation, deletes only the PC copy, and makes sure that photo is never downloaded again.

---

## 7. Automatic scheduled sync and scan

In **Synchronization**:

- **Automatic Sync:** ON/OFF.
- **Scan frequency:** Manual only, every 5 minutes, 30 minutes, hour, 6 hours, 12 hours, 24 hours, or weekly.
- **Automatic sync fetches:** newly added photos (default) or all permitted photos.
- **Scan right after each sync:** ON by default.
- **Sync on Wi-Fi only:** ON by default. The phone won't sync on mobile data.
- **Last successful sync** and **Next scheduled sync** are shown underneath.

What happens at each scheduled time:

1. The PC tells the connected phone to sync. The phone checks in every ~20 seconds while automatic sync is on.
2. The phone sends the new photos.
3. When the sync finishes, the new photos go straight to the scanning engine: SHA-256 exact duplicates, pHash + Hamming-distance similar photos, Laplacian blur, brightness, contrast and resolution, all using the SQLite hash cache.
4. Results appear under **Scan Results**, and the run is logged under **History & Messages**.

If the phone is offline at the scheduled time, waiting photos are still scanned, and the phone syncs as soon as it reconnects. A request it never picks up is closed as *skipped* after an hour. If the PC was off at a scheduled time, the missed run happens right after `python app.py` starts.

The schedule lives on the PC and is saved in the database. You never select folders again.

---

## 8. Scan settings

Used by both the upload page and the gallery scans: the similar-photo pHash distance (default 10), the blur threshold (Laplacian variance 100), large-file size (2 MB), too dark (<40), too bright (>220), low contrast (<25) and low resolution (<0.3 MP).

**Re-check library with these settings** re-evaluates every synced photo. It's fast because it uses the hash cache.

---

## 9. Security

- **Encryption:** the phone API is HTTPS-only (TLS 1.2+). The PC creates its own certificate in `data/certs/` on first start.
- **Certificate pinning:** during pairing you confirm the PC's SHA-256 fingerprint. After that, the phone rejects any other certificate, so another device on the Wi-Fi can't impersonate your PC.
- **Pairing:** a 6-digit code that is single-use, valid for 10 minutes, and locked after 5 wrong tries.
- **Device authentication:** each phone gets a random 256-bit token. The PC stores only its SHA-256 hash and compares tokens in constant time. **Disconnect** on either side revokes it immediately.
- **Network exposure:** the dashboard is bound to `127.0.0.1`, and its actions require a custom header, so other websites in your browser can't trigger them.
- **Input validation:** chunk and photo size limits, upload offset checks, SHA-256 verification, and safe file names. Uploaded files are never executed.

---

## 10. Testing

```bat
python tests/test_end_to_end.py
```

This starts the real app on test ports with a temporary database and drives it with the phone simulator. **All 59 checks pass**, covering:

- the original upload analysis, including the bug fix
- pairing, wrong codes, single-use codes, bad tokens and hashed storage
- the new, all and selected sync modes, and duplicate-free transfers
- modified and deleted photos
- interrupted and resumed uploads, corrupted uploads, and offset mismatches
- removal with confirmation, and no re-download afterwards
- scheduled sync followed by an automatic scan, and every frequency setting
- rescans, history and disconnecting

The scheduler's offline-phone, missed-run and timeout cases were tested separately.

### Demo without a phone (phone simulator)

```bat
python app.py
REM in a second window, after clicking "Connect Android Device" on the dashboard:
python tools/phone_simulator.py pair --host 127.0.0.1 --code 123456
python tools/phone_simulator.py run --gallery "C:\Users\HP\Pictures\some-folder"
```

The simulator behaves exactly like the phone app, using the same protocol, certificate pinning and resumable uploads, so you can use every dashboard button.

---

## 11. Troubleshooting

| Problem | Fix |
|---|---|
| Phone says "Could not reach the PC" | Same Wi-Fi? The PC network set to **Private**? Firewall rule from section 3? Use the address shown on the dashboard, not 127.0.0.1. |
| "The PC's certificate changed" | You deleted `data/certs`, or this is a different PC. Pair again. |
| Phone shows "This phone was disconnected" | It was disconnected on the PC. Pair again. |
| Scheduled syncs stop when the phone is idle | Set the app's battery usage to **Unrestricted** (section 4). |
| "Sync is waiting for Wi-Fi" | **Sync on Wi-Fi only** is on and the phone is on mobile data. |
| Only some photos sync on Android 14 | You chose *Select photos*. Use **Photo access settings** in the app to allow more, or allow all. |
| Errors | See **History & Messages → Messages & errors** on the dashboard. |

---

## 12. Notes and limits

- **The Android app could not be compiled where this update was built:** no Android SDK was available there. Its Kotlin code was checked with the Kotlin 2.0 compiler for syntax and language errors, its XML files were validated, and its protocol is the same one the phone simulator uses in the 59 passing tests. Build it once in Android Studio (section 4). If Gradle reports anything, the message usually names the exact line.
- **5-minute schedules** need the phone app's background service running, with battery set to Unrestricted. Android may still delay background work on some phones in deep sleep.
- **What counts as "new":** photos added after pairing. Use **Sync All Photos** once to bring in older photos.
- **Videos** are not synced. The scanner only handles images, as before.
- The phone app targets Android 14 (API 34). If you raise `targetSdk` to 35, Android 15's limits on data-sync services started at boot apply.
