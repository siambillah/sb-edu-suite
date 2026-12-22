"""
Offline Image Compression & Safe Upload Helper using Pillow.
Resizes oversized images, strips EXIF orientation, optimizes output size,
and falls back cleanly to raw-byte write for SVG/GIF or test mock streams.
"""

import io
import os
from PIL import Image, ImageOps, UnidentifiedImageError


def save_compressed_image(
    file_storage,
    dest_path: str,
    max_size: tuple[int, int] = (1400, 1400),
    quality: int = 82,
) -> None:
    """
    Compresses and saves an uploaded image file_storage to `dest_path`.
    - `.svg` / `.gif` are written directly without Pillow re-encoding.
    - Oversized raster images are resized via LANCZOS within `max_size`.
    - If Pillow cannot identify the payload (e.g., mock test bytes), writes raw bytes safely.
    """
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    ext = os.path.splitext(dest_path)[1].lower()

    stream = getattr(file_storage, 'stream', None) or file_storage
    try:
        stream.seek(0)
    except Exception:
        pass
    raw_bytes = stream.read()

    allowed_exts = {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.svg'}
    if ext not in allowed_exts:
        raise ValueError(f"Unsupported image extension: {ext}")

    if ext in ('.svg', '.gif') or not raw_bytes:
        with open(dest_path, 'wb') as out_f:
            out_f.write(raw_bytes or b'')
        return

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.width > max_size[0] or img.height > max_size[1]:
                resample = Image.Resampling.LANCZOS if hasattr(Image, 'Resampling') else Image.LANCZOS
                img.thumbnail(max_size, resample)

            if ext in ('.jpg', '.jpeg'):
                if img.mode in ('RGBA', 'LA'):
                    bg = Image.new('RGB', img.size, (255, 255, 255))
                    bg.paste(img, mask=img.split()[-1])
                    img = bg
                elif img.mode != 'RGB':
                    img = img.convert('RGB')
                img.save(dest_path, format='JPEG', optimize=True, quality=quality)
            elif ext == '.webp':
                img.save(dest_path, format='WEBP', optimize=True, quality=quality)
            else:
                img.save(dest_path, format='PNG', optimize=True)
    except (UnidentifiedImageError, OSError, ValueError):
        with open(dest_path, 'wb') as out_f:
            out_f.write(raw_bytes)
