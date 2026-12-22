import os
import datetime
from app.models import Student, Mark, Subject, Exam, ClassLevel

SCOPES = ['https://www.googleapis.com/auth/drive', 'https://www.googleapis.com/auth/spreadsheets']


def run_google_sync():
    """
    এই ফাংশনটি গুগল ড্রাইভে ডাটাবেজ ব্যাকআপ নেবে এবং গুগল শিটে ডাটা সিঙ্ক করবে।
    রিটার্ন করবে: (Success_Status: bool, Message: str, Sheet_URL: str)
    """
    from app.paths import get_token_path, get_db_path
    token_path = get_token_path()
    db_path = get_db_path()

    if not os.path.exists(token_path):
        return False, "Google Drive ও Sheets-এর পারমিশন প্রয়োজন। দয়া করে একাউন্ট কানেক্ট করুন।", None

    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        from googleapiclient.http import MediaFileUpload

        creds = Credentials.from_authorized_user_file(token_path, SCOPES)
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M")

        drive_service = build('drive', 'v3', credentials=creds)
        file_name = f'school_data_backup_{timestamp}.db'

        file_metadata = {'name': file_name}
        media = MediaFileUpload(db_path, mimetype='application/x-sqlite3', resumable=True)
        drive_service.files().create(body=file_metadata, media_body=media, fields='id').execute()

        sheets_service = build('sheets', 'v4', credentials=creds)

        query = "name='School_Academic_Results' and mimeType='application/vnd.google-apps.spreadsheet' and trashed=false"
        results = drive_service.files().list(q=query, fields="files(id, webViewLink)").execute()
        items = results.get('files', [])

        if items:
            sheet_id = items[0]['id']
            sheet_url = items[0]['webViewLink']
            sheets_service.spreadsheets().values().clear(spreadsheetId=sheet_id, range="Sheet1").execute()
        else:
            sheet_metadata = {'properties': {'title': 'School_Academic_Results'}}
            spreadsheet = sheets_service.spreadsheets().create(body=sheet_metadata, fields='spreadsheetId,spreadsheetUrl').execute()
            sheet_id = spreadsheet.get('spreadsheetId')
            sheet_url = spreadsheet.get('spreadsheetUrl')

        from app.services.tenant_service import scope_model_query
        students = scope_model_query(Student.query, Student).all()
        exams = scope_model_query(Exam.query, Exam).all()
        classes = scope_model_query(ClassLevel.query, ClassLevel).all()
        class_ids = [c.id for c in classes]
        student_ids = [s.id for s in students]
        subjects = Subject.query.filter(Subject.class_id.in_(class_ids)).all() if class_ids else []
        marks = Mark.query.filter(Mark.student_id.in_(student_ids)).all() if student_ids else []

        class_dict = {c.id: c.name for c in classes}
        exam_dict = {e.id: e.name for e in exams}
        subject_dict = {s.id: s for s in subjects}

        sheet_data = [
            ["Student ID", "Session", "Class", "Roll Number", "Student Name", "Phone (PIN)", "Exam Name", "Subject", "Full Marks", "Monthly", "Exam Mark", "Total Obtained"]
        ]

        for student in students:
            class_name = class_dict.get(student.class_id, "N/A")
            student_marks = [m for m in marks if m.student_id == student.id]

            if not student_marks:
                sheet_data.append([student.student_uid or "-", student.session_year or "2026", class_name, student.roll_number, student.name_en, student.phone or "-", "-", "-", "-", "-", "-", "-"])
            else:
                for m in student_marks:
                    exam_name = exam_dict.get(m.exam_id, "N/A")
                    subject_obj = subject_dict.get(m.subject_id)
                    subject_name = subject_obj.name if subject_obj else "N/A"
                    full_marks = subject_obj.full_marks if subject_obj else 0

                    if m.is_absent:
                        monthly, semester, total = 'Absent', 'Absent', 0
                    else:
                        monthly = m.monthly_mark if m.monthly_mark else 0
                        semester = m.semester_mark if m.semester_mark else 0
                        total = monthly + semester

                    sheet_data.append([
                        student.student_uid or "-", student.session_year or "2026",
                        class_name, student.roll_number, student.name_en, student.phone or "-",
                        exam_name, subject_name, full_marks, monthly, semester, total
                    ])

        body = {'values': sheet_data}
        sheets_service.spreadsheets().values().update(spreadsheetId=sheet_id, range="Sheet1!A1", valueInputOption="RAW", body=body).execute()

        return True, "✅ Sync Successful! ডাটাবেজ ব্যাকআপ হয়েছে এবং রেজাল্ট শিট আপডেট করা হয়েছে।", sheet_url

    except Exception as e:
        return False, str(e), None
