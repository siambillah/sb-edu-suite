"""Bidirectional EN <-> BN translator for Flask flash() messages.

Supports:
- Leading emoji preservation (e.g. '✅ ', '❌ ', '⚠️ ', 'ℹ️ ', '🗑️ ', '🔒 ', '🔓 ', '🎓 ', '🔌 ')
- Exact static phrase lookup (both EN -> BN and BN -> EN)
- Dynamic f-string regex pattern templates (e.g. Voucher / Student / Branch / Staff / Tenant messages)
- Fallback to app/translations/bn.json via translate()
"""

import re

_EMOJI_PREFIX_RE = re.compile(
    r'^((?:✅|❌|⚠️|⚠|ℹ️|ℹ|🗑️|🗑|🔒|🔓|🎓|🔌)\s*)+'
)

# Exact EN -> BN flash messages
EN_TO_BN = {
    # Auth & Login
    "Logged in successfully!": "সফলভাবে লগইন হয়েছে!",
    "Invalid username or password.": "ভুল ইউজারনেম অথবা পাসওয়ার্ড।",
    "You have been logged out.": "আপনি সফলভাবে লগআউট হয়েছেন।",
    "Admin already exists! Please login.": "অ্যাডমিন অ্যাকাউন্ট ইতিমধ্যেই আছে! অনুগ্রহ করে লগইন করুন।",
    # Academic
    "Class added successfully!": "শ্রেণি সফলভাবে যুক্ত হয়েছে!",
    "Please select a valid class.": "অনুগ্রহ করে একটি সঠিক শ্রেণি নির্বাচন করুন।",
    "Section added successfully!": "সেকশন সফলভাবে যুক্ত হয়েছে!",
    "Please select at least one class.": "অনুগ্রহ করে অন্তত একটি শ্রেণি নির্বাচন করুন।",
    "Subject added successfully to selected classes!": "নির্বাচিত শ্রেণিগুলোতে বিষয় সফলভাবে যুক্ত হয়েছে!",
    "Exam added successfully!": "পরীক্ষা সফলভাবে যুক্ত হয়েছে!",
    "Subject updated successfully!": "বিষয় সফলভাবে আপডেট হয়েছে!",
    "Class updated successfully!": "শ্রেণি সফলভাবে আপডেট হয়েছে!",
    "Section updated successfully!": "সেকশন সফলভাবে আপডেট হয়েছে!",
    "Exam updated successfully!": "পরীক্ষা সফলভাবে আপডেট হয়েছে!",
    # Marks & Exams
    "Please select Subject and Exam properly before saving marks.": "নম্বর সংরক্ষণের আগে অনুগ্রহ করে বিষয় ও পরীক্ষা সঠিকভাবে নির্বাচন করুন।",
    "Marks saved and updated successfully!": "নম্বর সফলভাবে সংরক্ষণ ও আপডেট হয়েছে!",
    "Please upload a valid Excel file (.xlsx)": "অনুগ্রহ করে একটি সঠিক Excel ফাইল (.xlsx) আপলোড করুন।",
    "Uploaded Excel file is empty!": "আপলোড করা Excel ফাইলটি খালি!",
    "Invalid Exam selected.": "অবৈধ পরীক্ষা নির্বাচন করা হয়েছে।",
    "Please select all 3 exams to calculate the annual result.": "বার্ষিক ফলাফল হিসাব করতে ৩টি পরীক্ষাই নির্বাচন করুন।",
    "Please select a Class first to export Excel.": "Excel এক্সপোর্ট করতে প্রথমে একটি শ্রেণি নির্বাচন করুন।",
    # HR & Biometric
    "Staff status updated.": "স্টাফের স্ট্যাটাস আপডেট হয়েছে।",
    "Staff name is required.": "স্টাফের নাম দেওয়া বাধ্যতামূলক।",
    "Staff code already exists.": "এই স্টাফ কোডটি ইতিমধ্যেই ব্যবহৃত হচ্ছে।",
    "Device name and serial number are required.": "ডিভাইসের নাম এবং সিরিয়াল নম্বর বাধ্যতামূলক।",
    "Serial number already registered to another device.": "এই সিরিয়াল নম্বরটি অন্য একটি ডিভাইসে নিবন্ধিত আছে।",
    "A biometric device with this serial number already exists.": "এই সিরিয়াল নম্বরে একটি বায়োমেট্রিক ডিভাইস ইতিমধ্যেই আছে।",
    "Please choose a .dat, .csv, or .xlsx biometric log file.": "অনুগ্রহ করে একটি .dat, .csv অথবা .xlsx বায়োমেট্রিক লগ ফাইল নির্বাচন করুন।",
    "Unsupported file type. Upload .dat, .csv, or .xlsx.": "অসমর্থিত ফাইল টাইপ। .dat, .csv অথবা .xlsx আপলোড করুন।",
    "No valid punch records found in uploaded file.": "আপলোড করা ফাইলে কোনো বৈধ পাঞ্চ রেকর্ড পাওয়া যায়নি।",
    "No staff profile is linked to your user account.": "আপনার ইউজার অ্যাকাউন্টের সাথে কোনো স্টাফ প্রোফাইল যুক্ত নেই।",
    "No staff profile found to apply for leave.": "ছুটির আবেদনের জন্য কোনো স্টাফ প্রোফাইল পাওয়া যায়নি।",
    "Valid start date and end date are required.": "সঠিক শুরুর ও শেষের তারিখ দেওয়া বাধ্যতামূলক।",
    "End date cannot be earlier than start date.": "শেষের তারিখ শুরুর তারিখের আগে হতে পারবে না।",
    "Leave request is already approved.": "ছুটির আবেদনটি ইতিমধ্যেই অনুমোদিত হয়েছে।",
    "Leave request rejected.": "ছুটির আবেদন প্রত্যাখ্যাত হয়েছে।",
    # Operations / Students
    "Invalid sample template requested.": "অবৈধ স্যাম্পল টেমপ্লেট অনুরোধ করা হয়েছে।",
    "Excel file is empty!": "Excel ফাইলটি খালি!",
    "Settings, Branding, Admit Rules & ID Card defaults updated successfully!": "সেটিংস, ব্র্যান্ডিং, প্রবেশপত্রের নিয়ম ও আইডি কার্ডের ডিফল্ট তথ্য সফলভাবে আপডেট হয়েছে!",
    "Google Account Successfully Connected!": "গুগল অ্যাকাউন্ট সফলভাবে যুক্ত হয়েছে!",
    # Portal
    "Child selection cleared.": "শিক্ষার্থী নির্বাচন বাতিল করা হয়েছে।",
    "Please enter a valid Student ID.": "অনুগ্রহ করে একটি সঠিক স্টুডেন্ট আইডি দিন।",
    "Student not found in this school! Please verify Student ID.": "এই প্রতিষ্ঠানে শিক্ষার্থী পাওয়া যায়নি! স্টুডেন্ট আইডি যাচাই করুন।",
    "Phone number did not match registered guardian phone.": "ফোন নম্বরটি নিবন্ধিত অভিভাবকের নম্বরের সাথে মিলছে না।",
    "Permission denied.": "অনুমতি নেই।",
    "Title and Class are required.": "শিরোনাম ও শ্রেণি দেওয়া বাধ্যতামূলক।",
    "Homework posted successfully!": "হোমওয়ার্ক সফলভাবে পোস্ট হয়েছে!",
    "Homework deleted.": "হোমওয়ার্ক মুছে ফেলা হয়েছে।",
    "Exam, Class, and Exam Date are required.": "পরীক্ষা, শ্রেণি এবং পরীক্ষার তারিখ বাধ্যতামূলক।",
    "Exam routine entry added!": "পরীক্ষার রুটিন যুক্ত হয়েছে!",
    "Class and Day are required.": "শ্রেণি ও বার নির্বাচন বাধ্যতামূলক।",
    "Class routine entry added!": "ক্লাস রুটিন যুক্ত হয়েছে!",
    "Class routine entry deleted.": "ক্লাস রুটিন মুছে ফেলা হয়েছে।",
    "Exam routine entry deleted.": "পরীক্ষার রুটিন মুছে ফেলা হয়েছে।",
    # Reports
    "Student not found! Please check Class, Roll Number (e.g. 01) or Student ID (e.g. 20251001).": "শিক্ষার্থী পাওয়া যায়নি! অনুগ্রহ করে শ্রেণি, রোল নম্বর (যেমন: 01) বা স্টুডেন্ট আইডি (যেমন: 20251001) যাচাই করুন।",
    "Student not found! Check Class, Roll Number (01) or Student ID (20251001).": "শিক্ষার্থী পাওয়া যায়নি! শ্রেণি, রোল নম্বর (01) বা স্টুডেন্ট আইডি (20251001) যাচাই করুন।",
    # SuperAdmin
    "School Name and valid Slug are required.": "স্কুলের নাম ও বৈধ স্লাগ (Slug) দেওয়া বাধ্যতামূলক।",
    "Tenant admin username is required.": "টেন্যান্ট অ্যাডমিন ইউজারনেম বাধ্যতামূলক।",
    "The primary default school tenant cannot be suspended.": "প্রাইমারি ডিফল্ট স্কুল টেন্যান্টটি সাসপেন্ড করা যাবে না।",
    "Branch name is required.": "শাখার নাম দেওয়া বাধ্যতামূলক।",
    "Switched to All Branches (Consolidated View).": "সকল শাখা (একীভূত ভিউ)-তে পরিবর্তন করা হয়েছে।",
    "Invalid or inactive branch selected.": "অবৈধ বা নিষ্ক্রিয় শাখা নির্বাচন করা হয়েছে।",
    "Please select a valid branch.": "অনুগ্রহ করে একটি সঠিক শাখা নির্বাচন করুন।",
    "Invalid billing month format. Use YYYY-MM.": "বিলিং মাসের ফরম্যাট সঠিক নয়। YYYY-MM ফরম্যাট ব্যবহার করুন।",
    "Invalid invoice status.": "অবৈধ ইনভয়েস স্ট্যাটাস।",
}

# Exact BN -> EN flash messages (for English UI mode)
BN_TO_EN = {
    "অনুগ্রহ করে প্রথমে লগইন করুন।": "Please log in first.",
    "আপনার এই পেজটি দেখার পারমিশন নেই!": "You do not have permission to view this page!",
    "আপনার এই হিসাব বা পেমেন্ট পেজটি দেখার পারমিশন নেই!": "You do not have permission to view this accounts or payment page!",
    "শুধুমাত্র SuperAdmin এই পেজটি অ্যাক্সেস করতে পারবেন!": "Only SuperAdmin can access this page!",
    "শুধুমাত্র অ্যাডমিন বা শিক্ষকরা এই পেজটি দেখতে পারবেন!": "Only admins or teachers can view this page!",
    "আপনার এই বিষয়ে নম্বর ইনপুট দেওয়ার পারমিশন নেই!": "You do not have permission to enter marks for this subject!",
    "ক্লাস, বিষয় এবং পরীক্ষা নির্বাচন করুন।": "Please select Class, Subject, and Exam.",
    "নির্বাচিত বিষয়টি এই ক্লাসের জন্য সঠিক নয়।": "The selected subject does not belong to this class.",
    "আপনার এই বিষয়ে নম্বর ইমপোর্ট করার পারমিশন নেই!": "You do not have permission to import marks for this subject!",
    "হাজিরা সেভ করতে ক্লাস নির্বাচন করুন।": "Please select a class to save attendance.",
    "আপনার এই ক্লাসের হাজিরা নেওয়ার পারমিশন নেই!": "You do not have permission to take attendance for this class!",
    "শিক্ষার্থী পাওয়া যায়নি! সঠিক Student ID বা Class + Roll দিন।": "Student not found! Please provide a valid Student ID or Class + Roll.",
    "শিক্ষার্থী পাওয়া যায়নি! সঠিক Student ID (যেমন: 20251001) অথবা Class ও Roll দিন।": "Student not found! Please provide a valid Student ID (e.g. 20251001) or Class and Roll.",
    "অনুগ্রহ করে সঠিক টাকার পরিমাণ (Paid Amount) দিন।": "Please enter a valid Paid Amount.",
    "অনুগ্রহ করে একটি `.zip` ব্যাকআপ ফাইল নির্বাচন করুন।": "Please select a `.zip` backup file.",
    "শুধু অ্যাডমিন লাইসেন্স পরিবর্তন করতে পারবেন।": "Only admins can modify the license.",
    "লাইসেন্স কী মুছে ফেলা হয়েছে। এখন Trial Mode চালু আছে।": "License key removed. Trial Mode is now active.",
    "আপনার স্কুলের সেটাপ সফলভাবে সম্পন্ন হয়েছে!": "Your school setup has been completed successfully!",
    "নিশ্চিত করতে বক্সে `RESET` লিখে সাবমিট করুন।": "Type `RESET` in the box and submit to confirm.",
    "সব পুরোনো ডাটা মুছে ফেলা হয়েছে! এখন নতুন স্কুলের তথ্য সেটাপ করুন।": "All old data has been cleared! Please set up your new school now.",
    "অনুমোদিত ফাইল ফরম্যাট নয় (PDF, DOCX, XLSX, PPTX, TXT বা ছবি আপলোড করুন)।": "Unsupported file format (upload PDF, DOCX, XLSX, PPTX, TXT, or an image).",
    "অনুমোদিত ছবির ফরম্যাট নয় (PNG, JPG, WEBP, GIF আপলোড করুন)।": "Unsupported image format (upload PNG, JPG, WEBP, or GIF).",
    "প্রশ্নপত্র সফলভাবে সংরক্ষণ করা হয়েছে!": "Question paper saved successfully!",
    "প্রশ্নপত্র আপডেট করা হয়েছে!": "Question paper updated!",
    "প্রশ্নপত্রের কপি তৈরি করা হয়েছে।": "Question paper duplicated.",
    "প্রশ্নপত্র মুছে ফেলা হয়েছে।": "Question paper deleted.",
    "৭ দিনের ট্রায়াল মেয়াদ শেষ! সফটওয়্যার ব্যবহার অব্যাহত রাখতে লাইসেন্স কী অ্যাক্টিভেট করুন।": "Your 7-day trial has expired! Please activate a license key to continue.",
    "রেজাল্ট এখন পাবলিক পোর্টালে প্রকাশিত (Published) হয়েছে!": "Results are now published on the public portal!",
    "পাবলিক পোর্টালে রেজাল্ট লক (Hidden) করা হয়েছে। শুধু লগইন করা অ্যাডমিন/শিক্ষকরা দেখতে পারবেন।": "Results are now hidden on the public portal. Only logged-in admins/teachers can view them.",
    "শিক্ষকের নাম, ইউজারনেম এবং পাসওয়ার্ড দেওয়া বাধ্যতামূলক।": "Teacher name, username, and password are required.",
    "ইউজারনেমে কোনো স্পেস রাখা যাবে না।": "Username cannot contain spaces.",
    "এই ইউজারনেমটি আগে থেকেই ব্যবহার করা হচ্ছে! অন্য নাম দিন।": "This username is already taken! Please choose another.",
    "অনুগ্রহ করে শিক্ষক, ক্লাস এবং অন্তত একটি বিষয় নির্বাচন করুন।": "Please select a teacher, class, and at least one subject.",
    "শুধুমাত্র শিক্ষক অ্যাকাউন্টে বিষয় অ্যাসাইন করা যাবে।": "Subjects can only be assigned to teacher accounts.",
    "নির্বাচিত বিষয়গুলো ইতিমধ্যেই এই শিক্ষকের জন্য অ্যাসাইন করা আছে।": "The selected subjects are already assigned to this teacher.",
    "বিষয়ের পারমিশন মুছে ফেলা হয়েছে।": "Subject permission removed.",
    "অ্যাডমিন একাউন্ট ডিলিট করা যাবে না!": "Admin account cannot be deleted!",
    "ফলাফল এখনো প্রকাশিত হয়নি। রেজাল্ট পাবলিশ হওয়ার পর পুনরায় চেষ্টা করুন।": "Results are not published yet. Please try again after results are published.",
    "ফলাফল এখনো প্রকাশিত হয়নি! রেজাল্ট পাবলিশ হওয়ার পর QR ভেরিফিকেশন চালু হবে।": "Results are not published yet! QR verification will be enabled once results are published.",
    "স্টুডেন্ট পাওয়া যায়নি! সঠিক স্টুডেন্ট আইডি (যেমন: 20251001) অথবা ক্লাস ও রোল নম্বর চেক করুন।": "Student not found! Please check the Student ID (e.g. 20251001) or Class and Roll Number.",
    "ফোন নম্বরটি মিলছে না! স্কুলে দেওয়া সঠিক নম্বরটি দিন।": "Phone number did not match! Enter the registered number provided to the school.",
    "এই আইডির কোনো ভেরিফাইড শিক্ষার্থী ডাটাবেজে পাওয়া যায়নি!": "No verified student was found in the database for this ID!",
    "Google Sync চালু করতে নিচের Google Cloud Setup সেকশনে `client_secret.json` আপলোড করুন।": "To enable Google Sync, upload `client_secret.json` in the Google Cloud Setup section below.",
    "অনুগ্রহ করে Google Cloud থেকে ডাউনলোড করা `client_secret.json` ফাইল নির্বাচন করুন।": "Please select the `client_secret.json` file downloaded from Google Cloud.",
    "এটি সঠিক Google OAuth `client_secret.json` ফাইল নয়!": "This is not a valid Google OAuth `client_secret.json` file!",
    'Google `client_secret.json` সেভ হয়েছে! এখন "Connect Google Account" বাটনে ক্লিক করুন।': 'Google `client_secret.json` saved! Now click "Connect Google Account".',
    "Google Account ডিসকানেক্ট করা হয়েছে। এখন নতুন স্কুলের একাউন্ট যুক্ত করতে পারবেন।": "Google Account disconnected. You can now connect a new school account.",
    "আগে Settings → Google Cloud Setup থেকে `client_secret.json` আপলোড করুন।": "First upload `client_secret.json` under Settings → Google Cloud Setup.",
    "লাইভ ডেমো স্যান্ডবক্স চালু হয়েছে! সব ফিচার পরীক্ষা করে দেখুন।": "Live demo sandbox started! Feel free to explore all features.",
    "লাইভ ডেমো সেশন থেকে বের হয়েছেন।": "Exited live demo session.",
    "Source Session এবং Target Session একই হতে পারবে না!": "Source Session and Target Session cannot be the same!",
    "ইমপোর্ট করার আগে অন্তত একটি ক্লাস তৈরি করুন।": "Please create at least one class before importing.",
    "অনুগ্রহ করে অন্তত একটি ছবি অথবা .zip ফাইল নির্বাচন করুন।": "Please select at least one image or .zip file.",
    "কোনো শিক্ষার্থীর সাথে ছবি ম্যাচ হয়নি! ফাইলের নাম Student ID (যেমন: 20261001.jpg) অথবা ক্লাস সিলেক্ট করে রোল (01.jpg) হিসেবে রাখুন।": "No photos matched any student! Name files by Student ID (e.g. 20261001.jpg) or select a class and use Roll (01.jpg).",
    "মাদ্রাসা ও বোর্ডিং হিসাব খাতসমূহ সফলভাবে লোড হয়েছে! / Madrasa preset account heads loaded.": "Madrasa & boarding preset account heads loaded successfully!",
}

# Dynamic regex patterns: (compiled_regex, replacement_template_using_groups)
_EN_TO_BN_PATTERNS = [
    (re.compile(r'^Voucher (.+) created successfully\.$'), r'ভাউচার \1 সফলভাবে তৈরি হয়েছে।'),
    (re.compile(r'^Voucher (.+) deleted\.$'), r'ভাউচার \1 মুছে ফেলা হয়েছে।'),
    (re.compile(r'^(.+) status updated\.$'), r'\1-এর স্ট্যাটাস আপডেট হয়েছে।'),
    (re.compile(r"^Account head '(.+)' added\.$"), r"হিসাব খাত '\1' যুক্ত হয়েছে।"),
    (re.compile(r"^Staff '(.+)' deleted\.$"), r"স্টাফ '\1' মুছে ফেলা হয়েছে।"),
    (re.compile(r"^Staff '(.+)' updated successfully\.$"), r"স্টাফ '\1' সফলভাবে আপডেট হয়েছে।"),
    (re.compile(r"^Staff '(.+)' \((.+)\) added successfully\.$"), r"স্টাফ '\1' (\2) সফলভাবে যুক্ত হয়েছে।"),
    (re.compile(r"^Device '(.+)' is now (Active|Inactive)\.$"), lambda m: f"ডিভাইস '{m.group(1)}' এখন {'সক্রিয়' if m.group(2) == 'Active' else 'নিষ্ক্রিয়'}।"),
    (re.compile(r"^Device '(.+)' deleted\.$"), r"ডিভাইস '\1' মুছে ফেলা হয়েছে।"),
    (re.compile(r"^Device '(.+)' updated\.$"), r"ডিভাইস '\1' আপডেট হয়েছে।"),
    (re.compile(r"^Biometric device '(.+)' registered\.$"), r"বায়োমেট্রিক ডিভাইস '\1' নিবন্ধিত হয়েছে।"),
    (re.compile(r"^Failed to parse biometric file: (.+)$"), r"বায়োমেট্রিক ফাইল পার্স করতে ব্যর্থ হয়েছে: \1"),
    (re.compile(r"^Staff attendance saved for (.+) \((\d+) records\)\.$"), r"\1 তারিখের স্টাফ হাজিরা সংরক্ষিত হয়েছে (\2টি রেকর্ড)।"),
    (re.compile(r"^Leave request submitted for (\d+) day\(s\)\.$"), r"\1 দিনের ছুটির আবেদন জমা হয়েছে।"),
    (re.compile(r"^Leave approved and (\d+) attendance day\(s\) marked as Leave\.$"), r"ছুটি অনুমোদিত হয়েছে এবং \1 দিনের হাজিরা 'ছুটি' হিসেবে চিহ্নিত হয়েছে।"),
    (re.compile(r"^Leave request is already (.+)\.$"), r"ছুটির আবেদনটি ইতিমধ্যেই \1 অবস্থায় আছে।"),
    (re.compile(r"^Payroll processed for (.+): (\d+) salary payment\(s\) created\.$"), r"\1 মাসের বেতন প্রসেস হয়েছে: \2টি পেমেন্ট তৈরি হয়েছে।"),
    (re.compile(r"^Salary paid to (.+) for (.+)\.$"), r"\1-কে \2 মাসের বেতন পরিশোধ করা হয়েছে।"),
    (re.compile(r"^Salary for (.+) \((.+)\) was already paid\.$"), r"\1 (\2)-এর বেতন ইতিমধ্যেই পরিশোধ করা হয়েছে।"),
    (re.compile(r"^Error saving marks: (.+)$"), r"নম্বর সংরক্ষণে ত্রুটি: \1"),
    (re.compile(r"^(\d+) students marks imported & updated successfully!$"), r"\1 জন শিক্ষার্থীর নম্বর সফলভাবে ইমপোর্ট ও আপডেট হয়েছে!"),
    (re.compile(r"^Error importing marks: (.+)$"), r"নম্বর ইমপোর্টে ত্রুটি: \1"),
    (re.compile(r"^Auto snapshot saved: (.+)$"), r"অটো স্ন্যাপশট সংরক্ষিত হয়েছে: \1"),
    (re.compile(r"^License Activation Failed: (.+)$"), r"লাইসেন্স অ্যাক্টিভেশন ব্যর্থ হয়েছে: \1"),
    (re.compile(r"^Showing portal for (.+)$"), r"\1-এর পোর্টাল দেখানো হচ্ছে।"),
    (re.compile(r"^Student added successfully! Auto-Generated ID: (.+) \| Roll: (.+)$"), r"শিক্ষার্থী সফলভাবে যুক্ত হয়েছে! অটো আইডি: \1 | রোল: \2"),
    (re.compile(r"^Student updated! ID: (.+) \| Roll: (.+)$"), r"শিক্ষার্থীর তথ্য আপডেট হয়েছে! আইডি: \1 | রোল: \2"),
    (re.compile(r'^Student "(.+)" deleted successfully\.$'), r'শিক্ষার্থী "\1" সফলভাবে মুছে ফেলা হয়েছে।'),
    (re.compile(r"^(\d+) students imported with Auto-Generated Unique IDs!$"), r"\1 জন শিক্ষার্থী অটো-জেনারেটেড ইউনিক আইডিসহ ইমপোর্ট হয়েছে!"),
    (re.compile(r"^Error importing file: (.+)$"), r"ফাইল ইমপোর্টে ত্রুটি: \1"),
    (re.compile(r'^Slug "(.+)" is already in use\. Please choose another\.$'), r'স্লাগ "\1" ইতিমধ্যেই ব্যবহৃত হচ্ছে। অন্যটি নির্বাচন করুন।'),
    (re.compile(r'^Custom domain "(.+)" is already assigned to another tenant\.$'), r'কাস্টম ডোমেইন "\1" অন্য একটি টেন্যান্টে যুক্ত আছে।'),
    (re.compile(r'^Custom domain "(.+)" is already used by "(.+)"\.$'), r'কাস্টম ডোমেইন "\1" ইতিমধ্যেই "\2" ব্যবহার করছে।'),
    (re.compile(r'^Tenant "(.+)" status changed to (.+)\.$'), r'টেন্যান্ট "\1"-এর স্ট্যাটাস পরিবর্তন করে \2 করা হয়েছে।'),
    (re.compile(r'^Tenant "(.+)" updated\.$'), r'টেন্যান্ট "\1" আপডেট হয়েছে।'),
    (re.compile(r'^Tenant "(.+)" \((.+)\) created with admin "(.+)"!$'), r'টেন্যান্ট "\1" (\2) অ্যাডমিন "\3" সহ তৈরি হয়েছে!'),
    (re.compile(r'^Branch "(.+)" status updated\.$'), r'শাখা "\1"-এর স্ট্যাটাস আপডেট হয়েছে।'),
    (re.compile(r'^Branch "(.+)" added!$'), r'শাখা "\1" যুক্ত হয়েছে!'),
    (re.compile(r'^Branch "(.+)" (activated|deactivated)\.$'), lambda m: f'শাখা "{m.group(1)}" {"সক্রিয়" if m.group(2) == "activated" else "নিষ্ক্রিয়"} করা হয়েছে।'),
    (re.compile(r'^Branch "(.+)" rollout & module settings updated\.$'), r'শাখা "\1"-এর রোলআউট ও মডিউল সেটিংস আপডেট হয়েছে।'),
    (re.compile(r'^Active branch switched to "(.+)"\.$'), r'সক্রিয় শাখা পরিবর্তন করে "\1" করা হয়েছে।'),
    (re.compile(r"^Application (.+) has been rejected\.$"), r"আবেদন \1 প্রত্যাখ্যান করা হয়েছে।"),
    (re.compile(r"^Sync Error: (.+)$"), r"সিঙ্ক ত্রুটি: \1"),
    (re.compile(r"^Generated (\d+) invoice\(s\) for (.+) \(skipped (\d+) existing\)\.$"), r"\2 মাসের জন্য \1টি ইনভয়েস তৈরি হয়েছে (\3টি বিদ্যমান বাদ দেওয়া হয়েছে)।"),
    (re.compile(r"^Invoice (.+) marked as paid\.$"), r"ইনভয়েস \1 পরিশোধিত হিসেবে চিহ্নিত হয়েছে।"),
    (re.compile(r"^Invoice (.+) status updated to (.+)\.$"), r"ইনভয়েস \1-এর স্ট্যাটাস \2 করা হয়েছে।"),
]

_BN_TO_EN_PATTERNS = [
    (re.compile(r'^শিক্ষক (.+)-এর একাউন্ট সফলভাবে তৈরি হয়েছে!$'), r'Teacher account for \1 created successfully!'),
    (re.compile(r'^শিক্ষকের জন্য (\d+)টি বিষয় সফলভাবে অ্যাসাইন করা হয়েছে!$'), r'Successfully assigned \1 subject(s) to the teacher!'),
    (re.compile(r'^শিক্ষক (.+)-এর একাউন্ট মুছে ফেলা হয়েছে।$'), r'Teacher account for \1 deleted.'),
    (re.compile(r'^JSON ফাইলটি পড়া যায়নি: (.+)$'), r'Failed to read JSON file: \1'),
    (re.compile(r'^Restore ব্যর্থ হয়েছে: (.+)$'), r'Restore failed: \1'),
    (re.compile(r'^(.+) একটি বৈধ ZIP ফাইল নয়।$'), r'\1 is not a valid ZIP file.'),
    (re.compile(r'^মোট (\d+) জন শিক্ষার্থীর ছবি সফলভাবে আপডেট হয়েছে!(.*)$'), r'Successfully updated photos for \1 student(s)!\2'),
    (re.compile(r'^Trial Mode সীমা \((\d+) জন শিক্ষার্থী\) পূর্ণ হয়েছে! আনলিমিটেড শিক্ষার্থীর জন্য লাইসেন্স অ্যাক্টিভেট করুন।$'), r'Trial Mode limit (\1 students) reached! Activate a license for unlimited students.'),
    (re.compile(r'^আপনার প্ল্যানের সর্বোচ্চ শিক্ষার্থী সীমা \((\d+)\) পূর্ণ হয়েছে।$'), r'Your plan maximum student limit (\1) has been reached.'),
]


def translate_flash_message(msg: str, lang: str, fallback_dict: dict | None = None) -> str:
    if not msg:
        return ''
    raw = str(msg)
    m = _EMOJI_PREFIX_RE.match(raw)
    prefix = m.group(0) if m else ''
    body = raw[len(prefix):].strip()
    if not body:
        return raw

    if lang == 'bn':
        if body in EN_TO_BN:
            return f"{prefix}{EN_TO_BN[body]}"
        if fallback_dict and body in fallback_dict:
            return f"{prefix}{fallback_dict[body]}"
        for pattern, repl in _EN_TO_BN_PATTERNS:
            if pattern.match(body):
                translated = pattern.sub(repl, body)
                return f"{prefix}{translated}"
        return raw

    # lang == 'en'
    if body in BN_TO_EN:
        return f"{prefix}{BN_TO_EN[body]}"
    for pattern, repl in _BN_TO_EN_PATTERNS:
        if pattern.match(body):
            translated = pattern.sub(repl, body)
            return f"{prefix}{translated}"
    return raw
