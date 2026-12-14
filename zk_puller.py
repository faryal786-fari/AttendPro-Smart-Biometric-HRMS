"""
ZKTeco SDK Puller — pulls attendance from K50/non-ADMS devices via port 4370.
Runs as a PM2 process every 60 seconds.
Devices: Male Trainee 2 (192.168.10.103), Outside Office (192.168.10.201)
"""
import sqlite3, json, time, os, sys
from datetime import datetime
from pathlib import Path
from zk import ZK, const

DB_PATH    = Path(os.environ.get('ATTENDANCE_DATA_DIR', r'C:\AttendPro\data')) / 'attendance.sqlite3'
STATE_FILE = Path(os.environ.get('ATTENDANCE_DATA_DIR', r'C:\AttendPro\data')) / 'zk_puller_state.json'
POLL_SECS  = 60

SDK_DEVICES = [
    {'id': 8,  'name': 'Male Trainee 2',  'ip': '192.168.10.103', 'sn': 'RKQ4262200144'},
    {'id': 5,  'name': 'Outside Office',  'ip': '192.168.10.201', 'sn': 'ANM4243900281'},
]

def db_conn():
    con = sqlite3.connect(str(DB_PATH), timeout=15)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    return con

def load_state():
    try:
        raw = Path(STATE_FILE).read_bytes()
        return json.loads(raw.decode('utf-8-sig'))
    except Exception:
        return {}

def save_state(state):
    Path(STATE_FILE).write_text(json.dumps(state, indent=2), encoding='utf-8')

def stamp():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

def punch_kind(punch_type):
    # ZKTeco punch type: 0=check_in, 1=check_out, 4=ot_in, 5=ot_out
    if punch_type in (0, 4):
        return 'IN'
    return 'OUT'

def ensure_device_sn(db, device_id, sn, ip):
    """Update device SN and mark online."""
    existing = db.execute('SELECT adms_sn FROM devices WHERE id=?', (device_id,)).fetchone()
    if not existing:
        return
    current_sn = str(existing['adms_sn'] or '').strip()
    # Only set SN if not already claimed by another device
    owner = db.execute('SELECT id FROM devices WHERE adms_sn=? AND id!=?', (sn, device_id)).fetchone()
    if not owner:
        db.execute('UPDATE devices SET adms_sn=?, status=?, last_sync=?, device_ip=? WHERE id=?',
                   (sn, 'online', stamp(), ip, device_id))
    else:
        db.execute('UPDATE devices SET status=?, last_sync=? WHERE id=?',
                   ('online', stamp(), device_id))

def build_badge_map(db):
    """badge_number -> employee_id mapping."""
    rows = db.execute('SELECT id, badge_number, device_user_id FROM employees WHERE active=1').fetchall()
    m = {}
    for r in rows:
        if r['badge_number']:
            m[str(r['badge_number']).strip()] = r['id']
        if r['device_user_id']:
            m[str(r['device_user_id']).strip()] = r['id']
    return m

def sync_device(device, state):
    dev_id   = device['id']
    name     = device['name']
    ip       = device['ip']
    sn       = device['sn']
    source   = f'sdk:{sn}'
    state_key = f'dev_{dev_id}'

    last_ts_str = state.get(state_key, {}).get('last_ts', '2000-01-01 00:00:00')
    last_ts     = datetime.strptime(last_ts_str, '%Y-%m-%d %H:%M:%S')

    print(f'[{stamp()}] {name}: connecting to {ip}:4370 (last_ts={last_ts_str})')

    zk   = ZK(ip, port=4370, timeout=10, password=0, force_udp=False, ommit_ping=True)
    conn = None
    try:
        conn = zk.connect()

        # Pull attendance
        records = conn.get_attendance()
        new_records = [r for r in records if r.timestamp and r.timestamp > last_ts]
        new_records.sort(key=lambda r: r.timestamp)

        print(f'[{stamp()}] {name}: {len(records)} total, {len(new_records)} new since {last_ts_str}')

        if not new_records:
            with db_conn() as db:
                ensure_device_sn(db, dev_id, sn, ip)
                db.commit()
            return 0

        # Build user map uid -> user_id (badge)
        zk_users = conn.get_users()
        uid_to_badge = {u.uid: str(u.user_id).strip() for u in zk_users if u.user_id}

        inserted = 0
        max_ts = last_ts

        with db_conn() as db:
            ensure_device_sn(db, dev_id, sn, ip)
            badge_map = build_badge_map(db)

            for rec in new_records:
                ts   = rec.timestamp
                uid  = rec.user_id          # ZKTeco uid (int)
                badge = uid_to_badge.get(uid, str(uid))
                emp_id = badge_map.get(badge)
                kind   = punch_kind(rec.punch)
                ts_str = ts.strftime('%Y-%m-%d %H:%M:%S')

                # Skip duplicate
                exists = db.execute(
                    'SELECT 1 FROM punches WHERE source=? AND happened_at=? AND employee_id IS ?',
                    (source, ts_str, emp_id)
                ).fetchone()
                if exists:
                    if ts > max_ts: max_ts = ts
                    continue

                db.execute(
                    'INSERT INTO punches (employee_id, device_user_id, happened_at, kind, source) VALUES (?,?,?,?,?)',
                    (emp_id, badge, ts_str, kind, source)
                )
                inserted += 1
                if ts > max_ts:
                    max_ts = ts

            db.commit()

        state[state_key] = {
            'last_ts':  max_ts.strftime('%Y-%m-%d %H:%M:%S'),
            'last_run': stamp(),
            'inserted': inserted,
        }
        print(f'[{stamp()}] {name}: inserted {inserted} punches, new last_ts={max_ts}')
        return inserted

    except Exception as e:
        print(f'[{stamp()}] {name}: ERROR — {e}', file=sys.stderr)
        # Mark device error
        try:
            with db_conn() as db:
                db.execute("UPDATE devices SET status='error' WHERE id=?", (dev_id,))
                db.commit()
        except Exception:
            pass
        return -1
    finally:
        if conn:
            try: conn.disconnect()
            except Exception: pass

def main():
    print(f'[{stamp()}] ZK Puller starting — polling every {POLL_SECS}s')
    print(f'[{stamp()}] DB: {DB_PATH}')
    print(f'[{stamp()}] Devices: {[d["name"] for d in SDK_DEVICES]}')

    while True:
        state = load_state()
        total = 0
        for dev in SDK_DEVICES:
            n = sync_device(dev, state)
            if n > 0: total += n
        save_state(state)
        if total > 0:
            print(f'[{stamp()}] Cycle done — {total} new punches total')
        time.sleep(POLL_SECS)

if __name__ == '__main__':
    main()
