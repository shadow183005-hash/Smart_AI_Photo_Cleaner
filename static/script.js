
const photoInput = document.getElementById("photoInput");
const preview = document.getElementById("preview");

let selectedPhotos = [];

photoInput.addEventListener("change", function () {

    selectedPhotos = Array.from(photoInput.files)
        .filter(file => file.type.startsWith("image/"));

    preview.innerHTML = "";

    let totalSize = 0;

    selectedPhotos.forEach(photo => {

        totalSize += photo.size;

        const imageURL = URL.createObjectURL(photo);

        const img = document.createElement("img");
        img.src = imageURL;
        img.alt = photo.name;

        preview.appendChild(img);
    });

    const sizeMB = totalSize / (1024 * 1024);

    document.getElementById("totalPhotos").textContent =
        selectedPhotos.length;

    document.getElementById("storage").textContent =
        sizeMB.toFixed(2) + " MB";

    document.getElementById("storageText").textContent =
        "Selected photos are using " + sizeMB.toFixed(2) + " MB.";

    const percentage = Math.min((sizeMB / 100) * 100, 100);

    document.querySelector(".storage-fill").style.width =
        percentage + "%";

    document.getElementById("duplicates").textContent = "0";
    document.getElementById("blurry").textContent = "0";

    document.getElementById("analysisMessage").textContent =
        selectedPhotos.length + " photos ready for analysis! 💗";
});


document.getElementById("analyzeBtn").addEventListener("click", async function () {

    const message = document.getElementById("analysisMessage");

    if (selectedPhotos.length === 0) {
        message.textContent = "Please upload photos first! 🌸";
        return;
    }

    message.textContent = "Analyzing your photos... ✨";

    const formData = new FormData();

    selectedPhotos.forEach(photo => {
        formData.append("photos", photo);
    });

    try {

        const response = await fetch("/analyze", {
            method: "POST",
            body: formData
        });

        if (!response.ok) {
            throw new Error("Analysis failed");
        }

        const result = await response.json();

const gallery = document.getElementById("similarPhotoResults");

gallery.innerHTML = "";

if (result.similar_matches.length === 0) {

    gallery.textContent = "No similar photo pairs found. 🌸";

} else {

    result.similar_matches.forEach(match => {

        const firstPhoto = selectedPhotos[match.first];
        const secondPhoto = selectedPhotos[match.second];

        if (!firstPhoto || !secondPhoto) return;

        const pair = document.createElement("div");
        pair.className = "similar-pair";

        const firstImage = document.createElement("img");
        firstImage.src = URL.createObjectURL(firstPhoto);
        firstImage.alt = "First similar photo";

        const secondImage = document.createElement("img");
        secondImage.src = URL.createObjectURL(secondPhoto);
        secondImage.alt = "Second similar photo";

        const details = document.createElement("p");
        details.textContent =
            "Matching pair • Difference: " + match.difference;

        pair.appendChild(firstImage);
        pair.appendChild(secondImage);
        pair.appendChild(details);

        gallery.appendChild(pair);
    });

}


        document.getElementById("totalPhotos").textContent =
            result.total;

        document.getElementById("duplicates").textContent =
            result.duplicates;
        document.getElementById("similar").textContent =
    result.similar;

        document.getElementById("blurry").textContent =
            result.blurry;

        document.getElementById("storage").textContent =
            result.storage + " MB";

        document.getElementById("storageText").textContent =
            "Total selected image storage: " +
            result.storage + " MB.";

        message.textContent =
    "✨ Analysis completed! " +
    result.duplicates + " duplicates, " +
    result.similar + " similar pairs, " +
    result.blurry + " blurry photos and " +
    result.large + " large images found.";
    } catch (error) {

        message.textContent =
            "Something went wrong. Please check your Flask server.";

        console.error(error);
    }

});
