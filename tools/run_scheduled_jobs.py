#!/usr/bin/env python3
"""
Phase 7.4 CLI Cron Runner for SB EduSuite SaaS:
Schedule daily via crontab, e.g.:
  0 2 * * * /path/to/.venv/bin/python /path/to/tools/run_scheduled_jobs.py
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app
from app.services.scheduler_service import run_daily_maintenance_jobs


def main():
    app = create_app()
    summary = run_daily_maintenance_jobs(app)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
