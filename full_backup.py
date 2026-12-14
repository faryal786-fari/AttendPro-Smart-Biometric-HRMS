"""
AttendPro Full Excel Backup
----------------------------
Creates a comprehensive Excel backup of ALL punch data from ALL devices.
Run manually:  python full_backup.py
Or add to PM2 / Task Scheduler for automatic daily backup.

Output: C:\AttendPro\exports\backups\AttendPro_Backup_YYYY-MM-DD.xlsx
"""

import sqlite3, os, sys
from pathlib import Path
from datetime import datetime
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

DB_PATH    = Path(r'C:\AttendPro\data\attendance.sqlite3')
BACKUP_DIR = Path(r'C:\AttendPro\exports\backups')

# ── Style constants ──────────────────────────────────────────────────────────
H_FILL   = PatternFill('solid', fgColor='1E3A5F')
H_FONT   = Font(color='FFFFFF', bold=True, size=10)
EVEN     = PatternFill('solid', fgColor='EBF3FB')
ODD      = PatternFill('solid', fgColor='FFFFFF')
RED_FILL = PatternFill('solid', fgColor='FDECEA')
GRN_FILL = PatternFill('solid', fgColor='E8F5E9')
BORDER   = Border(*[Side(style='thin', color='CCCCCC')]*0,
                  left=Side(style='thin', color='CCCCCC'),
                  right=Side(style='thin', color='CCCCCC'),
                  top=Side(style='thin', color='CCCCCC'),
                  bottom=Side(style='thin', color='CCCCCC'))
CTR      = Alignment(horizontal='center', vertical='center')
VCTR     = Alignment(vertical='center')


def style_header(ws, ncols, row=1):
    for c in range(1, ncols+1):
        cell = ws.cell(row=row, column=c)
        cell.fill = H_FILL; cell.font = H_FONT
        cell.alignment = CTR; cell.border = BORDER
    ws.row_dimensions[row].height = 20


def style_row(ws, row_num, ncols, fill=None):
    f = fill or (EVEN if row_num % 2 == 0 else ODD)
    for c in range(1, ncols+1):
        cell = ws.cell(row=row_num, column=c)
        cell.fill = f; cell.border = BORDER; cell.alignment = VCTR


def set_col_widths(ws, widths):
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w


def title_row(ws, text, ncols, row=1):
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=ncols)
    c = ws.cell(row=row, column=1, value=text)
    c.font = Font(bold=True, size=12, color='1E3A5F')
    c.alignment = CTR
    ws.row_dimensions[row].height = 24


# ── Helpers ───────────────────────────────────────────────────────────────────
def dt_parts(val):
    s = str(val or '').replace('T', ' ')
    return s[:10] or '—', s[11:16] or '—'


def kind_label(k):
    return 'IN' if str(k or '').upper() in ('IN', 'CHECK_IN', 'CHECKIN') else 'OUT'


# ── Sheet 1: All Punches (master) ─────────────────────────────────────────────
def sheet_all_punches(wb, conn):
    ws = wb.create_sheet('All Punches')
    HEADERS = ['Sr#','Date','Time','Badge No','Employee Name',
               'Department','Designation','Punch Type','Device','Source']
    WIDTHS  = [6, 12, 8, 10, 32, 24, 20, 11, 22, 24]

    title_row(ws, 'AttendPro — Complete Punch Log (All Devices)', len(HEADERS))
    for c, h in enumerate(HEADERS, 1):
        ws.cell(row=2, column=c, value=h)
    style_header(ws, len(HEADERS), row=2)
    set_col_widths(ws, WIDTHS)
    ws.freeze_panes = 'A3'

    rows = conn.execute('''
        SELECT p.id, p.happened_at, p.kind, p.source,
               e.badge_number, e.name emp_name, e.department, e.designation,
               d.name device_name
        FROM punches p
        LEFT JOIN employees e ON e.id = p.employee_id
        LEFT JOIN devices   d ON d.adms_sn = REPLACE(REPLACE(p.source,'adms:',''),'sdk:','')
                              OR d.id = CAST(REPLACE(p.source,'mdb:','') AS INTEGER)
        ORDER BY p.happened_at, p.id
    ''').fetchall()

    for sr, r in enumerate(rows, 1):
        date, time_ = dt_parts(r['happened_at'])
        k = kind_label(r['kind'])
        rn = sr + 2
        values = [sr, date, time_, str(r['badge_number'] or '—'),
                  str(r['emp_name'] or 'Unmapped'), str(r['department'] or 'Unassigned'),
                  str(r['designation'] or ''), k,
                  str(r['device_name'] or '—'), str(r['source'] or '')]
        for c, v in enumerate(values, 1):
            ws.cell(row=rn, column=c, value=v)
        fill = GRN_FILL if k == 'IN' else RED_FILL
        style_row(ws, rn, len(HEADERS), fill=fill)

    print(f'  Sheet "All Punches": {len(rows):,} records')
    return len(rows)


# ── Sheet per device ──────────────────────────────────────────────────────────
def sheet_per_device(wb, conn):
    devices = conn.execute(
        "SELECT id, name, adms_sn, device_ip, status FROM devices ORDER BY id"
    ).fetchall()

    for dev in devices:
        did  = dev['id']
        name = str(dev['name'] or f'Device {did}')[:31]
        sn   = str(dev['adms_sn'] or '').strip()

        # Build source patterns for this device
        source_conds = [f"p.source = 'mdb:{did}'"]
        if sn and sn.lower() not in ('', 'not configured', 'not_configured'):
            source_conds.append(f"p.source = 'adms:{sn}'")
            source_conds.append(f"p.source = 'sdk:{sn}'")
        where = ' OR '.join(source_conds)

        rows = conn.execute(f'''
            SELECT p.happened_at, p.kind, p.source,
                   e.badge_number, e.name emp_name, e.department, e.designation
            FROM punches p
            LEFT JOIN employees e ON e.id = p.employee_id
            WHERE {where}
            ORDER BY p.happened_at, p.id
        ''').fetchall()

        ws = wb.create_sheet(name)
        HEADERS = ['Sr#','Date','Time','Badge No','Employee Name','Department','Designation','Punch Type']
        WIDTHS  = [6, 12, 8, 10, 32, 24, 20, 11]

        title_row(ws, f'Punch Log — {name}  |  SN: {sn or "N/A"}', len(HEADERS))
        for c, h in enumerate(HEADERS, 1):
            ws.cell(row=2, column=c, value=h)
        style_header(ws, len(HEADERS), row=2)
        set_col_widths(ws, WIDTHS)
        ws.freeze_panes = 'A3'

        for sr, r in enumerate(rows, 1):
            date, time_ = dt_parts(r['happened_at'])
            k = kind_label(r['kind'])
            rn = sr + 2
            values = [sr, date, time_, str(r['badge_number'] or '—'),
                      str(r['emp_name'] or 'Unmapped'), str(r['department'] or 'Unassigned'),
                      str(r['designation'] or ''), k]
            for c, v in enumerate(values, 1):
                ws.cell(row=rn, column=c, value=v)
            fill = GRN_FILL if k == 'IN' else RED_FILL
            style_row(ws, rn, len(HEADERS), fill=fill)

        print(f'  Sheet "{name}": {len(rows):,} punches')


# ── Sheet: Employees ──────────────────────────────────────────────────────────
def sheet_employees(wb, conn):
    ws = wb.create_sheet('Employees')
    HEADERS = ['Sr#','Badge No','Name','Department','Designation','Active','Total Punches','Last Punch']
    WIDTHS  = [6, 10, 32, 24, 20, 8, 14, 18]

    title_row(ws, 'Employee Directory', len(HEADERS))
    for c, h in enumerate(HEADERS, 1):
        ws.cell(row=2, column=c, value=h)
    style_header(ws, len(HEADERS), row=2)
    set_col_widths(ws, WIDTHS)
    ws.freeze_panes = 'A3'

    rows = conn.execute('''
        SELECT e.id, e.badge_number, e.name, e.department, e.designation, e.active,
               COUNT(p.id) total_punches, MAX(p.happened_at) last_punch
        FROM employees e
        LEFT JOIN punches p ON p.employee_id = e.id
        GROUP BY e.id ORDER BY e.name
    ''').fetchall()

    for sr, r in enumerate(rows, 1):
        rn = sr + 2
        active = 'Yes' if r['active'] else 'No'
        last   = str(r['last_punch'] or '—').replace('T', ' ')[:16]
        values = [sr, str(r['badge_number'] or ''), str(r['name'] or ''),
                  str(r['department'] or ''), str(r['designation'] or ''),
                  active, r['total_punches'], last]
        for c, v in enumerate(values, 1):
            ws.cell(row=rn, column=c, value=v)
        style_row(ws, rn, len(HEADERS))

    print(f'  Sheet "Employees": {len(rows):,} employees')


# ── Sheet: Devices summary ────────────────────────────────────────────────────
def sheet_devices(wb, conn):
    ws = wb.create_sheet('Devices')
    HEADERS = ['ID','Device Name','IP Address','Serial No (SN)','Status','Total Punches','Last Punch']
    WIDTHS  = [5, 24, 16, 20, 14, 14, 18]

    title_row(ws, 'Device Summary', len(HEADERS))
    for c, h in enumerate(HEADERS, 1):
        ws.cell(row=2, column=c, value=h)
    style_header(ws, len(HEADERS), row=2)
    set_col_widths(ws, WIDTHS)
    ws.freeze_panes = 'A3'

    devices = conn.execute(
        "SELECT id, name, device_ip, adms_sn, status FROM devices ORDER BY id"
    ).fetchall()

    for sr, dev in enumerate(devices, 1):
        did = dev['id']
        sn  = str(dev['adms_sn'] or '').strip()
        sources = [f'mdb:{did}']
        if sn:
            sources += [f'adms:{sn}', f'sdk:{sn}']
        ph = ','.join('?'*len(sources))
        cnt_row = conn.execute(
            f"SELECT COUNT(*) cnt, MAX(happened_at) last FROM punches WHERE source IN ({ph})",
            sources
        ).fetchone()
        cnt  = cnt_row['cnt'] or 0
        last = str(cnt_row['last'] or '—').replace('T', ' ')[:16]

        rn = sr + 2
        values = [did, str(dev['name'] or ''), str(dev['device_ip'] or ''),
                  sn or 'Not configured', str(dev['status'] or ''), cnt, last]
        for c, v in enumerate(values, 1):
            ws.cell(row=rn, column=c, value=v)
        style_row(ws, rn, len(HEADERS))

    print(f'  Sheet "Devices": {len(devices)} devices')


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp    = datetime.now().strftime('%Y-%m-%d_%H%M')
    out_path = BACKUP_DIR / f'AttendPro_Backup_{stamp}.xlsx'

    print(f'AttendPro Full Backup — {datetime.now().strftime("%Y-%m-%d %H:%M")}')
    print(f'Database : {DB_PATH}')
    print(f'Output   : {out_path}')
    print()

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row

    wb = openpyxl.Workbook()
    wb.remove(wb.active)   # remove default sheet

    print('Building sheets...')
    total = sheet_all_punches(wb, conn)
    sheet_per_device(wb, conn)
    sheet_employees(wb, conn)
    sheet_devices(wb, conn)

    conn.close()

    print(f'\nSaving Excel file...')
    wb.save(str(out_path))
    size_kb = out_path.stat().st_size // 1024
    print(f'Done! {total:,} total punch records saved.')
    print(f'File : {out_path}  ({size_kb:,} KB)')

    # Keep only last 30 backups
    all_backups = sorted(BACKUP_DIR.glob('AttendPro_Backup_*.xlsx'), reverse=True)
    for old in all_backups[30:]:
        old.unlink()
        print(f'Deleted old backup: {old.name}')

    return str(out_path)


if __name__ == '__main__':
    main()
