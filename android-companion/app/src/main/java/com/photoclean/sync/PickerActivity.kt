package com.photoclean.sync

import android.graphics.Bitmap
import android.os.Bundle
import android.util.LruCache
import android.view.LayoutInflater
import android.view.View
import android.view.ViewGroup
import android.widget.Button
import android.widget.CheckBox
import android.widget.ImageView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import androidx.recyclerview.widget.GridLayoutManager
import androidx.recyclerview.widget.RecyclerView
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/** Pick individual photos on the phone and send just those to the PC. */
class PickerActivity : AppCompatActivity() {

    private val selected = linkedSetOf<Long>()
    private val cache = LruCache<Long, Bitmap>(200)
    private lateinit var btnSend: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_picker)
        val recycler = findViewById<RecyclerView>(R.id.recycler)
        val empty = findViewById<TextView>(R.id.txtEmpty)
        btnSend = findViewById(R.id.btnSend)
        recycler.layoutManager = GridLayoutManager(this, 3)

        btnSend.setOnClickListener {
            SyncService.start(this, "selected", selected.toLongArray())
            Toast.makeText(this, "Sending ${selected.size} photo(s) to your PC…", Toast.LENGTH_LONG).show()
            finish()
        }
        updateButton()

        lifecycleScope.launch {
            val photos = withContext(Dispatchers.IO) { MediaStoreRepo.query(this@PickerActivity) }
            empty.visibility = if (photos.isEmpty()) View.VISIBLE else View.GONE
            recycler.adapter = PhotoAdapter(photos)
        }
    }

    private fun updateButton() {
        btnSend.isEnabled = selected.isNotEmpty()
        btnSend.text = if (selected.isEmpty()) "Select photos to send" else "Send ${selected.size} photo(s) to PC"
    }

    private inner class Holder(view: View) : RecyclerView.ViewHolder(view) {
        val image: ImageView = view.findViewById(R.id.image)
        val check: CheckBox = view.findViewById(R.id.check)
        var job: Job? = null
    }

    private inner class PhotoAdapter(private val items: List<GalleryPhoto>) : RecyclerView.Adapter<Holder>() {
        override fun onCreateViewHolder(parent: ViewGroup, viewType: Int) =
            Holder(LayoutInflater.from(parent.context).inflate(R.layout.item_photo, parent, false))

        override fun getItemCount() = items.size

        override fun onBindViewHolder(holder: Holder, position: Int) {
            val photo = items[position]
            holder.job?.cancel()
            val cached = cache.get(photo.id)
            if (cached != null) {
                holder.image.setImageBitmap(cached)
            } else {
                holder.image.setImageDrawable(null)
                holder.job = lifecycleScope.launch {
                    val bmp = withContext(Dispatchers.IO) {
                        MediaStoreRepo.thumbnailBitmap(this@PickerActivity, photo.uri, 240)
                    }
                    if (bmp != null) {
                        cache.put(photo.id, bmp)
                        holder.image.setImageBitmap(bmp)
                    }
                }
            }
            holder.check.setOnCheckedChangeListener(null)
            holder.check.isChecked = photo.id in selected
            holder.check.setOnCheckedChangeListener { _, checked ->
                if (checked) selected += photo.id else selected -= photo.id
                updateButton()
            }
            holder.itemView.setOnClickListener { holder.check.toggle() }
        }
    }
}
