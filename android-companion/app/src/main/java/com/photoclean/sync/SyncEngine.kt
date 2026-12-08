package com.photoclean.sync

import android.content.Context
import org.json.JSONArray
import java.io.IOException
import java.io.InputStream

/**
 * One synchronisation with the PC:
 *  1. tell the PC the sync starts (a sync the PC asked for, or one started on the phone)
 *  2. send the metadata of every permitted photo (manifest) – the PC answers which photos
 *     it still needs (new / modified / requested) and which need a preview thumbnail
 *  3. send each needed photo: SHA-256 first (so a photo the PC already has is skipped),
 *     then 1 MB chunks; an interrupted transfer resumes where it stopped
 *  4. finish – the PC then scans the new photos automatically
 *
 * Nothing on the phone is ever modified or deleted.
 */
class SyncEngine(private val context: Context, private val api: ApiClient) {

    data class Result(val syncId: Long, val sent: Int, val alreadyOnPc: Int, val failed: Int)

    private class RestartFromServerOffset : Exception()

    fun run(
        syncId: Long?,
        mode: String,
        mediaIds: List<String>?,
        onProgress: (message: String, done: Int, total: Int) -> Unit,
    ): Result {
        val start = api.startSync(syncId, mode)
        val id = start.getLong("sync_id")
        val actualMode = start.getString("mode")
        var sent = 0
        var skipped = 0
        var failed = 0
        var error: String? = null

        try {
            val needed = ArrayList<String>()
            if (actualMode == "selected") {
                needed += mediaIds.orEmpty()
            } else {
                onProgress("Reading your gallery…", 0, 0)
                val photos = MediaStoreRepo.query(context)
                val byId = photos.associateBy { it.id.toString() }
                val pages = if (photos.isEmpty()) listOf(emptyList()) else photos.chunked(MANIFEST_PAGE)
                for ((index, page) in pages.withIndex()) {
                    val array = JSONArray()
                    for (p in page) array.put(p.toJson())
                    val answer = api.manifest(id, array, index == pages.lastIndex)
                    answer.optJSONArray("need_upload")?.let { a ->
                        for (k in 0 until a.length()) needed += a.getString(k)
                    }
                    val thumbs = answer.optJSONArray("need_thumbnail") ?: JSONArray()
                    for (k in 0 until thumbs.length()) {
                        val photo = byId[thumbs.getString(k)] ?: continue
                        val jpeg = MediaStoreRepo.thumbnailJpeg(context, photo.uri) ?: continue
                        try {
                            api.thumbnail(id, photo.id.toString(), jpeg)
                        } catch (e: ApiException) {
                            if (e.code == 401) throw e
                        }
                        onProgress("Sending previews", k + 1, thumbs.length())
                    }
                }
            }

            val lookup = MediaStoreRepo.query(context, needed.mapNotNull { it.toLongOrNull() })
                .associateBy { it.id.toString() }
            for ((index, mediaId) in needed.withIndex()) {
                onProgress("Sending photos", index, needed.size)
                val photo = lookup[mediaId]
                if (photo == null) {
                    reportFailure(id, mediaId, "Photo is no longer on the phone or access was removed")
                    failed++
                    continue
                }
                when (uploadOne(id, photo)) {
                    "sent" -> sent++
                    "skipped" -> skipped++
                    else -> failed++
                }
            }
            onProgress("Sending photos", needed.size, needed.size)
        } catch (e: ApiException) {
            if (e.code == 401) throw e
            error = e.message
        } catch (e: Exception) {
            error = e.message ?: e.javaClass.simpleName
        }

        try {
            api.finish(id, error)
        } catch (e: IOException) {
            // PC unreachable: it closes the sync itself after a timeout, and the next sync continues
        }
        if (error != null) throw IOException(error)
        return Result(id, sent, skipped, failed)
    }

    private fun reportFailure(syncId: Long, mediaId: String, message: String) {
        try {
            api.failed(syncId, mediaId, message)
        } catch (e: IOException) {
            // nothing else to do; the photo is retried next time
        }
    }

    /** Returns "sent", "skipped" (PC already has it) or "failed". */
    private fun uploadOne(syncId: Long, photo: GalleryPhoto): String {
        val mediaId = photo.id.toString()
        try {
            val (sha256, size) = MediaStoreRepo.sha256AndSize(context, photo.uri)
            val meta = photo.toJson().put("sha256", sha256).put("size", size)
            var init = api.uploadInit(syncId, meta)
            if (init.optBoolean("skip")) return "skipped"
            var uploadId = init.getString("upload_id")
            var offset = init.optLong("offset", 0L)
            val buffer = ByteArray(CHUNK)
            var retries = 0

            while (offset < size) {
                try {
                    val input = context.contentResolver.openInputStream(photo.uri)
                        ?: throw IOException("Cannot open photo")
                    input.use {
                        skipFully(it, offset)
                        while (offset < size) {
                            val n = readUpTo(it, buffer)
                            if (n <= 0) throw IOException("The photo changed while it was being sent")
                            val answer = api.uploadChunk(uploadId, offset, buffer, n)
                            offset = answer.getLong("offset")
                            if (answer.optInt("_status") == 409) throw RestartFromServerOffset()
                        }
                    }
                } catch (restart: RestartFromServerOffset) {
                    continue   // reopen the file at the offset the PC really has
                } catch (e: IOException) {
                    if (e is ApiException && e.code != 409) throw e
                    retries++
                    if (retries > MAX_RETRIES) throw e
                    Thread.sleep(2000L * retries)
                    // network hiccup: ask the PC how much it already has and continue from there
                    init = api.uploadInit(syncId, meta)
                    if (init.optBoolean("skip")) return "skipped"
                    uploadId = init.getString("upload_id")
                    offset = init.optLong("offset", 0L)
                }
            }

            val done = api.uploadComplete(uploadId)
            if (!done.optBoolean("ok")) {
                reportFailure(syncId, mediaId, done.optString("error", "Upload rejected"))
                return "failed"
            }
            return "sent"
        } catch (e: ApiException) {
            if (e.code == 401) throw e
            reportFailure(syncId, mediaId, e.message ?: "Upload failed")
        } catch (e: SecurityException) {
            reportFailure(syncId, mediaId, "No permission to read this photo")
        } catch (e: IOException) {
            reportFailure(syncId, mediaId, e.message ?: "Could not read or send the photo")
        }
        return "failed"
    }

    private fun skipFully(input: InputStream, count: Long) {
        var remaining = count
        while (remaining > 0) {
            val skipped = input.skip(remaining)
            if (skipped > 0) {
                remaining -= skipped
            } else if (input.read() >= 0) {
                remaining--
            } else {
                throw IOException("Photo is shorter than expected")
            }
        }
    }

    private fun readUpTo(input: InputStream, buffer: ByteArray): Int {
        var filled = 0
        while (filled < buffer.size) {
            val n = input.read(buffer, filled, buffer.size - filled)
            if (n < 0) break
            filled += n
        }
        return filled
    }

    companion object {
        private const val CHUNK = 1024 * 1024
        private const val MANIFEST_PAGE = 500
        private const val MAX_RETRIES = 5
    }
}
