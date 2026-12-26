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

---

## ✅ Phase 4: মাদ্রাসা/প্রতিষ্ঠানের প্রোফাইল, ডায়নামিক কমিটি, কাস্টম SEO ও শিক্ষক পাসওয়ার্ড ম্যানেজমেন্ট — **সম্পন্ন (Done)**
- [x] **ডায়নামিক মাল্টি-কমিটি ও প্রতিষ্ঠানের প্রোফাইল (`/admin/website/committee`, `/committee`):**
  - `CommitteeGroup` ও `CommitteeMember` মডেল — যত খুশি কমিটি গ্রুপ (উপদেষ্টা কমিটি, গভর্নিং বডি, মজলিসে শূরা, মজলিসে আমেলা ইত্যাদি), ১-ক্লিকে মাদ্রাসা/স্কুল প্রিসেট, সদস্যের ছবি/পদবি/মেয়াদ ও হোমপেজ হাইলাইট (`show_on_home`)।
  - হোমপেজ ও প্রোফাইলে EIIN/মাদ্রাসা কোড, প্রতিষ্ঠার সন, বোর্ড/অধিভুক্তি এবং বাংলা-ইংরেজি ইতিহাস।
- [x] **কাস্টম SEO ও গুগল র‍্যাংকিং সাপোর্ট (`/admin/website`, `/robots.txt`, `/sitemap.xml`):**
  - সাইট-ওয়াইড ও প্রতি পেজ/নোটিশভিত্তিক Meta Title, Meta Description, Keywords, Open Graph / Twitter Card, Canonical URL, Google Search Console ভেরিফিকেশন ও XSS-সেফ `EducationalOrganization` JSON-LD।
  - টেন্যান্ট-ভিত্তিক ডায়নামিক `/robots.txt` ও `/sitemap.xml` এবং প্রাইভেট/অ্যাডমিন পেজে স্বয়ংক্রিয় `noindex, nofollow`।
- [x] **শিক্ষক পাসওয়ার্ড ম্যানেজমেন্ট — ৩টি মাধ্যম:**
  - **মাধ্যম ১:** টিচার পোর্টাল (`/portal/teacher`) ও কোর `/account/password` থেকে নিজ পাসওয়ার্ড পরিবর্তন, ইমেইল সিঙ্ক (`User` ↔ `StaffProfile`) ও `_pw_fp` সেশন ইনভ্যালিডেশন।
  - **মাধ্যম ২:** পেন্ডিং রিকোয়েস্ট কিউ (`/admin/password-reset-requests`) + লাইভ ব্যাজ + ১-ক্লিক অটো/কাস্টম পাসওয়ার্ড অ্যাপ্রুভাল এবং `/add-teacher` ও `/hr/staff` থেকে সরাসরি রিসেট (প্রিভিলেজ-এস্কেলেশন গার্ডসহ)।
  - **মাধ্যম ৩:** `/settings`-এ SMTP কনফিগারেশন ও টেস্ট ইমেইল + `/forgot-password` → ৩০ মিনিটের একবার ব্যবহারযোগ্য SHA-256 হ্যাশড রিসেট লিংক (SMTP বন্ধ/ফেল হলে স্বয়ংক্রিয় অ্যাডমিন অ্যাপ্রুভাল ফলব্যাক)।

---

## ✅ Phase 5: SuperAdmin প্ল্যাটফর্ম গভর্ন্যান্স, গ্র্যানুলার RBAC ও এডিটরিয়াল ওয়ার্কফ্লো — **সম্পন্ন (Done)**

প্রতিষ্ঠানের অ্যাডমিন যেন ভুল করে টেকনিক্যাল/সিস্টেম-লেভেল সেটিংস নষ্ট না করতে পারে এবং আলাদা টিম মেম্বারদের জন্য নির্দিষ্ট রোল-ভিত্তিক অ্যাক্সেস থাকে — তার জন্য এই ধাপটি বাস্তবায়ন করা হয়েছে।

### 5.1 SuperAdmin প্ল্যাটফর্ম ও ফুটার/ব্র্যান্ডিং কন্ট্রোল (`/superadmin/platform-settings`)
- [x] **গ্লোবাল + প্রতি-টেন্যান্ট ফুটার ও কপিরাইট ম্যানেজমেন্ট:**
  - কপিরাইট সাল মোড: `Auto (বর্তমান সাল)` অথবা ম্যানুয়াল ওভাররাইড (যেমন `2026` → `2027` বা `2025–2027`) — এক জায়গা থেকে আপডেট করলেই পাবলিক ওয়েবসাইট (`base_public.html`), অ্যাডমিন ড্যাশবোর্ড (`base.html`) ও লগইন পেজ (`login.html`) সব জায়গায় স্বয়ংক্রিয়ভাবে পরিবর্তন হবে।
  - কাস্টম কপিরাইট টেক্সট, `Powered by SB EduSuite` ও `SB EduSuite Platform` লিংক দেখানো/লুকানো (হোয়াইট-লেবেল ক্লায়েন্টের জন্য) এবং ডেভেলপার ক্রেডিট কনফিগারেশন।
- [x] **মেইনটেন্যান্স মোড ও গ্লোবাল অ্যানাউন্সমেন্ট ব্যানার:**
  - পুরো প্ল্যাটফর্ম বা নির্দিষ্ট টেন্যান্টে ১-ক্লিক Maintenance Mode (পাবলিক ভিজিটর সুন্দর নোটিশ দেখবে, কিন্তু SuperAdmin লগইন করে কাজ করতে পারবে)।
  - ড্যাশবোর্ডের উপরে জরুরি প্ল্যাটফর্ম নোটিশ ব্যানার (যেমন: সার্ভার আপডেট, বিলিং রিমাইন্ডার বা নতুন ফিচার ঘোষণা)।

### 5.2 টেকনিক্যাল ও ডেঞ্জার-জোন লক (SuperAdmin-Controlled Governance)
- [x] **প্রতিষ্ঠানের Admin থেকে ঝুঁকিপূর্ণ অপশন লক করা:**
  - **Factory Reset** ও **Load Demo Data** — শুধুমাত্র SuperAdmin অ্যাক্সেস।
  - **Backup Restore** — প্রতিষ্ঠানের Admin ব্যাকআপ `.zip` ডাউনলোড করতে পারবে, কিন্তু Restore শুধুমাত্র SuperAdmin করবে।
  - **Technical SEO Lock** — Google Search Console টোকেন ও `Allow Search Indexing (robots.txt)` টগল (যেন ভুল করে সাইট `noindex` না হয়)।
  - **System Integrations & Layout Lock** — SMTP সার্ভার, Payment Gateway (SSLCommerz keys), SMS API Keys, Header/Footer Navigation JSON এবং Custom Domain।
- [x] **প্রতি টেন্যান্টে "Technical Delegation" টগল:**
  - SuperAdmin চাইলে কোনো অ্যাডভান্সড প্রতিষ্ঠানের জন্য নির্দিষ্ট অপশন (যেমন SMTP বা Custom SEO) টেম্পোরারি/পার্মানেন্টভাবে আনলক করে দিতে পারবে।
- [x] **Admin-এর জন্য ক্লিন CMS ও Settings ভিউ:**
  - প্রতিষ্ঠানের Admin দেখবে শুধু দৈনন্দিন ক্লিন কাজ: শিক্ষার্থী, একাডেমিক, রেজাল্ট, নোটিশ, পেজ কনটেন্ট, গ্যালারি, কমিটি, প্রতিষ্ঠানের প্রোফাইল, অনলাইন ভর্তি ও স্টাফ/ইউজার ম্যানেজমেন্ট।

### 5.3 গ্র্যানুলার Role-Based Access Control (RBAC) ও রোল ম্যাট্রিক্স
নতুন ২টি রোল (`editor`, `content_creator`) যুক্ত করে কেন্দ্রীয় পারমিশন ইঞ্জিন (`app/services/auth_service.py` → `@permission_required(...)`) তৈরি করা হবে:

| মডিউল / অ্যাকশন | `superadmin` | `admin` | `editor` | `content_creator` | `teacher` | `accountant` |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| প্ল্যাটফর্ম, ফুটার/কপিরাইট, মেইনটেন্যান্স, ফ্যাক্টরি রিসেট, টেকনিক্যাল SEO/SMTP | ✅ | 🔒 (SuperAdmin লক) | ❌ | ❌ | ❌ | ❌ |
| শিক্ষার্থী, একাডেমিক সেটআপ, রেজাল্ট পাবলিশ, ভর্তি অ্যাপ্রুভাল, স্টাফ ও ইউজার রোল তৈরি | ✅ | ✅ | ❌ | ❌ | ❌ | ❌ |
| নোটিশ, পেজ, গ্যালারি, কমিটি — ড্রাফট তৈরি ও নিজের ড্রাফট এডিট | ✅ | ✅ | ✅ | ✅ | ❌ | ❌ |
| নোটিশ, পেজ, গ্যালারি, কমিটি — সরাসরি পাবলিশ, এডিট, অ্যাপ্রুভ ও ডিলিট | ✅ | ✅ | ✅ | ❌ (রিভিউ কিউ) | ❌ | ❌ |
| মার্কস এন্ট্রি, হাজিরা, হোমওয়ার্ক, রুটিন, প্রশ্নপত্র বিল্ডার | ✅ | ✅ | ❌ | ❌ | ✅ (নিজ বিষয়) | ❌ |
| ফি কালেকশন, ভাউচার, ক্যাশবুক, লেজার, পেরোল | ✅ | ✅ | ❌ | ❌ | ❌ | ✅ |
| নিজ প্রোফাইল পাসওয়ার্ড পরিবর্তন ও রিসেট রিকোয়েস্ট | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |

### 5.4 ইউজার ও রোল ম্যানেজমেন্ট (`/admin/users`) এবং এডিটরিয়াল ওয়ার্কফ্লো
- [x] **ডেডিকেটেড User & Role Management পেজ (`/admin/users`):**
  - প্রতিষ্ঠানের Admin নতুন `editor`, `content_creator`, `accountant`, `teacher` অ্যাকাউন্ট তৈরি, রোল পরিবর্তন, অ্যাকাউন্ট Active/Suspend টগল এবং পাসওয়ার্ড রিসেট করতে পারবে (কঠোর প্রিভিলেজ-এস্কেলেশন গার্ডসহ — Admin কখনো SuperAdmin বা অন্য Admin-এর রোল পরিবর্তন/রিসেট করতে পারবে না)।
- [x] **Content Creator → Editor/Admin অ্যাপ্রুভাল ওয়ার্কফ্লো:**
  - `WebsiteNotice`, `WebsitePage` ও `WebsiteGallery`-তে `created_by_id`, `review_status` (`draft` / `pending_review` / `published` / `rejected`) এবং `reviewed_by_id` যুক্ত করা।
  - `content_creator` কোনো নোটিশ/পেজ/গ্যালারি সাবমিট করলে সেটি সরাসরি পাবলিক সাইটে না গিয়ে **Pending Review** কিউতে যাবে; `editor` বা `admin` প্রিভিউ দেখে ১ ক্লিকে **Approve & Publish** অথবা নোটসহ **Send Back to Draft** করবে।

---

## ✅ Phase 6: অতিরিক্ত প্রোডাকশন ও SaaS ফিচার (Production & SaaS Enhancements) — **সম্পন্ন (Done)**

সিস্টেমটিকে আরও নির্ভরযোগ্য, নিরাপদ ও প্রফেশনাল করতে Phase 6-এর সবগুলো ফিচার বাস্তবায়ন করা হয়েছে:

- [x] **1. SuperAdmin Impersonation ("Login as Institution Admin"):**
  - `/superadmin/tenants/<id>/impersonate` ও `/superadmin/exit-impersonation` — পাসওয়ার্ড না জেনেই SuperAdmin ১ ক্লিকে যেকোনো মাদ্রাসা/স্কুলের ড্যাশবোর্ডে প্রবেশ করে সমস্যা দেখতে পারবে (উপরে লাল ব্যানার ও "Exit Impersonation" বাটনসহ, সম্পূর্ণ অডিট লগড)।
- [x] **2. Scheduled Publishing ও Auto-Expiry (নোটিশ ও ভর্তি ব্যানার):**
  - `WebsiteNotice` (`publish_at`, `expires_at`) ও হোমপেজ ভর্তি ব্যানারে (`admission_banner_*`) নির্ধারিত সময়ে অটো প্রকাশ এবং মেয়াদ শেষ হলে অটো আর্কাইভ।
- [x] **3. Soft Delete / ৩০ দিনের Recycle Bin (Trash):**
  - `/admin/website/trash` — নোটিশ, কাস্টম পেজ, কমিটি গ্রুপ/সদস্য বা গ্যালারি ছবি ডিলিট হলে ৩০ দিনের মধ্যে Admin/SuperAdmin ১ ক্লিকে Restore বা মেয়াদোত্তীর্ণ আইটেম Purge করতে পারবে।
- [x] **4. রোল-ভিত্তিক সূক্ষ্ম পারমিশন ওভাররাইড (Per-User Permission Flags):**
  - `User.permission_overrides` (JSON `grant` / `revoke`) — `/admin/users` থেকে নির্দিষ্ট ইউজারের জন্য নিরাপদ পারমিশন ওভাররাইড (যেমন সিনিয়র `content_creator`-কে সরাসরি গ্যালারি পাবলিশ বা নির্দিষ্ট `teacher`-কে নোটিশ ড্রাফট লেখার অনুমতি)।
- [x] **5. অ্যাকাউন্ট সিকিউরিটি হার্ডেনিং:**
  - `must_change_password` (**Force Password Change on Next Login**) ও `is_active` (**Suspend / Deactivate** তাৎক্ষণিক সেশন ইনভ্যালিডেশনসহ)।
- [x] **6. টেন্যান্ট স্টোরেজ কোটা ও অটোমেটেড অফসাইট ব্যাকআপ অ্যালার্ট:**
  - `SchoolTenant.storage_quota_mb`, `/superadmin/health` ও `/superadmin/health.json` — প্রতি প্রতিষ্ঠানের আপলোড + SQLite ডাটাবেজ সাইজ মনিটরিং, কোটার ৮০% পূর্ণ হলে সতর্কবার্তা এবং ব্যাকআপ সতেজতা/অফসাইট অ্যালার্ট।
- [x] **7. পাবলিক সাইট পারফরম্যান্স ও ডিজিটাল রিচ:**
  - নোটিশ বোর্ডের জন্য RSS 2.0 Feed (`/notices.xml`), আপলোডকৃত CMS ছবির অটো `WebP` কনভার্সন (`save_webp_optimized_image`) এবং হোয়াটসঅ্যাপ/ফেসবুক শেয়ারের জন্য ১২০×৬৩০ অটো-অপ্টিমাইজড OG কার্ড (`/og-card.png`)।

---

## ✅ Phase 7: অটোমেটেড অ্যালার্ট, মাদ্রাসা-আবাসিক মডিউল, কোয়েশ্চেন ব্যাংক ও 2FA সিকিউরিটি (Production Expansion) — **সম্পন্ন (Done)**

- [x] **7.1 অটোমেটেড গার্ডিয়ান অ্যালার্ট হাব (`/alerts`):**
  - ১ ক্লিকে অনুপস্থিত শিক্ষার্থীদের অভিভাবকদের SMS/WhatsApp অ্যালার্ট, মাসিক বকেয়া ফি রিমাইন্ডার, শ্রেণিভিত্তিক পরীক্ষার রেজাল্ট ব্লাস্ট এবং `NotificationLog` ডেলিভারি হিস্ট্রি ও **Retry** বাটন।
- [x] **7.2 মাদ্রাসা হিফজ/নাজেরা ট্র্যাকার (`/hifz`) ও হোস্টেল/বোর্ডিং ম্যানেজমেন্ট (`/hostel`):**
  - দৈনিক **সবক, সাতসবক ও আমুখতা** প্রগ্রেস ট্র্যাকিং, প্রিন্টেবল মাসিক হিফজ রিপোর্ট কার্ড (`/hifz/report/<id>`) এবং প্যারেন্ট পোর্টালে হিফজ অগ্রগতি প্রদর্শন।
  - আবাসিক রুম ও সিট ক্যাপাসিটি গার্ড, অটো-ভাউচারসহ মাসিক বোর্ডিং ফি কালেকশন এবং দৈনিক বাজার ও মিল রেট লেজার।
- [x] **7.3 কোয়েশ্চেন ব্যাংক v2 (`/questions/bank`) ও এক্সাম হল রোস্টার (`/exams/hall-roster`):**
  - বিষয় ও অধ্যায়ভিত্তিক পুনঃব্যবহারযোগ্য প্রশ্নভান্ডার (MCQ/CQ/Short/Arabic) এবং ১ ক্লিকে প্রশ্ন ও অপশন শাফল করে **সেট ক (Set A) ও সেট খ (Set B)** তৈরি।
  - পরীক্ষার হল ইনভিজিলেটর ডিউটি রোস্টার ও প্রিন্টেবল পরীক্ষার্থী স্বাক্ষর শিট (`/exams/hall-roster/print`)।
- [x] **7.4 টেন্যান্ট সেলফ-সার্ভিস বিলিং পোর্টাল (`/admin/billing`) ও অটোমেটেড ক্রন শিডিউলার:**
  - টেন্যান্ট অ্যাডমিনের জন্য প্ল্যান, মডিউল, স্টোরেজ ব্যবহার, ইনভয়েস প্রিন্ট এবং বিকাশ/নগদ রিনিউয়াল `TrxID` সাবমিশন।
  - `app/services/scheduler_service.py`, `tools/run_scheduled_jobs.py` ও SuperAdmin ১-ক্লিক **Run Scheduled Jobs** (`/superadmin/run-jobs`) — অটো ব্যাকআপ, ৩০ দিনের পুরোনো ট্র্যাশ ক্লিনআপ, আইডেমপোটেন্ট মাসিক ইনভয়েস ও ৭ দিনের মেয়াদ সতর্কতা।
- [x] **7.5 অফলাইন 2FA (TOTP), অ্যাক্টিভ সেশন ম্যানেজার, একাডেমিক অ্যানালিটিক্স ও অডিট এক্সপোর্ট:**
  - ১০০% অফলাইন pure-Python RFC 6238 Authenticator App 2FA + অ্যাক্টিভ ডিভাইস সেশন লগআউট/রিভোক (`/account/security`, `/login/2fa`)।
  - সাময়িক তুলনামূলক ফলাফল অ্যানালিটিক্স, দুর্বল শিক্ষার্থী (<৪০% বা ফেল) ও সেরা উন্নতি শনাক্তকরণ (`/analytics`) এবং অডিট লগ `.xlsx`/`.csv` এক্সপোর্ট (`/admin/audit-logs/export`)।
- [x] **7.6 প্যারেন্ট পোর্টাল অনলাইন ছুটির আবেদন (`/leaves/students`) ও এক্সেল স্মার্ট ড্রাই-রান ভ্যালিডেটর (`/import/validate`):**
  - অভিভাবক পোর্টাল থেকে শিক্ষার্থীর ছুটির আবেদন -> শিক্ষক/অ্যাডমিন অনুমোদন/বাতিল।
  - ডাটাবেজে কোনো লেখা ছাড়াই `.xlsx` ফাইল প্রি-ভ্যালিডেশন (ডুপ্লিকেট রোল, মিসিং নাম ও সীমাতিরিক্ত নম্বর শনাক্তকরণ)।

---

## 📋 Phase 5 বাস্তবায়ন ক্রম (Execution Order)
1. **Sprint 1 — Schema & Governance Foundation:** `PlatformSetting` (গ্লোবাল ফুটার/কপিরাইট/হোয়াইট-লেবেল/মেইনটেন্যান্স), `SystemSetting` টেন্যান্ট ওভাররাইড + লক ফ্ল্যাগ, `User.is_active` / `must_change_password` ও এডিটরিয়াল রিভিউ কলাম অটো-মাইগ্রেশন।
2. **Sprint 2 — SuperAdmin Controls & Clean Admin UI:** `/superadmin/platform-settings` UI, ডায়নামিক ফুটার/কপিরাইট টেমপ্লেট ইন্টিগ্রেশন, ডেঞ্জার-জোন ও টেকনিক্যাল সেটিংস গার্ড।
3. **Sprint 3 — Granular RBAC & User Management:** `@permission_required` ডেকোরেটর, `editor` ও `content_creator` রোল, `/admin/users` CRUD, ও রোল-ভিত্তিক ক্লিন সাইডবার/ড্রয়ার।
4. **Sprint 4 — Editorial Review Queue & Full Tests:** `Pending Review` অ্যাপ্রুভাল কিউ, বাংলা অনুবাদ (`bn.json`) এবং RBAC/Tenant-Isolation/Governance ইউনিট টেস্ট স্যুট (১০০% পাস)।

