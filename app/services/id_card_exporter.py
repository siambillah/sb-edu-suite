"""
300 DPI Commercial PVC Print-Shop Exporter for CR80 Student ID Cards.
Generates:
1. Individual 300 DPI PNG images bundled in a ZIP (`20261001_front.png`, `20261001_back.png`)
2. Multi-page CR80 Print-Ready 300 DPI PDF (using Pillow native PDF writer — zero extra deps)

Exact CR80 PVC Dimensions at 300 DPI:
- Portrait  (54mm x 85.6mm):  638 x 1011 px
- Landscape (85.6mm x 54mm): 1011 x 638 px
"""

import io
import os
import zipfile
from PIL import Image, ImageDraw, ImageFont, ImageOps
from app.paths import get_uploads_dir, get_bundle_root
from app.services.qr_generator import _build_matrix


def _hex_to_rgb(hex_color: str, fallback=(13, 59, 102)):
    s = (hex_color or '').strip().lstrip('#')
    if len(s) == 3:
        s = ''.join(c * 2 for c in s)
    if len(s) != 6:
        return fallback
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except ValueError:
        return fallback


def _tint_rgb(rgb, factor=0.88):
    return tuple(min(255, int(c + (255 - c) * factor)) for c in rgb)


def _load_font(size: int, bold: bool = False, card_font: str = ''):
    candidates = []
    fonts_custom_dir = os.path.join(get_bundle_root(), 'app', 'static', 'fonts', 'custom')
    cf = (card_font or '').strip()
    if cf.startswith('custom:'):
        fname = os.path.basename(cf.split(':', 1)[1].strip())
        if fname.lower().endswith(('.ttf', '.otf')):
            base, ext = os.path.splitext(fname)
            if bold:
                for cand_name in (
                    fname.replace('-Regular', '-Bold').replace('_Regular', '_Bold'),
                    f"{base}-Bold{ext}",
                    f"{base}_Bold{ext}",
                    fname,
                ):
                    cp = os.path.join(fonts_custom_dir, cand_name)
                    if os.path.isfile(cp) and cp not in candidates:
                        candidates.append(cp)
            else:
                cp = os.path.join(fonts_custom_dir, fname)
                if os.path.isfile(cp):
                    candidates.append(cp)
    # Default to Bornomala (Regular + Bold) everywhere
    bornomala_pref = (
        ['Bornomala-Bold.ttf', 'Bornomala-Regular.ttf']
        if bold else ['Bornomala-Regular.ttf', 'Bornomala-Bold.ttf']
    )
    for bf in bornomala_pref:
        bp = os.path.join(fonts_custom_dir, bf)
        if os.path.isfile(bp) and bp not in candidates:
            candidates.append(bp)
    if os.name == 'nt':
        win_fonts = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts')
        if bold:
            candidates.extend([
                os.path.join(win_fonts, 'NirmalaB.ttf'),
                os.path.join(win_fonts, 'segoeuib.ttf'),
                os.path.join(win_fonts, 'arialbd.ttf'),
            ])
        else:
            candidates.extend([
                os.path.join(win_fonts, 'Nirmala.ttf'),
                os.path.join(win_fonts, 'segoeui.ttf'),
                os.path.join(win_fonts, 'arial.ttf'),
            ])
    else:
        if bold:
            candidates.extend([
                '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
                '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
            ])
        else:
            candidates.extend([
                '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
                '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf',
            ])

    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
    return ImageFont.load_default()


def _render_qr_image(data: str, pixel_size: int = 180) -> Image.Image:
    matrix = _build_matrix(str(data or 'SB-RESULT-APP'))
    n = len(matrix)
    border = 2
    total = n + border * 2
    scale = max(2, pixel_size // total)
    img_dim = total * scale
    img = Image.new('RGB', (img_dim, img_dim), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val:
                x0 = (c + border) * scale
                y0 = (r + border) * scale
                draw.rectangle([x0, y0, x0 + scale - 1, y0 + scale - 1], fill=(15, 23, 42))
    return img.resize((pixel_size, pixel_size), Image.NEAREST)


def _draw_gender_sketch_avatar(width: int, height: int, gender: str = '') -> Image.Image:
    """Draws a crisp gender-appropriate sketch avatar when a student has no uploaded photo."""
    g = str(gender or '').strip().lower()
    is_female = g in ('female', 'girl', 'f', 'মেয়ে', 'মহিলা')
    is_male = g in ('male', 'boy', 'm', 'ছেলে', 'পুরুষ')
    bg = (252, 231, 243) if is_female else ((224, 242, 254) if is_male else (241, 245, 249))
    img = Image.new('RGB', (width, height), bg)
    d = ImageDraw.Draw(img)
    cx = width // 2

    # Hair back for female
    if is_female:
        d.rounded_rectangle([int(width * 0.2), int(height * 0.14), int(width * 0.8), int(height * 0.72)],
                            radius=int(width * 0.24), fill=(51, 65, 85))
    # Shoulders / uniform
    d.pieslice([int(width * 0.08), int(height * 0.66), int(width * 0.92), int(height * 1.25)],
               180, 360, fill=(255, 255, 255), outline=(51, 65, 85), width=3)
    if is_male:
        d.polygon([(cx - 8, int(height * 0.74)), (cx + 8, int(height * 0.74)),
                   (cx + 12, height), (cx - 12, height)], fill=(29, 78, 216))
    elif is_female:
        d.polygon([(int(width * 0.28), int(height * 0.72)), (int(width * 0.72), int(height * 0.72)),
                   (int(width * 0.78), int(height * 0.92)), (int(width * 0.22), int(height * 0.92))],
                  fill=(199, 210, 254), outline=(79, 70, 229), width=2)
    # Neck
    d.rectangle([cx - int(width * 0.09), int(height * 0.56), cx + int(width * 0.09), int(height * 0.72)],
                fill=(253, 226, 200))
    # Head
    hr = int(min(width, height) * 0.23)
    hy = int(height * 0.40)
    d.ellipse([cx - hr, hy - hr, cx + hr, hy + hr], fill=(254, 233, 214), outline=(51, 65, 85), width=3)
    # Hair top
    d.chord([cx - hr - 2, hy - hr - 6, cx + hr + 2, hy + int(hr * 0.15)], 180, 360, fill=(30, 41, 59))
    # Eyes & smile
    d.ellipse([cx - int(hr * 0.42) - 4, hy - 2, cx - int(hr * 0.42) + 4, hy + 6], fill=(15, 23, 42))
    d.ellipse([cx + int(hr * 0.42) - 4, hy - 2, cx + int(hr * 0.42) + 4, hy + 6], fill=(15, 23, 42))
    d.arc([cx - int(hr * 0.32), hy + int(hr * 0.18), cx + int(hr * 0.32), hy + int(hr * 0.56)],
          15, 165, fill=(51, 65, 85), width=3)
    return img


def _load_student_photo(student, width: int, height: int) -> Image.Image:
    photo = getattr(student, 'photo', None)
    if photo and str(photo).strip() and str(photo).strip() != 'default.png':
        uploads_root = os.path.abspath(get_uploads_dir())
        clean_name = os.path.basename(str(photo).strip())
        fpath = os.path.abspath(os.path.join(uploads_root, clean_name))
        if fpath.startswith(uploads_root + os.sep) and os.path.isfile(fpath):
            try:
                with Image.open(fpath) as im:
                    im = ImageOps.exif_transpose(im).convert('RGB')
                    return ImageOps.fit(im, (width, height), method=Image.LANCZOS)
            except Exception:
                pass
    return _draw_gender_sketch_avatar(width, height, getattr(student, 'gender', ''))


def _load_static_image(rel_path: str, max_w: int, max_h: int):
    if not rel_path:
        return None
    uploads_root = os.path.abspath(get_uploads_dir())
    static_root = os.path.abspath(os.path.join(get_bundle_root(), 'app', 'static'))
    base_name = os.path.basename(str(rel_path).strip())
    rel_clean = str(rel_path).strip().lstrip('/').replace('/', os.sep)
    cand_up = os.path.abspath(os.path.join(uploads_root, base_name))
    cand_st = os.path.abspath(os.path.join(static_root, rel_clean))
    candidates = []
    if cand_up.startswith(uploads_root + os.sep):
        candidates.append(cand_up)
    if cand_st.startswith(static_root + os.sep):
        candidates.append(cand_st)
    for p in candidates:
        if os.path.isfile(p) and not p.lower().endswith('.svg'):
            try:
                with Image.open(p) as im:
                    im = im.convert('RGBA')
                    im.thumbnail((max_w, max_h), Image.LANCZOS)
                    return im
            except Exception:
                continue
    return None


def _draw_centered_text(draw, text, cx, y, font, fill):
    clean = ' '.join(str(text or '').splitlines()).strip()
    bbox = draw.textbbox((0, 0), clean, font=font)
    tw = bbox[2] - bbox[0]
    draw.text((cx - tw // 2, y), clean, font=font, fill=fill)


def _truncate_text(draw, text, font, max_w):
    s = ' '.join(str(text or '').splitlines()).strip()
    if draw.textlength(s, font=font) <= max_w:
        return s
    while len(s) > 3 and draw.textlength(s + '...', font=font) > max_w:
        s = s[:-1]
    return s + '...'


def render_id_card_front(student, setting, opts: dict) -> Image.Image:
    is_land = opts.get('orientation') == 'landscape'
    template = opts.get('template', 'classic')
    accent = _hex_to_rgb(opts.get('card_color', '#0d3b66'))
    accent_soft = _tint_rgb(accent, 0.88)
    gold = (212, 175, 55)

    W, H = (1011, 638) if is_land else (638, 1011)
    img = Image.new('RGB', (W, H), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    is_bn = opts.get('lang') == 'bn'
    cf_opt = opts.get('card_font', '')
    raw_school_name = (setting.school_name_bn if (is_bn and setting and getattr(setting, 'school_name_bn', None)) else (setting.school_name if setting and setting.school_name else 'School Name'))
    school_name = raw_school_name if is_bn else raw_school_name.upper()
    f_school = _load_font(26 if is_land else 24, bold=True, card_font=cf_opt)
    f_badge = _load_font(20, bold=True, card_font=cf_opt)
    f_name = _load_font(34 if is_land else 32, bold=True, card_font=cf_opt)
    f_uid = _load_font(24, bold=True, card_font=cf_opt)
    f_info = _load_font(24 if is_land else 25, bold=False, card_font=cf_opt)
    f_info_b = _load_font(24 if is_land else 25, bold=True, card_font=cf_opt)
    f_small = _load_font(20, bold=True, card_font=cf_opt)

    # Frame header & border styling
    header_h = 128 if is_land else 175
    if template == 'minimal':
        draw.rectangle([0, 0, W, 24], fill=accent)
        draw.line([(28, header_h), (W - 28, header_h)], fill=accent, width=4)
        header_text_color = accent
    elif template == 'wave':
        draw.rectangle([0, 0, W, header_h - 28], fill=accent)
        draw.pieslice([-80, header_h - 90, W + 80, header_h + 45], 0, 180, fill=accent)
        header_text_color = (255, 255, 255)
    elif template == 'royal':
        draw.rectangle([0, 0, W, header_h], fill=accent)
        draw.rectangle([10, 10, W - 11, H - 11], outline=gold, width=5)
        draw.rectangle([20, 20, W - 21, H - 21], outline=accent, width=2)
        header_text_color = (255, 255, 255)
    else:
        draw.rectangle([0, 0, W, header_h], fill=accent)
        header_text_color = (255, 255, 255)

    # Bottom accent bar
    draw.rectangle([0, H - 22, W, H], fill=gold if template == 'royal' else accent)

    # School Logo
    logo = _load_static_image(setting.school_logo if setting else None, 86, 86)
    if logo:
        lx = 34
        ly = (header_h - logo.height) // 2 + (8 if template == 'minimal' else 0)
        bg_pad = Image.new('RGBA', (logo.width + 12, logo.height + 12), (255, 255, 255, 255))
        bg_pad.paste(logo, (6, 6), logo)
        img.paste(bg_pad.convert('RGB'), (lx, ly))

    # School Name & Badge
    title_x = W // 2 + (30 if logo else 0)
    sn_fit = _truncate_text(draw, school_name, f_school, W - (165 if logo else 70))
    _draw_centered_text(draw, sn_fit, title_x, 32 if template == 'minimal' else 26, f_school, header_text_color)

    badge_txt = "STUDENT ID CARD"
    bw = int(draw.textlength(badge_txt, font=f_badge)) + 40
    bx = title_x - bw // 2
    by = 78 if is_land else 96
    draw.rounded_rectangle([bx, by, bx + bw, by + 38], radius=16, fill=(250, 204, 21) if template != 'minimal' else accent)
    _draw_centered_text(draw, badge_txt, title_x, by + 6, f_badge, (15, 23, 42) if template != 'minimal' else (255, 255, 255))

    # Gather rows based on field toggles
    rows = []
    cls_str = student.class_info.name if student.class_info else ''
    if opts.get('show_section', True) and student.section:
        cls_str += f" ({student.section.name})"
    rows.append(("Class", cls_str))
    rows.append(("Roll No", str(student.roll_number)))
    rows.append(("Session", str(student.session_year or '2026')))
    if opts.get('show_blood', True) and student.blood_group:
        rows.append(("Blood", str(student.blood_group)))
    if opts.get('custom_label_1') and opts.get('custom_value_1'):
        rows.append((opts['custom_label_1'], opts['custom_value_1']))
    if opts.get('custom_label_2') and opts.get('custom_value_2'):
        rows.append((opts['custom_label_2'], opts['custom_value_2']))

    if is_land:
        # Landscape body
        pw, ph = 220, 265
        photo_img = _load_student_photo(student, pw, ph)
        px, py = 46, header_h + 38
        draw.rounded_rectangle([px - 5, py - 5, px + pw + 5, py + ph + 5], radius=14, fill=accent)
        img.paste(photo_img, (px, py))

        uid_txt = f"ID: {student.student_uid or 'N/A'}"
        draw.rounded_rectangle([px, py + ph + 16, px + pw, py + ph + 62], radius=10, fill=accent_soft, outline=accent, width=2)
        _draw_centered_text(draw, uid_txt, px + pw // 2, py + ph + 24, f_uid, accent)

        rx = px + pw + 44
        ry = header_h + 34
        st_name = _truncate_text(draw, (student.name_en or '').upper(), f_name, W - rx - 34)
        draw.text((rx, ry), st_name, font=f_name, fill=accent)
        draw.line([(rx, ry + 48), (W - 40, ry + 48)], fill=accent_soft, width=3)

        iy = ry + 64
        for lbl, val in rows[:6]:
            draw.text((rx, iy), f"{lbl}", font=f_info_b, fill=(71, 85, 105))
            v_color = (220, 38, 38) if lbl == 'Blood' else (15, 23, 42)
            v_fit = _truncate_text(draw, f": {val}", f_info, W - (rx + 150) - 34)
            draw.text((rx + 150, iy), v_fit, font=f_info_b, fill=v_color)
            iy += 42

        # Principal Signature bottom-right
        sig = _load_static_image(setting.principal_signature if setting else None, 170, 56)
        sx = W - 220
        sy = H - 102
        if sig:
            img.paste(sig, (sx + (180 - sig.width) // 2, sy - sig.height + 16), sig)
        draw.line([(sx, sy + 20), (sx + 180, sy + 20)], fill=(15, 23, 42), width=2)
        _draw_centered_text(draw, "Headmaster", sx + 90, sy + 26, f_small, (15, 23, 42))
    else:
        # Portrait body
        pw, ph = 240, 280
        photo_img = _load_student_photo(student, pw, ph)
        px = (W - pw) // 2
        py = header_h + 26
        draw.rounded_rectangle([px - 6, py - 6, px + pw + 6, py + ph + 6], radius=16, fill=accent)
        img.paste(photo_img, (px, py))

        ny = py + ph + 24
        st_name = _truncate_text(draw, (student.name_en or '').upper(), f_name, W - 56)
        _draw_centered_text(draw, st_name, W // 2, ny, f_name, accent)

        uid_txt = f"ID: {student.student_uid or 'N/A'}"
        uw = int(draw.textlength(uid_txt, font=f_uid)) + 52
        ux = (W - uw) // 2
        uy = ny + 50
        draw.rounded_rectangle([ux, uy, ux + uw, uy + 46], radius=12, fill=accent_soft, outline=accent, width=2)
        _draw_centered_text(draw, uid_txt, W // 2, uy + 8, f_uid, accent)

        iy = uy + 68
        for lbl, val in rows[:6]:
            draw.text((54, iy), f"{lbl}", font=f_info_b, fill=(71, 85, 105))
            v_color = (220, 38, 38) if lbl == 'Blood' else (15, 23, 42)
            v_fit = _truncate_text(draw, f": {val}", f_info_b, W - 260)
            draw.text((210, iy), v_fit, font=f_info_b, fill=v_color)
            iy += 42

        sig = _load_static_image(setting.principal_signature if setting else None, 170, 56)
        sx = W - 225
        sy = H - 108
        if sig:
            img.paste(sig, (sx + (180 - sig.width) // 2, sy - sig.height + 16), sig)
        draw.line([(sx, sy + 20), (sx + 180, sy + 20)], fill=(15, 23, 42), width=2)
        _draw_centered_text(draw, "Headmaster", sx + 90, sy + 26, f_small, (15, 23, 42))

    # Trial Watermark if unlicensed
    if opts.get('is_trial'):
        f_wm = _load_font(42, bold=True)
        _draw_centered_text(draw, "TRIAL / DEMO", W // 2, H // 2 - 20, f_wm, (220, 38, 38))

    return img


def render_id_card_back(student, setting, opts: dict, verify_url: str = '') -> Image.Image:
    is_land = opts.get('orientation') == 'landscape'
    accent = _hex_to_rgb(opts.get('card_color', '#0d3b66'))
    W, H = (1011, 638) if is_land else (638, 1011)
    img = Image.new('RGB', (W, H), (255, 255, 255))
    draw = ImageDraw.Draw(img)

    is_bn = opts.get('lang') == 'bn'
    cf_opt = opts.get('card_font', '')
    raw_school_name = (setting.school_name_bn if (is_bn and setting and getattr(setting, 'school_name_bn', None)) else (setting.school_name if setting and setting.school_name else 'School Name'))
    school_name = raw_school_name if is_bn else raw_school_name.upper()
    school_addr = (setting.school_address_bn if (is_bn and setting and getattr(setting, 'school_address_bn', None)) else (setting.school_address if setting and setting.school_address else 'School Office'))

    f_hdr = _load_font(24, bold=True, card_font=cf_opt)
    f_row_b = _load_font(23, bold=True, card_font=cf_opt)
    f_row = _load_font(23, bold=False, card_font=cf_opt)
    f_small = _load_font(19, bold=False, card_font=cf_opt)

    draw.rectangle([0, 0, W, 88], fill=accent)
    _draw_centered_text(draw, _truncate_text(draw, school_name, f_hdr, W - 40), W // 2, 28, f_hdr, (255, 255, 255))

    rows = []
    if opts.get('show_parents', True):
        rows.append(("Father", student.father_name or 'N/A'))
        rows.append(("Mother", student.mother_name or 'N/A'))
    if opts.get('show_phone', True):
        rows.append(("Phone", student.guardian_phone or student.phone or 'N/A'))
    if opts.get('show_dob', True) and student.dob:
        rows.append(("DOB", student.dob))
    if opts.get('show_address', True) and student.address:
        rows.append(("Address", student.address))
    valid_thru = opts.get('valid_thru') or f"31 Dec {student.session_year or '2026'}"
    rows.append(("Valid Thru", valid_thru))

    if is_land:
        iy = 126
        max_w = W - 340
        for lbl, val in rows[:6]:
            line = _truncate_text(draw, f"{lbl}: {val}", f_row, max_w)
            draw.text((44, iy), line, font=f_row, fill=(15, 23, 42))
            iy += 48
        if opts.get('show_qr', True) and verify_url:
            qr_img = _render_qr_image(verify_url, 210)
            qx, qy = W - 260, 145
            draw.rectangle([qx - 6, qy - 6, qx + 216, qy + 216], outline=(203, 213, 225), width=2)
            img.paste(qr_img, (qx, qy))
            _draw_centered_text(draw, "Scan to Verify", qx + 105, qy + 224, f_small, (100, 116, 139))
    else:
        iy = 130
        for lbl, val in rows[:7]:
            draw.text((44, iy), f"{lbl}:", font=f_row_b, fill=(51, 65, 85))
            v_fit = _truncate_text(draw, str(val), f_row, W - 220)
            draw.text((185, iy), v_fit, font=f_row, fill=(15, 23, 42))
            iy += 54

        if opts.get('show_qr', True) and verify_url:
            qr_img = _render_qr_image(verify_url, 220)
            qx = (W - 220) // 2
            qy = H - 395
            draw.rectangle([qx - 6, qy - 6, qx + 226, qy + 226], outline=(203, 213, 225), width=2)
            img.paste(qr_img, (qx, qy))
            _draw_centered_text(draw, "Scan to Verify Result & ID", W // 2, qy + 234, f_small, (100, 116, 139))

    # Footer
    draw.rectangle([0, H - 110, W, H - 22], fill=(248, 250, 252))
    draw.line([(0, H - 110), (W, H - 110)], fill=(203, 213, 225), width=2)
    _draw_centered_text(draw, "If found, please return to:", W // 2, H - 96, f_small, (51, 65, 85))
    _draw_centered_text(draw, _truncate_text(draw, school_addr, f_small, W - 40), W // 2, H - 64, f_small, (15, 23, 42))
    draw.rectangle([0, H - 22, W, H], fill=accent)

    return img


def build_id_cards_png_zip(students, setting, opts: dict, verify_url_builder) -> io.BytesIO:
    """Exports 300 DPI Front (+ Back) PNG files in a ZIP ready for PVC card print shops."""
    buf = io.BytesIO()
    include_back = opts.get('side_mode', 'both') == 'both'
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for st in students:
            uid = st.student_uid or f"roll_{st.roll_number}"
            front = render_id_card_front(st, setting, opts)
            fb = io.BytesIO()
            front.save(fb, format='PNG', dpi=(300, 300))
            zf.writestr(f"{uid}_front.png", fb.getvalue())

            if include_back:
                vurl = verify_url_builder(st)
                back = render_id_card_back(st, setting, opts, verify_url=vurl)
                bb = io.BytesIO()
                back.save(bb, format='PNG', dpi=(300, 300))
                zf.writestr(f"{uid}_back.png", bb.getvalue())
    buf.seek(0)
    return buf


def build_id_cards_cr80_pdf(students, setting, opts: dict, verify_url_builder) -> io.BytesIO:
    """Exports an exact CR80-sized 300 DPI multi-page PDF ready for PVC card printers."""
    include_back = opts.get('side_mode', 'both') == 'both'
    pages = []
    for st in students:
        pages.append(render_id_card_front(st, setting, opts))
        if include_back:
            pages.append(render_id_card_back(st, setting, opts, verify_url=verify_url_builder(st)))

    buf = io.BytesIO()
    if pages:
        pages[0].save(buf, format='PDF', resolution=300.0, save_all=True, append_images=pages[1:])
    buf.seek(0)
    return buf
