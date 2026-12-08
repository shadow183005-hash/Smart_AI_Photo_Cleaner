package com.photoclean.sync

import android.Manifest
import android.content.Intent
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.text.format.DateUtils
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.ProgressBar
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.google.android.material.dialog.MaterialAlertDialogBuilder
import com.google.android.material.materialswitch.MaterialSwitch
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

class MainActivity : AppCompatActivity() {

    private lateinit var prefs: Prefs

    private lateinit var pairGroup: View
    private lateinit var pairedGroup: View
    private lateinit var editHost: EditText
    private lateinit var editPort: EditText
    private lateinit var editCode: EditText
    private lateinit var btnConnect: Button
    private lateinit var txtServer: TextView
    private lateinit var txtConnection: TextView
    private lateinit var txtPermission: TextView
    private lateinit var txtSchedule: TextView
    private lateinit var txtMessage: TextView
    private lateinit var txtLastSync: TextView
    private lateinit var progress: ProgressBar
    private lateinit var btnPermission: Button
    private lateinit var switchBackground: MaterialSwitch

    private val permissionLauncher =
        registerForActivityResult(ActivityResultContracts.RequestMultiplePermissions()) {
            render()
            if (prefs.isPaired && prefs.backgroundSync) SyncService.start(this)
        }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        prefs = Prefs(this)

        pairGroup = findViewById(R.id.pairGroup)
        pairedGroup = findViewById(R.id.pairedGroup)
        editHost = findViewById(R.id.editHost)
        editPort = findViewById(R.id.editPort)
        editCode = findViewById(R.id.editCode)
        btnConnect = findViewById(R.id.btnConnect)
        txtServer = findViewById(R.id.txtServer)
        txtConnection = findViewById(R.id.txtConnection)
        txtPermission = findViewById(R.id.txtPermission)
        txtSchedule = findViewById(R.id.txtSchedule)
        txtMessage = findViewById(R.id.txtMessage)
        txtLastSync = findViewById(R.id.txtLastSync)
        progress = findViewById(R.id.progress)
        btnPermission = findViewById(R.id.btnPermission)
        switchBackground = findViewById(R.id.switchBackground)

        prefs.host?.let { editHost.setText(it) }
        editPort.setText(prefs.port.toString())

        btnConnect.setOnClickListener { connect() }
        btnPermission.setOnClickListener { askPermissions() }
        findViewById<Button>(R.id.btnSyncNew).setOnClickListener { syncFromPhone("new") }
        findViewById<Button>(R.id.btnSyncAll).setOnClickListener { syncFromPhone("all") }
        findViewById<Button>(R.id.btnPick).setOnClickListener {
            startActivity(Intent(this, PickerActivity::class.java))
        }
        findViewById<Button>(R.id.btnDisconnect).setOnClickListener { confirmDisconnect() }
        switchBackground.setOnCheckedChangeListener { _, checked ->
            prefs.backgroundSync = checked
            if (checked) SyncService.start(this) else SyncService.stop(this)
            render()
        }

        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                SyncState.status.collect { showStatus(it) }
            }
        }
        render()
        if (prefs.isPaired && prefs.backgroundSync) SyncService.start(this)
    }

    override fun onResume() {
        super.onResume()
        render()   // the user may have changed photo access in system settings
    }

    // ------------------------------------------------------------------ pairing
    private fun connect() {
        val host = editHost.text.toString().trim()
        val port = editPort.text.toString().trim().toIntOrNull() ?: 5443
        val code = editCode.text.toString().trim()
        if (host.isEmpty() || code.length != 6) {
            toast("Enter the PC address and the 6-digit code shown on the PC")
            return
        }
        btnConnect.isEnabled = false
        lifecycleScope.launch {
            var seen: String? = null
            val reached = withContext(Dispatchers.IO) {
                runCatching { ApiClient(host, port, null, onSeen = { seen = it }).hello() }
            }
            btnConnect.isEnabled = true
            val fingerprint = seen
            if (reached.isFailure || fingerprint == null) {
                showError("Could not reach the PC at $host:$port.\n\nCheck that both devices are on the same Wi-Fi, " +
                    "the PC app is running, and the firewall allows port $port.")
                return@launch
            }
            MaterialAlertDialogBuilder(this@MainActivity)
                .setTitle("Is this your PC?")
                .setMessage("Compare this fingerprint with the one shown on the PC's Smart Gallery Sync page:\n\n$fingerprint")
                .setPositiveButton("It matches") { _, _ -> pair(host, port, fingerprint, code) }
                .setNegativeButton("Cancel", null)
                .show()
        }
    }

    private fun pair(host: String, port: Int, fingerprint: String, code: String) {
        lifecycleScope.launch {
            val result = withContext(Dispatchers.IO) {
                runCatching {
                    ApiClient(host, port, fingerprint).pair(code, deviceName(), Build.MODEL, Build.VERSION.RELEASE)
                }
            }
            result.onSuccess { json ->
                prefs.host = host
                prefs.port = port
                prefs.fingerprint = fingerprint
                prefs.token = json.getString("token")
                prefs.deviceId = json.optString("device_id")
                prefs.backgroundSync = true
                editCode.setText("")
                toast("Paired with your PC ✓")
                render()
                askPermissions()
            }.onFailure { showError("Pairing failed: ${it.message}") }
        }
    }

    private fun deviceName(): String =
        Settings.Global.getString(contentResolver, Settings.Global.DEVICE_NAME)
            ?: "${Build.MANUFACTURER} ${Build.MODEL}"

    private fun confirmDisconnect() {
        MaterialAlertDialogBuilder(this)
            .setTitle("Disconnect from the PC?")
            .setMessage("Photos already on the PC stay there. Nothing on this phone is deleted.")
            .setPositiveButton("Disconnect") { _, _ ->
                val api = prefs.api()
                SyncService.stop(this)
                lifecycleScope.launch {
                    withContext(Dispatchers.IO) { runCatching { api?.unpair() } }
                    prefs.clearPairing()
                    render()
                }
            }
            .setNegativeButton("Cancel", null)
            .show()
    }

    // ------------------------------------------------------------------ actions
    private fun askPermissions() {
        val permissions = MediaStoreRepo.requiredPermissions().toMutableList()
        if (Build.VERSION.SDK_INT >= 33) permissions += Manifest.permission.POST_NOTIFICATIONS
        permissionLauncher.launch(permissions.toTypedArray())
    }

    private fun syncFromPhone(mode: String) {
        if (MediaStoreRepo.permissionStatus(this) == "denied") {
            askPermissions()
            return
        }
        SyncService.start(this, mode)
        toast(if (mode == "all") "Syncing all permitted photos…" else "Syncing newly added photos…")
    }

    // ------------------------------------------------------------------ display
    private fun render() {
        val paired = prefs.isPaired
        pairGroup.visibility = if (paired) View.GONE else View.VISIBLE
        pairedGroup.visibility = if (paired) View.VISIBLE else View.GONE
        if (!paired) return
        txtServer.text = "PC: ${prefs.host}:${prefs.port}"
        txtPermission.text = when (MediaStoreRepo.permissionStatus(this)) {
            "full" -> "Photo access: all photos ✓"
            "partial" -> "Photo access: selected photos only (tap below to choose more)"
            else -> "Photo access: not allowed – tap “Allow photo access”"
        }
        btnPermission.text = if (MediaStoreRepo.permissionStatus(this) == "full") "Photo access settings" else "Allow photo access"
        txtLastSync.text = if (prefs.lastSync > 0)
            "Last sync from this phone: " + DateUtils.getRelativeTimeSpanString(prefs.lastSync)
        else "No sync yet"
        if (switchBackground.isChecked != prefs.backgroundSync) switchBackground.isChecked = prefs.backgroundSync
    }

    private fun showStatus(s: SyncState.Status) {
        txtConnection.text = if (s.connected) "● Connected to your PC" else "○ Not connected"
        txtMessage.text = s.message
        txtSchedule.text = if (s.autoSync) "Automatic sync: ON (${frequencyLabel(s.frequency)}) – set on the PC"
        else "Automatic sync: OFF – turn it on in the PC's Smart Gallery Sync page"
        progress.visibility = if (s.busy) View.VISIBLE else View.INVISIBLE
        progress.isIndeterminate = s.total == 0
        if (s.total > 0) {
            progress.max = s.total
            progress.progress = s.done
        }
        if (!s.busy) render()
    }

    private fun frequencyLabel(f: String) = when (f) {
        "5m" -> "every 5 min"; "30m" -> "every 30 min"; "1h" -> "every hour"; "6h" -> "every 6 hours"
        "12h" -> "every 12 hours"; "24h" -> "every 24 hours"; "weekly" -> "weekly"; else -> "manual"
    }

    private fun toast(text: String) = Toast.makeText(this, text, Toast.LENGTH_LONG).show()

    private fun showError(text: String) {
        MaterialAlertDialogBuilder(this).setTitle("Photo Cleaner Sync").setMessage(text)
            .setPositiveButton("OK", null).show()
    }
}
