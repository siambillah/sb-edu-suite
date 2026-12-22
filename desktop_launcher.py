"""
SB EduSuite — Standalone Commercial Desktop Launcher
======================================================
Designed for non-technical school staff on Windows (100% offline capable):
- Auto-finds a free localhost port (starts at 5000)
- Auto-initializes fresh database, default admin (admin / 123456), and Setup Wizard on first install
- Opens the school's default web browser automatically
- Displays a clean native Control Panel window (Open Browser, Open Data Folder, Machine ID, Exit)
"""

import os
import socket
import sys
import threading
import time
import webbrowser
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server

from app import create_app, db
from app.models import User, SystemSetting, DEFAULT_ADMIT_RULES
from app.paths import get_data_dir
from app.services.license_service import get_machine_id, get_license_status


def find_free_port(preferred: int = 5000) -> int:
    for port in [preferred, 5050, 5080, 8080, 0]:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    return 5000


def ensure_first_run_bootstrap(app):
    """Creates default Admin account & triggers First-Time Setup Wizard on brand-new client PCs."""
    with app.app_context():
        if not User.query.filter_by(role='admin').first():
            admin = User(
                name='School Admin',
                username='admin',
                password_hash=generate_password_hash('123456'),
                role='admin',
            )
            db.session.add(admin)
        setting = SystemSetting.query.first()
        if not setting:
            setting = SystemSetting(
                school_name='New School Name',
                school_address='School Address, Bangladesh',
                admit_rules=DEFAULT_ADMIT_RULES,
                setup_completed=False,
            )
            db.session.add(setting)
        db.session.commit()


class ServerThread(threading.Thread):
    def __init__(self, app, host: str, port: int):
        super().__init__(daemon=True)
        self.server = make_server(host, port, app, threaded=True)
        self.ctx = app.app_context()
        self.ctx.push()

    def run(self):
        self.server.serve_forever()

    def shutdown(self):
        try:
            self.server.shutdown()
        except Exception:
            pass


def run_gui(server_thread: ServerThread, url: str, machine_id: str, lic_status: dict, data_dir: str):
    try:
        import tkinter as tk
        from tkinter import messagebox
    except Exception:
        print(f"SB EduSuite running at: {url}")
        print(f"Machine ID: {machine_id}")
        print("Press Ctrl+C to stop.")
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            server_thread.shutdown()
        return

    root = tk.Tk()
    root.title("SB EduSuite — School Management System")
    root.geometry("460x320")
    root.resizable(False, False)
    root.configure(bg="#0f172a")

    tk.Label(
        root, text="SB EduSuite", font=("Segoe UI", 18, "bold"),
        fg="#ffffff", bg="#0f172a"
    ).pack(pady=(18, 2))
    tk.Label(
        root, text="School Result & Management System (Offline Ready)",
        font=("Segoe UI", 9), fg="#94a3b8", bg="#0f172a"
    ).pack(pady=(0, 12))

    info_frame = tk.Frame(root, bg="#1e293b", padx=14, pady=12)
    info_frame.pack(fill="x", padx=22, pady=4)

    status_txt = f"ACTIVE ({lic_status.get('plan', 'PRO')})" if lic_status.get('licensed') else f"TRIAL ({lic_status.get('days_left', 0)} days left)"
    status_clr = "#34d399" if lic_status.get('licensed') else "#fbbf24"

    tk.Label(info_frame, text=f"Local URL:  {url}", font=("Consolas", 9, "bold"), fg="#38bdf8", bg="#1e293b", anchor="w").pack(fill="x")
    tk.Label(info_frame, text=f"Machine ID: {machine_id}", font=("Consolas", 9, "bold"), fg="#e2e8f0", bg="#1e293b", anchor="w").pack(fill="x", pady=(4, 0))
    tk.Label(info_frame, text=f"License:    {status_txt}", font=("Segoe UI", 9, "bold"), fg=status_clr, bg="#1e293b", anchor="w").pack(fill="x", pady=(4, 0))
    tk.Label(info_frame, text="Default Login: admin / 123456", font=("Segoe UI", 8), fg="#94a3b8", bg="#1e293b", anchor="w").pack(fill="x", pady=(4, 0))

    btn_frame = tk.Frame(root, bg="#0f172a")
    btn_frame.pack(pady=16)

    tk.Button(
        btn_frame, text="Open in Browser", width=18, font=("Segoe UI", 10, "bold"),
        bg="#2563eb", fg="#ffffff", relief="flat", cursor="hand2",
        command=lambda: webbrowser.open(url)
    ).grid(row=0, column=0, padx=6, pady=4)

    def copy_mid():
        root.clipboard_clear()
        root.clipboard_append(machine_id)
        messagebox.showinfo("Copied", f"Machine ID copied:\n{machine_id}")

    tk.Button(
        btn_frame, text="Copy Machine ID", width=18, font=("Segoe UI", 10),
        bg="#334155", fg="#ffffff", relief="flat", cursor="hand2",
        command=copy_mid
    ).grid(row=0, column=1, padx=6, pady=4)

    def open_data():
        if os.name == "nt":
            os.startfile(data_dir)
        else:
            webbrowser.open("file://" + data_dir)

    tk.Button(
        btn_frame, text="Open Data Folder", width=18, font=("Segoe UI", 9),
        bg="#1e293b", fg="#cbd5e1", relief="flat", cursor="hand2",
        command=open_data
    ).grid(row=1, column=0, padx=6, pady=4)

    def on_exit():
        if messagebox.askyesno("Exit", "Stop SB EduSuite server and exit?"):
            server_thread.shutdown()
            root.destroy()

    tk.Button(
        btn_frame, text="Stop & Exit", width=18, font=("Segoe UI", 9, "bold"),
        bg="#dc2626", fg="#ffffff", relief="flat", cursor="hand2",
        command=on_exit
    ).grid(row=1, column=1, padx=6, pady=4)

    tk.Label(
        root, text="Developed by Siam Billah (github.com/siambillah)",
        font=("Segoe UI", 8), fg="#64748b", bg="#0f172a"
    ).pack(side="bottom", pady=(0, 8))

    root.protocol("WM_DELETE_WINDOW", on_exit)
    root.mainloop()


def main():
    app = create_app()
    ensure_first_run_bootstrap(app)

    port = find_free_port(5000)
    url = f"http://127.0.0.1:{port}/login"

    with app.app_context():
        setting = SystemSetting.query.first()
        lic_status = get_license_status(setting=setting, db_ext=db)

    server = ServerThread(app, "127.0.0.1", port)
    server.start()

    # Open browser slightly after server binds
    threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    run_gui(server, url, get_machine_id(), lic_status, get_data_dir())


if __name__ == "__main__":
    main()
