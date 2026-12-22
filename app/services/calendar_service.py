"""
Pure-Python 100%-Offline Calendar Date Converters for SB EduSuite:
- Revised Bangla Academy Calendar (Bangabda)
- Tabular Islamic / Hijri Calendar
- Bilingual (English + Bengali) Header Date Formatting
"""

from datetime import date

_BN_DIGITS = str.maketrans('0123456789', '০১২৩৪৫৬৭৮৯')

BANGLA_MONTHS = (
    'বৈশাখ', 'জ্যৈষ্ঠ', 'আষাঢ়', 'শ্রাবণ', 'ভাদ্র', 'আশ্বিন',
    'কার্তিক', 'অগ্রহায়ণ', 'পৌষ', 'মাঘ', 'ফাল্গুন', 'চৈত্র',
)

BANGLA_MONTHS_EN = (
    'Boishakh', 'Joishtho', 'Asharh', 'Srabon', 'Bhadro', 'Ashwin',
    'Kartik', 'Ograhayon', 'Poush', 'Magh', 'Falgun', 'Chaitra',
)

BANGLA_WEEKDAYS = (
    'সোমবার', 'মঙ্গলবার', 'বুধবার', 'বৃহস্পতিবার', 'শুক্রবার', 'শনিবার', 'রবিবার',
)

GREGORIAN_MONTHS_BN = (
    'জানুয়ারি', 'ফেব্রুয়ারি', 'মার্চ', 'এপ্রিল', 'মে', 'জুন',
    'জুলাই', 'আগস্ট', 'সেপ্টেম্বর', 'অক্টোবর', 'নভেম্বর', 'ডিসেম্বর',
)

HIJRI_MONTHS_EN = (
    'Muharram', 'Safar', "Rabi' al-Awwal", "Rabi' al-Thani",
    'Jumada al-Awwal', 'Jumada al-Thani', 'Rajab', "Sha'ban",
    'Ramadan', 'Shawwal', "Dhu al-Qi'dah", 'Dhu al-Hijjah',
)

HIJRI_MONTHS_BN = (
    'মুহররম', 'সফর', 'রবিউল আউয়াল', 'রবিউস সানি',
    'জমাদিউল আউয়াল', 'জমাদিউস সানি', 'রজব', 'শাবান',
    'রমজান', 'শাওয়াল', 'জিলকদ', 'জিলহজ',
)


def to_bn_digits(value) -> str:
    return str(value).translate(_BN_DIGITS)


def _is_leap_year(year: int) -> bool:
    return (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0)


def get_bangla_date(dt: date | None = None) -> dict:
    """
    Converts a Gregorian date to the Revised Bangla Academy calendar:
    - Boishakh 1 = April 14
    - Months 1–6 = 31 days; Months 7–10 = 30 days
    - Falgun (Month 11) = 30 days if the Gregorian year containing its February is a leap year, else 29
    - Chaitra (Month 12) = 30 days
    - Bangla year = g_year - 593 on/after April 14, else g_year - 594
    """
    if dt is None:
        dt = date.today()

    if (dt.month, dt.day) >= (4, 14):
        start_g_year = dt.year
        bn_year = dt.year - 593
    else:
        start_g_year = dt.year - 1
        bn_year = dt.year - 594

    days_since = (dt - date(start_g_year, 4, 14)).days
    falgun_days = 30 if _is_leap_year(start_g_year + 1) else 29
    month_lengths = (31, 31, 31, 31, 31, 31, 30, 30, 30, 30, falgun_days, 30)

    rem = days_since
    month_idx = 0
    for idx, m_len in enumerate(month_lengths):
        if rem < m_len:
            month_idx = idx
            break
        rem -= m_len
    bn_day = rem + 1

    month_bn = BANGLA_MONTHS[month_idx]
    month_en = BANGLA_MONTHS_EN[month_idx]
    weekday_bn = BANGLA_WEEKDAYS[dt.weekday()]
    formatted_bn = f"{to_bn_digits(bn_day)} {month_bn} {to_bn_digits(bn_year)} বঙ্গাব্দ"
    formatted_en = f"{bn_day} {month_en} {bn_year}"

    return {
        'year': bn_year,
        'month': month_idx + 1,
        'day': bn_day,
        'month_bn': month_bn,
        'month_en': month_en,
        'weekday_bn': weekday_bn,
        'formatted_bn': formatted_bn,
        'formatted_en': formatted_en,
    }


def _gregorian_to_jdn(year: int, month: int, day: int) -> int:
    a = (14 - month) // 12
    y = year + 4800 - a
    m = month + 12 * a - 3
    return day + ((153 * m + 2) // 5) + 365 * y + (y // 4) - (y // 100) + (y // 400) - 32045


def get_hijri_date(dt: date | None = None) -> dict:
    """
    Pure-Python Tabular Islamic/Hijri civil date converter with English & Bengali formatting.
    """
    if dt is None:
        dt = date.today()

    jdn = _gregorian_to_jdn(dt.year, dt.month, dt.day)
    l = jdn - 1948440 + 10632
    n = (l - 1) // 10631
    l = l - 10631 * n + 354
    j = ((10985 - l) // 5316) * ((50 * l) // 17719) + (l // 5670) * ((43 * l) // 15238)
    l = l - ((30 - j) // 15) * ((17719 * j) // 50) - (j // 16) * ((15238 * j) // 43) + 29
    h_month = (24 * l) // 709
    h_day = l - (709 * h_month) // 24
    h_year = 30 * n + j - 30

    m_idx = max(0, min(11, h_month - 1))
    month_en = HIJRI_MONTHS_EN[m_idx]
    month_bn = HIJRI_MONTHS_BN[m_idx]

    return {
        'year': h_year,
        'month': h_month,
        'day': h_day,
        'month_en': month_en,
        'month_bn': month_bn,
        'formatted_en': f"{h_day} {month_en} {h_year} AH",
        'formatted_bn': f"{to_bn_digits(h_day)} {month_bn} {to_bn_digits(h_year)} হিজরি",
    }


def get_header_calendar_dates(dt: date | None = None) -> dict:
    """Returns formatted Gregorian, Bangla (Bangabda), and Hijri dates for website headers."""
    if dt is None:
        dt = date.today()

    bangla = get_bangla_date(dt)
    hijri = get_hijri_date(dt)

    en_gregorian = dt.strftime('%a, %d %b %Y')
    bn_gregorian = (
        f"{BANGLA_WEEKDAYS[dt.weekday()]}, "
        f"{to_bn_digits(dt.day)} {GREGORIAN_MONTHS_BN[dt.month - 1]} {to_bn_digits(dt.year)}"
    )

    return {
        'en_gregorian': en_gregorian,
        'bn_gregorian': bn_gregorian,
        'bn_bangabda': bangla['formatted_bn'],
        'en_hijri': hijri['formatted_en'],
        'bn_hijri': hijri['formatted_bn'],
        'bangla': bangla,
        'hijri': hijri,
    }
