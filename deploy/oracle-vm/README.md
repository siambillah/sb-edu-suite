# Oracle VM + Cloudflare Tunnel Live Setup

এই গাইড অনুযায়ী আপনার **Oracle Cloud VM (Ubuntu/Debian)**-এ শুধু লাইভ সার্ভার চালানোর জন্য প্রয়োজনীয় ফাইলগুলো নিয়ে অ্যাপটি স্থায়ীভাবে রান করতে পারবেন এবং **Cloudflare Tunnel** দিয়ে HTTPS পাবলিক লিংক পাবেন।

---

## ১. Oracle VM-এ শুধু লাইভের ফাইলগুলো ক্লোন করা (Sparse Checkout)

Oracle VM-এ SSH করে নিচের কমান্ডগুলো দিন (এতে Windows `.exe` বিল্ড স্ক্রিপ্ট বা `tools/` বাদ দিয়ে শুধু `app/`, `run.py`, `requirements.txt` এবং `deploy/oracle-vm/` নামবে):

```bash
sudo mkdir -p /opt/sb-result-app
sudo chown -R $USER:$USER /opt/sb-result-app
git clone --depth 1 --filter=blob:none --no-checkout https://github.com/YOUR_GITHUB_USERNAME/sb-result-app.git /opt/sb-result-app
cd /opt/sb-result-app
git sparse-checkout init --no-cone
git sparse-checkout set /app/ /deploy/oracle-vm/ /run.py /requirements.txt
git checkout
```

---

## ২. এক কমান্ডে সার্ভার সেটআপ (Gunicorn + Systemd)

```bash
chmod +x deploy/oracle-vm/setup_oracle_vm.sh
./deploy/oracle-vm/setup_oracle_vm.sh
```

এটি অটোমেটিক:
- `/opt/sb-result-app-data` ফোল্ডারে আপনার **SQLite ডাটাবেজ ও আপলোডস** আলাদা রাখবে (যাতে পরে `git pull` করলে ডাটা না হারায়)।
- `127.0.0.1:5000`-এ `gunicorn` দিয়ে অ্যাপটি ব্যাকগ্রাউন্ড সার্ভিস (`sb-result-app`) হিসেবে চালু করবে।

---

## ৩. Cloudflare Tunnel দিয়ে পাবলিক লিংক তৈরি

Oracle VM-এ ফায়ারওয়াল পোর্ট ওপেন না করেই Cloudflare দিয়ে নিরাপদ HTTPS লিংক নিতে পারেন:

1. **Quick Test লিংকের জন্য:**
   ```bash
   cloudflared tunnel --url http://localhost:5000
   ```
2. **স্থায়ী নিজের ডোমেইন লিংকের জন্য (Cloudflare Zero Trust Dashboard থেকে):**
   - Tunnel সার্ভিসটি `http://localhost:5000`-এ পয়েন্ট করে দিন (যেমন: `result.yourdomain.com -> http://localhost:5000`)।
   - অ্যাপে `ProxyFix` যুক্ত থাকায় QR কোডের ভেরিফিকেশন লিংকগুলোও অটোমেটিক `https://result.yourdomain.com/verify/...` হবে।

---

## ৪. Oracle VM লাইসেন্স অ্যাক্টিভেশন (নিরাপদ পদ্ধতি)

- আপনার প্রাইভেট কী (`license_private_key.json`) কখনোই GitHub বা Oracle VM-এ রাখবেন না—ওটা শুধু আপনার নিজের পিসিতেই থাকবে।
- Oracle VM-এ সাইট ওপেন করে `/license` পেজ থেকে **Device Code** কপি করুন।
- নিজের পিসিতে `python tools/license_keygen.py` চালিয়ে ওই Device Code-এর জন্য লাইসেন্স কী বানিয়ে Oracle VM-এ বসিয়ে অ্যাক্টিভেট করে দিন।

---

## ৫. পরে কোড আপডেট করার নিয়ম

```bash
cd /opt/sb-result-app
git pull
sudo systemctl restart sb-result-app
```
