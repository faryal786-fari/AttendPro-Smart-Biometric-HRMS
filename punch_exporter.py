# AttendPro Punch Exporter - separate background service.
# Reads punches from the SQLite database and writes per-device Excel files
# to C:/AttendPro/exports/ as new punches arrive.
# Nothing in the main AttendPro system is changed.
import sqlite3, json, time, os, re
from pathlib import Path
from datetime import datetime
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

DB_PATH   = r'C:\AttendPro\data\attendance.sqlite3'
EXPORT_DIR = Path(r'C:\AttendPro\exports')
STATE_FILE = EXPORT_DIR / '.punch_exporter_state.json'
POLL_SECONDS = 30   # check for new punches every 30 s

HEADER_FILL  = PatternFill('solid', fgColor='1E3A5F')
HEADER_FONT  = Font(color='FFFFFF', bold=True, size=10)
EVEN_FILL    = PatternFill('solid', fgColor='EBF3FB')
ODD_FILL     = PatternFill('solid', fgColor='FFFFFF')
BORDER_SIDE  = Side(style='thin', color='CCCCCC')
THIN_BORDER  = Border(left=BORDER_SIDE, right=BORDER_SIDE,
                      top=BORDER_SIDE, bottom=BORDER_SIDE)

COLUMNS = [
    ('Sr#',         6),
    ('Date',        12),
    ('Time',        9),
    ('Badge No',    10),
    ('Employee Name', 32),
    ('Department',  26),
    ('Designation', 20),
    ('Punch Type',  11),
    ('Device',      22),
]


def safe_name(s):
    return re.sub(r'[\\/*?:"<>|]', '_', str(s or 'Unknown'))[:31]


def load_state():
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text('utf-8'))
        except Exception:
            pass
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), 'utf-8')


def get_devices(conn):
    rows = conn.execute(
        "SELECT id, name, adms_sn FROM devices ORDER BY id"
    ).fetchall()
    # Build candidate list (only devices with a real ADMS SN)
    candidates = []
    for r in rows:
        sn = str(r['adms_sn'] or '').strip()
        if sn.lower() in ('', 'not configured', 'not_configured'):
            continue  # skip devices with no valid SN
        sources = [f'mdb:{r["id"]}', f'adms:{sn}', f'sdk:{sn}']
        candidates.append({'id': r['id'], 'name': r['name'], 'sn': sn, 'sources': sources})

    # Deduplicate shared SNs: keep only one device per SN.
    # Priority: 1) active device  2) most recent last_sync  3) lowest ID
    try:
        active_id = int(conn.execute(
            "SELECT value FROM settings WHERE key='active_device_id'"
        ).fetchone()[0] or 0)
    except Exception:
        active_id = 0

    sn_groups = {}
    for d in candidates:
        sn_groups.setdefault(d['sn'], []).append(d)

    result = []
    for sn, group in sn_groups.items():
        if len(group) == 1:
            result.append(group[0])
        else:
            # Prefer: 1) active device  2) lowest ID (stable, avoids flip-flopping on last_sync)
            best = max(group, key=lambda d: (1 if d['id'] == active_id else 0, -d['id']))
            result.append(best)
    return sorted(result, key=lambda d: d['id'])


def fetch_new_punches(conn, sources, last_id):
    ph = ','.join('?' * len(sources))
    rows = conn.execute(f'''
        SELECT p.id, p.happened_at, p.kind, p.source, p.employee_id,
               e.name emp_name, e.badge_number, e.department, e.designation
        FROM punches p
        LEFT JOIN employees e ON e.id = p.employee_id
        WHERE p.source IN ({ph}) AND p.id > ?
        ORDER BY p.happened_at, p.id
    ''', sources + [last_id]).fetchall()
    return rows


def style_header_row(ws, col_count):
    for col in range(1, col_count + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill   = HEADER_FILL
        cell.font   = HEADER_FONT
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        cell.border = THIN_BORDER
    ws.row_dimensions[1].height = 20


def style_data_row(ws, row_num, col_count):
    fill = EVEN_FILL if row_num % 2 == 0 else ODD_FILL
    for col in range(1, col_count + 1):
        cell = ws.cell(row=row_num, column=col)
        cell.fill   = fill
        cell.border = THIN_BORDER
        cell.alignment = Alignment(vertical='center')


def create_or_open_workbook(path, device_name, device_sn):
    if path.exists():
        try:
            wb = openpyxl.load_workbook(str(path))
            ws = wb.active
            return wb, ws
        except Exception:
            pass

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = 'Punch Log'

    # Title row
    ws.merge_cells('A1:I1')
    title_cell = ws['A1']
    title_cell.value = f'Punch Log — {device_name}  |  SN: {device_sn or "N/A"}'
    title_cell.font  = Font(bold=True, size=12, color='1E3A5F')
    title_cell.alignment = Alignment(horizontal='center', vertical='center')
    ws.row_dimensions[1].height = 24

    # Header row
    for col_idx, (header, width) in enumerate(COLUMNS, start=1):
        cell = ws.cell(row=2, column=col_idx, value=header)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal='center', vertical='center')
        cell.border = THIN_BORDER
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    ws.row_dimensions[2].height = 20

    ws.freeze_panes = 'A3'
    return wb, ws


def append_punches_to_sheet(ws, punches, start_sr):
    sr = start_sr
    for p in punches:
        dt_str = str(p['happened_at'] or '')
        date_part = dt_str[:10] if len(dt_str) >= 10 else dt_str
        time_part = dt_str[11:16] if len(dt_str) >= 16 else ''
        row_num = ws.max_row + 1
        values = [
            sr,
            date_part,
            time_part,
            str(p['badge_number'] or ''),
            str(p['emp_name'] or 'Unmapped'),
            str(p['department'] or 'Unassigned'),
            str(p['designation'] or ''),
            str(p['kind'] or 'IN'),
            str(p['source'] or ''),
        ]
        for col_idx, val in enumerate(values, start=1):
            cell = ws.cell(row=row_num, column=col_idx, value=val)
            fill = EVEN_FILL if row_num % 2 == 0 else ODD_FILL
            cell.fill   = fill
            cell.border = THIN_BORDER
            cell.alignment = Alignment(vertical='center')
        sr += 1
    return sr


def export_device(conn, device, state):
    dev_key   = f"device_{device['id']}"
    last_id   = state.get(dev_key, {}).get('last_punch_id', 0)
    file_name = safe_name(f"{device['name']}_{device['sn'] or device['id']}")
    file_path = EXPORT_DIR / f"{file_name}.xlsx"

    punches = fetch_new_punches(conn, device['sources'], last_id)
    if not punches:
        return 0  # nothing new (also avoids creating empty placeholder files)

    wb, ws = create_or_open_workbook(file_path, device['name'], device['sn'])

    # Count existing data rows (rows after title+header = row 3+)
    existing_rows = max(0, ws.max_row - 2)
    start_sr = existing_rows + 1

    added = append_punches_to_sheet(ws, punches, start_sr)
    new_count = added - start_sr

    if new_count > 0 or not file_path.exists():
        wb.save(str(file_path))
        if punches:
            new_last_id = max(p['id'] for p in punches)
            state.setdefault(dev_key, {})['last_punch_id'] = new_last_id
            state[dev_key]['last_export'] = datetime.now().isoformat()
            state[dev_key]['total_rows']  = existing_rows + new_count

    return new_count


def run():
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    print(f'[punch_exporter] Started — writing to {EXPORT_DIR}', flush=True)

    while True:
        try:
            conn = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True)
            conn.row_factory = sqlite3.Row

            devices = get_devices(conn)
            total_new = 0
            for dev in devices:
                n = export_device(conn, dev, state)
                if n:
                    print(f'[punch_exporter] {dev["name"]}: +{n} punches saved to Excel', flush=True)
                    total_new += n

            conn.close()
            if total_new:
                save_state(state)

        except Exception as exc:
            print(f'[punch_exporter] ERROR: {exc}', flush=True)

        time.sleep(POLL_SECONDS)


if __name__ == '__main__':
    run()
