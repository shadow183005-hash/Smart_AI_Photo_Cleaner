package com.photoclean.sync

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.util.concurrent.TimeUnit
import javax.net.ssl.SSLContext
import javax.net.ssl.TrustManager
import javax.net.ssl.X509TrustManager

/** Raised for any non-OK answer from the PC; [code] is the HTTP status (401 = not paired any more). */
class ApiException(val code: Int, message: String) : IOException(message)

/**
 * Certificate pinning: the connection is accepted only if the PC presents the exact
 * certificate whose SHA-256 fingerprint the user confirmed when pairing.
 * With expected == null (first contact only) any certificate is accepted but its
 * fingerprint is reported through [onSeen] so the user can compare it with the PC.
 */
class PinningTrustManager(
    private val expected: String?,
    private val onSeen: (String) -> Unit = {},
) : X509TrustManager {

    override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) {
        throw CertificateException("Client certificates are not used")
    }

    override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) {
        if (chain.isEmpty()) throw CertificateException("The PC sent no certificate")
        val fp = fingerprintOf(chain[0])
        onSeen(fp)
        if (expected != null && !fp.equals(expected, ignoreCase = true)) {
            throw CertificateException("The PC's certificate changed. Pair this phone again.")
        }
    }

    override fun getAcceptedIssuers(): Array<X509Certificate> = arrayOf()

    companion object {
        fun fingerprintOf(cert: X509Certificate): String =
            MessageDigest.getInstance("SHA-256").digest(cert.encoded)
                .joinToString(":") { "%02X".format(it) }
    }
}

/** Every call is blocking: use it from a background thread / Dispatchers.IO. */
class ApiClient(
    host: String,
    port: Int,
    fingerprint: String?,
    private val token: String? = null,
    onSeen: (String) -> Unit = {},
) {
    private val base = "https://$host:$port/api/device"
    private val http: OkHttpClient

    init {
        val trust = PinningTrustManager(fingerprint, onSeen)
        val tls = SSLContext.getInstance("TLS")
        tls.init(null, arrayOf<TrustManager>(trust), SecureRandom())
        http = OkHttpClient.Builder()
            .sslSocketFactory(tls.socketFactory, trust)
            .hostnameVerifier { _, _ -> true }   // trust comes from the pinned certificate, not the IP/name
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(60, TimeUnit.SECONDS)
            .writeTimeout(60, TimeUnit.SECONDS)
            .build()
    }

    private fun request(path: String): Request.Builder {
        val builder = Request.Builder().url(base + path)
        token?.let { builder.header("Authorization", "Bearer $it") }
        return builder
    }

    private fun exec(req: Request, allowed: Set<Int> = emptySet()): JSONObject {
        http.newCall(req).execute().use { resp ->
            val text = resp.body?.string().orEmpty()
            val json = try {
                JSONObject(text)
            } catch (e: Exception) {
                JSONObject().put("error", text.take(200))
            }
            if (!resp.isSuccessful && resp.code !in allowed) {
                throw ApiException(resp.code, json.optString("error", "HTTP ${resp.code}"))
            }
            json.put("_status", resp.code)
            return json
        }
    }

    private fun post(path: String, body: JSONObject = JSONObject(), allowed: Set<Int> = emptySet()): JSONObject =
        exec(request(path).post(body.toString().toRequestBody(JSON)).build(), allowed)

    fun hello(): JSONObject = exec(request("/hello").get().build())

    fun pair(code: String, deviceName: String, model: String, androidVersion: String): JSONObject =
        post("/pair", JSONObject()
            .put("code", code)
            .put("device_name", deviceName)
            .put("model", model)
            .put("android_version", androidVersion)
            .put("app_version", APP_VERSION))

    fun heartbeat(info: JSONObject): JSONObject = post("/heartbeat", info)

    fun startSync(syncId: Long?, mode: String): JSONObject {
        val body = JSONObject().put("mode", mode)
        if (syncId != null) body.put("sync_id", syncId)
        return post("/sync/start", body)
    }

    fun manifest(syncId: Long, photos: JSONArray, lastPage: Boolean): JSONObject =
        post("/sync/$syncId/manifest", JSONObject().put("photos", photos).put("last_page", lastPage))

    fun thumbnail(syncId: Long, mediaId: String, jpeg: ByteArray): JSONObject =
        exec(request("/sync/$syncId/thumbnail/$mediaId").post(jpeg.toRequestBody(JPEG)).build())

    fun uploadInit(syncId: Long, meta: JSONObject): JSONObject = post("/sync/$syncId/upload/init", meta)

    /** Returns the PC's new offset. A 409 answer means "resume from offset" (returned in the JSON). */
    fun uploadChunk(uploadId: String, offset: Long, data: ByteArray, length: Int): JSONObject =
        exec(request("/upload/$uploadId?offset=$offset")
            .put(data.toRequestBody(OCTET, 0, length)).build(), allowed = setOf(409))

    fun uploadComplete(uploadId: String): JSONObject = post("/upload/$uploadId/complete", allowed = setOf(422))

    fun failed(syncId: Long, mediaId: String, error: String): JSONObject =
        post("/sync/$syncId/failed", JSONObject().put("media_id", mediaId).put("error", error))

    fun finish(syncId: Long, error: String?): JSONObject {
        val body = JSONObject()
        if (error != null) body.put("error", error)
        return post("/sync/$syncId/finish", body)
    }

    fun unpair(): JSONObject = post("/unpair")

    companion object {
        private val JSON = "application/json; charset=utf-8".toMediaType()
        private val JPEG = "image/jpeg".toMediaType()
        private val OCTET = "application/octet-stream".toMediaType()
    }
}
