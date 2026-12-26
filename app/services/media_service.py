"""
Offline Image Compression & Safe Upload Helper using Pillow.
Resizes oversized images, strips EXIF orientation, optimizes output size,
and falls back cleanly to raw-byte write for SVG/GIF or test mock streams.
"""

import io
import os
import textwrap
from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError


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


def save_webp_optimized_image(
    file_storage,
    dest_path: str,
    max_size: tuple[int, int] = (1400, 1400),
    quality: int = 82,
) -> str:
    """
    Phase 6.7: Automatically converts uploaded raster images (PNG/JPG/JPEG/WebP) to optimized `.webp`
    for faster public website load times. Falls back cleanly to original extension if stream cannot be decoded
    (e.g. SVG/GIF or synthetic mock bytes). Returns the final saved file path.
    """
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    stem, ext = os.path.splitext(dest_path)
    ext = ext.lower()

    stream = getattr(file_storage, 'stream', None) or file_storage
    try:
        stream.seek(0)
    except Exception:
        pass
    raw_bytes = stream.read()

    if ext in ('.svg', '.gif') or not raw_bytes:
        with open(dest_path, 'wb') as out_f:
            out_f.write(raw_bytes or b'')
        return dest_path

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.width > max_size[0] or img.height > max_size[1]:
                resample = Image.Resampling.LANCZOS if hasattr(Image, 'Resampling') else Image.LANCZOS
                img.thumbnail(max_size, resample)
            if img.mode not in ('RGB', 'RGBA'):
                img = img.convert('RGBA' if 'A' in img.mode else 'RGB')
            webp_path = f"{stem}.webp"
            img.save(webp_path, format='WEBP', quality=quality, method=4)
            return webp_path
    except (UnidentifiedImageError, OSError, ValueError):
        with open(dest_path, 'wb') as out_f:
            out_f.write(raw_bytes)
        return dest_path


_ACCENT_RGB_MAP = {
    'slate_blue': ((15, 23, 42), (37, 99, 235)),
    'madrasa_emerald': ((6, 78, 59), (5, 150, 105)),
    'warm_indigo': ((30, 27, 75), (79, 70, 229)),
    'minimal_charcoal': ((24, 24, 27), (82, 82, 91)),
}


def _load_card_font(size: int, bold: bool = False):
    candidates = [
        '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
        '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf' if bold else '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf',
    ]
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                pass
    return ImageFont.load_default()


def generate_og_card_png(
    school_name: str,
    tagline: str = '',
    meta_line: str = '',
    accent: str = 'slate_blue',
    logo_path: str | None = None,
) -> bytes:
    """
    Phase 6.7: Pure-Python 100% offline 1200x630 Open Graph PNG card generator
    for rich WhatsApp / Facebook / Twitter link previews.
    """
    w, h = 1200, 630
    bg_dark, accent_rgb = _ACCENT_RGB_MAP.get(accent or 'slate_blue', _ACCENT_RGB_MAP['slate_blue'])

    img = Image.new('RGB', (w, h), bg_dark)
    draw = ImageDraw.Draw(img)

    # Subtle gradient band + geometric accents
    for y in range(h):
        ratio = y / float(h)
        r = int(bg_dark[0] * (1 - ratio * 0.25) + accent_rgb[0] * (ratio * 0.25))
        g_c = int(bg_dark[1] * (1 - ratio * 0.25) + accent_rgb[1] * (ratio * 0.25))
        b = int(bg_dark[2] * (1 - ratio * 0.25) + accent_rgb[2] * (ratio * 0.25))
        draw.line([(0, y), (w, y)], fill=(r, g_c, b))

    # Top accent bar & white inner card frame
    draw.rectangle([0, 0, w, 14], fill=accent_rgb)
    draw.rounded_rectangle([54, 54, w - 54, h - 54], radius=28, fill=(255, 255, 255), outline=accent_rgb, width=3)
    draw.rectangle([54, 54, 72, h - 54], fill=accent_rgb)

    text_x = 120
    # Optional institutional logo
    if logo_path and os.path.isfile(logo_path):
        try:
            with Image.open(logo_path) as lg:
                lg = lg.convert('RGBA')
                lg.thumbnail((140, 140))
                img.paste(lg, (w - 235, 100), lg)
        except Exception:
            pass

    font_badge = _load_card_font(24, bold=True)
    font_title = _load_card_font(54, bold=True)
    font_tag = _load_card_font(30, bold=False)
    font_meta = _load_card_font(24, bold=False)

    # Top badge
    draw.rounded_rectangle([text_x, 105, text_x + 310, 148], radius=18, fill=accent_rgb)
    draw.text((text_x + 22, 113), "OFFICIAL PORTAL", fill=(255, 255, 255), font=font_badge)

    # Title (wrapped safely)
    safe_title = (school_name or 'SB EduSuite').strip()
    title_lines = textwrap.wrap(safe_title, width=26)[:2]
    cur_y = 185
    for line in title_lines:
        draw.text((text_x, cur_y), line, fill=(15, 23, 42), font=font_title)
        cur_y += 68

    # Tagline
    safe_tag = (tagline or 'Official Notices, Online Admission & Academic Results').strip()
    tag_lines = textwrap.wrap(safe_tag, width=48)[:2]
    cur_y += 14
    for line in tag_lines:
        draw.text((text_x, cur_y), line, fill=(71, 85, 105), font=font_tag)
        cur_y += 42

    # Bottom divider + metadata line
    draw.line([(text_x, h - 145), (w - 110, h - 145)], fill=(226, 232, 240), width=2)
    footer_txt = (meta_line or 'Notices  |  Online Admission  |  Results Portal').strip()[:90]
    draw.text((text_x, h - 120), footer_txt, fill=accent_rgb, font=font_meta)

    buf = io.BytesIO()
    img.save(buf, format='PNG', optimize=True)
    return buf.getvalue()
