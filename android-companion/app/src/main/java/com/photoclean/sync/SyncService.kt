package com.photoclean.sync

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withTimeoutOrNull
import org.json.JSONObject
import java.io.IOException
import kotlin.coroutines.coroutineContext

/** Live status shown on the main screen. */
object SyncState {
    data class Status(
        val connected: Boolean = false,
        val message: String = "Background sync is not running",
        val done: Int = 0,
        val total: Int = 0,
        val busy: Boolean = false,
        val autoSync: Boolean = false,
        val frequency: String = "manual",
    )

    val status = MutableStateFlow(Status())
}

/**
 * Foreground service that keeps the phone connected to the PC.
 *
 * Every ~20 s (60 s when automatic sync is off) it checks in with the PC: it reports
 * gallery permission, network and photo count, and receives any waiting command –
 * a scheduled sync, "Sync Now", or a request for individually selected photos.
 * The PC decides the schedule; the phone just follows it.
 */
class SyncService : Service() {

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val syncLock = Mutex()
    private val wake = Channel<Unit>(Channel.CONFLATED)
    private var loop: Job? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        val channel = NotificationChannel(CHANNEL, "Photo sync", NotificationManager.IMPORTANCE_LOW)
        channel.description = "Shows while photos sync with your PC"
        getSystemService(NotificationManager::class.java).createNotificationChannel(channel)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val type = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC else 0
        ServiceCompat.startForeground(this, NOTIFICATION_ID, notification("Connecting to your PC…"), type)

        if (intent?.action == ACTION_SYNC) {
            val mode = intent.getStringExtra(EXTRA_MODE) ?: "new"
            val ids = intent.getLongArrayExtra(EXTRA_IDS)?.map { it.toString() }
            scope.launch { runSync(null, mode, ids) }
        }
        if (loop?.isActive != true) loop = scope.launch { pollLoop() }
        wake.trySend(Unit)
        return START_STICKY
    }

    override fun onDestroy() {
        scope.cancel()
        SyncState.status.update { it.copy(connected = false, busy = false, message = "Background sync is not running") }
        super.onDestroy()
    }

    private suspend fun pollLoop() {
        while (coroutineContext.isActive) {
            val prefs = Prefs(this)
            val api = prefs.api()
            if (api == null) {
                stopSelf()
                return
            }
            var waitSeconds = 30L
            try {
                val info = JSONObject()
                    .put("permission", MediaStoreRepo.permissionStatus(this))
                    .put("network", Net.type(this))
                    .put("photo_count", MediaStoreRepo.count(this))
                    .put("app_version", APP_VERSION)
                val hb = api.heartbeat(info)
                waitSeconds = hb.optLong("poll_seconds", 30L)
                prefs.wifiOnly = hb.optBoolean("wifi_only", true)
                SyncState.status.update {
                    it.copy(
                        connected = true,
                        autoSync = hb.optBoolean("auto_sync"),
                        frequency = hb.optString("frequency", "manual"),
                        message = if (it.busy) it.message else "Connected to your PC",
                    )
                }
                val command = hb.optJSONObject("command")
                if (command != null) {
                    val ids = command.optJSONArray("media_ids")?.let { a -> List(a.length()) { a.getString(it) } }
                    runSync(command.getLong("sync_id"), command.getString("mode"), ids)
                } else if (!syncLock.isLocked) {
                    setNotification("Connected to your PC")
                }
            } catch (e: ApiException) {
                if (e.code == 401) {
                    prefs.clearPairing()
                    SyncState.status.update { it.copy(connected = false, message = "This phone was disconnected from the PC. Pair it again.") }
                    stopSelf()
                    return
                }
                SyncState.status.update { it.copy(message = "PC error: ${e.message}") }
            } catch (e: IOException) {
                SyncState.status.update {
                    it.copy(connected = false, message = "PC not reachable. Is it on the same Wi-Fi with the app running?")
                }
                setNotification("Waiting for your PC…")
            }
            withTimeoutOrNull(waitSeconds * 1000) { wake.receive() }
        }
    }

    private suspend fun runSync(syncId: Long?, mode: String, ids: List<String>?) {
        syncLock.withLock {
            val prefs = Prefs(this)
            val api = prefs.api() ?: return
            if (prefs.wifiOnly && Net.type(this) != "wifi") {
                // a PC-commanded sync stays waiting on the PC and runs once Wi-Fi is back
                SyncState.status.update { it.copy(message = "Sync is waiting for Wi-Fi (Wi-Fi only is on)") }
                return
            }
            if (MediaStoreRepo.permissionStatus(this) == "denied") {
                SyncState.status.update { it.copy(message = "Allow photo access in the app to sync") }
                return
            }
            SyncState.status.update { it.copy(busy = true, message = "Syncing…", done = 0, total = 0) }
            try {
                val result = SyncEngine(this, api).run(syncId, mode, ids) { message, done, total ->
                    SyncState.status.update { it.copy(busy = true, message = message, done = done, total = total) }
                    setNotification(if (total > 0) "$message ($done of $total)" else message)
                }
                prefs.lastSync = System.currentTimeMillis()
                SyncState.status.update {
                    it.copy(busy = false, done = 0, total = 0,
                        message = "Last sync: ${result.sent} sent, ${result.alreadyOnPc} already on PC, ${result.failed} failed")
                }
            } catch (e: ApiException) {
                if (e.code == 401) {
                    prefs.clearPairing()
                    stopSelf()
                }
                SyncState.status.update { it.copy(busy = false, message = "Sync failed: ${e.message}") }
            } catch (e: Exception) {
                SyncState.status.update { it.copy(busy = false, message = "Sync stopped: ${e.message}. It continues next time.") }
            }
            setNotification("Connected to your PC")
        }
    }

    private fun notification(text: String) = NotificationCompat.Builder(this, CHANNEL)
        .setSmallIcon(R.drawable.ic_sync)
        .setContentTitle("Photo Cleaner Sync")
        .setContentText(text)
        .setOngoing(true)
        .setOnlyAlertOnce(true)
        .setContentIntent(
            PendingIntent.getActivity(
                this, 0, Intent(this, MainActivity::class.java),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
            ),
        )
        .build()

    private fun setNotification(text: String) {
        getSystemService(NotificationManager::class.java).notify(NOTIFICATION_ID, notification(text))
    }

    companion object {
        const val ACTION_SYNC = "com.photoclean.sync.SYNC"
        const val EXTRA_MODE = "mode"
        const val EXTRA_IDS = "ids"
        private const val CHANNEL = "sync"
        private const val NOTIFICATION_ID = 42

        fun start(context: Context, mode: String? = null, ids: LongArray? = null) {
            val intent = Intent(context, SyncService::class.java)
            if (mode != null) {
                intent.action = ACTION_SYNC
                intent.putExtra(EXTRA_MODE, mode)
                ids?.let { intent.putExtra(EXTRA_IDS, it) }
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun stop(context: Context) {
            context.stopService(Intent(context, SyncService::class.java))
        }
    }
}
