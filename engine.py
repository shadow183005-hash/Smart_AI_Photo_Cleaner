"""
Photo analysis engine.

These are the app's original algorithms, moved out of app.py so that both the
upload page (/analyze) and the new Smart Gallery Sync scanner use the same code:

  * get_phash()        – DCT perceptual hash (unchanged from app.py)
  * compare_hashes()   – Hamming distance between two hashes (unchanged; an
                         optional `axis` lets it compare one hash with many)
  * Laplacian variance – blur detection (same OpenCV call as before)

Added for the gallery scanner:
  * SHA-256 exact-duplicate hashing (replaces MD5 – same idea, stronger hash)
  * brightness, contrast and resolution measurements
  * a SQLite hash cache: a file whose SHA-256 was analysed before is never
    decoded again
"""
import hashlib

import cv2
import numpy as np

import database

ENGINE_VERSION = 1


# ------------------------------------------------------------------ original algorithms
# Create a perceptual hash for an image
def get_phash(image):
    resized = cv2.resize(image, (32, 32))
    dct = cv2.dct(np.float32(resized))
    low_frequency = dct[:8, :8]
    median = np.median(low_frequency[1:, 1:])
    hash_bits = low_frequency > median
    return hash_bits.flatten()


# Compare two image hashes (axis=1 compares one hash against a matrix of hashes)
def compare_hashes(hash1, hash2, axis=None):
    return np.count_nonzero(hash1 != hash2, axis=axis)


def blur_variance(gray_image):
    return float(cv2.Laplacian(gray_image, cv2.CV_64F).var())


# ------------------------------------------------------------------ helpers
def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path, chunk=1024 * 1024):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def phash_to_hex(bits):
    value = 0
    for b in bits:
        value = (value << 1) | int(bool(b))
    return f"{value:016x}"


def hex_to_phash(hex_str):
    value = int(hex_str, 16)
    return np.array([(value >> (63 - i)) & 1 for i in range(64)], dtype=bool)


def decode_gray(image_bytes):
    array = np.frombuffer(image_bytes, np.uint8)
    return cv2.imdecode(array, cv2.IMREAD_GRAYSCALE)


# ------------------------------------------------------------------ analysis
def analyze_bytes(image_bytes):
    """Full analysis of one image. Returns None if the bytes are not a decodable image."""
    gray = decode_gray(image_bytes)
    if gray is None:
        return None
    height, width = gray.shape[:2]
    return {
        "phash": phash_to_hex(get_phash(gray)),
        "blur_variance": blur_variance(gray),
        "brightness": float(gray.mean()),
        "contrast": float(gray.std()),
        "width": int(width),
        "height": int(height),
        "size_bytes": len(image_bytes),
    }


def analyze_with_cache(image_bytes, sha256=None):
    """
    Analyse an image, using the SQLite hash cache.
    Returns (sha256, analysis_dict_or_None, cache_hit).
    """
    sha256 = sha256 or sha256_bytes(image_bytes)
    cached = database.query_one(
        "SELECT * FROM photo_analysis WHERE sha256 = ? AND engine_version = ?", (sha256, ENGINE_VERSION))
    if cached:
        return sha256, cached, True
    result = analyze_bytes(image_bytes)
    if result is None:
        return sha256, None, False
    with database.transaction() as db:
        db.execute(
            "INSERT OR REPLACE INTO photo_analysis (sha256, phash, blur_variance, brightness, contrast, "
            "width, height, size_bytes, engine_version, analyzed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (sha256, result["phash"], result["blur_variance"], result["brightness"], result["contrast"],
             result["width"], result["height"], result["size_bytes"], ENGINE_VERSION, database.now_iso()))
    return sha256, dict(result, sha256=sha256), False


def quality_flags(analysis, settings):
    """Turn raw measurements into yes/no quality flags using the user's scan settings."""
    megapixels = (analysis["width"] * analysis["height"]) / 1_000_000
    return {
        "is_blurry": analysis["blur_variance"] < float(settings["blur_threshold"]),
        "is_dark": analysis["brightness"] < float(settings["dark_threshold"]),
        "is_bright": analysis["brightness"] > float(settings["bright_threshold"]),
        "is_low_contrast": analysis["contrast"] < float(settings["low_contrast_threshold"]),
        "is_low_res": megapixels < float(settings["min_megapixels"]),
        "is_large": analysis["size_bytes"] > float(settings["large_file_mb"]) * 1024 * 1024,
    }


def find_similar(target_hex, candidates, threshold):
    """
    candidates: list of (photo_id, phash_hex). Returns [(photo_id, distance)] within threshold,
    using compare_hashes on all candidates at once.
    """
    if not candidates:
        return []
    target = hex_to_phash(target_hex)
    matrix = np.array([hex_to_phash(h) for _, h in candidates])
    distances = compare_hashes(matrix, target, axis=1)
    return [(candidates[i][0], int(d)) for i, d in enumerate(distances) if d <= threshold]
