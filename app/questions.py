"""
Mobile-Friendly Question Paper Frame Builder (বাংলা + আরবি RTL + ইংরেজি)
Teachers can pick a ready-made frame on mobile/desktop, type questions in Bangla,
Arabic (with full RTL & harakat), or English, and print cleanly on A4/Legal with
optional institutional letterhead & answer key.
"""

import json
import math
from datetime import datetime

from flask import Blueprint, flash, g, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from app import db
from app.models import ClassLevel, Exam, QuestionPaper, Subject, log_activity
from app.services.auth_service import staff_required
from app.services.tenant_service import (
    get_scoped_or_404,
    get_tenant_setting,
    scope_model_query,
)

questions_bp = Blueprint('questions', __name__, url_prefix='/questions')


# ==========================================
# STARTER FRAMES (1-CLICK TEMPLATES)
# ==========================================
STARTER_FRAMES = {
    'standard_bn': {
        'key': 'standard_bn',
        'name': 'বাংলা সাধারণ প্রশ্নপত্র',
        'subtitle': 'ক-বিভাগ (সংক্ষিপ্ত) + খ-বিভাগ (রচনামূলক)',
        'icon': 'fa-file-alt',
        'language_mode': 'bn',
        'columns_count': 1,
        'paper_size': 'A4',
        'bismillah_text': 'বিসমিল্লাহির রাহমানির রাহিম',
        'duration_text': '২ ঘণ্টা ৩০ মিনিট',
        'full_marks': 100,
        'pass_marks': 33,
        'instructions': '[দ্রষ্টব্য: ডান পাশের সংখ্যা প্রশ্নের পূর্ণমান জ্ঞাপক। প্রতিটি বিভাগের প্রশ্নের উত্তর ধারাবাহিকভাবে লিখতে হবে।]',
        'sections': [
            {
                'title': 'ক-বিভাগ : সংক্ষিপ্ত উত্তর প্রশ্ন',
                'direction': 'ltr',
                'instruction': 'যেকোনো ৫টি প্রশ্নের উত্তর দাও। (৫ × ৪ = ২০)',
                'q_type': 'short',
                'questions': [
                    {'text': 'বাংলা ভাষার উৎপত্তি ও ক্রমবিকাশ সম্পর্কে সংক্ষেপে লেখ।', 'marks': 4, 'options': [], 'sub_questions': [], 'answer_key': ''},
                    {'text': 'সন্ধি ও সমাসের মধ্যে প্রধান দুটি পার্থক্য লেখ।', 'marks': 4, 'options': [], 'sub_questions': [], 'answer_key': ''},
                ],
            },
            {
                'title': 'খ-বিভাগ : রচনামূলক প্রশ্ন',
                'direction': 'ltr',
                'instruction': 'যেকোনো ২টি প্রশ্নের উত্তর দাও। (২ × ১০ = ২০)',
                'q_type': 'essay',
                'questions': [
                    {'text': 'শিক্ষা জাতির মেরুদণ্ড — ভাবসম্প্রসারণ লেখ।', 'marks': 10, 'options': [], 'sub_questions': [], 'answer_key': ''},
                ],
            },
        ],
    },
    'mcq_2col': {
        'key': 'mcq_2col',
        'name': 'বহুনির্বাচনি (MCQ ২-কলাম)',
        'subtitle': 'ক, খ, গ, ঘ অপশনসহ প্রিন্ট-রেডি ২ কলাম ফ্রেম',
        'icon': 'fa-list-ol',
        'language_mode': 'bn',
        'columns_count': 2,
        'paper_size': 'A4',
        'bismillah_text': 'বিসমিল্লাহির রাহমানির রাহিম',
        'duration_text': '৩০ মিনিট',
        'full_marks': 30,
        'pass_marks': 10,
        'instructions': '[দ্রষ্টব্য: সঠিক উত্তরের বৃত্তটি কালো বলপয়েন্ট কলম দিয়ে ভরাট কর। প্রতিটি প্রশ্নের মান ১।]',
        'sections': [
            {
                'title': 'বহুনির্বাচনি প্রশ্ন (MCQ)',
                'direction': 'ltr',
                'instruction': 'সকল প্রশ্নের উত্তর দাও।',
                'q_type': 'mcq',
                'questions': [
                    {
                        'text': 'বাংলাদেশের জাতীয় সংগীতের রচয়িতা কে?',
                        'marks': 1,
                        'options': ['কাজী নজরুল ইসলাম', 'রবীন্দ্রনাথ ঠাকুর', 'জসীমউদ্দীন', 'মাইকেল মধুসূদন দত্ত'],
                        'sub_questions': [],
                        'answer_key': 'খ) রবীন্দ্রনাথ ঠাকুর',
                    },
                    {
                        'text': 'নিচের কোনটি মৌলিক সংখ্যা?',
                        'marks': 1,
                        'options': ['৯', '১৫', '১৭', '২১'],
                        'sub_questions': [],
                        'answer_key': 'গ) ১৭',
                    },
                ],
            },
        ],
    },
    'cq_bn': {
        'key': 'cq_bn',
        'name': 'সৃজনশীল প্রশ্নপত্র (CQ)',
        'subtitle': 'উদ্দীপক + ক, খ, গ, ঘ (১+২+৩+৪ = ১০ নম্বর)',
        'icon': 'fa-lightbulb',
        'language_mode': 'bn',
        'columns_count': 1,
        'paper_size': 'A4',
        'bismillah_text': 'বিসমিল্লাহির রাহমানির রাহিম',
        'duration_text': '২ ঘণ্টা ৩০ মিনিট',
        'full_marks': 70,
        'pass_marks': 23,
        'instructions': '[দ্রষ্টব্য: উদ্দীপকগুলো মনোযোগসহকারে পড়ে যেকোনো ৭টি সৃজনশীল প্রশ্নের উত্তর দাও। প্রতিটি প্রশ্নের মান ১০।]',
        'sections': [
            {
                'title': 'সৃজনশীল অংশ',
                'direction': 'ltr',
                'instruction': 'প্রতিটি প্রশ্নের ক, খ, গ ও ঘ অংশের উত্তর দাও।',
                'q_type': 'cq',
                'questions': [
                    {
                        'text': 'উদ্দীপক: রাফি প্রতিদিন সকালে নিয়মিত পড়াশোনা করে এবং শ্রেণিকক্ষে শিক্ষকের প্রতিটি নির্দেশনা মনোযোগ দিয়ে শোনে। ফলে বার্ষিক পরীক্ষায় সে প্রথম স্থান অধিকার করে।',
                        'marks': 10,
                        'options': [],
                        'sub_questions': [
                            {'label': 'ক', 'text': 'নিয়মানুবর্তিতা কাকে বলে?', 'marks': 1},
                            {'label': 'খ', 'text': 'শিক্ষার্থীর জীবনে সময়ের মূল্য অপরিসীম কেন? ব্যাখ্যা কর।', 'marks': 2},
                            {'label': 'গ', 'text': 'উদ্দীপকের রাফির সাফল্যের মূল কারণগুলো পাঠ্যবইয়ের আলোকে বিশ্লেষণ কর।', 'marks': 3},
                            {'label': 'ঘ', 'text': '“নিয়মিত অধ্যবসায়ই সাফল্যের চাবিকাঠি” — উদ্দীপকের আলোকে মন্তব্যটির যথার্থতা মূল্যায়ন কর।', 'marks': 4},
                        ],
                        'answer_key': '',
                    },
                ],
            },
        ],
    },
    'madrasa_ar': {
        'key': 'madrasa_ar',
        'name': 'মাদ্রাসা আরবি প্রশ্নপত্র (RTL)',
        'subtitle': 'ডান-থেকে-বামে সম্পূর্ণ আরবি ফ্রেম (বিসমিল্লাহ ও আরবি নম্বর)',
        'icon': 'fa-mosque',
        'language_mode': 'ar',
        'columns_count': 1,
        'paper_size': 'A4',
        'bismillah_text': 'بِسْمِ اللّٰهِ الرَّحْمٰنِ الرَّحِيْمِ',
        'duration_text': 'ساعتان ونصف',
        'full_marks': 100,
        'pass_marks': 33,
        'instructions': 'ملاحظة: أجب عن جميع الأسئلة بوضوح وخط جميل. الأرقام على اليسار تدل على الدرجات.',
        'sections': [
            {
                'title': 'القسم الأول : الأسئلة الإنشائية',
                'direction': 'rtl',
                'instruction': 'أجب عن سؤالين من الأسئلة الآتية:',
                'q_type': 'essay',
                'questions': [
                    {'text': 'اكتب ترجمة سورة الفاتحة مع بيان فضائلها بإيجاز.', 'marks': 15, 'options': [], 'sub_questions': [], 'answer_key': ''},
                    {'text': 'عرّف الفقه لغةً واصطلاحاً، واذكر مصادره الأساسية.', 'marks': 15, 'options': [], 'sub_questions': [], 'answer_key': ''},
                ],
            },
            {
                'title': 'القسم الثاني : الأسئلة القصيرة',
                'direction': 'rtl',
                'instruction': 'أجب باختصار عن الأسئلة الآتية:',
                'q_type': 'short',
                'questions': [
                    {'text': 'ما هي أركان الإسلام الخمسة؟', 'marks': 5, 'options': [], 'sub_questions': [], 'answer_key': ''},
                    {'text': 'اذكر شروط صحة الصلاة.', 'marks': 5, 'options': [], 'sub_questions': [], 'answer_key': ''},
                ],
            },
        ],
    },
    'mixed_bn_ar': {
        'key': 'mixed_bn_ar',
        'name': 'মিশ্র বাংলা + আরবি প্রশ্নপত্র',
        'subtitle': 'একই প্রশ্নপত্রে আরবি RTL ও বাংলা LTR বিভাগ',
        'icon': 'fa-language',
        'language_mode': 'mixed',
        'columns_count': 1,
        'paper_size': 'A4',
        'bismillah_text': 'بِسْمِ اللّٰهِ الرَّحْمٰنِ الرَّحِيْمِ',
        'duration_text': '২ ঘণ্টা ৩০ মিনিট',
        'full_marks': 100,
        'pass_marks': 33,
        'instructions': '[দ্রষ্টব্য: আরবি অংশের উত্তর আরবিতে এবং বাংলা অংশের উত্তর বাংলায় লিখতে হবে।]',
        'sections': [
            {
                'title': 'القسم الأول : ترجمة القرآن والحديث (আরবি অংশ)',
                'direction': 'rtl',
                'instruction': 'اقرأ الآيات والأحاديث التالية وترجمها إلى اللغة البنغالية:',
                'q_type': 'short',
                'questions': [
                    {'text': 'قَالَ رَسُولُ اللّٰهِ ﷺ: «طَلَبُ الْعِلْمِ فَرِيضَةٌ عَلَى كُلِّ مُسْلِمٍ» — এর বঙ্গানুবাদ ও শিক্ষা লেখ।', 'marks': 10, 'options': [], 'sub_questions': [], 'answer_key': ''},
                ],
            },
            {
                'title': 'দ্বিতীয় বিভাগ : বাংলা ব্যাখ্যামূলক প্রশ্ন',
                'direction': 'ltr',
                'instruction': 'যেকোনো ২টি প্রশ্নের উত্তর দাও।',
                'q_type': 'essay',
                'questions': [
                    {'text': 'ইসলামে পিতা-মাতার প্রতি সদ্ব্যবহারের গুরুত্ব কোরআন ও হাদিসের আলোকে আলোচনা কর।', 'marks': 15, 'options': [], 'sub_questions': [], 'answer_key': ''},
                ],
            },
        ],
    },
}


def _to_arabic_numerals(val):
    trans = str.maketrans('0123456789', '٠١٢٣٤٥٦٧٨٩')
    return str(val).translate(trans)


def _to_bangla_numerals(val):
    trans = str.maketrans('0123456789', '০১২৩৪৫৬৭৮৯')
    return str(val).translate(trans)


def _format_paper_num(val, lang_mode='bn'):
    try:
        f = float(val)
        s = str(int(f)) if f.is_integer() else str(round(f, 1))
    except (ValueError, TypeError):
        s = str(val)
    if lang_mode == 'ar':
        return _to_arabic_numerals(s)
    if lang_mode in ('bn', 'mixed'):
        return _to_bangla_numerals(s)
    return s


def _safe_load_sections(raw_json):
    try:
        data = json.loads(raw_json or '[]')
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return []


def _sanitize_sections(raw_sections):
    cleaned = []
    if not isinstance(raw_sections, list):
        return cleaned
    for sec in raw_sections:
        if not isinstance(sec, dict):
            continue
        direction = sec.get('direction', 'ltr')
        if direction not in ('ltr', 'rtl'):
            direction = 'ltr'
        q_type = sec.get('q_type', 'short')
        if q_type not in ('short', 'essay', 'mcq', 'cq'):
            q_type = 'short'
        qs = []
        for q in (sec.get('questions') or []):
            if not isinstance(q, dict):
                continue
            text = (q.get('text') or '').strip()
            try:
                marks = float(q.get('marks') or 0)
            except (ValueError, TypeError):
                marks = 0.0
            opts = [str(o).strip() for o in (q.get('options') or []) if str(o).strip()]
            subs = []
            for sq in (q.get('sub_questions') or []):
                if isinstance(sq, dict):
                    sq_text = (sq.get('text') or '').strip()
                    if sq_text:
                        try:
                            sq_m = float(sq.get('marks') or 0)
                        except (ValueError, TypeError):
                            sq_m = 0.0
                        subs.append({
                            'label': (sq.get('label') or '').strip()[:10],
                            'text': sq_text,
                            'marks': sq_m,
                        })
            qs.append({
                'text': text,
                'marks': marks,
                'options': opts,
                'sub_questions': subs,
                'answer_key': (q.get('answer_key') or '').strip(),
            })
        cleaned.append({
            'title': (sec.get('title') or '').strip()[:200],
            'direction': direction,
            'instruction': (sec.get('instruction') or '').strip()[:300],
            'q_type': q_type,
            'questions': qs,
        })
    return cleaned


def _resolve_write_branch_id():
    bid = getattr(g, 'current_branch_id', None)
    if bid:
        return bid
    return getattr(current_user, 'branch_id', None)


# ==========================================
# ROUTES
# ==========================================
@questions_bp.route('/')
@login_required
@staff_required
def list_papers():
    q_lang = (request.args.get('lang') or '').strip()
    q_search = (request.args.get('q') or '').strip()

    query = scope_model_query(QuestionPaper.query, QuestionPaper)
    if q_lang in ('bn', 'ar', 'en', 'mixed'):
        query = query.filter(QuestionPaper.language_mode == q_lang)
    if q_search:
        like_pat = f"%{q_search}%"
        query = query.filter(
            (QuestionPaper.title.ilike(like_pat))
            | (QuestionPaper.subject_name.ilike(like_pat))
            | (QuestionPaper.class_name.ilike(like_pat))
            | (QuestionPaper.exam_name.ilike(like_pat))
        )

    papers = query.order_by(QuestionPaper.id.desc()).all()
    return render_template(
        'questions/list.html',
        papers=papers,
        starter_frames=STARTER_FRAMES,
        q_lang=q_lang,
        q_search=q_search,
    )


@questions_bp.route('/new', methods=['GET', 'POST'])
@login_required
@staff_required
def create_paper():
    frame_key = (request.args.get('frame') or request.form.get('frame_type') or 'standard_bn').strip()
    starter = STARTER_FRAMES.get(frame_key, STARTER_FRAMES['standard_bn'])

    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    class_ids = [c.id for c in classes]
    exams = scope_model_query(Exam.query, Exam).order_by(Exam.id.desc()).all()
    subjects = Subject.query.filter(Subject.class_id.in_(class_ids)).order_by(Subject.name.asc()).all() if class_ids else []
    unique_subjects = sorted({s.name for s in subjects if s.name})

    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()
        if not title:
            title = f"{request.form.get('subject_name') or 'প্রশ্নপত্র'} - {request.form.get('class_name') or ''}".strip(' -')

        try:
            sections_raw = json.loads(request.form.get('sections_json') or '[]')
        except Exception:
            sections_raw = []
        sections = _sanitize_sections(sections_raw)

        try:
            full_marks = float(request.form.get('full_marks') or 100)
            if not math.isfinite(full_marks) or full_marks < 0:
                full_marks = 100.0
        except (ValueError, TypeError):
            full_marks = 100.0
        try:
            pass_marks = float(request.form.get('pass_marks') or 33)
            if not math.isfinite(pass_marks) or pass_marks < 0:
                pass_marks = 33.0
        except (ValueError, TypeError):
            pass_marks = 33.0
        try:
            cols = int(request.form.get('columns_count') or 1)
        except (ValueError, TypeError):
            cols = 1
        cols = 2 if cols == 2 else 1

        lang_mode = (request.form.get('language_mode') or 'bn').strip()
        if lang_mode not in ('bn', 'ar', 'en', 'mixed'):
            lang_mode = 'bn'
        paper_size = (request.form.get('paper_size') or 'A4').strip()
        if paper_size not in ('A4', 'Legal'):
            paper_size = 'A4'

        paper = QuestionPaper(
            tenant_id=getattr(g, 'current_tenant_id', None),
            branch_id=_resolve_write_branch_id(),
            title=title[:200],
            exam_name=(request.form.get('exam_name') or '').strip()[:150] or None,
            class_name=(request.form.get('class_name') or '').strip()[:100] or None,
            subject_name=(request.form.get('subject_name') or '').strip()[:120] or None,
            language_mode=lang_mode,
            frame_type=frame_key if frame_key in STARTER_FRAMES else 'standard_bn',
            bismillah_text=(request.form.get('bismillah_text') or '').strip()[:150] or None,
            duration_text=(request.form.get('duration_text') or '২ ঘণ্টা ৩০ মিনিট').strip()[:60],
            full_marks=full_marks,
            pass_marks=pass_marks,
            instructions=(request.form.get('instructions') or '').strip() or None,
            paper_size=paper_size,
            columns_count=cols,
            use_letterhead=bool(request.form.get('use_letterhead')),
            sections_json=json.dumps(sections, ensure_ascii=False),
            created_by=getattr(current_user, 'username', 'admin'),
            created_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
            updated_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
        )
        db.session.add(paper)
        db.session.commit()
        log_activity('QUESTION_PAPER_CREATED', 'QuestionPaper', paper.id, f'Created question paper: {paper.title}')

        if request.form.get('action') == 'save_and_print':
            return redirect(url_for('questions.print_paper', paper_id=paper.id))
        flash('✅ প্রশ্নপত্র সফলভাবে সংরক্ষণ করা হয়েছে!', 'success')
        return redirect(url_for('questions.edit_paper', paper_id=paper.id))

    # Build initial unsaved paper object for builder form
    draft_paper = {
        'id': None,
        'title': starter['name'],
        'exam_name': exams[0].name if exams else ('الامتحان النصفي ٢٠٢٦' if starter['language_mode'] == 'ar' else 'অর্ধবার্ষিক পরীক্ষা ২০২৬'),
        'class_name': classes[0].name if classes else ('الصف الخامس' if starter['language_mode'] == 'ar' else 'পঞ্চম শ্রেণি'),
        'subject_name': 'القرآن والفقه' if starter['language_mode'] == 'ar' else 'বাংলা প্রথম পত্র',
        'language_mode': starter['language_mode'],
        'frame_type': starter['key'],
        'bismillah_text': starter['bismillah_text'],
        'duration_text': starter['duration_text'],
        'full_marks': starter['full_marks'],
        'pass_marks': starter['pass_marks'],
        'instructions': starter['instructions'],
        'paper_size': starter['paper_size'],
        'columns_count': starter['columns_count'],
        'use_letterhead': True,
    }
    return render_template(
        'questions/builder.html',
        paper=draft_paper,
        sections_data=starter['sections'],
        is_edit=False,
        classes=classes,
        exams=exams,
        subjects=unique_subjects,
        starter_frames=STARTER_FRAMES,
    )


@questions_bp.route('/<int:paper_id>/edit', methods=['GET', 'POST'])
@login_required
@staff_required
def edit_paper(paper_id):
    paper = get_scoped_or_404(QuestionPaper, paper_id)
    classes = scope_model_query(ClassLevel.query, ClassLevel).order_by(ClassLevel.id.asc()).all()
    class_ids = [c.id for c in classes]
    exams = scope_model_query(Exam.query, Exam).order_by(Exam.id.desc()).all()
    subjects = Subject.query.filter(Subject.class_id.in_(class_ids)).order_by(Subject.name.asc()).all() if class_ids else []
    unique_subjects = sorted({s.name for s in subjects if s.name})

    if request.method == 'POST':
        title = (request.form.get('title') or '').strip()
        if title:
            paper.title = title[:200]
        paper.exam_name = (request.form.get('exam_name') or '').strip()[:150] or None
        paper.class_name = (request.form.get('class_name') or '').strip()[:100] or None
        paper.subject_name = (request.form.get('subject_name') or '').strip()[:120] or None

        lang_mode = (request.form.get('language_mode') or 'bn').strip()
        if lang_mode in ('bn', 'ar', 'en', 'mixed'):
            paper.language_mode = lang_mode
        frame_type = (request.form.get('frame_type') or paper.frame_type or 'standard_bn').strip()
        if frame_type in STARTER_FRAMES:
            paper.frame_type = frame_type

        paper.bismillah_text = (request.form.get('bismillah_text') or '').strip()[:150] or None
        paper.duration_text = (request.form.get('duration_text') or '২ ঘণ্টা ৩০ মিনিট').strip()[:60]
        try:
            fm_val = float(request.form.get('full_marks') or 100)
            if math.isfinite(fm_val) and fm_val >= 0:
                paper.full_marks = fm_val
        except (ValueError, TypeError):
            pass
        try:
            pm_val = float(request.form.get('pass_marks') or 33)
            if math.isfinite(pm_val) and pm_val >= 0:
                paper.pass_marks = pm_val
        except (ValueError, TypeError):
            pass
        paper.instructions = (request.form.get('instructions') or '').strip() or None
        paper_size = (request.form.get('paper_size') or 'A4').strip()
        if paper_size in ('A4', 'Legal'):
            paper.paper_size = paper_size
        try:
            cols = int(request.form.get('columns_count') or 1)
            paper.columns_count = 2 if cols == 2 else 1
        except (ValueError, TypeError):
            paper.columns_count = 1
        paper.use_letterhead = bool(request.form.get('use_letterhead'))

        try:
            sections_raw = json.loads(request.form.get('sections_json') or '[]')
        except Exception:
            sections_raw = []
        paper.sections_json = json.dumps(_sanitize_sections(sections_raw), ensure_ascii=False)
        paper.updated_at = datetime.now().strftime('%Y-%m-%d %H:%M')

        db.session.commit()
        log_activity('QUESTION_PAPER_UPDATED', 'QuestionPaper', paper.id, f'Updated question paper: {paper.title}')

        if request.form.get('action') == 'save_and_print':
            return redirect(url_for('questions.print_paper', paper_id=paper.id))
        flash('✅ প্রশ্নপত্র আপডেট করা হয়েছে!', 'success')
        return redirect(url_for('questions.edit_paper', paper_id=paper.id))

    return render_template(
        'questions/builder.html',
        paper=paper,
        sections_data=_safe_load_sections(paper.sections_json),
        is_edit=True,
        classes=classes,
        exams=exams,
        subjects=unique_subjects,
        starter_frames=STARTER_FRAMES,
    )


@questions_bp.route('/<int:paper_id>/duplicate', methods=['POST'])
@login_required
@staff_required
def duplicate_paper(paper_id):
    src = get_scoped_or_404(QuestionPaper, paper_id)
    clone = QuestionPaper(
        tenant_id=src.tenant_id,
        branch_id=src.branch_id,
        title=f"{src.title} (কপি)"[:200],
        exam_name=src.exam_name,
        class_name=src.class_name,
        subject_name=src.subject_name,
        language_mode=src.language_mode,
        frame_type=src.frame_type,
        bismillah_text=src.bismillah_text,
        duration_text=src.duration_text,
        full_marks=src.full_marks,
        pass_marks=src.pass_marks,
        instructions=src.instructions,
        paper_size=src.paper_size,
        columns_count=src.columns_count,
        use_letterhead=src.use_letterhead,
        sections_json=src.sections_json,
        created_by=getattr(current_user, 'username', 'admin'),
        created_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
        updated_at=datetime.now().strftime('%Y-%m-%d %H:%M'),
    )
    db.session.add(clone)
    db.session.commit()
    flash('✅ প্রশ্নপত্রের কপি তৈরি করা হয়েছে।', 'success')
    return redirect(url_for('questions.edit_paper', paper_id=clone.id))


@questions_bp.route('/<int:paper_id>/delete', methods=['POST'])
@login_required
@staff_required
def delete_paper(paper_id):
    paper = get_scoped_or_404(QuestionPaper, paper_id)
    title = paper.title
    db.session.delete(paper)
    db.session.commit()
    log_activity('QUESTION_PAPER_DELETED', 'QuestionPaper', paper_id, f'Deleted question paper: {title}')
    flash('🗑️ প্রশ্নপত্র মুছে ফেলা হয়েছে।', 'info')
    return redirect(url_for('questions.list_papers'))


@questions_bp.route('/<int:paper_id>/print')
@login_required
@staff_required
def print_paper(paper_id):
    paper = get_scoped_or_404(QuestionPaper, paper_id)
    setting = get_tenant_setting()
    sections = _safe_load_sections(paper.sections_json)
    show_answer_key = request.args.get('answer_key') in ('1', 'true', 'yes')
    return render_template(
        'questions/print.html',
        paper=paper,
        setting=setting,
        sections=sections,
        show_answer_key=show_answer_key,
        fmt_qnum=lambda n, l=paper.language_mode: _format_paper_num(n, l),
    )
