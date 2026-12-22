# School Result Management System (SB Result App) 🎓

A complete, cross-platform (Windows & Linux) School Result, Student Directory, and Academic Transcript Management Software built with **Python & Flask**. Designed with a clean Bootstrap 5 interface, a dual-storage architecture (**SQLite** + **Google Sheets Cloud Sync**), and an automated result engine supporting both **2025 & 2026 academic sessions**.

---

## ✨ Key Features

### 1. 🆔 Auto-Generated Unique Student ID & 2-Digit Roll System
- **2-Digit Class Roll:** Automatically formats rolls as `01`, `02`, `03`...
- **8-Digit Unique Student ID (`YYYYCCRR`):** Generated dynamically from `Session Year (4) + Class Code (2) + Roll Number (2)` (e.g., `20251001` for Play Roll `01` in 2025, `20262001` for Nursery Roll `01` in 2026).
- **Universal Search:** Search students or results by either **Unique Student ID** (`20251001`) or **Class Roll** (`01`).

### 2. 🧮 2025/2026 Standard Result Engine
- **Monthly Assessment:** Full Marks `30` (with automatic Merit Position `1st, 2nd, 3rd...`).
- **Semester Assessment:** `Monthly (30) + Semester (70) = 100` (or direct `50` marks for 50-mark subjects like Drawing / Physical Edu with `18/50` pass mark).
- **Annual / Final Result (`25% + 25% + 50%`):**
  - Combines **1st Semester (25%) + 2nd Semester (25%) + 3rd Semester (50%)**.
  - Supports both **2025 Summary View** (Term Totals, Converted 25%/25%/50%, Grand Total, Average %, Overall GPA/Grade, Merit Position) and **Subject-Wise Detailed Breakdown**.

### 3. 🖨️ Bulk Printing, CR80 ID Cards, Certificates & Offline QR
- **Bulk Class Marksheets (`/reports/bulk-marksheets`):** Generate and print all students' Term or Annual marksheets with ornamental frames, school logo watermark, and automatic A4 page breaks.
- **Standard CR80 Student ID Cards (`/reports/id-cards`):** Exact standard PVC size (**Portrait `54×85.6mm`** & **Landscape `85.6×54mm`**), Front + Back, custom theme color, English/বাংলা toggle, and offline QR code.
- **Testimonial, TC & Character Certificates (`/reports/certificates`):** Auto-filled bilingual (English/বাংলা) certificates with latest GPA, attendance summary, watermark, and offline QR verification.
- **Admit Card & Seat Plan Generator (`/reports/admit-cards`):** Print exam Admit Cards and Desk Seat Plan Slips.
- **100% Offline SVG QR Verification (`/qr-code`, `/verify/<student_uid>`):** Pure-Python vector QR generator works completely offline without external APIs.
- **WhatsApp & SMS Result Sharing:** One-click WhatsApp share (auto `+88` formatting) and Copy SMS summary directly from marksheets.

### 4. 📋 Attendance, Bulk Photos, Fees & Admin Controls
- **Daily Attendance & Monthly Summary (`/attendance`):** Fast Present/Late/Absent entry (with teacher class restrictions), monthly Excel export, and automatic Attendance % on marksheets.
- **Bulk Student Photo Upload (`/students/bulk-photos`):** Upload multiple images or a `.zip` archive matched automatically by Student ID or Roll and optimized via Pillow.
- **Fee Collection & Dual Money Receipts (`/fees`):** Track tuition/admission/exam fees, export to `.xlsx`, and print dual Student + Office Copy receipts with amount in words & offline QR.
- **One-Click Full Backup & Restore (`/settings`):** Download or safely restore `school_data.db` + `uploads/` as a single `.zip` archive.
- **Activity Audit Logs (`/admin/audit-logs`) & Result Publish Lock:** Track all admin/teacher actions and lock/unlock public portal visibility with one click.

### 5. 🚀 Auto Class Promotion (`2025 -> 2026`)
- **One-Click Promotion (`/students/promote`):** Promote an entire class from Session `2025` to Session `2026` into the next class with merit-based or existing rolls.

### 6. 📊 Native Excel (`.xlsx`) Import & Export & Interactive Charts
- **Zero-Dependency Native `.xlsx` Engine:** Built-in XML/ZIP `.xlsx` reader and writer (`app/services/excel_handler.py`).
- **Interactive Analytics Dashboard (`/dashboard`):** Chart.js class-wise Pass Rate bar chart, Grade Distribution doughnut chart, Session Growth comparison, Today's Attendance, Monthly Fee KPI, and Class-wise Top 3 Merit List.

---

## 📂 Project Structure

```text
sb-result-app/
├── app/
│   ├── __init__.py                 # Flask App Factory & Blueprint Registration
│   ├── models.py                   # SQLAlchemy Models (Student, ClassLevel, Subject, Mark, TeacherSubject, etc.)
│   ├── routes.py                   # Dashboard Analytics, Public Result Portal, QR Verify, Teacher & Settings Routes
│   ├── students.py                 # Student CRUD, Auto-ID API, Multi-Sheet Importer & 2025->2026 Promotion
│   ├── academic.py                 # Class, Section, Subject & Exam Setup Routes
│   ├── marks.py                    # Marks Entry & Excel Upload (with Teacher Subject Permissions)
│   ├── reports.py                  # Tabulation Sheets, Marksheets, Bulk Print, Admit Cards, CR80 ID Cards & Excel Export
│   ├── operations.py               # Attendance, Testimonial/TC Certificates, Fees/Receipts, Backup/Restore & Audit Logs
│   ├── services/
│   │   ├── result_engine.py        # Grading, GPA (100 & 50 marks), 25%+25%+50% Annual Engine & Ordinal Rank
│   │   ├── excel_handler.py        # Native Pure-Python .xlsx Reader & Writer
│   │   ├── qr_generator.py         # Zero-Dependency Pure-Python Offline SVG QR Code Generator
│   │   ├── backup_service.py       # Full ZIP Backup & Safe Validated Restore Service
│   │   ├── share_service.py        # WhatsApp/SMS Result Sharing & Amount-to-Words Helpers
│   │   └── gsheets.py              # Google Drive & Google Sheets Cloud Sync Service
│   ├── static/
│   │   ├── css/modern_theme.css    # Unified Modern Design System, Watermark & Print Frames
│   │   └── uploads/                # Student Photos, School Logo & Principal Signature
│   └── templates/
│       ├── base.html               # Modern Admin Layout, Grouped Sidebar & Sticky Top Bar
│       ├── dashboard.html          # Chart.js Analytics Dashboard, KPIs & Top 3 Merit List
│       ├── public_home.html        # Public Result Search Portal (with Publish Lock Support)
│       ├── public_marksheet.html   # Public & Offline-QR Verified Marksheet View
│       ├── students_list.html      # Student Directory, Quick Search, Bulk Photo & Excel Import
│       ├── student_form.html       # Add/Edit Student with Live Auto Student ID Preview
│       ├── student_view.html       # Student Profile Card & Quick Action Shortcuts
│       ├── promote_students.html   # Auto Class Promotion (2025 -> 2026)
│       ├── academic_setup.html     # Manage Classes (with Class Codes), Sections, Subjects & Exams
│       ├── add_teacher.html        # Teacher Account Creation & Subject Permission Assignment
│       ├── marks_entry.html        # Monthly & Semester Marks Entry Form
│       ├── attendance.html         # Daily Attendance Entry & Monthly Summary Report
│       ├── monthly_tabulation.html # Monthly Exam (30 Marks) Tabulation & Notice Board
│       ├── tabulation_sheet.html   # Semester Tabulation Sheet (Roll / Merit Sort + Excel Export)
│       ├── annual_tabulation.html  # Annual Result Sheet (25% + 25% + 50% + Excel Export)
│       ├── marksheet.html          # Individual Semester Marksheet (Offline QR, Attendance & WhatsApp)
│       ├── annual_marksheet.html   # Individual Annual Transcript (Offline QR, Attendance & WhatsApp)
│       ├── bulk_marksheets.html    # Bulk Class Marksheets Print (Watermarked A4 Pages)
│       ├── admit_seat.html         # Printable Admit Cards & Desk Seat Plan Slips
│       ├── id_cards.html           # CR80 Standard ID Cards (Portrait/Landscape, Color & EN/BN)
│       ├── certificates.html       # Bilingual Testimonial, Transfer Certificate (TC) & Character Cert
│       ├── fees.html               # Fee Collection Dashboard & Excel Export
│       ├── fee_receipt.html        # Printable Dual Money Receipt (Student + Office Copy)
│       ├── audit_logs.html         # Filterable Activity & Audit Log Viewer
│       ├── settings.html           # Branding, ID Card Theme, Publish Lock & One-Click Backup/Restore
│       └── login.html              # Admin & Teacher Login Page
├── 2025 Data/                      # 2025 Ready Class Workbooks & Final Result Reference Sheets
├── config.py                       # App & Database Configuration
├── run.py                          # Application Entry Point
├── requirements.txt                # Python Dependencies
├── school_data.db                  # SQLite Database (Pre-loaded with 2025 Classes, 116 Students & 2,592 Marks)
├── start.sh                        # Linux Startup Script
└── start.bat                       # Windows Startup Script
```

---

## 🛠️ Tech Stack

- **Backend:** Python 3, Flask, Flask-SQLAlchemy, Flask-Login, Flask-Migrate
- **Database:** SQLite (`school_data.db`) + Google Sheets API (`gspread`)
- **Excel Engine:** Native `zipfile` + `xml.etree.ElementTree` (`.xlsx` import/export)
- **Frontend:** HTML5, Bootstrap 5, FontAwesome 6, Jinja2

---

## 🚀 Installation & Quick Start

### 1. Clone the Repository
```bash
git clone https://github.com/siambillah/sb-result-app.git
cd sb-result-app
```

### 2. Create Virtual Environment & Install Dependencies
**Linux / macOS:**
```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

**Windows:**
```cmd
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
```

### 3. Run the Application
```bash
python run.py
```
- **Public Result Portal:** `http://127.0.0.1:5000/`
- **Admin / Teacher Login:** `http://127.0.0.1:5000/login`
- **First-Time Admin Setup (if needed):** Visit `http://127.0.0.1:5000/setup-admin` (Default: `admin` / `123456`)

---

## 🔐 Commercial Licensing, Anti-Piracy & Trial Mode

- **RSA-2048 Hardware-Locked Licensing (`app/services/license_service.py`):**
  - Only the **Public Key** is embedded in the codebase (100% safe to store on GitHub).
  - The creator keeps `license_private_key.json` strictly private (ignored by `.gitignore`).
  - Unlicensed installations automatically run in **7-Day / 15-Student Trial Mode** with a subtle `TRIAL / DEMO` print watermark.
- **Generating a Client License Key (Creator Only):**
  ```bash
  # Interactive mode
  python tools/license_keygen.py

  # Hardware-locked + School-name-locked Lifetime License
  python tools/license_keygen.py --mid SB-XXXX-XXXX-XXXX --school "Ideal School" --lifetime --lock-school

  # Creator Cloud / GitHub Master Key (for your own Render/VPS online deployments)
  python tools/license_keygen.py --cloud-master --school "Creator Master" --lifetime
  ```

---

## 📦 Offline Windows `.exe` & Ready-to-Sell Installer

- **100% Offline Capable:** Bootstrap 5, FontAwesome 6 (with webfonts), Chart.js, html2pdf.js, offline SVG QR, and gender sketch avatars are all bundled locally inside `app/static/`.
- **Build Standalone Windows Executable Locally:** Double-click `build_exe.bat` (creates `dist\SB_Result_App\SB_Result_App.exe`).
- **Build One-Click Setup Installer:** Compile `installer\SB_Result_App.iss` with Inno Setup 6 to produce `release\SB_Result_App_Setup_v2.0.0.exe`.
- **Use / Build Anywhere from GitHub:**
  - **GitHub Actions Auto-Build:** Trigger `.github/workflows/build-windows.yml` (or push tag `v2.0.0`) to automatically compile and download the Windows `.exe` + Installer directly from GitHub on any PC.
  - **Cloud Deploy (Render / Railway / VPS):** Uses `Procfile` (`gunicorn "app:create_app()"`). Set environment variable `SB_LICENSE_KEY` to your signed Cloud Master key so your online instance runs fully unlocked.

---

## 📌 Class Code Reference (`YYYYCCRR`)

| Class Name | Class Code (`CC`) | Sample 2025 ID | Sample 2026 ID |
| :--- | :---: | :---: | :---: |
| **Play** | `10` | `20251001` | `20261001` |
| **Nursery** | `20` | `20252001` | `20262001` |
| **Class 1 (One)** | `30` | `20253001` | `20263001` |
| **Class 2 (Two)** | `40` | `20254001` | `20264001` |
| **Class 3 (Three)** | `50` | `20255001` | `20265001` |
| **Class 4 (Four)** | `60` | `20256001` | `20266001` |
| **Class 5 (Five)** | `70` | `20257001` | `20267001` |

---

Developed with ❤️ by **Siam Billah**
