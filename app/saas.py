import json
import os

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import current_user, login_user, logout_user

from app.models import User
from app.services.demo_service import provision_demo_sandbox
from app.services.module_service import MODULES, PLAN_PRESETS
from app.services.tenant_service import tenant_db_context

saas_bp = Blueprint('saas', __name__)


def render_saas_landing(active_section: str = 'all'):
    modules_list = list(MODULES.values())
    presets_list = [
        PLAN_PRESETS[k]
        for k in ('STARTER', 'STANDARD', 'PRO', 'ENTERPRISE')
    ]
    return render_template(
        'saas/landing.html',
        modules=modules_list,
        modules_map=MODULES,
        presets=presets_list,
        plan_presets=PLAN_PRESETS,
        modules_json=json.dumps(modules_list, ensure_ascii=False),
        presets_json=json.dumps(PLAN_PRESETS, ensure_ascii=False),
        active_section=active_section,
    )


@saas_bp.route('/platform', methods=['GET'])
def platform():
    return render_saas_landing(active_section='all')


@saas_bp.route('/features', methods=['GET'])
def features():
    return render_saas_landing(active_section='features')


@saas_bp.route('/pricing', methods=['GET'])
def pricing():
    return render_saas_landing(active_section='pricing')


@saas_bp.route('/demo', methods=['GET'])
def demo_hub():
    return render_template('saas/demo.html')


@saas_bp.route('/demo/start', methods=['POST'])
def demo_start():
    reset_flag = (request.form.get('reset') or '').strip() == '1'
    role = (request.form.get('role') or 'admin').strip().lower()
    target = (request.form.get('target') or 'dashboard').strip().lower()

    demo_tenant, _summary = provision_demo_sandbox(current_app, reset=reset_flag)

    if current_user.is_authenticated:
        logout_user()

    session['preview_tenant_slug'] = 'demo'
    session['_auth_tenant_slug'] = 'demo'
    req_lang = (request.form.get('lang') or '').strip().lower()
    if req_lang in ('en', 'bn'):
        session['lang'] = req_lang
    elif 'lang' not in session:
        session['lang'] = 'bn'

    role_user_map = {
        'admin': 'demo_admin',
        'teacher': 'demo_teacher',
        'parent': 'demo_parent',
        'accountant': 'demo_accountant',
    }
    target_uname = role_user_map.get(role, 'demo_admin')

    with tenant_db_context(current_app, demo_tenant):
        user = User.query.filter_by(username=target_uname).first()
        if not user:
            user = User.query.filter_by(role='admin').first()
        if user:
            session.permanent = True
            login_user(user)
            session['_auth_tenant_slug'] = 'demo'

    target_urls = {
        'public': url_for('main.public_home'),
        'teacher': url_for('portal.teacher_dashboard'),
        'parent': url_for('portal.parent_dashboard'),
        'accounting': url_for('accounting.vouchers'),
        'dashboard': url_for('main.index'),
    }
    flash('🎓 লাইভ ডেমো স্যান্ডবক্স চালু হয়েছে! সব ফিচার পরীক্ষা করে দেখুন।', 'success')
    return redirect(target_urls.get(target, url_for('main.index')))


@saas_bp.route('/demo/exit', methods=['GET', 'POST'])
def demo_exit():
    if current_user.is_authenticated:
        logout_user()
    session.pop('preview_tenant_slug', None)
    session.pop('_auth_tenant_slug', None)
    session.pop('guardian_student_id', None)
    session.pop('guardian_tenant_id', None)
    flash('লাইভ ডেমো সেশন থেকে বের হয়েছেন।', 'info')
    return redirect(url_for('saas.platform'))
