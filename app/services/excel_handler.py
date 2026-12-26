# app/services/excel_handler.py
import io
import zipfile
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape


def read_xlsx_sheets(file_or_path):
    """
    openpyxl ছাড়াও যেকোনো .xlsx ফাইল থেকে সবগুলো শিটের ডাটা পড়ার নেটিভ ফাংশন।
    Returns: list of (sheet_name, rows_dict) where rows_dict[row_num_1based] = {'A': val, 'B': val, ...}
    """
    with zipfile.ZipFile(file_or_path) as z:
        ss = []
        if 'xl/sharedStrings.xml' in z.namelist():
            root = ET.fromstring(z.read('xl/sharedStrings.xml'))
            for si in root.findall('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}si'):
                ss.append(''.join(
                    t.text or '' for t in si.iter('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t')
                ))
        wb = ET.fromstring(z.read('xl/workbook.xml'))
        ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
        rels = {
            rel.attrib['Id']: rel.attrib['Target']
            for rel in ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
        }
        namelist = set(z.namelist())
        sheets_out = []
        for sh in wb.findall('.//s:sheet', ns):
            name = sh.attrib['name']
            rid = sh.attrib['{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id']
            raw_target = rels.get(rid, '').lstrip('/')
            if not raw_target:
                continue
            target = raw_target if raw_target.startswith('xl/') else ('xl/' + raw_target)
            if target not in namelist:
                continue
            sroot = ET.fromstring(z.read(target))
            rows_data = {}
            for r in sroot.findall('.//s:row', ns):
                r_idx = int(r.attrib.get('r', 0))
                row_dict = {}
                for c in r.findall('s:c', ns):
                    col = ''.join(ch for ch in c.attrib.get('r', '') if ch.isalpha())
                    t = c.attrib.get('t')
                    v = c.find('s:v', ns)
                    val = (v.text or '') if (v is not None and v.text is not None) else ''
                    if t == 's' and val.isdigit():
                        idx_ss = int(val)
                        val = ss[idx_ss] if 0 <= idx_ss < len(ss) else ''
                    elif t == 'inlineStr':
                        t_el = c.find('.//s:t', ns)
                        val = (t_el.text or '') if (t_el is not None and t_el.text is not None) else ''
                    row_dict[col] = val.strip() if isinstance(val, str) else val
                rows_data[r_idx] = row_dict
            sheets_out.append((name, rows_data))
        return sheets_out


def col_dict_to_list(row_dict, max_cols=15):
    """{'A': '01', 'B': 'Name'} কে ['01', 'Name', ...] লিস্টে রূপান্তর করে।"""
    cols = [chr(ord('A') + i) for i in range(max_cols)]
    return [row_dict.get(c, None) for c in cols]


def _col_letter(col_idx_1based):
    """1 -> A, 26 -> Z, 27 -> AA"""
    result = ""
    n = col_idx_1based
    while n > 0:
        n, rem = divmod(n - 1, 26)
        result = chr(65 + rem) + result
    return result


def generate_xlsx_bytes(sheet_title_or_sheets, rows=None):
    """
    কোনো থার্ড-পার্টি লাইব্রেরি ছাড়াই পিওর পাইথনে স্ট্যান্ডার্ড .xlsx (Excel) ফাইল তৈরি করে।
    Supports both:
      - generate_xlsx_bytes("Sheet1", rows)
      - generate_xlsx_bytes([("Sheet1", rows1), ("Sheet2", rows2)])
    Returns: BytesIO object ready for Flask send_file.
    """
    if rows is None and isinstance(sheet_title_or_sheets, list):
        sheets_spec = sheet_title_or_sheets
    else:
        sheets_spec = [(sheet_title_or_sheets or "Result", rows or [])]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        overrides = [
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        ]
        wb_sheets = []
        wb_rels = []

        for idx, (raw_title, sheet_rows) in enumerate(sheets_spec, start=1):
            clean_title = (
                (raw_title or f"Sheet{idx}")[:31]
                .replace('/', '-').replace('\\', '-').replace(':', '-')
                .replace('*', '').replace('?', '').replace('[', '').replace(']', '')
            )
            safe_title = escape(clean_title, {'"': '&quot;', "'": '&apos;'})
            sheet_rows_xml = []
            for r_idx, row in enumerate(sheet_rows, start=1):
                cells_xml = []
                for c_idx, val in enumerate(row, start=1):
                    ref = f"{_col_letter(c_idx)}{r_idx}"
                    if val is None or val == "":
                        continue
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        cells_xml.append(f'<c r="{ref}"><v>{val}</v></c>')
                    else:
                        s_val = escape(str(val))
                        cells_xml.append(f'<c r="{ref}" t="inlineStr"><is><t>{s_val}</t></is></c>')
                sheet_rows_xml.append(f'<row r="{r_idx}">{"".join(cells_xml)}</row>')

            worksheet_xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                f'<sheetData>{"".join(sheet_rows_xml)}</sheetData>'
                '</worksheet>'
            )
            zf.writestr(f'xl/worksheets/sheet{idx}.xml', worksheet_xml)
            overrides.append(
                f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            )
            wb_sheets.append(f'<sheet name="{safe_title}" sheetId="{idx}" r:id="rId{idx}"/>')
            wb_rels.append(
                f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
            )

        workbook_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets>{"".join(wb_sheets)}</sheets>'
            '</workbook>'
        )
        wb_rels_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(wb_rels) + '</Relationships>'
        )
        root_rels_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>'
        )
        content_types_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            + "".join(overrides) + '</Types>'
        )

        zf.writestr('[Content_Types].xml', content_types_xml)
        zf.writestr('_rels/.rels', root_rels_xml)
        zf.writestr('xl/workbook.xml', workbook_xml)
        zf.writestr('xl/_rels/workbook.xml.rels', wb_rels_xml)

    buf.seek(0)
    return buf
