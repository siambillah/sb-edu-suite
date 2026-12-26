"""
Custom SEO, Open Graph, Twitter Card, JSON-LD (EducationalOrganization),
Google Search Console Verification, and Dynamic Tenant-Aware robots.txt / sitemap.xml Service.
"""

import json
import re
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

from flask import g, request, url_for


def clean_google_verification_token(raw_value: str | None) -> str | None:
    """
    Accepts either a raw Google Search Console token or a full
    `<meta name="google-site-verification" content="...">` snippet and extracts the clean token.
    """
    val = (raw_value or '').strip()
    if not val:
        return None
    m = re.search(r'content\s*=\s*["\']([^"\']+)["\']', val, flags=re.IGNORECASE)
    if m:
        val = m.group(1).strip()
    # Keep safe verification token characters only
    val = re.sub(r'[^A-Za-z0-9._\-]+', '', val)[:150]
    return val or None


def sanitize_og_image_url(raw_url: str | None) -> str | None:
    val = (raw_url or '').strip()[:255]
    if not val:
        return None
    if val.startswith('uploads/') or val.startswith('img/'):
        return val
    if val.startswith('/') and not val.startswith('//'):
        return val
    parsed = urlparse(val)
    if parsed.scheme.lower() in ('http', 'https') and parsed.netloc:
        return val
    return None


def get_tenant_canonical_base_url(tenant=None) -> str:
    """
    Returns canonical scheme://host for the active tenant without trailing slash.
    Prefers tenant.custom_domain if configured and active on non-local requests,
    otherwise uses the current request's host_url.
    """
    req_scheme = 'https' if request.is_secure else 'http'
    xf_proto = (request.headers.get('X-Forwarded-Proto') or '').split(',')[0].strip().lower()
    if xf_proto in ('http', 'https'):
        req_scheme = xf_proto

    req_host = (request.host or 'localhost').strip()
    target_tenant = tenant or getattr(g, 'current_tenant', None)
    custom_dom = (getattr(target_tenant, 'custom_domain', None) or '').strip().lower() if target_tenant else ''
    if custom_dom and not any(h in req_host.lower() for h in ('localhost', '127.0.0.1')):
        custom_dom = re.sub(r'^https?://', '', custom_dom).strip('/')
        if custom_dom and '/' not in custom_dom and ' ' not in custom_dom:
            return f"{req_scheme}://{custom_dom}"

    return f"{req_scheme}://{req_host}".rstrip('/')


def resolve_absolute_media_url(path_or_url: str | None, base_url: str) -> str:
    val = (path_or_url or '').strip()
    if not val:
        return ''
    if val.startswith(('http://', 'https://')):
        return val
    if val.startswith('/'):
        return f"{base_url}{val}"
    rel = val.lstrip('/')
    try:
        static_path = url_for('static', filename=rel)
    except Exception:
        static_path = f"/static/{rel}"
    return f"{base_url}{static_path}"


def is_indexing_allowed(setting) -> bool:
    if setting is None:
        return True
    flag = getattr(setting, 'seo_allow_indexing', True)
    return True if flag is None else bool(flag)


def build_seo_context(
    setting=None,
    tenant=None,
    *,
    page_title: str | None = None,
    page_description: str | None = None,
    page_keywords: str | None = None,
    page_image: str | None = None,
    og_type: str = 'website',
    noindex: bool = False,
    canonical_path: str | None = None,
) -> dict:
    """
    Builds a normalized SEO context dictionary for public_site/base_public.html.
    Supports site-wide defaults in SystemSetting with per-page/per-notice overrides.
    """
    base_url = get_tenant_canonical_base_url(tenant=tenant)
    school_name = (
        (getattr(setting, 'school_name', None) or '').strip()
        or (getattr(tenant, 'name', None) or '').strip()
        or 'SB EduSuite'
    )
    tagline = (getattr(setting, 'website_tagline', None) or '').strip()

    site_title = (getattr(setting, 'seo_meta_title', None) or '').strip() or school_name
    final_title = (page_title or '').strip() or site_title

    site_desc = (
        (getattr(setting, 'seo_meta_description', None) or '').strip()
        or tagline
        or (getattr(setting, 'institution_history_en', None) or '').strip()[:260]
        or (getattr(setting, 'institution_history_bn', None) or '').strip()[:260]
        or f"{school_name} — Official Institutional Profile, Notices, Admissions & Results."
    )
    final_desc = (page_description or '').strip() or site_desc
    if len(final_desc) > 320:
        final_desc = final_desc[:317].rstrip() + '...'

    final_keywords = (page_keywords or '').strip() or (getattr(setting, 'seo_meta_keywords', None) or '').strip()

    raw_img = (
        (page_image or '').strip()
        or (getattr(setting, 'seo_og_image', None) or '').strip()
        or '/og-card.png'
    )
    abs_og_image = resolve_absolute_media_url(raw_img, base_url)

    path_part = canonical_path if canonical_path is not None else (request.path or '/')
    if not path_part.startswith('/'):
        path_part = '/' + path_part
    parsed_base_host = (urlparse(base_url).hostname or '').lower()
    is_local_host = parsed_base_host in ('localhost', '127.0.0.1', '0.0.0.0')
    canonical_url = '' if is_local_host else f"{base_url}{path_part}"

    allow_idx = is_indexing_allowed(setting) and (not noindex)
    robots_content = 'index, follow' if allow_idx else 'noindex, nofollow'
    gsc_token = clean_google_verification_token(getattr(setting, 'seo_google_verification', None))

    json_ld_str = build_educational_organization_jsonld(
        setting=setting,
        tenant=tenant,
        base_url=base_url,
        description=site_desc,
        logo_url=resolve_absolute_media_url(
            (getattr(setting, 'school_logo', None) or '').strip() or raw_img,
            base_url,
        ),
    )

    return {
        'title': final_title,
        'site_name': school_name,
        'description': final_desc,
        'keywords': final_keywords,
        'robots': robots_content,
        'allow_indexing': allow_idx,
        'canonical_url': canonical_url,
        'og_type': og_type or 'website',
        'og_image': abs_og_image,
        'google_verification': gsc_token,
        'json_ld': json_ld_str,
    }


def build_educational_organization_jsonld(
    setting=None,
    tenant=None,
    base_url: str = '',
    description: str = '',
    logo_url: str = '',
) -> str:
    """
    Produces XSS-safe JSON-LD for Schema.org EducationalOrganization.
    Escapes `<`, `>`, `&`, `/` in script-sensitive sequences (`</script>`).
    """
    school_name = (
        (getattr(setting, 'school_name', None) or '').strip()
        or (getattr(tenant, 'name', None) or '').strip()
        or 'SB EduSuite'
    )
    school_name_bn = (getattr(setting, 'school_name_bn', None) or '').strip()
    address = (getattr(setting, 'school_address', None) or '').strip()
    phone = (getattr(setting, 'phone', None) or '').strip()
    email = (getattr(setting, 'email', None) or '').strip()
    est_year = (getattr(setting, 'established_year', None) or '').strip()
    eiin = (getattr(setting, 'eiin_number', None) or '').strip()
    board = (getattr(setting, 'board_affiliation', None) or '').strip()

    payload = {
        '@context': 'https://schema.org',
        '@type': 'EducationalOrganization',
        'name': school_name,
        'url': (base_url or '') + '/',
    }
    if school_name_bn and school_name_bn != school_name:
        payload['alternateName'] = school_name_bn
    if description:
        payload['description'] = description
    if logo_url:
        payload['logo'] = logo_url
        payload['image'] = logo_url
    if phone:
        payload['telephone'] = phone
    if email:
        payload['email'] = email
    if address:
        payload['address'] = {
            '@type': 'PostalAddress',
            'streetAddress': address,
            'addressCountry': 'BD',
        }
    if est_year:
        payload['foundingDate'] = est_year
    if eiin:
        payload['identifier'] = {
            '@type': 'PropertyValue',
            'name': 'EIIN',
            'value': eiin,
        }
    if board:
        payload['memberOf'] = {
            '@type': 'Organization',
            'name': board,
        }

    raw_json = json.dumps(payload, ensure_ascii=False)
    # Prevent any `</script>` or HTML comment breakout inside <script type="application/ld+json">
    safe_json = (
        raw_json
        .replace('<', '\\u003c')
        .replace('>', '\\u003e')
        .replace('&', '\\u0026')
    )
    return safe_json


def build_robots_txt(setting=None, tenant=None) -> str:
    if not is_indexing_allowed(setting):
        return "User-agent: *\nDisallow: /\n"

    base_url = get_tenant_canonical_base_url(tenant=tenant)
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /admin/",
        "Disallow: /superadmin/",
        "Disallow: /dashboard",
        "Disallow: /login",
        "Disallow: /logout",
        "Disallow: /forgot-password",
        "Disallow: /reset-password/",
        "Disallow: /account/",
        "Disallow: /settings",
        "Disallow: /portal/",
        "Disallow: /pay/",
        "Disallow: /verify/",
        "Disallow: /admission/status",
        "Disallow: /fees",
        "Disallow: /accounting",
        "Disallow: /hr/",
        "Disallow: /marks",
        "Disallow: /reports/",
        f"Sitemap: {base_url}/sitemap.xml",
        "",
    ]
    return "\n".join(lines)


def build_sitemap_xml(
    setting=None,
    tenant=None,
    cms_enabled: bool = True,
    notices=None,
    pages=None,
    standard_slugs=('about', 'principal', 'history', 'contact'),
) -> str:
    """
    Generates a valid XML sitemap for the active tenant.
    Returns an empty <urlset> when indexing is disabled (`seo_allow_indexing == False`).
    """
    header = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
    )
    if not is_indexing_allowed(setting):
        return header + '</urlset>\n'

    base_url = get_tenant_canonical_base_url(tenant=tenant)
    entries = [('/', '1.0', 'daily', None)]

    if cms_enabled:
        entries.extend([
            ('/committee', '0.8', 'weekly', None),
            ('/teachers', '0.8', 'weekly', None),
            ('/notices', '0.9', 'daily', None),
            ('/admission', '0.9', 'weekly', None),
            ('/gallery', '0.7', 'weekly', None),
            ('/results', '0.8', 'weekly', None),
            ('/downloads', '0.7', 'weekly', None),
            ('/events', '0.7', 'weekly', None),
            ('/donate', '0.6', 'monthly', None),
        ])

        seen_slugs = set()
        page_map = {}
        for p in (pages or []):
            slug = (getattr(p, 'slug', None) or '').strip()
            if slug:
                page_map[slug] = p

        # Standard pages (include unless explicitly deactivated)
        for s in standard_slugs:
            p_obj = page_map.get(s)
            if p_obj is not None and getattr(p_obj, 'is_active', True) is False:
                continue
            lastmod = p_obj.updated_at.strftime('%Y-%m-%d') if (p_obj and getattr(p_obj, 'updated_at', None)) else None
            entries.append((f'/page/{s}', '0.7', 'monthly', lastmod))
            seen_slugs.add(s)

        # Active custom pages
        for p in (pages or []):
            slug = (getattr(p, 'slug', None) or '').strip()
            if not slug or slug in seen_slugs:
                continue
            if getattr(p, 'is_active', True) is False:
                continue
            lastmod = p.updated_at.strftime('%Y-%m-%d') if getattr(p, 'updated_at', None) else None
            entries.append((f'/page/{slug}', '0.6', 'monthly', lastmod))
            seen_slugs.add(slug)

        # Published notices
        for n in (notices or []):
            if not getattr(n, 'is_published', False):
                continue
            lm = None
            pub_str = (getattr(n, 'published_at', None) or '').strip()
            if re.match(r'^\d{4}-\d{2}-\d{2}$', pub_str):
                lm = pub_str
            elif getattr(n, 'created_at', None):
                lm = n.created_at.strftime('%Y-%m-%d')
            entries.append((f'/notices/{n.id}', '0.7', 'weekly', lm))

    body_parts = []
    for path, priority, freq, lastmod in entries:
        loc = xml_escape(f"{base_url}{path}")
        parts = [f"  <url>\n    <loc>{loc}</loc>"]
        if lastmod:
            parts.append(f"    <lastmod>{xml_escape(lastmod)}</lastmod>")
        if freq:
            parts.append(f"    <changefreq>{xml_escape(freq)}</changefreq>")
        if priority:
            parts.append(f"    <priority>{xml_escape(priority)}</priority>")
        parts.append("  </url>")
        body_parts.append("\n".join(parts))

    return header + "\n".join(body_parts) + ("\n" if body_parts else "") + "</urlset>\n"


def build_notices_rss_xml(setting=None, tenant=None, notices=None) -> str:
    """
    Phase 6.7: Generates a valid RSS 2.0 XML feed (`/notices.xml`) for published notices.
    """
    from datetime import datetime
    from email.utils import format_datetime

    base_url = get_tenant_canonical_base_url(tenant=tenant)
    school_name = (
        (getattr(setting, 'school_name', None) or '').strip()
        or (getattr(tenant, 'name', None) or '').strip()
        or 'SB EduSuite'
    )
    desc = (
        (getattr(setting, 'seo_meta_description', None) or '').strip()
        or (getattr(setting, 'website_tagline', None) or '').strip()
        or f"Latest official notices and announcements from {school_name}."
    )
    feed_url = f"{base_url}/notices.xml"
    home_url = f"{base_url}/notices"

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        '  <channel>',
        f'    <title>{xml_escape(school_name)} — Notices</title>',
        f'    <link>{xml_escape(home_url)}</link>',
        f'    <description>{xml_escape(desc)}</description>',
        f'    <atom:link href="{xml_escape(feed_url)}" rel="self" type="application/rss+xml" />',
        f'    <lastBuildDate>{format_datetime(datetime.utcnow())}</lastBuildDate>',
    ]
    for n in (notices or []):
        n_link = f"{base_url}/notices/{n.id}"
        n_title = (n.title or 'Notice').strip()
        if getattr(n, 'title_bn', None) and n.title_bn.strip() != n_title:
            n_title = f"{n_title} ({n.title_bn.strip()})"
        n_desc = (n.meta_description or n.content or n_title).strip()[:500]
        pub_dt = getattr(n, 'created_at', None) or datetime.utcnow()
        lines.extend([
            '    <item>',
            f'      <title>{xml_escape(n_title)}</title>',
            f'      <link>{xml_escape(n_link)}</link>',
            f'      <guid isPermaLink="true">{xml_escape(n_link)}</guid>',
            f'      <category>{xml_escape(getattr(n, "category", None) or "General")}</category>',
            f'      <pubDate>{format_datetime(pub_dt)}</pubDate>',
            f'      <description>{xml_escape(n_desc)}</description>',
            '    </item>',
        ])
    lines.extend(['  </channel>', '</rss>'])
    return '\n'.join(lines) + '\n'
