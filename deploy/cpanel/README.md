# Shared cPanel Hosting Deployment Guide (`Setup Python App` / Phusion Passenger)

SB Result App supports shared cPanel hosting out of the box via the committed `passenger_wsgi.py` entrypoint with **single-codebase multi-tenant Database-per-Tenant isolation**.

One shared git clone (`~/sb-result-app`) powers unlimited schools/madrasas—each with its own completely separate SQLite database, uploads folder, and backup snapshots—so running `git pull` updates every institution simultaneously without duplicating Python code files.

---

## 1. Create the Single Shared Python App in cPanel

1. Clone or upload the repository into a single folder outside `public_html`, e.g.:
   ```text
   /home/<cpanel_user>/sb-result-app
   ```
2. Open **cPanel → Setup Python App → Create Application**:
   - **Python version**: `3.11+` (3.12 or 3.13 recommended)
   - **Application root**: `sb-result-app`
   - **Application URL**: your primary root/SaaS domain or main subdomain (e.g. `app.yourdomain.com` or `yourdomain.com`)
   - **Application startup file**: `passenger_wsgi.py`
   - **Application Entry point**: `application`
3. Click **Create**, then install dependencies from the virtual environment terminal (or cPanel **Run Pip Install**):
   ```bash
   pip install -r requirements.txt
   ```

---

## 2. Environment Variables (`.env` or cPanel UI)

Set these variables either in cPanel **Environment variables** or in `/home/<cpanel_user>/sb-result-app/.env`:

| Variable | Description | Example |
| :--- | :--- | :--- |
| `SB_SECRET_KEY` | Strong random Flask session secret key (falls back safely if blank, always set in production) | `openssl rand -hex 32` |
| `SB_DATA_DIR` | Persistent writable directory outside the git folder for primary & per-tenant DBs, uploads, and backups | `/home/<cpanel_user>/sb_app_data` |
| `SB_BASE_DOMAIN` | Base SaaS domain used to extract tenant slugs from subdomains (`<slug>.yourdomain.com`) | `yourdomain.com` |
| `SB_ROOT_MODE` | Optional (`saas` makes `GET /` on root domain serve the SaaS showcase `/platform`; omit for school homepage default) | `saas` |
| `DATABASE_URL` | Optional PostgreSQL/MySQL URI (only if not using SQLite-per-tenant mode) | `mysql+pymysql://user:pass@localhost/dbname` |

Create the writable data directory once:
```bash
mkdir -p ~/sb_app_data/uploads ~/sb_app_data/tenants
```

---

## 3. Multi-School Subdomains & Custom Domains (Zero Code Duplication)

### Option A: cPanel Domains UI (Recommended)
1. **Wildcard Subdomain (`*.yourdomain.com`)**:
   - Go to **cPanel → Domains → Create A New Domain**.
   - Enter `*.yourdomain.com` and point its **Document Root** to the exact same folder used by your Passenger app (e.g. `/home/<cpanel_user>/public_html` or the Passenger app's public root).
   - Ensure wildcard DNS (`*.yourdomain.com` → `A` record to your cPanel server IP) is active in Zone Editor / Cloudflare.
   - Set `SB_BASE_DOMAIN=yourdomain.com`.
   - Every tenant created in **SuperAdmin → Tenants** (e.g. `madrasa1`) is immediately reachable at `https://madrasa1.yourdomain.com`.
2. **Individual Subdomains or Addon/Alias Custom Domains (`www.abcmadrasa.edu.bd`)**:
   - Add the school's domain in **cPanel → Domains** as an **Alias (Parked)** or **Addon Domain** pointing to the **same Document Root** (zero separate Python app needed).
   - In **SuperAdmin → Tenants**, set `Custom Domain` to `www.abcmadrasa.edu.bd` (both `www.` and apex `abcmadrasa.edu.bd` are resolved automatically).

### Option B: `.htaccess` Passenger / Proxy Binding
If a subdomain or addon domain uses its own Document Root folder (e.g. `~/domains/madrasa1.yourdomain.com/public_html/.htaccess`), bind it directly to the single shared Passenger app without copying any source files:

```apache
# Point this subdomain/addon Document Root to the single shared Passenger Python app
PassengerEnabled On
PassengerAppRoot /home/<cpanel_user>/sb-result-app
PassengerBaseURI /
PassengerPython /home/<cpanel_user>/virtualenv/sb-result-app/3.12/bin/python
PassengerStartupFile passenger_wsgi.py
```

Or if Passenger is already running on `http://127.0.0.1:<port>` / local primary host and you prefer reverse proxy rules while preserving the original `Host` / `X-Forwarded-Host` header:

```apache
RewriteEngine On
RewriteCond %{REQUEST_FILENAME} !-f
RewriteRule ^(.*)$ http://127.0.0.1:8000/$1 [P,L]
RequestHeader set X-Forwarded-Host "%{HTTP_HOST}s"
```

> **Important:** Because `SB Result App` uses `ProxyFix` + `X-Forwarded-Host` / `Host` resolution, always preserve the incoming host header when proxying so each subdomain routes to its own tenant DB.

---

## 4. Per-Tenant Isolated Storage Layout

When `SB_DATA_DIR=/home/<cpanel_user>/sb_app_data` is configured:

```text
~/sb_app_data/
├── school_data.db                    # Primary / Master DB (default tenant + SchoolTenant registry)
├── uploads/                          # Default tenant uploads
├── backups/                          # Default tenant auto-backup ZIP snapshots
└── tenants/
    ├── madrasa1/
    │   ├── school_data.db            # Isolated SQLite DB (WAL mode) for madrasa1
    │   ├── uploads/                  # Isolated logos, student photos, attachments for madrasa1
    │   └── backups/                  # Isolated auto-backup snapshots for madrasa1
    └── school2/
        ├── school_data.db
        ├── uploads/
        └── backups/
```

### Per-Tenant Backup & Restore Workflow
- **From SuperAdmin (`/superadmin/tenants`)**: Download any school's isolated `.zip` backup (`GET /superadmin/tenants/<id>/backup`) or raw SQLite snapshot (`?format=db`).
- **From School Admin (`/settings` → Backup & Restore)**:
  - **Download Backup (.zip)** & **Auto Snapshot** back up ONLY that school's `school_data.db` + `uploads/` into `~/sb_app_data/tenants/<slug>/backups/`.
  - **Restore Backup (.zip)** safely checkpoints WAL, disposes that tenant's engine, saves a `.pre_restore.bak`, restores `school_data.db` + `uploads/`, and runs idempotent schema migrations.

---

## 5. ZKTeco / eSSL ADMS Biometric Device Routing

For isolated tenants, biometric push requests (`/iclock/cdata` and `/iclock/getrequest`) **must target that tenant's subdomain or custom domain URL** (not the root/master domain), so the middleware binds the tenant's isolated database before looking up `BiometricDevice.serial_number`:

- Correct: `https://madrasa1.yourdomain.com/iclock/cdata` (or `http://madrasa1.yourdomain.com/iclock/cdata`)
- Also ensure the tenant's plan/modules include **`hr_biometric`**.

---

## 6. Updating All Schools Simultaneously

After pulling new releases into `~/sb-result-app`:
```bash
cd ~/sb-result-app
git pull origin main
touch tmp/restart.txt
```
Or click **Restart** in **cPanel → Setup Python App**. All tenant databases automatically run idempotent schema migrations on first request.
