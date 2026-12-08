package com.photoclean.sync

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** Restarts background sync after the phone reboots (if it was paired and switched on). */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_BOOT_COMPLETED) return
        val prefs = Prefs(context)
        if (prefs.isPaired && prefs.backgroundSync) {
            SyncService.start(context)
        }
    }
}
