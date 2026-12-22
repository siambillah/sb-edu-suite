# 🗺️ SB Result App — Product & Design Roadmap

এই ডকুমেন্টে **SB Result App**–কে প্রফেশনাল, আধুনিক, ক্লিন এবং পূর্ণাঙ্গ স্কুল ম্যানেজমেন্ট ও রেজাল্ট প্ল্যাটফর্মে উন্নীত করার ৩টি ধাপের সকল কাজের অগ্রগতি সংরক্ষিত রয়েছে।

---

## ✅ Phase 1: প্রফেশনাল ও ক্লিন UI/UX ডিজাইন আপগ্রেড — **সম্পন্ন (Done)**
- [x] **Unified Modern Design System (`app/static/css/modern_theme.css` ও `base.html`):**
  - ডিপ নেভি-স্লেট সাইডবার, সেকশন গ্রুপ (*Overview, Students, Academic & Marks, Reports & Cards, Administration*), Active Menu Highlight এবং বাংলা-ইংরেজি ফন্ট (`Inter` + `Hind Siliguri`)।
  - স্টিকি টপ-বার: Quick Student Search, Active Session ব্যাজ, এক-ক্লিক **Public Results Publish/Lock** বাটন ও ইউজার রোল চিপ।
- [x] **প্রফেশনাল প্রিন্ট ও PDF লেআউট:**
  - Marksheet, Annual Marksheet, Bulk Marksheet, Admit Card, Certificate এবং Money Receipt-এ স্কুলের লোগো ওয়াটারমার্ক (`.sb-print-watermark`) ও ডাবল-বর্ডার ফ্রেম (`.sb-print-frame`)।
- [x] **ID Card কাস্টমাইজেশন (`/reports/id-cards` ও `/settings`):**
  - স্ট্যান্ডার্ড CR80 সাইজে **Portrait (`54mm × 85.6mm`)** এবং **Landscape (`85.6mm × 54mm`)** লেআউট।
  - কাস্টম থিম কালার পিকার এবং **English / বাংলা** ভাষা নির্বাচন।
- [x] **ড্যাশবোর্ড চার্ট ও ভিজুয়ালাইজেশন (`/dashboard`):**
  - Chart.js দিয়ে Class-wise Pass Rate বার চার্ট, Grade Distribution (`A+` থেকে `F`) ডোনাট চার্ট, Session Growth তুলনা এবং আজকের হাজিরা ও চলতি মাসের ফি কালেকশন KPI।

---

## ✅ Phase 2: নতুন স্কুল ও একাডেমিক ফিচার — **সম্পন্ন (Done)**
- [x] **দৈনিক হাজিরা ও মাসিক রিপোর্ট (`/attendance`):**
  - Present / Late / Absent এন্ট্রি (Mark All Present/Absent বাটনসহ), মাসিক উপস্থিতির রিপোর্ট ও `.xlsx` এক্সপোর্ট।
  - উপস্থিতির হার (`Attendance %`) স্বয়ংক্রিয়ভাবে Term, Annual, Bulk এবং Public মার্কশিটে যুক্ত।
- [x] **প্রশংসাপত্র ও ছাড়পত্র জেনারেটর (`/reports/certificates`):**
  - অটো-ফিল্ড ও অফলাইন QR ভেরিফায়েড **Testimonial**, **Transfer Certificate (TC)** এবং **Character Certificate** (English ও বাংলা দুই ভাষাতেই)।
- [x] **WhatsApp ও SMS রেজাল্ট শেয়ারিং (`app/services/share_service.py`):**
  - Term ও Annual মার্কশিট থেকে সরাসরি অভিভাবকের নম্বরে (`+88` ফরম্যাটে) **WhatsApp** শেয়ার এবং এক-ক্লিকে **Copy SMS**।
- [x] **বাল্ক স্টুডেন্ট ফটো আপলোড (`/students/bulk-photos`):**
  - একসাথে একাধিক ছবি বা `.zip` আর্কাইভ আপলোড করে `Student ID` বা `Roll` দিয়ে অটো-ম্যাচ এবং Pillow দিয়ে অপ্টিমাইজড রিসাইজ।
- [x] **১০০% অফলাইন QR কোড জেনারেশন (`app/services/qr_generator.py` ও `/qr-code`):**
  - কোনো এক্সটার্নাল API বা প্যাকেজ ছাড়াই পিওর-পাইথন ISO/IEC 18004 ভেক্টর SVG QR কোড।

---

## ✅ Phase 3: অ্যাডমিন কন্ট্রোল, নিরাপত্তা ও রক্ষণাবেক্ষণ — **সম্পন্ন (Done)**
- [x] **এক-ক্লিক ডাটাবেস ব্যাকআপ ও রিস্টোর (`/admin/backup/download`, `/admin/backup/restore`):**
  - `school_data.db`, `app/static/uploads/*` এবং `backup_manifest.json` একসাথে `.zip` ব্যাকআপ ও নিরাপদ ভ্যালিডেটেড রিস্টোর (প্রি-রিস্টোর `.pre_restore.bak` সেফটি কপিসহ)।
- [x] **অ্যাক্টিভিটি / অডিট লগ (`/admin/audit-logs`):**
  - লগইন, মার্কস সেভ/ইমপোর্ট, হাজিরা, স্টুডেন্ট সংযোজন, বাল্ক ফটো, ফি কালেকশন, সেটিংস ও ব্যাকআপ অ্যাকশনের ফিল্টারযোগ্য লগ।
- [x] **ফি কালেকশন ও প্রিন্টেবল মানি রসিদ (`/fees`, `/fees/receipt/<id>`):**
  - ভর্তি/মাসিক/পরীক্ষার ফি সংগ্রহ, ডিসকাউন্ট হিসাব, **Student Copy + Office Copy** দ্বৈত প্রিন্টেবল মানি রসিদ (টাকা কথায়, অফলাইন QR সহ) এবং `.xlsx` এক্সপোর্ট।
- [x] **পাবলিক পোর্টাল রেজাল্ট পাবলিশ লক (`results_published`):**
  - Settings বা টপ-বার থেকে এক ক্লিকে পাবলিক পোর্টাল ও QR ভেরিফিকেশন লক/আনলক করার সুবিধা; টিচারদের জন্য ক্লাস/সাবজেক্টভিত্তিক রোল পারমিশন।
