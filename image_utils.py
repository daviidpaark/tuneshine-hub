import io
import hashlib
from PIL import Image, ImageOps

TUNESHINE_SIZE = (64, 64)
MAX_IMAGE_PIXELS = 40_000_000


def process_image_to_webp(image_data: bytes) -> bytes:
    """
    Decodes an image (JPEG/PNG/WebP), center-crops it to a square and resizes it to 64x64
    using bilinear filtering, and encodes it as lossless WebP.
    """
    with Image.open(io.BytesIO(image_data)) as img:
        if img.width * img.height > MAX_IMAGE_PIXELS:
            raise ValueError(f"image is too large ({img.width}x{img.height})")
        if img.format == "JPEG":
            img.draft("RGB", (TUNESHINE_SIZE[0] * 2, TUNESHINE_SIZE[1] * 2))

        if img.mode in ("RGB", "RGBA", "L", "LA"):
            with ImageOps.fit(img, TUNESHINE_SIZE, method=Image.Resampling.BILINEAR) as resized:
                converted = resized.convert("RGBA") if resized.mode != "RGBA" else resized
                try:
                    output = io.BytesIO()
                    converted.save(output, format="WEBP", lossless=True)
                    return output.getvalue()
                finally:
                    if converted is not resized:
                        converted.close()

        # Palettized and 1-bit modes need RGBA conversion before bilinear resampling
        with img.convert("RGBA") as converted:
            with ImageOps.fit(converted, TUNESHINE_SIZE, method=Image.Resampling.BILINEAR) as resized:
                output = io.BytesIO()
                resized.save(output, format="WEBP", lossless=True)
                return output.getvalue()


def compute_image_hash(data: bytes) -> str:
    """Computes a SHA-256 hash string for deduplicating artwork uploads."""
    return hashlib.sha256(data).hexdigest()
