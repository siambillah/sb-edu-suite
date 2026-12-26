"""
WhatsApp & SMS Result Sharing + Receipt Amount-to-Words Helpers.
"""

import re
from urllib.parse import quote


def normalize_bd_phone(phone_raw: str) -> str:
    """Converts local Bangladesh phone (017XXXXXXXX) to WhatsApp international format (88017XXXXXXXX)."""
    if not phone_raw:
        return ""
    digits = re.sub(r"\D+", "", str(phone_raw))
    if not digits:
        return ""
    if digits.startswith("880") and len(digits) == 13:
        return digits
    if digits.startswith("0") and len(digits) == 11:
        return "88" + digits
    if len(digits) == 10 and digits.startswith("1"):
        return "880" + digits
    return digits


def build_result_share_message(
    school_name: str,
    student_name: str,
    student_uid: str,
    class_name: str,
    roll_number: str,
    exam_name: str,
    total_obtained,
    full_marks,
    gpa,
    grade: str,
    position: str = "",
    verify_url: str = "",
) -> str:
    """Builds a clean, readable result message suitable for WhatsApp and SMS."""
    lines = [
        f"*{school_name}*",
        f"Academic Result ({exam_name})",
        f"Student: {student_name}",
        f"ID: {student_uid or 'N/A'} | Class: {class_name} | Roll: {roll_number}",
        f"Total Marks: {total_obtained}/{full_marks}",
        f"GPA: {gpa:.2f} | Grade: {grade}" if isinstance(gpa, (int, float)) else f"GPA: {gpa} | Grade: {grade}",
    ]
    if position and position != "-":
        lines.append(f"Merit Position: {position}")
    if verify_url:
        lines.append(f"Verify Online: {verify_url}")
    return "\n".join(lines)


def build_whatsapp_url(phone_raw: str, message: str) -> str:
    """Returns a clickable WhatsApp share link (wa.me)."""
    phone = normalize_bd_phone(phone_raw)
    encoded = quote(message or "")
    if phone:
        return f"https://wa.me/{phone}?text={encoded}"
    return f"https://wa.me/?text={encoded}"


def amount_to_words(amount) -> str:
    """Converts numeric Taka amount into English words for printable money receipts."""
    import math
    try:
        val = float(amount or 0)
        if not math.isfinite(val):
            return "Zero Taka Only"
        n = int(round(val))
    except (ValueError, TypeError, OverflowError):
        return "Zero Taka Only"

    if n <= 0:
        return "Zero Taka Only"

    ones = [
        "", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine",
        "Ten", "Eleven", "Twelve", "Thirteen", "Fourteen", "Fifteen", "Sixteen",
        "Seventeen", "Eighteen", "Nineteen"
    ]
    tens = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]

    def under_1000(num):
        res = []
        if num >= 100:
            res.append(ones[num // 100] + " Hundred")
            num %= 100
        if num >= 20:
            w = tens[num // 10]
            if num % 10:
                w += " " + ones[num % 10]
            res.append(w)
        elif num > 0:
            res.append(ones[num])
        return " ".join(res)

    def convert_indian(num):
        parts = []
        crore = num // 10000000
        num %= 10000000
        lakh = num // 100000
        num %= 100000
        thousand = num // 1000
        num %= 1000
        if crore:
            parts.append((convert_indian(crore) if crore >= 1000 else under_1000(crore)) + " Crore")
        if lakh:
            parts.append(under_1000(lakh) + " Lakh")
        if thousand:
            parts.append(under_1000(thousand) + " Thousand")
        if num:
            parts.append(under_1000(num))
        return " ".join(parts)

    return convert_indian(n) + " Taka Only"
