"""
Automatic scheduled sync + scan.

A small background thread checks every few seconds whether the next run is due.
The schedule is stored in SQLite (settings.next_run_at / last_run_at), so it
survives restarts: if the PC was off at the scheduled time, the missed run happens
right after the app starts again.

At each scheduled run:
  1. connected phones are told to sync (new photos, or all if the user chose that);
  2. when the phone finishes, the new photos are scanned automatically
     (library.finish_sync -> submit_scan);
  3. if no phone is connected, any photos already waiting are scanned anyway, and the
     phone syncs as soon as it reconnects.

Why not APScheduler? The app only needs one repeating job whose next run time must
be saved in the existing database; a 60-line thread does exactly that with no extra
dependency, and never blocks the web server.
"""
import threading
from datetime import datetime, timedelta, timezone

import database
import library

FREQUENCIES = {
    "manual": None,
    "5m": timedelta(minutes=5),
    "30m": timedelta(minutes=30),
    "1h": timedelta(hours=1),
    "6h": timedelta(hours=6),
    "12h": timedelta(hours=12),
    "24h": timedelta(hours=24),
    "weekly": timedelta(weeks=1),
}
FREQUENCY_LABELS = {
    "manual": "Manual only", "5m": "Every 5 minutes", "30m": "Every 30 minutes", "1h": "Every hour",
    "6h": "Every 6 hours", "12h": "Every 12 hours", "24h": "Every 24 hours", "weekly": "Weekly",
}
TICK_SECONDS = 5


def _now():
    return datetime.now(timezone.utc)


def compute_next(settings, from_time=None):
    """Next run time for the current settings, or '' when automatic runs are off."""
    interval = FREQUENCIES.get(settings.get("scan_frequency"))
    if settings.get("auto_sync") != "1" or interval is None:
        return ""
    return ((from_time or _now()) + interval).isoformat(timespec="seconds")


def reschedule():
    """Call after the user changes auto sync or frequency."""
    settings = database.get_settings()
    database.set_settings({"next_run_at": compute_next(settings)})


def run_scheduled_job(trigger="schedule"):
    settings = database.get_settings()
    scope = "all" if settings.get("auto_sync_scope") == "all" else "new"
    devices = database.query("SELECT * FROM devices WHERE is_active = 1")
    online = [d for d in devices if library.is_online(d)]
    database.log_event("scheduler", f"Scheduled run: {len(online)} of {len(devices)} paired phone(s) connected.")
    if devices:
        library.request_sync(scope, trigger)
    if not online:
        # nothing will arrive right now – still scan whatever is already waiting
        library.submit_scan(trigger)


class Scheduler:
    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="sync-scheduler", daemon=True)

    def start(self):
        settings = database.get_settings()
        if settings.get("auto_sync") == "1" and FREQUENCIES.get(settings.get("scan_frequency")):
            if not settings.get("next_run_at"):
                reschedule()
            else:
                due = database.parse_iso(settings["next_run_at"])
                if due < _now():
                    database.log_event("scheduler", "A scheduled run was missed while the app was closed – "
                                                    "running it now.", "warning")
        self._thread.start()

    def stop(self):
        self._stop.set()

    def _loop(self):
        while not self._stop.wait(TICK_SECONDS):
            try:
                self.tick()
            except Exception as exc:          # keep the scheduler alive no matter what
                database.log_event("scheduler", f"Scheduler error: {exc}", "error")

    def tick(self, now=None):
        now = now or _now()
        library.expire_stale_syncs()
        settings = database.get_settings()
        next_run = database.parse_iso(settings.get("next_run_at"))
        if not next_run or settings.get("auto_sync") != "1" or not FREQUENCIES.get(settings.get("scan_frequency")):
            return False
        if now < next_run:
            return False
        database.set_settings({"last_run_at": now.isoformat(timespec="seconds"),
                               "next_run_at": compute_next(settings, now)})
        run_scheduled_job("schedule")
        return True
