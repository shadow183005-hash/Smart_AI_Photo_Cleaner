package com.photoclean.sync

import android.content.Context

const val APP_VERSION = "1.0"

/**
 * Pairing details, kept in the app's private storage (other apps cannot read it).
 * The token is the only secret; the PC stores just its SHA-256 hash.
 */
class Prefs(context: Context) {
    private val sp = context.getSharedPreferences("pairing", Context.MODE_PRIVATE)

    var host: String?
        get() = sp.getString("host", null)
        set(v) = sp.edit().putString("host", v).apply()

    var port: Int
        get() = sp.getInt("port", 5443)
        set(v) = sp.edit().putInt("port", v).apply()

    var token: String?
        get() = sp.getString("token", null)
        set(v) = sp.edit().putString("token", v).apply()

    /** SHA-256 fingerprint of the PC's certificate, confirmed by the user when pairing. */
    var fingerprint: String?
        get() = sp.getString("fingerprint", null)
        set(v) = sp.edit().putString("fingerprint", v).apply()

    var deviceId: String?
        get() = sp.getString("device_id", null)
        set(v) = sp.edit().putString("device_id", v).apply()

    /** Keep the sync service running in the background (and after reboot). */
    var backgroundSync: Boolean
        get() = sp.getBoolean("background_sync", true)
        set(v) = sp.edit().putBoolean("background_sync", v).apply()

    /** Sent by the PC in every heartbeat. */
    var wifiOnly: Boolean
        get() = sp.getBoolean("wifi_only", true)
        set(v) = sp.edit().putBoolean("wifi_only", v).apply()

    var lastSync: Long
        get() = sp.getLong("last_sync", 0L)
        set(v) = sp.edit().putLong("last_sync", v).apply()

    val isPaired: Boolean
        get() = token != null && host != null && fingerprint != null

    fun api(): ApiClient? =
        if (isPaired) ApiClient(host!!, port, fingerprint, token) else null

    fun clearPairing() {
        sp.edit().remove("token").remove("fingerprint").remove("device_id").apply()
    }
}
