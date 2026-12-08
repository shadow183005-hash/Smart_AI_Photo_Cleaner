package com.photoclean.sync

import android.Manifest
import android.content.ContentUris
import android.content.Context
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.provider.BaseColumns
import android.provider.MediaStore
import android.util.Size
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.IOException
import java.security.MessageDigest

/** One photo as MediaStore describes it. Only metadata – the file is read when it is sent. */
data class GalleryPhoto(
    val id: Long,
    val name: String,
    val mime: String?,
    val size: Long,
    val width: Int,
    val height: Int,
    val dateAdded: Long,      // seconds since 1970
    val dateModified: Long,   // seconds since 1970
    val uri: Uri,
) {
    fun toJson(): JSONObject = JSONObject()
        .put("media_id", id.toString())
        .put("filename", name)
        .put("mime_type", mime ?: "image/jpeg")
        .put("size", size)
        .put("width", width)
        .put("height", height)
        .put("date_added", dateAdded)
        .put("date_modified", dateModified)
        .put("content_uri", uri.toString())
}

/**
 * Reads individual photos through Android's MediaStore API. The user never has to pick
 * folders: MediaStore lists every photo the app is allowed to see (all photos, or only
 * the ones the user selected on Android 14+).
 */
object MediaStoreRepo {

    private val collection: Uri
        get() = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q)
            MediaStore.Images.Media.getContentUri(MediaStore.VOLUME_EXTERNAL)
        else MediaStore.Images.Media.EXTERNAL_CONTENT_URI

    fun requiredPermissions(): Array<String> = when {
        Build.VERSION.SDK_INT >= 34 -> arrayOf(
            Manifest.permission.READ_MEDIA_IMAGES,
            Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED,
        )
        Build.VERSION.SDK_INT >= 33 -> arrayOf(Manifest.permission.READ_MEDIA_IMAGES)
        else -> arrayOf(Manifest.permission.READ_EXTERNAL_STORAGE)
    }

    /** "full" = all photos, "partial" = only photos the user selected (Android 14+), "denied". */
    fun permissionStatus(context: Context): String {
        fun granted(p: String) = ContextCompat.checkSelfPermission(context, p) == PackageManager.PERMISSION_GRANTED
        return when {
            Build.VERSION.SDK_INT >= 33 && granted(Manifest.permission.READ_MEDIA_IMAGES) -> "full"
            Build.VERSION.SDK_INT >= 34 && granted(Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED) -> "partial"
            Build.VERSION.SDK_INT < 33 && granted(Manifest.permission.READ_EXTERNAL_STORAGE) -> "full"
            else -> "denied"
        }
    }

    private val projection = arrayOf(
        BaseColumns._ID,
        MediaStore.MediaColumns.DISPLAY_NAME,
        MediaStore.MediaColumns.MIME_TYPE,
        MediaStore.MediaColumns.SIZE,
        MediaStore.MediaColumns.WIDTH,
        MediaStore.MediaColumns.HEIGHT,
        MediaStore.MediaColumns.DATE_ADDED,
        MediaStore.MediaColumns.DATE_MODIFIED,
    )

    /** All permitted photos (newest first), or just the given MediaStore ids. */
    fun query(context: Context, ids: Collection<Long>? = null): List<GalleryPhoto> {
        if (permissionStatus(context) == "denied") return emptyList()
        if (ids != null && ids.isEmpty()) return emptyList()
        val result = ArrayList<GalleryPhoto>()
        val batches: List<List<Long>?> = ids?.toList()?.chunked(500) ?: listOf(null)
        for (batch in batches) {
            val selection = batch?.let { "${BaseColumns._ID} IN (${it.joinToString(",") { "?" }})" }
            val args = batch?.map { it.toString() }?.toTypedArray()
            context.contentResolver.query(
                collection, projection, selection, args,
                "${MediaStore.MediaColumns.DATE_ADDED} DESC",
            )?.use { c ->
                val idCol = c.getColumnIndexOrThrow(BaseColumns._ID)
                val nameCol = c.getColumnIndexOrThrow(MediaStore.MediaColumns.DISPLAY_NAME)
                val mimeCol = c.getColumnIndexOrThrow(MediaStore.MediaColumns.MIME_TYPE)
                val sizeCol = c.getColumnIndexOrThrow(MediaStore.MediaColumns.SIZE)
                val wCol = c.getColumnIndexOrThrow(MediaStore.MediaColumns.WIDTH)
                val hCol = c.getColumnIndexOrThrow(MediaStore.MediaColumns.HEIGHT)
                val addedCol = c.getColumnIndexOrThrow(MediaStore.MediaColumns.DATE_ADDED)
                val modCol = c.getColumnIndexOrThrow(MediaStore.MediaColumns.DATE_MODIFIED)
                while (c.moveToNext()) {
                    val id = c.getLong(idCol)
                    result += GalleryPhoto(
                        id = id,
                        name = c.getString(nameCol) ?: "photo_$id.jpg",
                        mime = c.getString(mimeCol),
                        size = c.getLong(sizeCol),
                        width = c.getInt(wCol),
                        height = c.getInt(hCol),
                        dateAdded = c.getLong(addedCol),
                        dateModified = c.getLong(modCol),
                        uri = ContentUris.withAppendedId(collection, id),
                    )
                }
            }
        }
        return result
    }

    fun count(context: Context): Int {
        if (permissionStatus(context) == "denied") return 0
        return context.contentResolver.query(collection, arrayOf(BaseColumns._ID), null, null, null)
            ?.use { it.count } ?: 0
    }

    fun thumbnailBitmap(context: Context, uri: Uri, size: Int = 256): Bitmap? = try {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            context.contentResolver.loadThumbnail(uri, Size(size, size), null)
        } else {
            val bounds = BitmapFactory.Options().apply { inJustDecodeBounds = true }
            context.contentResolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, bounds) }
            var sample = 1
            while (bounds.outWidth / (sample * 2) >= size && bounds.outHeight / (sample * 2) >= size) sample *= 2
            val opts = BitmapFactory.Options().apply { inSampleSize = sample }
            context.contentResolver.openInputStream(uri)?.use { BitmapFactory.decodeStream(it, null, opts) }
        }
    } catch (e: Exception) {
        null
    }

    /** Small JPEG preview for the PC's "Select Individual Photos" screen. */
    fun thumbnailJpeg(context: Context, uri: Uri): ByteArray? {
        val bmp = thumbnailBitmap(context, uri) ?: return null
        val out = ByteArrayOutputStream()
        bmp.compress(Bitmap.CompressFormat.JPEG, 70, out)
        return out.toByteArray()
    }

    /** SHA-256 and exact byte count of the photo, in one pass over the file. */
    fun sha256AndSize(context: Context, uri: Uri): Pair<String, Long> {
        val digest = MessageDigest.getInstance("SHA-256")
        var total = 0L
        val input = context.contentResolver.openInputStream(uri) ?: throw IOException("Cannot open photo")
        input.use {
            val buf = ByteArray(64 * 1024)
            while (true) {
                val n = it.read(buf)
                if (n < 0) break
                digest.update(buf, 0, n)
                total += n
            }
        }
        return digest.digest().joinToString("") { "%02x".format(it) } to total
    }
}

object Net {
    /** "wifi", "cellular" or "none". Ethernet counts as Wi-Fi (same local network). */
    fun type(context: Context): String {
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val caps = cm.getNetworkCapabilities(cm.activeNetwork) ?: return "none"
        return when {
            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) -> "wifi"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> "wifi"
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> "cellular"
            else -> "none"
        }
    }
}
