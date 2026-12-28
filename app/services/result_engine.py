# app/services/result_engine.py


def format_ordinal(n):
    """
    র‍্যাঙ্ক বা পজিশনকে ২০২৫ এক্সেল শিটের মতো 1st, 2nd, 3rd, 4th ফরম্যাটে রূপান্তর করে।
    """
    if not n or n <= 0:
        return "-"
    n = int(n)
    if 11 <= (n % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def format_ordinal_bn(n):
    """র‍্যাঙ্ক বা মেধাস্থানকে বাংলায় রূপান্তর করে (যেমন: ১ম (প্রথম), ২য় (দ্বিতীয়), ৬ষ্ঠ, ১১তম)।"""
    if not n or n <= 0:
        return "-"
    n = int(n)
    bn_digits = str(n).translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))
    words = {
        1: "১ম (প্রথম)",
        2: "২য় (দ্বিতীয়)",
        3: "৩য় (তৃতীয়)",
        4: "৪র্থ (চতুর্থ)",
        5: "৫ম (পঞ্চম)",
        6: "৬ষ্ঠ (ষষ্ঠ)",
        7: "৭ম (সপ্তম)",
        8: "৮ম (অষ্টম)",
        9: "৯ম (নবম)",
        10: "১০ম (দশম)",
    }
    if n in words:
        return words[n]
    return f"{bn_digits}তম"


def grade_from_gpa(gpa):
    """GPA পয়েন্ট থেকে লেটার গ্রেড বের করার ফাংশন।"""
    if gpa >= 5.0:
        return 'A+'
    elif gpa >= 4.0:
        return 'A'
    elif gpa >= 3.5:
        return 'A-'
    elif gpa >= 3.0:
        return 'B'
    elif gpa >= 2.0:
        return 'C'
    elif gpa >= 1.0:
        return 'D'
    else:
        return 'F'


def calculate_gpa(marks_percentage, full_marks=100, raw_obtained=None):
    """
    মার্কস পার্সেন্টেজ থেকে গ্রেড এবং পয়েন্ট (GPA) বের করার ফাংশন।
    ২০২৫ ডাটার নিয়ম অনুযায়ী:
    - ১০০ নম্বরের বিষয়ে: 80->5, 70->4, 60->3.5, 50->3, 40->2, 33->1
    - ৫০ নম্বরের বিষয়ে: 40(80%)->5, 35(70%)->4, 30(60%)->3.5, 25(50%)->3, 20(40%)->2, 18(36%)->1
    """
    pass_threshold = 36.0 if full_marks == 50 else 33.0
    if marks_percentage >= 80:
        return {'grade': 'A+', 'point': 5.0}
    elif marks_percentage >= 70:
        return {'grade': 'A', 'point': 4.0}
    elif marks_percentage >= 60:
        return {'grade': 'A-', 'point': 3.5}
    elif marks_percentage >= 50:
        return {'grade': 'B', 'point': 3.0}
    elif marks_percentage >= 40:
        return {'grade': 'C', 'point': 2.0}
    elif marks_percentage >= pass_threshold:
        return {'grade': 'D', 'point': 1.0}
    else:
        return {'grade': 'F', 'point': 0.0}


def calculate_single_term_result(semester_mark, monthly_mark=0, full_marks=100, has_monthly=True):
    """
    ১ম, ২য় বা ৩য় সেমিস্টারের একক রেজাল্ট তৈরি করার জন্য।
    মাসিক পরীক্ষা (৩০) + সেমিস্টার পরীক্ষা (৭০) = ১০০ (বা ৫০/১০০ সরাসরি)।
    """
    sem = float(semester_mark or 0)
    mon = float(monthly_mark or 0)
    if has_monthly:
        total_obtained = sem + mon
    else:
        total_obtained = sem

    fm = float(full_marks or 0)
    marks_percentage = (total_obtained / fm) * 100 if fm > 0 else 0
    gpa_info = calculate_gpa(marks_percentage, full_marks=fm, raw_obtained=total_obtained)

    return {
        'semester_mark': round(sem, 2),
        'monthly_mark': round(mon, 2) if has_monthly else '-',
        'total_obtained': round(total_obtained, 2),
        'grade': gpa_info['grade'],
        'gpa_point': gpa_info['point'],
        'is_fail': gpa_info['grade'] == 'F'
    }


def calculate_final_yearly_result(term_1_total, term_2_total, term_3_total, full_marks=100):
    """
    বার্ষিক পরীক্ষার পর ২৫% + ২৫% + ৫০% রেশিওতে ফাইনাল রেজাল্ট।
    """
    term_1_converted = (float(term_1_total or 0) * 25.0) / 100.0
    term_2_converted = (float(term_2_total or 0) * 25.0) / 100.0
    term_3_converted = (float(term_3_total or 0) * 50.0) / 100.0

    total_final_marks = term_1_converted + term_2_converted + term_3_converted
    fm = float(full_marks or 0)
    marks_percentage = (total_final_marks / fm) * 100.0 if fm > 0 else 0.0
    gpa_info = calculate_gpa(marks_percentage, full_marks=fm, raw_obtained=total_final_marks)

    return {
        'term_1_raw': round(float(term_1_total or 0), 2),
        'term_2_raw': round(float(term_2_total or 0), 2),
        'term_3_raw': round(float(term_3_total or 0), 2),
        'term_1_25_percent': round(term_1_converted, 2),
        'term_2_25_percent': round(term_2_converted, 2),
        'term_3_50_percent': round(term_3_converted, 2),
        'total_yearly_obtained': round(total_final_marks, 2),
        'average_percentage': round(marks_percentage, 2),
        'final_grade': gpa_info['grade'],
        'final_gpa': gpa_info['point'],
        'is_fail': gpa_info['grade'] == 'F'
    }
