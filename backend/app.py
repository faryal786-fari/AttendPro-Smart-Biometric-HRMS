"""ZKTeco Attendance Hub — local-first FastAPI service. No cloud services required."""
from __future__ import annotations
import asyncio, csv, io, json, os, re, secrets, sqlite3, threading, hashlib, time, unicodedata, hmac, functools, inspect, socket
from contextlib import asynccontextmanager,contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Optional
from urllib.parse import quote
from fastapi import FastAPI, HTTPException, Request, Response, Depends, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from .tools.importers import import_spreadsheet, get_workbook, safe_datetime
from .tools.access_live import verify_source, sync_access, SourceError
from .tools.report_export import build_report_xlsx
from .cloud_service import CLOUD_ENABLED, cloud, CloudError, cloud_or_503
from .cloud_projection import prepare_raw_tables, capture_original_from_daily, apply_override_local, push_sources, pull_cloud
from .trainee_mdb_sync import extract_trainee_roster
from .redis_cache import redis_cache

ROOT = Path(__file__).resolve().parents[1]  # repository root (keeps Render/local paths stable)
BACKEND_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get('ATTENDANCE_DATA_DIR', ROOT/'data'))
DATA_DIR.mkdir(exist_ok=True,parents=True)
DB_PATH = DATA_DIR/'attendance.sqlite3'
STATIC = ROOT/'frontend'
TEMPLATE_DIR = BACKEND_DIR/'templates'
WRITE_LOCK=threading.RLock()
SYNC_LOCK=threading.Lock()
AUTH=HTTPBasic(auto_error=False)
SESSION_TOKENS={}
SESSION_LOCK=threading.RLock()
SESSION_COOKIE='attendpro_session'
ROLE_LABELS={'view_only':'View Only User','supervisor':'Supervisor','super_admin':'Super Admin'}

DEFAULT_APP_CONFIG = {
    'organization': {'name':'Al-Rehman Industries Ltd.','short_name':'ARI','hr_contact':'hr@alrehman.com',
                     'phone':'+92-42-111-000-000','address':'123 Industrial Area, Lahore, Punjab, Pakistan'},
    'shifts': [
        {'name':'Morning Shift','start':'08:00','end':'17:00','late_after':'08:10','grace':10},
        {'name':'General Shift','start':'09:00','end':'18:00','late_after':'09:10','grace':10},
        {'name':'Evening Shift','start':'14:00','end':'23:00','late_after':'14:15','grace':15},
    ],
    'departments': [
        {'name':'Engineering','head':'Omar Farooq'},{'name':'Finance','head':'Zara Sheikh'},
        {'name':'HR','head':'Admin Rehman'},{'name':'Operations','head':'Khalid Mirza'},
        {'name':'Sales','head':'Nadia Pervez'},
    ],
    'attendance_rules': {'minimum_working_hours':8,'late_arrival_threshold_minutes':10,
                         'early_departure_threshold_minutes':15,'overtime_after_minutes':30},
    'notifications': {'late_arrivals':True,'missing_check_ins':True,'missing_check_outs':False,
                      'daily_summary_email':True,'device_sync_failure':False},
}


def redis_cached_endpoint(namespace):
    """Cache authenticated JSON read endpoints for the configured Redis window."""
    def decorate(func):
        signature = inspect.signature(func)
        @functools.wraps(func)
        def wrapped(*args, **kwargs):
            if not redis_cache.enabled or cloud_source_upload_pending():
                return func(*args, **kwargs)
            try:
                bound = signature.bind_partial(*args, **kwargs)
                request = next((v for v in bound.arguments.values() if isinstance(v, Request)), None)
                params = dict(request.query_params) if request is not None else {
                    k:v for k,v in bound.arguments.items() if k != 'request'
                }
                raw = json.dumps(params, sort_keys=True, ensure_ascii=False, default=str, separators=(',', ':'))
                digest = hashlib.sha256(raw.encode('utf-8')).hexdigest()
                key = f'api:{namespace}:{digest}'
                cached = redis_cache.get_json(key)
            except Exception as exc:
                print(f'Redis API cache read warning ({namespace}): {str(exc)[:180]}')
                cached = None
                key = None
            if cached is not None:
                return cached
            # Keep endpoint exceptions/HTTP status codes intact; only cache failures
            # are swallowed. Never execute a read endpoint twice after an exception.
            result = func(*args, **kwargs)
            if key and isinstance(result, (dict, list)):
                try:
                    redis_cache.set_json(key, result, ttl=redis_cache.api_ttl_seconds)
                except Exception as exc:
                    print(f'Redis API cache write warning ({namespace}): {str(exc)[:180]}')
            return result
        return wrapped
    return decorate


def env_flag(name, default=False):
    return os.getenv(name, '1' if default else '0').strip().lower() in ('1','true','yes','on')


def scheduler_interval_seconds():
    try:
        return max(3600, int(os.getenv('ATTENDPRO_MDB_SCHEDULER_INTERVAL_SECONDS', '3600')))
    except ValueError:
        return 3600


def scheduler_lock_ttl_seconds():
    try:
        return max(scheduler_interval_seconds()+60, int(os.getenv('REDIS_SCHEDULER_LOCK_TTL_SECONDS', '4200')))
    except ValueError:
        return max(scheduler_interval_seconds()+60,4200)


HOURLY_SCHEDULER_ENABLED = env_flag('ATTENDPRO_HOURLY_SCHEDULER_ENABLED', redis_cache.enabled)
AUTO_BIOMETRIC_LEAVE_ENABLED = env_flag('ATTENDPRO_AUTO_LEAVE_UNCONFIGURED_BIOMETRIC', True)
HOURLY_JOB_LOCK = threading.Lock()
SCHEDULER_LOCK_KEY = 'scheduler:hourly-mdb-sync'
# Manual "Run Scheduler Now" wakes the background loop so the next interval
# is measured from that completed run instead of keeping an old sleep timer.
SCHEDULER_WAKE_EVENT = asyncio.Event()

@contextmanager
def connection():
 db=sqlite3.connect(DB_PATH, timeout=30)
 db.row_factory=sqlite3.Row
 db.execute('PRAGMA foreign_keys=ON')
 db.execute('PRAGMA busy_timeout=30000')
 try:
  yield db
  db.commit()
 except Exception:
  db.rollback()
  raise
 finally:
  db.close()


def cloud_source_upload_pending():
    if not CLOUD_ENABLED:
        return False
    try:
        with connection() as db:
            row=db.execute("SELECT value FROM cloud_replication_state WHERE key='pending'").fetchone()
        return bool(row and row[0]=='1')
    except Exception:
        # Fail closed: do not put a possibly unconfirmed local source projection in Redis.
        return True

def init_db():
 with connection() as db:
  db.executescript('''
  PRAGMA journal_mode=WAL;
  CREATE TABLE IF NOT EXISTS employees (
   id INTEGER PRIMARY KEY, device_user_id TEXT NOT NULL UNIQUE, source_userid TEXT,
   badge_number TEXT, name TEXT NOT NULL, department TEXT NOT NULL DEFAULT 'Unassigned',
   active INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
  );
  CREATE INDEX IF NOT EXISTS ix_employees_dept ON employees(department);
  CREATE TABLE IF NOT EXISTS daily (
   employee_id INTEGER NOT NULL REFERENCES employees(id), work_date TEXT NOT NULL,
   status TEXT NOT NULL, clock_in TEXT, clock_out TEXT, late_minutes INTEGER,
   early_minutes INTEGER, work_minutes INTEGER, shift TEXT, source TEXT NOT NULL,
   raw_absent TEXT, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
   PRIMARY KEY(employee_id,work_date)
  );
  CREATE INDEX IF NOT EXISTS ix_daily_date ON daily(work_date,status);
  CREATE TABLE IF NOT EXISTS punches (
   id INTEGER PRIMARY KEY, employee_id INTEGER REFERENCES employees(id), device_user_id TEXT NOT NULL,
   happened_at TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'CHECK', source TEXT NOT NULL,
   raw_status TEXT, UNIQUE(device_user_id,happened_at,kind,source)
  );
  CREATE INDEX IF NOT EXISTS ix_punches_time ON punches(happened_at DESC);
  CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
  CREATE TABLE IF NOT EXISTS app_config(key TEXT PRIMARY KEY,value TEXT NOT NULL,updated_by TEXT,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE TABLE IF NOT EXISTS watched_files(path TEXT PRIMARY KEY, checksum TEXT NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
  CREATE TABLE IF NOT EXISTS device_people(device_user_id TEXT PRIMARY KEY,name TEXT,seen_at TEXT DEFAULT CURRENT_TIMESTAMP);
  CREATE TABLE IF NOT EXISTS device_map(device_user_id TEXT PRIMARY KEY,employee_id INTEGER NOT NULL REFERENCES employees(id));
  CREATE TABLE IF NOT EXISTS imports(id INTEGER PRIMARY KEY, filename TEXT, source TEXT,
    imported_at TEXT DEFAULT CURRENT_TIMESTAMP, employee_rows INTEGER DEFAULT 0,
    attendance_rows INTEGER DEFAULT 0, skipped_rows INTEGER DEFAULT 0, details TEXT);
  CREATE TABLE IF NOT EXISTS devices(
   id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, model TEXT NOT NULL DEFAULT 'ZKTeco uFace 800',
   serial_number TEXT NOT NULL DEFAULT 'Not configured', mdb_path TEXT NOT NULL DEFAULT '',
   auto_sync INTEGER NOT NULL DEFAULT 0, sync_interval INTEGER NOT NULL DEFAULT 90,
   status TEXT NOT NULL DEFAULT 'not_configured', last_sync TEXT, last_test TEXT, last_attempt TEXT,
   last_error TEXT, last_fetched INTEGER NOT NULL DEFAULT 0, last_inserted INTEGER NOT NULL DEFAULT 0,
   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE TABLE IF NOT EXISTS app_users(
   id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL,
   role TEXT NOT NULL CHECK(role IN ('view_only','supervisor','super_admin')),
   password_hash TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE TABLE IF NOT EXISTS attendance_changes(
   id INTEGER PRIMARY KEY AUTOINCREMENT, employee_id INTEGER NOT NULL, work_date TEXT NOT NULL,
   changed_by TEXT NOT NULL, action TEXT NOT NULL, before_json TEXT, after_json TEXT,
   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE TABLE IF NOT EXISTS discrepancy_reviews(
   employee_id INTEGER NOT NULL REFERENCES employees(id), work_date TEXT NOT NULL,
   issue_type TEXT NOT NULL, resolution TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
   reviewed_by TEXT NOT NULL, reviewed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
   PRIMARY KEY(employee_id, work_date, issue_type));
  CREATE TABLE IF NOT EXISTS biometric_status_changes(
   id INTEGER PRIMARY KEY AUTOINCREMENT, employee_id INTEGER NOT NULL REFERENCES employees(id),
   prior_status TEXT NOT NULL, new_status TEXT NOT NULL, changed_by TEXT NOT NULL,
   note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  -- PTC Lahore Manawan training data. Existing employees/daily tables remain the staff source.
  CREATE TABLE IF NOT EXISTS pts_trainees(
   id INTEGER PRIMARY KEY AUTOINCREMENT, employee_no TEXT NOT NULL,
   name TEXT NOT NULL, father_name TEXT NOT NULL DEFAULT '', course_name TEXT NOT NULL DEFAULT '',
   platoon TEXT NOT NULL DEFAULT '', course_start_date TEXT, course_end_date TEXT,
   status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
   updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE INDEX IF NOT EXISTS ix_pts_trainees_course ON pts_trainees(employee_no,course_name,platoon,course_start_date,course_end_date,status);
  CREATE TABLE IF NOT EXISTS pts_trainee_attendance(
   id INTEGER PRIMARY KEY AUTOINCREMENT, trainee_id INTEGER NOT NULL REFERENCES pts_trainees(id) ON DELETE CASCADE,
   attendance_date TEXT NOT NULL, shift TEXT NOT NULL DEFAULT 'Morning', status TEXT NOT NULL,
   check_in TEXT, check_out TEXT, course_name TEXT NOT NULL DEFAULT '',
   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
   UNIQUE(trainee_id,attendance_date,shift));
  CREATE INDEX IF NOT EXISTS ix_pts_trainee_attendance_date ON pts_trainee_attendance(attendance_date,shift,status);
  CREATE TABLE IF NOT EXISTS pts_leave_records(
   id INTEGER PRIMARY KEY AUTOINCREMENT, person_type TEXT NOT NULL CHECK(person_type IN ('trainee','staff')),
   person_id TEXT NOT NULL, person_name TEXT NOT NULL, course_name TEXT NOT NULL DEFAULT '',
   platoon TEXT NOT NULL DEFAULT '', staff_category TEXT NOT NULL DEFAULT '', staff_branch TEXT NOT NULL DEFAULT '',
   leave_type TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT NOT NULL, reason TEXT NOT NULL,
   reference_no TEXT NOT NULL DEFAULT '', remarks TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
   created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
   updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE INDEX IF NOT EXISTS ix_pts_leave_dates ON pts_leave_records(person_type,status,start_at,end_at);
  CREATE TABLE IF NOT EXISTS pts_osd_records(
   id INTEGER PRIMARY KEY AUTOINCREMENT, person_type TEXT NOT NULL CHECK(person_type IN ('trainee','staff')),
   person_id TEXT NOT NULL, person_name TEXT NOT NULL, course_name TEXT NOT NULL DEFAULT '',
   platoon TEXT NOT NULL DEFAULT '', staff_category TEXT NOT NULL DEFAULT '', staff_branch TEXT NOT NULL DEFAULT '',
   start_at TEXT NOT NULL, end_at TEXT NOT NULL, reason TEXT NOT NULL, duty_place TEXT NOT NULL DEFAULT '',
   reference_no TEXT NOT NULL DEFAULT '', remarks TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',
   created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
   updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE INDEX IF NOT EXISTS ix_pts_osd_dates ON pts_osd_records(person_type,status,start_at,end_at);
  CREATE TABLE IF NOT EXISTS pts_duty_rest_records(
   id INTEGER PRIMARY KEY AUTOINCREMENT, person_type TEXT NOT NULL DEFAULT 'staff' CHECK(person_type='staff'),
   person_id TEXT NOT NULL, person_name TEXT NOT NULL, staff_category TEXT NOT NULL DEFAULT '',
   staff_branch TEXT NOT NULL DEFAULT '', start_at TEXT NOT NULL, end_at TEXT NOT NULL,
   reason TEXT NOT NULL DEFAULT 'Duty Rest', reference_no TEXT NOT NULL DEFAULT '',
   remarks TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'approved', created_by TEXT NOT NULL DEFAULT '',
   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE INDEX IF NOT EXISTS ix_pts_duty_rest_dates ON pts_duty_rest_records(status,start_at,end_at);
  CREATE TABLE IF NOT EXISTS pts_leave_announcements(
   id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, message TEXT NOT NULL DEFAULT '',
   start_date TEXT NOT NULL, end_date TEXT NOT NULL, audience TEXT NOT NULL DEFAULT 'all',
   active INTEGER NOT NULL DEFAULT 1, created_by TEXT NOT NULL DEFAULT '',
   created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE INDEX IF NOT EXISTS ix_pts_leave_announcements_dates ON pts_leave_announcements(active,start_date,end_date);
  CREATE TABLE IF NOT EXISTS pts_holidays(
   id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, holiday_date TEXT NOT NULL,
   category TEXT NOT NULL DEFAULT 'Institutional', description TEXT NOT NULL DEFAULT '',
   created_by TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP);
  CREATE INDEX IF NOT EXISTS ix_pts_holidays_date ON pts_holidays(holiday_date);
  ''')
  prepare_raw_tables(db)
  # Optional editable local HR profile fields; original Access MDB is never modified.
  existing_cols={r[1] for r in db.execute('PRAGMA table_info(employees)')}
  for col,typ in [('designation',"TEXT DEFAULT 'Staff'"),('shift',"TEXT DEFAULT 'General'"),('phone',"TEXT DEFAULT ''"),('email',"TEXT DEFAULT ''"),('biometric_enrollment',"TEXT NOT NULL DEFAULT 'unknown'")]:
   if col not in existing_cols:
    db.execute(f'ALTER TABLE employees ADD COLUMN {col} {typ}')
  osd_cols={r[1] for r in db.execute('PRAGMA table_info(pts_osd_records)')}
  if 'osd_type' not in osd_cols:
   db.execute("ALTER TABLE pts_osd_records ADD COLUMN osd_type TEXT NOT NULL DEFAULT 'temporary'")
  dev_cols={r[1] for r in db.execute('PRAGMA table_info(devices)')}
  for col,typ in [('adms_sn',"TEXT DEFAULT ''"),('location',"TEXT DEFAULT ''"),('device_ip',"TEXT DEFAULT ''"),('device_port',"TEXT DEFAULT '4370'"),('adms_port',"TEXT DEFAULT '8080'")]:
   if col not in dev_cols:db.execute(f'ALTER TABLE devices ADD COLUMN {col} {typ}')
  for key,value in {'device_ip':'','device_port':'4370','device_comm_key':'0','auto_sync':'false','sync_seconds':'60','office_start':'09:00','grace_minutes':'15','weekend_days':'6','device_status':'not_configured','last_sync':'','last_error':'','access_path':'','access_auto':'false','access_interval':'90','access_last_sync':'','access_last_error':'','access_status':'not_configured','access_signature':'','access_last_attempt':'','active_device_id':''}.items():
   db.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)',(key,value))
  # Migrate the older single-device settings into a multi-device table without
  # touching the client's original Access database.
  if not db.execute('SELECT 1 FROM devices LIMIT 1').fetchone():
   old_path=setting(db,'access_path','')
   cur=db.execute('''INSERT INTO devices(name,model,serial_number,mdb_path,auto_sync,sync_interval,status,last_sync,last_test,last_attempt,last_error,last_fetched,last_inserted)
    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',('ZKTeco uFace 800','ZKTeco uFace 800','Not configured',old_path,
    1 if setting(db,'access_auto')=='true' else 0,int(setting(db,'access_interval','90')),setting(db,'access_status','not_configured'),
    setting(db,'access_last_sync') or None,setting(db,'access_last_test') or None,setting(db,'access_last_attempt') or None,
    setting(db,'access_last_error') or None,int(setting(db,'access_last_fetched','0') or 0),int(setting(db,'access_last_inserted','0') or 0)))
   db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('active_device_id',?)",(str(cur.lastrowid),))
  elif not setting(db,'active_device_id'):
   first=db.execute('SELECT id FROM devices ORDER BY id LIMIT 1').fetchone()
   if first:db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('active_device_id',?)",(str(first['id']),))
  # Seed all 8 known biometric devices — skips any IP already in table
  _seed=[
   ('Cavity 8',           'ZKTeco K50/ID',   'CQU2230560929',  '192.168.10.36',  '4370','Cavity 8'),
   ('Trainees - Ladies 1','ZKTeco uFace 800','RKQ4253600183',  '192.168.10.8',   '4370','Trainees Block'),
   ('HRMS Office',        'ZKTeco K50/ID',   'CQU2230560388',  '192.168.10.23',  '4370','HRMS Office'),
   ('Outside Office',     'ZKTeco K50',      'ANM4243900281',  '192.168.10.201', '4370','Outside Office'),
   ('Ladies 2',           'ZKTeco uFace 800','Not configured',  '192.168.10.100', '4370','Ladies Block'),
   ('Male Trainee 1',     'ZKTeco uFace 800','RKQ42622-00024', '192.168.10.102', '4370','Male Trainee Block'),
   ('Male Trainee 2',     'ZKTeco uFace 800','RKQ42622-00144', '192.168.10.103', '4370','Male Trainee Block'),
   ('Trainee 3',          'ZKTeco uFace 800','Not configured',  '192.168.10.104', '4370','Male Trainee Block'),
  ]
  _existing_ips={r[0] for r in db.execute("SELECT device_ip FROM devices WHERE device_ip!=''").fetchall()}
  for _dn,_dm,_ds,_dip,_dp,_dl in _seed:
   if _dip not in _existing_ips:
    db.execute('INSERT INTO devices(name,model,serial_number,mdb_path,auto_sync,sync_interval,status,device_ip,device_port,adms_port,location) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
     (_dn,_dm,_ds,'',0,90,'not_configured',_dip,_dp,'8080',_dl))
    _existing_ips.add(_dip)
  # Migrate: add device category and employee person_type
  for _sql in [
    "ALTER TABLE devices ADD COLUMN category TEXT NOT NULL DEFAULT 'staff'",
    "ALTER TABLE employees ADD COLUMN person_type TEXT NOT NULL DEFAULT 'staff'",
  ]:
   try: db.execute(_sql)
   except: pass
  try: db.execute("UPDATE devices SET category='trainee' WHERE id IN (1,6,7,8,9)")
  except: pass
  try: db.execute("UPDATE employees SET person_type='trainee' WHERE department='Unassigned' AND person_type!='trainee'")
  except: pass
  if not db.execute('SELECT 1 FROM app_users LIMIT 1').fetchone():
   db.execute('INSERT INTO app_users(username,display_name,role,password_hash,active) VALUES(?,?,?,?,1)',
    ('admin','Admin Rehman','super_admin',hash_password('admin123')))

def setting(db,key,default=''):
 row=db.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
 return row[0] if row else default

def hash_password(password,salt=None):
 salt=salt or secrets.token_hex(16)
 digest=hashlib.pbkdf2_hmac('sha256',str(password).encode('utf-8'),salt.encode('utf-8'),160000).hex()
 return f'{salt}${digest}'

def verify_password(password,stored):
 try:
  salt,digest=stored.split('$',1)
  candidate=hashlib.pbkdf2_hmac('sha256',str(password).encode('utf-8'),salt.encode('utf-8'),160000).hex()
  return hmac.compare_digest(candidate,digest)
 except Exception:return False

def session_user(request):
 if CLOUD_ENABLED:
  token=request.cookies.get('attendpro_cloud_access','')
  return cloud.identity(token) if token else None
 token=request.cookies.get(SESSION_COOKIE,'')
 with SESSION_LOCK:
  data=SESSION_TOKENS.get(token)
  if not data:return None
  if data.get('expires',0)<time.time():
   SESSION_TOKENS.pop(token,None);return None
  return dict(data)

def auth_guard(request:Request,credentials: Optional[HTTPBasicCredentials]=Depends(AUTH)):
 if request.url.path in ('/','/api/auth/login','/api/auth/status','/api/auth/refresh','/api/biometric/adms-push','/api/health') or request.url.path.startswith(('/static/','/assets/','/src/')):
  return
 password='' if CLOUD_ENABLED else os.environ.get('DASHBOARD_PASSWORD','')
 if password:
  username=os.environ.get('DASHBOARD_USERNAME','admin')
  if credentials and secrets.compare_digest(credentials.username,username) and secrets.compare_digest(credentials.password,password):return
 user=session_user(request)
 if not user:
  raise HTTPException(401,'Login required')  # Never emit WWW-Authenticate: browser-native Basic Auth popup

# View Only is a read-only data-access role, not a dashboard-only role.
# These GET routes expose business/attendance data only. System users, settings,
# device configuration, scheduler controls and cache internals remain privileged.
_VIEW_ONLY_GET_PATHS = {
 '/api/auth/status','/api/health','/api/dashboard','/api/view-only/dashboard','/api/pts/dashboard',
 '/api/attendance','/api/attendance/history','/api/attendance/provenance',
 '/api/pts/trainees','/api/pts/attendance','/api/pts/attendance/history','/api/pts/records',
 '/api/pts/leave-announcements','/api/pts/holidays','/api/discrepancies',
 '/api/employees','/api/imports','/api/export'
}
_VIEW_ONLY_AUTH_POST_PATHS = {'/api/auth/login','/api/auth/logout','/api/auth/refresh'}

def view_only_request_allowed(method:str,path:str)->bool:
 method=str(method or 'GET').upper()
 if method in ('GET','HEAD'):
  if path in _VIEW_ONLY_GET_PATHS:return True
  if re.fullmatch(r'/api/employee/\d+',path):return True
  if path.startswith('/api/pts/templates/'):return True
  return False
 # Report generation creates a downloadable file only; it never writes attendance.
 if method=='POST' and path=='/api/reports/excel':return True
 if method=='POST' and path in _VIEW_ONLY_AUTH_POST_PATHS:return True
 return False

def require_roles(request:Request,*roles):
 user=cloud.identity(request.cookies.get('attendpro_cloud_access',''),force=True) if CLOUD_ENABLED else session_user(request)
 if not user:raise HTTPException(401,'Login required')
 if user.get('role')=='view_only' and view_only_request_allowed(request.method,request.url.path):return user
 if user.get('role') not in roles:raise HTTPException(403,'Your role does not allow this action.')
 return user

# Device timestamps are treated as local wall-clock time. The dashboard's server
# day is explicit so a UTC-configured Linux host does not silently shift dates.
def local_now():
 try:return datetime.now(ZoneInfo(os.getenv('APP_TIMEZONE','Asia/Karachi'))).replace(tzinfo=None)
 except (KeyError,ValueError):return datetime.now()
def today_iso():return local_now().date().isoformat()
def stamp():return local_now().isoformat(timespec='seconds')

def requested_date(db,work_date):
 if work_date:
  try:return date.fromisoformat(work_date).isoformat()
  except ValueError:raise HTTPException(400,'Date must be YYYY-MM-DD')
 if setting(db,'access_auto')=='true' and setting(db,'access_last_sync','')[:10]==today_iso():return today_iso()
 # Prefer last date that has actual processed records (not all "not checked in")
 row=db.execute("SELECT work_date FROM daily WHERE status IN ('Present','Absent','Late','On Leave','Duty Rest','OSD','Shift Duty') ORDER BY work_date DESC LIMIT 1").fetchone()
 if row and row[0]:return row[0]
 row=db.execute('SELECT MAX(work_date) FROM daily').fetchone()
 return row[0] if row and row[0] else today_iso()

def safe_pagination(page,per_page):
 return max(1,min(page,100000)),max(1,min(per_page,150))

def rows_as_dict(rows):return [dict(r) for r in rows]

def daily_query(work_date,status='',department='',search='',shift=''):
 where=['d.work_date=?'];args=[work_date]
 if status and status!='all': where.append('d.status=?');args.append(status)
 if department and department!='all':where.append('e.department=?');args.append(department)
 aliases=_shift_aliases(shift)
 if aliases:
  marks=','.join('?' for _ in aliases)
  where.append(f'(LOWER(d.shift) IN ({marks}) OR LOWER(e.shift) IN ({marks}))')
  values=[x.casefold() for x in aliases];args.extend(values+values)
 if search:
  where.append('(e.name LIKE ? OR e.badge_number LIKE ? OR e.device_user_id LIKE ?)')
  args.extend([f'%{search}%']*3)
 return '''FROM daily d JOIN employees e ON e.id=d.employee_id WHERE '''+' AND '.join(where),args

def _shift_aliases(shift):
 raw=str(shift or '').strip()
 if not raw or raw.lower() in ('all','all shifts','any'): return []
 key=raw.casefold().replace(' shift','').strip()
 aliases={
  'morning':['morning','morning shift','08:00','08:00 am'],
  'general':['general','general shift','09:00','09:00 am'],
  'evening':['evening','evening shift','14:00','02:00 pm'],
 }
 return aliases.get(key,[raw])

def _employee_matches_shift(employee, daily_row, shift):
 aliases=_shift_aliases(shift)
 if not aliases:return True
 values={str(employee.get('shift') or '').strip().casefold(),
         str((daily_row or {}).get('shift') or '').strip().casefold()}
 return bool(values.intersection({x.casefold() for x in aliases}))

def _record_matches_staff_employee(record, employee):
 person_id=str(record.get('person_id') or '').strip()
 identifiers={str(employee.get(k) or '').strip() for k in ('id','badge_number','device_user_id','source_userid')}
 identifiers.discard('')
 return bool(person_id and person_id in identifiers)

def _staff_attendance_overrides(db, work_day, shift='', device_emp_ids=None):
 employees=rows_as_dict(db.execute('SELECT id,badge_number,device_user_id,source_userid,name,department,designation,shift FROM employees WHERE active=1').fetchall())
 eligible={int(e['id']):e for e in employees}
 if device_emp_ids is not None:
  eligible={ident:e for ident,e in eligible.items() if ident in device_emp_ids}
 if shift:
  daily_map={int(r['employee_id']):dict(r) for r in db.execute(
   'SELECT employee_id,shift,status,clock_in,clock_out FROM daily WHERE work_date=?',(work_day,)).fetchall()}
  eligible={ident:e for ident,e in eligible.items() if _employee_matches_shift(e,daily_map.get(ident),shift)}
 try:
  osd_rows=_pts_rows('pts_osd_records')
 except Exception:
  osd_rows=[]
 try:
  leave_rows=_pts_rows('pts_leave_records')
 except Exception:
  leave_rows=[]
 try:
  duty_rest_rows=_pts_rows('pts_duty_rest_records')
 except Exception:
  duty_rest_rows=[]
 osd_ids=set();osd_permanent_ids=set();leave_ids=set();medical_ids=set();duty_rest_ids=set()
 for record in osd_rows:
  if record.get('person_type')!='staff' or not _pts_active_on(record,work_day):continue
  for ident,employee in eligible.items():
   if _record_matches_staff_employee(record,employee):
    osd_ids.add(ident)
    if str(record.get('osd_type') or 'temporary').strip().lower() in ('permanent','osd_permanent','permanent_osd'):
     osd_permanent_ids.add(ident)
 for record in leave_rows:
  if record.get('person_type')!='staff' or not _pts_active_on(record,work_day):continue
  for ident,employee in eligible.items():
   if _record_matches_staff_employee(record,employee):
    leave_ids.add(ident)
    leave_type=str(record.get('leave_type') or record.get('reason') or '').casefold()
    if 'medical' in leave_type or 'sick' in leave_type:
     medical_ids.add(ident)
 for record in duty_rest_rows:
  if record.get('person_type')!='staff' or not _pts_active_on(record,work_day):continue
  for ident,employee in eligible.items():
   if _record_matches_staff_employee(record,employee):duty_rest_ids.add(ident)
 leave_ids.difference_update(osd_ids|duty_rest_ids)
 medical_ids.difference_update(osd_ids|duty_rest_ids)
 return {'employees':eligible,'osd_ids':osd_ids,'osd_permanent_ids':osd_permanent_ids,
         'leave_ids':leave_ids,'medical_ids':medical_ids,'duty_rest_ids':duty_rest_ids}

def overview(db,work_date,shift='',staff_state=None):
 state=staff_state or _staff_attendance_overrides(db,work_date,shift)
 employees=state['employees']
 osd_ids=state['osd_ids'];osd_permanent_ids=state['osd_permanent_ids'];medical_ids=state['medical_ids'];leave_ids=state['leave_ids']
 daily_rows=rows_as_dict(db.execute('SELECT d.employee_id,d.status,d.clock_in,d.clock_out,d.late_minutes,d.shift FROM daily d WHERE d.work_date=?',(work_date,)).fetchall())
 by_id={int(r['employee_id']):r for r in daily_rows}
 selected=[(ident,e,by_id.get(ident)) for ident,e in employees.items()]
 present=absent=on_leave=late=early=missing_in=missing_out=duty_rest=shift_duty=0
 duty_rest_ids=state.get('duty_rest_ids',set());shift_duty_ids=set()
 for ident,employee,row in selected:
  if ident in duty_rest_ids:
   duty_rest+=1
   continue
  if ident in osd_ids:
   present+=1
   continue
  if ident in leave_ids:
   on_leave+=1
   continue
  status=str((row or {}).get('status') or '').lower()
  if status in ('present','late','early_arrival'):
   present+=1
   if status=='late':late+=1
   if status=='early_arrival':early+=1
  elif status in ('shift_duty','duty','on_duty'):
   shift_duty+=1;shift_duty_ids.add(ident)
  elif status=='absent':absent+=1
  elif status=='on_leave':on_leave+=1
  if row:
   if row.get('clock_out') and not row.get('clock_in'):missing_in+=1
   if row.get('clock_in') and not row.get('clock_out'):missing_out+=1
 total=len(selected)
 unknown=max(0,total-present-absent-on_leave-duty_rest-shift_duty)
 punches=db.execute("SELECT COUNT(*) FROM punches WHERE substr(happened_at,1,10)=?",(work_date,)).fetchone()[0]
 working=max(0,total-on_leave-duty_rest)
 return {'total':total,'present':present,'absent':absent,'on_leave':on_leave,'late':late,'early_arrival':early,
         'shift_duty':shift_duty,'duty_rest':duty_rest,'unknown':unknown,'working_employees':working,
         'attendance_percentage':round(100*(present+shift_duty)/working,1) if working else 0,
         'absence_percentage':round(100*absent/working,1) if working else 0,
         'missing_check_in':missing_in,'missing_check_out':missing_out,
         'incomplete':missing_in+missing_out,'punches':punches,'not_checked_in':unknown,
         'provisional_absent':unknown if (work_date==today_iso() and setting(db,'last_sync','')[:10]==today_iso()) else 0,
         'osd':len(osd_ids),'osd_permanent':len(osd_permanent_ids),'medical_leave':len(medical_ids),
         'osd_employee_ids':sorted(osd_ids),'osd_permanent_employee_ids':sorted(osd_permanent_ids),
         'medical_leave_employee_ids':sorted(medical_ids),'duty_rest_employee_ids':sorted(duty_rest_ids),
         'shift_duty_employee_ids':sorted(shift_duty_ids)}

def _staff_group_summary(db,work_day,shift,staff_state,field,group_key):
 rows_by_name={}
 duty_rest_ids=staff_state.get('duty_rest_ids',set())
 daily_rows=rows_as_dict(db.execute('SELECT employee_id,status,shift FROM daily WHERE work_date=?',(work_day,)).fetchall())
 daily_map={int(r['employee_id']):r for r in daily_rows}
 for ident,employee in staff_state['employees'].items():
  daily=daily_map.get(int(ident))
  if shift and not _employee_matches_shift(employee,daily,shift):continue
  label=str(employee.get(field) or '').strip() or 'Unassigned'
  item=rows_by_name.setdefault(label,{group_key:label,'total':0,'present':0,'late':0,'absent':0,
      'on_leave':0,'duty_rest':0,'osd':0,'osd_permanent':0,'medical_leave':0,
      'shift_duty':0,'unknown':0})
  item['total']+=1
  if ident in duty_rest_ids:status='duty_rest'
  elif ident in staff_state['osd_ids']:status='osd'
  elif ident in staff_state['leave_ids']:status='on_leave'
  else:status=str((daily or {}).get('status') or 'unknown').lower()
  if status in ('present','late','early_arrival'):
   item['present']+=1
   if status=='late':item['late']+=1
  elif status in ('shift_duty','duty','on_duty'):item['shift_duty']+=1
  elif status=='absent':item['absent']+=1
  elif status in ('on_leave','leave'):item['on_leave']+=1
  elif status=='duty_rest':item['duty_rest']+=1
  elif status=='osd':item['osd']+=1
  else:item['unknown']+=1
  if ident in staff_state['osd_ids']:
   item['osd']+=0
  if ident in staff_state['osd_permanent_ids']:item['osd_permanent']+=1
  if ident in staff_state['medical_ids']:item['medical_leave']+=1
 for item in rows_by_name.values():
  working=max(0,item['total']-item['on_leave']-item['duty_rest'])
  item['attendance_rate']=round(100*(item['present']+item['osd']+item['shift_duty'])/working,1) if working else 0
 return sorted(rows_by_name.values(),key=lambda x:(-x['total'],str(x[group_key]).casefold()))


def department_summary(db,work_day,shift,staff_state):
 # Kept for API compatibility; the visible label is Branch.
 rows=_staff_group_summary(db,work_day,shift,staff_state,'department','department')
 for row in rows:row['branch']=row['department']
 return rows


def staff_category_summary(db,work_day,shift,staff_state):
 return _staff_group_summary(db,work_day,shift,staff_state,'designation','category')


def yesterday_iso():
 return (local_now().date()-timedelta(days=1)).isoformat()

def _view_only_dashboard_payload(work_day=None,shift=''):
 # View Only can inspect today's live data or any earlier stored date. The
 # default remains yesterday so opening the dashboard never silently switches
 # the default report away from the previous completed day.
 day=str(work_day or yesterday_iso())
 try:day=date.fromisoformat(day).isoformat()
 except ValueError:raise HTTPException(400,'Date must use YYYY-MM-DD.')
 if day>today_iso():raise HTTPException(403,'View Only accounts cannot view future attendance dates.')
 shift=str(shift or '').strip()
 with connection() as db:
  dev_id=active_device_id(db)
  dev_cat='staff'
  if dev_id:
   _drow=db.execute('SELECT category FROM devices WHERE id=?',(dev_id,)).fetchone()
   if _drow: dev_cat=str(_drow['category'] or 'staff')
  if dev_cat=='staff':
   dev_emp_ids=_staff_dashboard_employee_ids(db)
  else:
   dev_emp_ids=_device_employee_ids(db,dev_id) if dev_id else _trainee_dashboard_employee_ids(db)
  state=_staff_attendance_overrides(db,day,shift,dev_emp_ids)
  metrics=overview(db,day,shift,state)
  raw=rows_as_dict(db.execute('''SELECT e.id,e.badge_number,e.name,e.department,e.designation,e.shift,
    d.status,d.clock_in,d.clock_out,d.shift daily_shift
    FROM employees e LEFT JOIN daily d ON d.employee_id=e.id AND d.work_date=?
    WHERE e.active=1 AND e.person_type=? ORDER BY e.name COLLATE NOCASE''',(day,dev_cat)).fetchall())
  attendance=[]
  for row in raw:
   ident=int(row['id'])
   if ident not in state['employees']:continue
   is_osd=ident in state['osd_ids']
   is_osd_permanent=ident in state['osd_permanent_ids']
   is_medical_leave=ident in state['medical_ids']
   is_duty_rest=ident in state.get('duty_rest_ids',set())
   if is_osd: status='osd'
   elif is_duty_rest: status='duty_rest'
   elif ident in state['leave_ids']: status='on_leave'
   else: status=str(row.get('status') or 'not_checked_in').lower()
   if status in ('duty','on_duty'):status='shift_duty'
   branch=str(row.get('department') or '').strip() or 'Unassigned'
   category=str(row.get('designation') or '').strip() or 'Staff'
   attendance.append({'employee_id':ident,'employee_no':row.get('badge_number') or '',
    'name':row.get('name') or 'Unknown','department':branch,'branch':branch,'designation':category,'category':category,
    'date':day,'shift':row.get('daily_shift') or row.get('shift') or '—',
    'clock_in':row.get('clock_in') or '','clock_out':row.get('clock_out') or '',
    'status':status,'is_osd':is_osd,'is_osd_permanent':is_osd_permanent,
    'is_medical_leave':is_medical_leave,'is_duty_rest':is_duty_rest})
 try:
  announcement_rows=_pts_rows('pts_leave_announcements')
 except Exception:
  announcement_rows=[]
 today=today_iso()
 announcements=[r for r in announcement_rows if bool(r.get('active',True))
   and str(r.get('end_date') or '9999-12-31')>=today]
 announcements.sort(key=lambda r:(str(r.get('start_date') or ''),int(r.get('id') or 0)),reverse=True)
 public_metrics={'total_staff':metrics['total'],'osd':metrics['osd'],
                 'osd_permanent':metrics['osd_permanent'],'medical_leave':metrics['medical_leave']}
 attendance.sort(key=lambda r:(0 if r['status'] in ('present','late','early_arrival') else 1,
                               r['clock_in'] or '99:99',str(r['name']).casefold()))

 # Status distribution for the clickable doughnut chart. Categories are
 # mutually exclusive so the chart always totals the active staff count.
 distribution={'present':0,'late':0,'early_arrival':0,'absent':0,'on_leave':0,'osd':0,
               'duty_rest':0,'shift_duty':0,'not_checked_in':0}
 branch_map={};category_map={};shift_map={};hour_map={}
 def add_group(target,key,label,status,row):
  item=target.setdefault(label,{key:label,'total':0,'present':0,'late':0,'absent':0,
   'on_leave':0,'unknown':0,'osd':0,'osd_permanent':0,'medical_leave':0,
   'duty_rest':0,'shift_duty':0})
  item['total']+=1
  if status in ('present','late','early_arrival'):
   item['present']+=1
   if status=='late':item['late']+=1
  elif status=='absent':item['absent']+=1
  elif status=='on_leave':item['on_leave']+=1
  elif status=='osd':item['osd']+=1
  elif status=='duty_rest':item['duty_rest']+=1
  elif status=='shift_duty':item['shift_duty']+=1
  else:item['unknown']+=1
  if row.get('is_osd_permanent'):item['osd_permanent']+=1
  if row.get('is_medical_leave'):item['medical_leave']+=1
 for row in attendance:
  status=str(row.get('status') or 'not_checked_in').lower()
  if status in ('duty','on_duty'):status='shift_duty'
  if status not in distribution:status='not_checked_in'
  distribution[status]+=1
  add_group(branch_map,'branch',row['branch'],status,row)
  add_group(category_map,'category',row.get('category') or 'Staff',status,row)
  row_shift=str(row.get('shift') or 'Unassigned').strip() or 'Unassigned'
  shift_item=shift_map.setdefault(row_shift,{'shift':row_shift,'total':0,'present':0,'late':0,'absent':0,
    'on_leave':0,'unknown':0,'osd':0,'duty_rest':0,'shift_duty':0})
  shift_item['total']+=1
  if status in ('present','late','early_arrival'):
   shift_item['present']+=1
   if status=='late':shift_item['late']+=1
  elif status=='absent':shift_item['absent']+=1
  elif status=='on_leave':shift_item['on_leave']+=1
  elif status=='osd':shift_item['osd']+=1
  elif status=='duty_rest':shift_item['duty_rest']+=1
  elif status=='shift_duty':shift_item['shift_duty']+=1
  else:shift_item['unknown']+=1
  clock_in=str(row.get('clock_in') or '')
  clock_match=re.search(r'(?:^|[ T])(\d{1,2}):[0-5]\d',clock_in)
  if clock_match:
   hour=clock_match.group(1).zfill(2)
   hour_map[hour]=hour_map.get(hour,0)+1
 for target in (branch_map,category_map):
  for item in target.values():
   working=max(0,item['total']-item['on_leave']-item['duty_rest'])
   item['attendance_rate']=round(100*(item['present']+item['osd']+item['shift_duty'])/working,1) if working else 0
 branch_summary=sorted(branch_map.values(),key=lambda x:(-x['total'],x['branch'].casefold()))
 category_summary=sorted(category_map.values(),key=lambda x:(-x['total'],x['category'].casefold()))
 shift_summary=sorted(shift_map.values(),key=lambda x:x['shift'].casefold())
 checkin_hours=[{'hour':hour,'count':hour_map[hour]} for hour in sorted(hour_map)]
 attendance_metrics={k:metrics[k] for k in (
  'total','present','absent','on_leave','late','early_arrival','shift_duty','duty_rest','unknown','working_employees',
  'attendance_percentage','absence_percentage','missing_check_in','missing_check_out','incomplete',
  'osd','osd_permanent','medical_leave')}
 public_metrics.update({'shift_duty':metrics.get('shift_duty',0),'duty_rest':metrics.get('duty_rest',0)})
 with connection() as db2:
  device_list=all_devices(db2)
 return {'date':day,'shift':shift or 'All Shifts','is_today':day==today_iso(),
         'metrics':public_metrics,'attendance_metrics':attendance_metrics,
         'attendance':attendance,'distribution':distribution,'branch_summary':branch_summary,
         'category_summary':category_summary,'rank_summary':[{'rank':x['category'],'total':x['total']} for x in category_summary],
         'shift_summary':shift_summary,'checkin_hours':checkin_hours,
         'announcements':announcements[:12],
         'devices':device_list['items'],'active_device_id':device_list['active_device_id']}


def active_device_id(db):
 try:return int(setting(db,'active_device_id','') or 0)
 except (TypeError,ValueError):return 0

def _ladies_device_sources(db):
 """Return (source_list, ladies_emp_frozenset) for all 'ladies' trainee devices."""
 ladies_devs=db.execute("SELECT id,adms_sn,serial_number FROM devices WHERE category='trainee' AND (LOWER(name) LIKE '%ladies%' OR LOWER(name) LIKE '%female%' OR LOWER(name) LIKE '%lady%')").fetchall()
 sources=[]
 for ld in ladies_devs:
  sources.append(f'mdb:{ld["id"]}')
  sn=str(ld['adms_sn'] or ld['serial_number'] or '').strip()
  if sn and sn not in ('Not configured',''):
   sources.extend([f'adms:{sn}',f'sdk:{sn}'])
 if not sources:return [],frozenset()
 ph=','.join('?'*len(sources))
 ids=frozenset(int(r[0]) for r in db.execute(f'SELECT DISTINCT employee_id FROM punches WHERE source IN ({ph})',sources))
 return sources,ids

def _device_employee_ids(db,device_id):
 """Return frozenset of employee IDs for this device using gender-group logic for trainees."""
 if not device_id:return None
 try:
  dev=db.execute('SELECT id,adms_sn,serial_number,category,name FROM devices WHERE id=?',(int(device_id),)).fetchone()
 except Exception:return None
 if not dev:return None
 cat=dev['category'] or 'staff'
 if cat!='trainee':
  return _staff_dashboard_employee_ids(db)
 # Trainee: group by gender derived from device name
 dev_name=(dev['name'] or '').lower()
 is_ladies='ladies' in dev_name or 'female' in dev_name or 'lady' in dev_name
 _,ladies_ids=_ladies_device_sources(db)
 all_ids=frozenset(int(r[0]) for r in db.execute("SELECT id FROM employees WHERE person_type='trainee' AND active=1"))
 if not ladies_ids:return all_ids
 if is_ladies:return ladies_ids if ladies_ids else all_ids
 male_ids=all_ids-ladies_ids
 return male_ids if male_ids else all_ids

def _staff_dashboard_employee_ids(db):
 rows=db.execute("SELECT id FROM employees WHERE person_type='staff' AND active=1").fetchall()
 return frozenset(int(r[0]) for r in rows) if rows else None

def _trainee_dashboard_employee_ids(db):
 rows=db.execute("SELECT id FROM employees WHERE person_type='trainee' AND active=1").fetchall()
 return frozenset(int(r[0]) for r in rows) if rows else None

def _category_employee_ids(db,category):
 return _trainee_dashboard_employee_ids(db) if category=='trainee' else _staff_dashboard_employee_ids(db)

def device_status(db,device_id=None):
    if device_id is None:device_id=active_device_id(db)
    row=db.execute('SELECT * FROM devices WHERE id=?',(device_id,)).fetchone() if device_id else None
    if not row:
        path=setting(db,'access_path');last=setting(db,'access_last_sync');error=setting(db,'access_last_error')
        status=setting(db,'access_status','not_configured');auto=setting(db,'access_auto')=='true';interval=int(setting(db,'access_interval','90'))
        last_test=setting(db,'access_last_test') or None;last_fetched=int(setting(db,'access_last_fetched','0') or 0);last_inserted=int(setting(db,'access_last_inserted','0') or 0)
        name='ZKTeco uFace 800';model='ZKTeco uFace 800';serial='Not configured';ident=device_id or None
        adms_sn='';location='';device_ip='';device_port='4370';adms_port_val='8080'
    else:
        path=row['mdb_path'];last=row['last_sync'];error=row['last_error'];status=row['status'];auto=bool(row['auto_sync']);interval=int(row['sync_interval'])
        last_test=row['last_test'];last_fetched=int(row['last_fetched'] or 0);last_inserted=int(row['last_inserted'] or 0)
        name=row['name'];model=row['model'];serial=row['serial_number'];ident=row['id']
        rk=row.keys()
        adms_sn=row['adms_sn'] if 'adms_sn' in rk else ''
        location=row['location'] if 'location' in rk else ''
        device_ip=row['device_ip'] if 'device_ip' in rk else ''
        device_port=row['device_port'] if 'device_port' in rk else '4370'
        adms_port_val=row['adms_port'] if 'adms_port' in rk else '8080'
        dev_category=row['category'] if 'category' in rk else 'staff'
    modified=None
    if path:
        try:
            modified=datetime.fromtimestamp(Path(path).stat().st_mtime).isoformat(timespec='seconds')
            if status=='online' and (local_now()-datetime.fromisoformat(modified)).total_seconds()>86400:status='stale_source'
        except OSError:status='missing_file'
    return {'id':ident,'name':name,'model':model,'serial_number':serial,'path':path or '',
        'adms_sn':adms_sn or '','location':location or '','device_ip':device_ip or '','device_port':device_port or '4370','adms_port':adms_port_val or '8080',
        'status':status if path else ('adms_active' if adms_sn else 'not_configured'),'configured':bool(path or adms_sn),'auto_sync':auto,'sync_interval':interval,
        'last_sync':last or None,'last_test':last_test,'file_modified':modified,'error':error or None,
        'last_fetched':last_fetched,'last_inserted':last_inserted,
        'category':dev_category or 'staff',
        'source':'Microsoft Access MDB (existing ZKTeco software)'}

def all_devices(db):
    rows=db.execute('SELECT id FROM devices ORDER BY id').fetchall()
    selected=active_device_id(db)
    return {'active_device_id':selected,'items':[device_status(db,int(r['id'])) for r in rows]}

def validate_mdb_path(value):
    path=str(value or '').strip()
    if len(path)>1024 or '\x00' in path or (path and Path(path).suffix.lower()!='.mdb'):
        raise HTTPException(400,'Please provide the full local path to an .mdb file')
    return path

def normalize_name(name):
 value=unicodedata.normalize('NFKC',str(name or '')).casefold()
 return ' '.join(''.join(ch if ch.isalnum() else ' ' for ch in value).split())

def candidate_matches(db):
 # All automatic candidates must match the same badge/AC-No. AND same name.
 # Never match by the Excel "Emp No." column: it has known collisions.
 people=rows_as_dict(db.execute('SELECT device_user_id,name FROM device_people ORDER BY device_user_id').fetchall())
 result=[]
 for p in people:
  uid=p['device_user_id'];record=db.execute('''SELECT e.id,e.name,e.badge_number,
   m.device_user_id AS already_mapped FROM employees e
   LEFT JOIN device_map m ON m.employee_id=e.id
   WHERE e.badge_number=? AND e.active=1''',(uid,)).fetchone()
  mapped=db.execute('SELECT employee_id FROM device_map WHERE device_user_id=?',(uid,)).fetchone()
  if mapped:status='mapped'
  elif not record:status='needs_manual_mapping'
  elif record['already_mapped']:status='employee_already_mapped'
  elif normalize_name(p['name']) and normalize_name(p['name'])==normalize_name(record['name']):status='verified_candidate'
  else:status='name_mismatch'
  result.append({'device_user_id':uid,'device_name':p['name'],
   'badge_number':record['badge_number'] if record else None,
   'employee_name':record['name'] if record else None,'status':status})
 return result

def scan_import_folder():
 """Pick up new or replaced report files saved by the client into a trusted local folder."""
 folder=os.environ.get('APP_WATCH_FOLDER','').strip()
 if not folder:return {'configured':False,'processed':0}
 root=Path(folder).expanduser()
 if not root.is_dir():return {'configured':True,'processed':0,'error':'Watch folder not found'}
 done=0;errors=[]
 for path in sorted(root.iterdir()):
  if not path.is_file() or path.suffix.lower() not in ('.xls','.xlsx','.csv'):continue
  try:
   st=path.stat()
   if st.st_size>25_000_000 or st.st_size<20 or time.time()-st.st_mtime<4:continue
   raw=path.read_bytes();checksum=hashlib.sha256(raw).hexdigest()
   with connection() as db:
    previous=db.execute('SELECT checksum FROM watched_files WHERE path=?',(str(path),)).fetchone()
    if previous and previous['checksum']==checksum:continue
   with WRITE_LOCK:
    with connection() as db:
     import_spreadsheet(db,raw,path.name)
     if CLOUD_ENABLED:
      capture_original_from_daily(db)
      mark_pending_sync(db)
     db.execute('INSERT OR REPLACE INTO watched_files(path,checksum) VALUES (?,?)',(str(path),checksum))
     db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',('last_folder_import',stamp()))
     db.commit()
   done+=1
  except Exception as exc:errors.append(f'{path.name}: {exc}')
 if errors:
  with connection() as db:db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',('last_folder_error','; '.join(errors)[:300]))
 return {'configured':True,'processed':done,'errors':errors[:5]}

def refresh_redis_snapshot():
    """Refresh rebuildable Redis cache from the current AttendPro read projection."""
    if not redis_cache.enabled:
        return {"success": False, "reason": "Redis cache is disabled"}
    if cloud_source_upload_pending():
        return {"success":False,"reason":"Source records are still pending Supabase confirmation; Redis was not refreshed."}
    with connection() as db:
        result=redis_cache.refresh_snapshot(db)
    if result.get('success'):
        redis_cache.invalidate_api_cache()
    return result


def _tcp_ping(ip:str,port:int,timeout:float=3.0)->bool:
    """Return True if device TCP port is open (device is reachable on the network)."""
    try:
        with socket.create_connection((ip,port),timeout=timeout):
            return True
    except OSError:
        return False

async def auto_ping_devices():
    """Ping all configured devices and update their online/offline status."""
    try:
        with connection() as db:
            devs=db.execute(
                "SELECT id,name,device_ip,device_port,adms_sn,status,last_sync FROM devices WHERE device_ip!='' AND device_ip IS NOT NULL"
            ).fetchall()
        for d in devs:
            ip=str(d['device_ip']).strip()
            if not ip:continue
            port=int(d['device_port'] or 4370)
            reachable=await asyncio.get_event_loop().run_in_executor(None,_tcp_ping,ip,port)
            with connection() as db:
                if reachable:
                    # Mark online; preserve last_sync timestamp
                    db.execute("UPDATE devices SET status='online',last_error=NULL WHERE id=? AND status!='online'",(d['id'],))
                else:
                    # Only mark offline if no recent ADMS push (>10 min since last sync)
                    last=d['last_sync'] or ''
                    stale=True
                    if last:
                        try:
                            from datetime import datetime,timezone
                            ls=datetime.fromisoformat(last.replace('Z',''))
                            diff=(datetime.now()-ls).total_seconds()
                            stale=diff>600
                        except Exception:stale=True
                    if stale and d['status']=='online':
                        db.execute("UPDATE devices SET status='offline' WHERE id=?",(d['id'],))
        print(f'[Device ping] {len(devs)} devices checked.')
    except Exception as e:
        print('Device ping error:',str(e)[:200])

async def auto_poll():
    last_folder_check=0
    last_cloud_check=0
    last_device_ping=0
    while True:
        await asyncio.sleep(5)
        if os.environ.get('APP_WATCH_FOLDER') and time.monotonic()-last_folder_check>25:
            last_folder_check=time.monotonic()
            try:
                folder_result=await asyncio.to_thread(scan_import_folder)
                if folder_result and folder_result.get('processed') and redis_cache.enabled and not cloud_source_upload_pending():
                    redis_cache.invalidate_api_cache()
                    await asyncio.to_thread(refresh_redis_snapshot)
            except Exception as e:
                print('Folder import warning:',str(e)[:250])
        if CLOUD_ENABLED and time.monotonic()-last_cloud_check>=20:
            last_cloud_check=time.monotonic()
            try:
                cloud_result=await asyncio.to_thread(refresh_cloud_projection)
                if cloud_result and cloud_result.get('changed') and redis_cache.enabled and not cloud_source_upload_pending():
                    # Supabase is authoritative. When its projection changes, invalidate
                    # stale API responses and rebuild the Redis snapshot immediately.
                    redis_cache.invalidate_api_cache()
                    cache_result=await asyncio.to_thread(refresh_redis_snapshot)
                    if not cache_result.get('success'):
                        print('Redis refresh after Supabase change warning:',cache_result.get('reason','unknown error'))
            except Exception as e:print('Supabase refresh warning:',str(e)[:250])
            try:await asyncio.to_thread(flush_pending_source_upload)
            except Exception as e:print('Supabase source upload pending:',str(e)[:250])
        # Automatic MDB reads are handled by the hourly scheduler below.
        # Ping all devices every 5 minutes to keep status current
        if time.monotonic()-last_device_ping>=300:
            last_device_ping=time.monotonic()
            await auto_ping_devices()

@asynccontextmanager
async def lifespan(app):
 init_db()
 cloud_ready=True
 if CLOUD_ENABLED:
  try:await asyncio.to_thread(refresh_cloud_projection)
  except Exception as e:
   cloud_ready=False
   print('Cloud not yet reachable; Redis initial snapshot deferred:',e)
 if redis_cache.enabled and cloud_ready and not cloud_source_upload_pending():
  try:
   result=await asyncio.to_thread(refresh_redis_snapshot)
   if not result.get('success'):print('Redis initial cache warning:',result.get('reason','unknown error'))
  except Exception as e:print('Redis initial cache warning:',str(e)[:250])
 # Ping all devices on startup so status shows immediately when server comes online
 asyncio.create_task(auto_ping_devices())
 worker=asyncio.create_task(auto_poll())
 scheduler_worker=asyncio.create_task(hourly_scheduler_loop()) if HOURLY_SCHEDULER_ENABLED else None
 try:yield
 finally:
  worker.cancel()
  try:await worker
  except asyncio.CancelledError:pass
  if scheduler_worker:
   scheduler_worker.cancel()
   try:await scheduler_worker
   except asyncio.CancelledError:pass

app=FastAPI(title='AttendPro Smart Biometric HRMS',description='AttendPro attendance, trainee and staff management API',version='2.1',lifespan=lifespan,dependencies=[Depends(auth_guard)])
# The same frontend is served by Vercel in production and by FastAPI during local development.
# These public assets must remain reachable before portal authentication.
app.mount('/assets', StaticFiles(directory=STATIC/'assets'), name='frontend-assets')
app.mount('/src', StaticFiles(directory=STATIC/'src'), name='frontend-source')
# CORS is enabled for the optional local-file preview; normal use is same-origin at http://127.0.0.1:8000.
if not CLOUD_ENABLED:
 app.add_middleware(CORSMiddleware, allow_origins=['*'], allow_methods=['*'], allow_headers=['*'])

@app.middleware('http')
async def restrict_view_only_api(request:Request,call_next):
    if request.url.path.startswith('/api/'):
        user=None
        if CLOUD_ENABLED and cloud is not None:
            try:user=cloud.identity(request.cookies.get('attendpro_cloud_access',''))
            except Exception:user=None
        elif not CLOUD_ENABLED:
            user=session_user(request)
        if user and user.get('role')=='view_only' and not view_only_request_allowed(request.method,request.url.path):
            return JSONResponse({'detail':'View Only access is read-only. Attendance, staff, trainee, leave, discrepancy and report data can be viewed or exported; changes are disabled.'},status_code=403)
    return await call_next(request)

@app.middleware('http')
async def protect_cloud_writes(request:Request,call_next):
 if CLOUD_ENABLED and request.method not in ('GET','HEAD','OPTIONS'):
  origin=request.headers.get('origin')
  # Vercel rewrites /api/* to Render; the browser's Origin is the Vercel site.
  # Allow explicitly configured frontends and this API's own origin, not every origin.
  origin_allowed={f'{request.url.scheme}://{request.headers.get("host","")}'.rstrip('/')}
  for item in (os.getenv('ATTENDPRO_PUBLIC_ORIGIN',''),os.getenv('ATTENDPRO_ALLOWED_ORIGINS','')):
   origin_allowed.update(x.strip().rstrip('/') for x in item.split(',') if x.strip())
  # Default Vercel production domain is exact, so no attacker-controlled wildcard is needed.
  origin_allowed.add('https://attendpro-smart-biometric-hrms-stat.vercel.app')
  # Vercel production aliases and exact legacy previews.
  origin_allowed.add('https://attendpro-smart-biometric-hrms-static.vercel.app')
  origin_allowed.add('https://attendpro-smart-biometric-hrms-static-ngnfhaoe7-faryal3.vercel.app')
  origin_allowed.add('https://attendpro-smart-biometric-hrms-static-nfn88kyvm-faryal3.vercel.app')
  origin_allowed.add('https://attendpro-smart-biometric-hrms-static-op69zq26j-faryal3.vercel.app')
  # Approved PTC Lahore public production domain; keep exact origins only.
  origin_allowed.add('https://ptclahore.co')
  origin_allowed.add('https://www.ptclahore.co')
  normalized_origin = origin.rstrip('/') if origin else ''
  # Vercel creates a new 8-12 character deployment hash for each preview.
  # Accept only the AttendPro project under the known Vercel account, not every
  # *.vercel.app site. This keeps login POST requests working after redeploys.
  own_vercel_preview = bool(re.fullmatch(
   r'https://attendpro-smart-biometric-hrms-static(?:-[a-z0-9]{6,12}|-git-[a-z0-9-]+)?-faryal3\.vercel\.app',
   normalized_origin,
  ))
  if origin and normalized_origin not in origin_allowed and not own_vercel_preview:
   return Response('Origin not permitted for this application.',status_code=403)
 return await call_next(request)

@app.middleware('http')
async def refresh_redis_after_write(request:Request, call_next):
    response = await call_next(request)
    path = request.url.path
    relevant = path.startswith((
        '/api/attendance', '/api/discrepancies', '/api/employees',
        '/api/devices', '/api/database', '/api/import-excel',
        '/api/settings', '/api/cloud', '/api/biometric'
    ))
    if (redis_cache.enabled and request.method in ('POST','PUT','PATCH','DELETE')
            and response.status_code < 400 and relevant):
        try:
            redis_cache.invalidate_api_cache()
            if cloud_source_upload_pending():
                print('Redis refresh deferred: source upload is pending Supabase confirmation.')
                return response
            redis_cache.delete_pattern('snapshot:*')
            result = await asyncio.to_thread(refresh_redis_snapshot)
            if not result.get('success'):
                print('Redis cache refresh warning:', result.get('reason','unknown error'))
        except Exception as exc:
            print('Redis cache refresh warning:', str(exc)[:250])
    return response


def set_cloud_cookies(response,tokens):
 secure=os.getenv('ATTENDPRO_HTTPS','0')=='1'
 response.set_cookie('attendpro_cloud_access',tokens['access_token'],httponly=True,
    samesite='strict',secure=secure,path='/',max_age=int(tokens.get('expires_in',3600)))
 if tokens.get('refresh_token'):
  response.set_cookie('attendpro_cloud_refresh',tokens['refresh_token'],httponly=True,
    samesite='strict',secure=secure,path='/',max_age=60*60*24*14)

def refresh_cloud_login(request,response):
 token=request.cookies.get('attendpro_cloud_refresh')
 if not token:return None
 try:
  result=cloud.refresh(token)
  set_cloud_cookies(response,result)
  return cloud.identity(result['access_token'])
 except (CloudError,KeyError):return None

def refresh_cloud_projection(force=False):
 if not CLOUD_ENABLED:return {'cloud':False,'changed':False}
 with WRITE_LOCK:
  with connection() as db:
   # Never pull a stale cloud snapshot over attendance not yet uploaded.
   pending=db.execute("SELECT value FROM cloud_replication_state WHERE key='pending'").fetchone()
   if pending and pending[0]=='1':
    push_sources(db)  # if cloud unavailable, keep pending data and retry later
    db.execute("INSERT OR REPLACE INTO cloud_replication_state(key,value) VALUES ('pending','0')")
   return pull_cloud(db, force=force)

def mark_pending_sync(db):
 db.execute("INSERT OR REPLACE INTO cloud_replication_state(key,value) VALUES ('pending','1')")

def flush_pending_source_upload():
 if not CLOUD_ENABLED:return
 with WRITE_LOCK:
  with connection() as db:
   pending=db.execute("SELECT value FROM cloud_replication_state WHERE key='pending'").fetchone()
   if not pending or pending[0]!='1':return
   push_sources(db)  # only clear pending AFTER Supabase accepted the full upload
   db.execute("INSERT OR REPLACE INTO cloud_replication_state(key,value) VALUES ('pending','0')")

# Manual corrections always go to Supabase FIRST. Raw punches/source rows are untouched.
def cloud_edit_attendance(user,body,employee_id,work_date,action):
 def valid_time(value):
  if value is None or str(value).strip()=='':return None
  value=str(value).strip()
  if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value):raise HTTPException(400,'Time must be HH:MM')
  return value
 reason=str(body.get('reason') or '').strip()
 if len(reason)<3:raise HTTPException(400,'Please provide a correction reason (at least 3 characters)')
 with WRITE_LOCK:
  with connection() as db:
   emp=db.execute('SELECT id,name FROM employees WHERE id=?',(employee_id,)).fetchone()
   if not emp:raise HTTPException(404,'Employee not found')
   old=db.execute('SELECT * FROM daily WHERE employee_id=? AND work_date=?',(employee_id,work_date)).fetchone()
   before=dict(old) if old else None
   cin=valid_time(body.get('clock_in')) if action=='update' else (local_now().strftime('%H:%M') if action=='check_in' else (old['clock_in'] if old else None))
   cout=valid_time(body.get('clock_out')) if action=='update' else (local_now().strftime('%H:%M') if action=='check_out' else (old['clock_out'] if old else None))
   shift=str(body.get('shift') or (old['shift'] if old else setting(db,'office_start','09:00'))).strip()[:40]
   status=str(body.get('status') or ('present' if cin or cout else 'absent')).lower().replace(' ','_')
   allowed={'present','late','absent','on_leave','early_arrival','missing_check_in','not_checked_in'}
   if status not in allowed:raise HTTPException(400,'Invalid attendance status')
   late_minutes=0
   if cin and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',shift):
    late_minutes=max(0,(int(cin[:2])*60+int(cin[3:]))-(int(shift[:2])*60+int(shift[3:])+int(setting(db,'grace_minutes','15'))))
    if late_minutes and status in ('present','early_arrival'):status='late'
   work_minutes=None
   if cin and cout:
    work_minutes=int((datetime.strptime(cout,'%H:%M')-datetime.strptime(cin,'%H:%M')).total_seconds()//60)
    if work_minutes<0:work_minutes+=1440
   after={'status':status,'clock_in':cin,'clock_out':cout,'late_minutes':late_minutes,
          'early_minutes':before.get('early_minutes') if before else 0,
          'work_minutes':work_minutes,'shift':shift}
   verrow=db.execute('SELECT version FROM cloud_adjustment_cache WHERE employee_id=? AND work_date=?',(employee_id,work_date)).fetchone()
   expected_version=int(verrow[0]) if verrow else 0
   # Atomic remote correction + immutable remote audit; errors reject entire save.
   result=cloud_or_503(lambda:cloud.save_adjustment(employee_id,work_date,after,
               user['auth_id'],action,reason,expected_version=expected_version))
   version=int(result['version']) if isinstance(result,dict) else expected_version+1
   apply_override_local(db,employee_id,work_date,after,version)
   record=dict(db.execute('SELECT * FROM daily WHERE employee_id=? AND work_date=?',(employee_id,work_date)).fetchone())
   db.execute("""INSERT INTO attendance_changes(employee_id,work_date,changed_by,action,before_json,after_json)
      VALUES(?,?,?,?,?,?)""",(employee_id,work_date,user.get('email','unknown'),action,
                     json.dumps(before,default=str),json.dumps(record,default=str)))
 return {'success':True,'message':'Correction saved in Supabase. Original MDB/raw punches unchanged.','record':record,'version':version}



@app.get('/')
def homepage():
    # Always serve the current UI build; this prevents stale cached inline JavaScript
    # from keeping an old Redis monitor renderer in the browser.
    return FileResponse(STATIC/'index.html', headers={
        'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
        'Pragma': 'no-cache',
        'Expires': '0',
    })

@app.get('/api/auth/status')
def auth_status(request:Request,response:Response):
    user=session_user(request)
    if CLOUD_ENABLED and not user:user=refresh_cloud_login(request,response)
    if user:
        return {'authenticated':True,'user':{k:user.get(k) for k in ('id','username','display_name','role')},
                'role_label':ROLE_LABELS.get(user.get('role'),user.get('role')),
                'mode':'supabase' if CLOUD_ENABLED else 'local'}
    return {'authenticated':False,'user':None,'mode':'supabase' if CLOUD_ENABLED else 'local'}

@app.post('/api/auth/login')
async def auth_login(request:Request,response:Response):
    body=await request.json()
    username=str(body.get('username','')).strip()
    password=str(body.get('password',''))
    if CLOUD_ENABLED:
        if '@' not in username:raise HTTPException(400,'Enter your Supabase account email address.')
        try:
            session=cloud.login(username,password)
            user=cloud.identity(session['access_token'])
            if not user:raise HTTPException(403,'Account is not enabled in AttendPro. Contact Super Admin.')
            set_cloud_cookies(response,session)
        except CloudError as e:raise HTTPException(401,'Incorrect email/password or account disabled.') from e
        return {'success':True,'user':{k:user.get(k) for k in ('id','username','display_name','role')},
                'role_label':ROLE_LABELS[user['role']],'mode':'supabase'}
    with connection() as db:
        row=db.execute('SELECT * FROM app_users WHERE username=? AND active=1',(username,)).fetchone()
    if not row or not verify_password(password,row['password_hash']):
        raise HTTPException(401,'Incorrect username/password.')
    token=secrets.token_urlsafe(36)
    data={'id':int(row['id']),'username':row['username'],'display_name':row['display_name'],
          'role':row['role'],'expires':time.time()+43200}
    with SESSION_LOCK:SESSION_TOKENS[token]=data
    response.set_cookie(SESSION_COOKIE,token,httponly=True,samesite='strict',max_age=43200,path='/')
    return {'success':True,'user':{k:data[k] for k in ('id','username','display_name','role')},'role_label':ROLE_LABELS[row['role']]}

@app.post('/api/auth/refresh')
def auth_refresh(request:Request,response:Response):
    if not CLOUD_ENABLED:raise HTTPException(400,'Local mode does not use refresh tokens')
    user=refresh_cloud_login(request,response)
    if not user:raise HTTPException(401,'Session expired; please sign in again')
    return {'authenticated':True,'user':{k:user.get(k) for k in ('id','username','display_name','role')}}

@app.post('/api/auth/logout')
def auth_logout(request:Request,response:Response):
    if CLOUD_ENABLED:
        response.delete_cookie('attendpro_cloud_access',path='/')
        response.delete_cookie('attendpro_cloud_refresh',path='/')
        return {'success':True}
    token=request.cookies.get(SESSION_COOKIE,'')
    with SESSION_LOCK:SESSION_TOKENS.pop(token,None)
    response.delete_cookie(SESSION_COOKIE,path='/')
    return {'success':True}

@app.post('/api/auth/change-password')
async def auth_change_password(request:Request):
    user=require_roles(request,'view_only','supervisor','super_admin')
    body=await request.json();old=str(body.get('current_password',''));new=str(body.get('new_password',''))
    if len(new)<8:raise HTTPException(400,'Password must contain at least 8 characters.')
    if CLOUD_ENABLED:
        try:
            cloud.login(user['email'],old)  # Explicitly re-authenticate before changing password.
            cloud.update_password(request.cookies.get('attendpro_cloud_access',''),new)
        except CloudError as e:raise HTTPException(400,'Current password incorrect or Supabase unavailable') from e
        return {'success':True,'message':'Password updated in Supabase Auth.'}
    with connection() as db:
        row=db.execute('SELECT password_hash FROM app_users WHERE id=?',(user['id'],)).fetchone()
        if not row or not verify_password(old,row['password_hash']):raise HTTPException(400,'Current password incorrect')
        db.execute('UPDATE app_users SET password_hash=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(hash_password(new),user['id']))
    return {'success':True,'message':'Password updated'}

@app.get('/api/cloud/status')
def cloud_sync_status(request:Request):
 require_roles(request,'view_only','supervisor','super_admin')
 from . import cloud_projection as cp
 with connection() as db:
  pending=setting_cloud(db,'pending','0')
  last_upload=setting_cloud(db,'last_push','')
  upload_error=setting_cloud(db,'last_push_error','')
 return {'enabled':CLOUD_ENABLED,'pending_source_upload':pending=='1','last_source_upload':last_upload,
         'last_source_error':upload_error if pending=='1' else '',
         'cloud_pull_error':cp.PULL_ERROR,'cloud_pull_active':bool(cp.PULL_LAST),
         'original_mdb_never_written':True}

@app.get('/api/cache/status')
def redis_cache_status(request:Request):
    require_roles(request,'view_only','supervisor','super_admin')
    return redis_cache.status()


@app.post('/api/cache/refresh')
def redis_cache_refresh(request:Request):
    require_roles(request,'super_admin')
    if not redis_cache.enabled:
        raise HTTPException(503,'Redis is not configured. Set REDIS_URL and REDIS_CACHE_ENABLED=1.')
    result=refresh_redis_snapshot()
    append_monitor_log('Manual Redis cache refresh', 'Success' if result.get('success') else 'Failed',
                       records=sum((result.get('counts') or {}).values()) if result.get('success') else None,
                       details=result.get('reason') or 'Snapshot rebuilt from the current AttendPro read projection.',
                       trigger='manual')
    if not result.get('success'):
        raise HTTPException(503,result.get('reason','Redis cache refresh failed'))
    return result


@app.get('/api/cache/snapshot/{dataset}')
def redis_cache_snapshot(dataset:str, request:Request, chunk:int=0):
    require_roles(request,'super_admin')
    if dataset not in redis_cache.SNAPSHOT_TABLES:
        raise HTTPException(404,'Unknown cache dataset')
    if chunk < 0:
        raise HTTPException(400,'Chunk must be zero or greater')
    manifest=redis_cache.get_json(f'snapshot:{dataset}:manifest')
    if manifest is None:
        raise HTTPException(503,'Redis snapshot is not available')
    if chunk >= int(manifest.get('chunks',0)):
        raise HTTPException(404,'Snapshot chunk not found')
    items=redis_cache.get_json(f'snapshot:{dataset}:{chunk:06d}')
    if items is None:
        raise HTTPException(404,'Snapshot chunk not found')
    return {'dataset':dataset,'chunk':chunk,'total_chunks':manifest.get('chunks',0),
            'total_records':manifest.get('records',0),'items':items}


@app.get('/api/scheduler/status')
def scheduler_status(request:Request):
    require_roles(request,'view_only','supervisor','super_admin')
    with connection() as db:
        state={r['key']:r['value'] for r in db.execute("SELECT key,value FROM settings WHERE key LIKE 'scheduler_%'").fetchall()}
        devices=rows_as_dict(db.execute("SELECT id,name,mdb_path,auto_sync,sync_interval,last_sync,last_error,status,last_attempt,last_fetched,last_inserted FROM devices ORDER BY id").fetchall())
    interval=scheduler_interval_seconds()
    last_finished=state.get('scheduler_last_finished')
    try:
        next_run=(datetime.fromisoformat(last_finished)+timedelta(seconds=interval)).isoformat(timespec='seconds') if last_finished else (local_now()+timedelta(seconds=interval)).isoformat(timespec='seconds')
    except (TypeError,ValueError):
        next_run=(local_now()+timedelta(seconds=interval)).isoformat(timespec='seconds')
    return {
        'enabled':HOURLY_SCHEDULER_ENABLED,
        'interval_seconds':interval,
        'interval_minutes':interval//60,
        'redis_connected':redis_cache.ping() if redis_cache.enabled else False,
        'last_started':state.get('scheduler_last_started'),
        'last_finished':last_finished,
        'last_success':state.get('scheduler_last_success'),
        'last_error':state.get('scheduler_last_error',''),
        'last_trigger':state.get('scheduler_last_trigger',''),
        'last_result':json.loads(state['scheduler_last_result']) if state.get('scheduler_last_result') else None,
        'next_run':next_run,
        'devices':[{'id':d['id'],'name':d['name'],'configured':bool(d['mdb_path']),
                    'automatic_sync_enabled':bool(d['auto_sync']),'last_sync':d['last_sync'],
                    'last_error':d['last_error'],'status':d['status'],'last_attempt':d['last_attempt'],
                    'last_fetched':d['last_fetched'],'last_inserted':d['last_inserted']} for d in devices]
    }


@app.post('/api/scheduler/run')
async def scheduler_run_now(request:Request):
    require_roles(request,'super_admin')
    result=await asyncio.to_thread(run_hourly_sync_cycle,True,'manual')
    if not result.get('success'):
        raise HTTPException(503,result.get('message','Scheduler run failed'))
    SCHEDULER_WAKE_EVENT.set()
    return result


@app.get('/api/monitor/logs')
def monitor_activity_logs(request:Request, limit:int=30):
    require_roles(request,'supervisor','super_admin')
    limit=max(1,min(int(limit or 30),100))
    with connection() as db:
        row=db.execute("SELECT value FROM settings WHERE key='monitor_activity_log'").fetchone()
    try:
        items=json.loads(row['value']) if row and row['value'] else []
    except (TypeError,ValueError):
        items=[]
    if not isinstance(items,list):items=[]
    return {'items':items[:limit],'total':len(items)}


def setting_cloud(db,key,default=''):
 row=db.execute('SELECT value FROM cloud_replication_state WHERE key=?',(key,)).fetchone()
 return row[0] if row else default

@app.post('/api/cloud/sync')
async def cloud_sync_now(request:Request):
 require_roles(request,'super_admin')
 if not CLOUD_ENABLED:raise HTTPException(400,'Supabase mode is not configured')
 try:
  await asyncio.to_thread(flush_pending_source_upload)
  await asyncio.to_thread(refresh_cloud_projection)
 except CloudError as e:raise HTTPException(503,str(e)) from e
 return {'success':True,'status':cloud_sync_status(request)}

@app.get('/api/attendance/provenance')
def attendance_provenance(request:Request,employee_id:int,work_date:str):
 require_roles(request,'view_only','supervisor','super_admin')
 try:work_date=date.fromisoformat(work_date).isoformat()
 except ValueError:raise HTTPException(400,'Invalid date')
 with connection() as db:
  source=db.execute('SELECT * FROM raw_daily WHERE employee_id=? AND work_date=?',(employee_id,work_date)).fetchone()
  effective=db.execute('SELECT * FROM daily WHERE employee_id=? AND work_date=?',(employee_id,work_date)).fetchone()
  raw_punches=rows_as_dict(db.execute("SELECT happened_at,kind,source,raw_status FROM punches WHERE employee_id=? AND substr(happened_at,1,10)=? ORDER BY happened_at",(employee_id,work_date)).fetchall())
 audit=[]
 if CLOUD_ENABLED:
  audit=cloud_or_503(lambda:cloud.rows('attendpro_correction_audit',{
      'employee_id':'eq.'+str(employee_id),'work_date':'eq.'+work_date,
      'order':'created_at.desc'}))
 return {'employee_id':employee_id,'work_date':work_date,
         'original':dict(source) if source else None,'effective':dict(effective) if effective else None,
         'raw_punches':raw_punches,'cloud_audit':audit,'mdb_changed':False}

@app.get('/api/health')
def health():
 with connection() as db:
  return {'ok':True,'database':'connected','employees':db.execute('SELECT COUNT(*) FROM employees').fetchone()[0],
          'time':stamp(),'mode':'supabase' if CLOUD_ENABLED else 'local',
          'view_only_policy_version':'2026-12-02-readonly-full-v1'}

@app.get('/api/dashboard')
def dashboard(request:Request,date:Optional[str]=None,shift:str='',device_id:Optional[int]=None):
 user=require_roles(request,'view_only','supervisor','super_admin')
 if user.get('role')=='view_only':
  return {**_view_only_dashboard_payload(date,shift),'view_only':True}
 with connection() as db:
  d=requested_date(db,date)
  # Use provided device_id (for tab-specific device selection) or fall back to global active device
  dev_id=device_id if device_id else active_device_id(db)
  dev_cat='staff'
  if dev_id:
   _drow=db.execute('SELECT category FROM devices WHERE id=?',(dev_id,)).fetchone()
   if _drow: dev_cat=str(_drow['category'] or 'staff')
  # Staff: show all staff regardless of device. Trainees: show only those enrolled on this device.
  if dev_cat=='staff':
   dev_emp_ids=_staff_dashboard_employee_ids(db)
  else:
   dev_emp_ids=_device_employee_ids(db,dev_id) if dev_id else _trainee_dashboard_employee_ids(db)
  staff_state=_staff_attendance_overrides(db,d,shift,dev_emp_ids)
  stats=overview(db,d,shift,staff_state)
  depts=department_summary(db,d,shift,staff_state)
  categories=staff_category_summary(db,d,shift,staff_state)
  dev_row=db.execute('SELECT id,adms_sn,serial_number FROM devices WHERE id=?',(dev_id,)).fetchone() if dev_id else None
  dev_sources=[f'mdb:{dev_id}'] if dev_id else []
  if dev_row:
   _sn=str(dev_row['adms_sn'] or dev_row['serial_number'] or '').strip()
   if _sn and _sn not in ('Not configured',''):dev_sources.append(f'adms:{_sn}')
  if dev_sources:
   _ph=','.join('?'*len(dev_sources))
   recent=rows_as_dict(db.execute(f'''SELECT p.happened_at,p.kind,p.source,p.employee_id,e.name,e.department,e.badge_number
    FROM punches p LEFT JOIN employees e ON e.id=p.employee_id
    WHERE substr(p.happened_at,1,10)=? AND p.source IN ({_ph})
    ORDER BY p.happened_at DESC,p.id DESC LIMIT 50''',([d]+dev_sources)).fetchall())
   total_punches=db.execute(f'SELECT COUNT(*) FROM punches WHERE source IN ({_ph})',dev_sources).fetchone()[0]
  else:
   recent=rows_as_dict(db.execute('''SELECT p.happened_at,p.kind,p.source,p.employee_id,e.name,e.department,e.badge_number
    FROM punches p LEFT JOIN employees e ON e.id=p.employee_id WHERE substr(p.happened_at,1,10)=?
    ORDER BY p.happened_at DESC,p.id DESC LIMIT 50''',(d,)).fetchall())
   total_punches=db.execute('SELECT COUNT(*) FROM punches WHERE substr(happened_at,1,10)=?',(d,)).fetchone()[0]
  hourly=rows_as_dict(db.execute('''SELECT substr(happened_at,12,2) hour,COUNT(DISTINCT employee_id) people,
   COUNT(*) punches FROM punches WHERE substr(happened_at,1,10)=? GROUP BY substr(happened_at,12,2)
   ORDER BY hour''',(d,)).fetchall())
  last_import=db.execute('SELECT filename,imported_at,attendance_rows FROM imports ORDER BY id DESC LIMIT 1').fetchone()
  dates=[r[0] for r in db.execute('SELECT DISTINCT work_date FROM daily ORDER BY work_date DESC LIMIT 150')]
  device_list=all_devices(db)
  osd_ids=sorted(staff_state['osd_ids'])
  osd_permanent_ids=sorted(staff_state['osd_permanent_ids'])
  medical_ids=sorted(staff_state['medical_ids'])
  duty_rest_ids=sorted(staff_state.get('duty_rest_ids',set()))
  shift_duty_ids=sorted(stats.get('shift_duty_employee_ids',[]))
  public_stats={k:v for k,v in stats.items() if not k.endswith('_employee_ids')}
  return {'date':d,'shift':shift or 'All Shifts','is_today':d==today_iso(),'metrics':public_stats,'departments':depts,
    'branch_summary':depts,'category_summary':categories,'rank_summary':[{'rank':x['category'],'total':x['total']} for x in categories],
    'osd_employee_ids':osd_ids,'osd_permanent_employee_ids':osd_permanent_ids,
    'medical_leave_employee_ids':medical_ids,'duty_rest_employee_ids':duty_rest_ids,
    'shift_duty_employee_ids':shift_duty_ids,'recent':recent,'hourly':hourly,'dates':dates,
    'device':device_status(db),'devices':device_list['items'],'active_device_id':device_list['active_device_id'],
    'active_device_category':dev_cat,
    'device_employee_ids':sorted(dev_emp_ids) if dev_emp_ids else [],
    'last_import':dict(last_import) if last_import else None,'server_time':stamp(),
    'watch_folder':bool(os.environ.get('APP_WATCH_FOLDER')),'total_punches':total_punches}

def _device_sources(db,device_id):
 dev=db.execute('SELECT id,adms_sn,serial_number FROM devices WHERE id=?',(device_id,)).fetchone()
 if not dev:return None,[]
 sn=str(dev['adms_sn'] or '').strip()
 srcs=[f'mdb:{device_id}']
 if sn and sn.lower() not in ('','not configured','not_configured'):
  srcs.append(f'adms:{sn}');srcs.append(f'sdk:{sn}')
 return dev,srcs

@app.get('/api/device-punches')
def device_punches(request:Request,device_id:Optional[int]=None,date_from:Optional[str]=None,
                   date_to:Optional[str]=None,page:int=1,limit:int=100):
 require_roles(request,'view_only','supervisor','super_admin')
 limit=max(1,min(500,limit));page=max(1,page)
 with connection() as db:
  # All devices with counts
  devs=rows_as_dict(db.execute('SELECT id,name,adms_sn,status,last_sync,device_ip FROM devices ORDER BY id').fetchall())
  for d in devs:
   _,srcs=_device_sources(db,d['id'])
   ph=','.join('?'*len(srcs))
   d['punch_count']=db.execute(f'SELECT COUNT(*) FROM punches WHERE source IN ({ph})',srcs).fetchone()[0]
   d['employee_count']=db.execute(f'SELECT COUNT(DISTINCT employee_id) FROM punches WHERE source IN ({ph})',srcs).fetchone()[0]
  # Build WHERE for selected device + date
  conds=[];params=[];srcs_sel=[]
  if device_id:
   _,srcs_sel=_device_sources(db,device_id)
   if not srcs_sel:raise HTTPException(404,'Device not found')
   ph=','.join('?'*len(srcs_sel));conds.append(f'p.source IN ({ph})');params.extend(srcs_sel)
  if date_from:conds.append('substr(p.happened_at,1,10)>=?');params.append(date_from)
  if date_to:conds.append('substr(p.happened_at,1,10)<=?');params.append(date_to)
  where=('WHERE '+' AND '.join(conds)) if conds else ''
  # Employee summary (per-employee punch count + last seen)
  emp_summary=rows_as_dict(db.execute(f'''
   SELECT e.id,e.badge_number,e.name emp_name,e.department,e.designation,
    COUNT(p.id) total_punches,
    MAX(p.happened_at) last_punch,
    (SELECT kind FROM punches p2 WHERE p2.employee_id=e.id
     {"AND p2.source IN ("+",".join("?"*len(srcs_sel))+")" if srcs_sel else ""}
     ORDER BY p2.happened_at DESC,p2.id DESC LIMIT 1) last_kind
   FROM punches p LEFT JOIN employees e ON e.id=p.employee_id
   {where} GROUP BY p.employee_id ORDER BY last_punch DESC''',
   params+(srcs_sel if srcs_sel else [])).fetchall())
  # Recent punch log
  recent=rows_as_dict(db.execute(f'''SELECT p.id,p.happened_at,p.kind,p.source,p.employee_id,
   e.name emp_name,e.badge_number,e.department
   FROM punches p LEFT JOIN employees e ON e.id=p.employee_id
   {where} ORDER BY p.happened_at DESC,p.id DESC LIMIT 100''',params).fetchall())
  total_punches=db.execute(f'SELECT COUNT(*) FROM punches p {where}',params).fetchone()[0]
  last_activity=db.execute(f'SELECT MAX(happened_at) FROM punches p {where}',params).fetchone()[0]
  return {'devices':devs,'employee_summary':emp_summary,'recent_punches':recent,
          'total_punches':total_punches,'total_employees':len(emp_summary),
          'last_activity':last_activity,'device_id':device_id}

@app.get('/api/device-export-file')
def device_export_file(request:Request,device_id:int):
 require_roles(request,'view_only','supervisor','super_admin')
 import re as _re
 export_dir=Path(os.environ.get('ATTENDANCE_DATA_DIR',r'C:\AttendPro\data')).parent/'exports'
 with connection() as db:
  dev=db.execute('SELECT id,name,adms_sn FROM devices WHERE id=?',(device_id,)).fetchone()
  if not dev:raise HTTPException(404,'Device not found')
  sn=str(dev['adms_sn'] or '').strip()
  name=str(dev['name'] or 'Device')
  # Match the same safe_name logic as punch_exporter.py
  safe=_re.sub(r'[\\/*?:"<>|]','_',f"{name}_{sn or device_id}")[:60]
  path=export_dir/f"{safe}.xlsx"
  if not path.exists():
   raise HTTPException(404,f'Excel file not found for this device. Run the punch exporter first.')
 fname=f"{name}_punches.xlsx"
 return FileResponse(str(path),filename=fname,
  media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.get('/api/view-only/dashboard')
def view_only_dashboard(request:Request,date:Optional[str]=None,shift:str=''):
 require_roles(request,'view_only')
 return _view_only_dashboard_payload(date,shift)

# ── PTC LAHORE / MANAWAN TRAINING MANAGEMENT ───────────────────────────────
PTS_TABLES = {'leave':'pts_leave_records','osd':'pts_osd_records','osd_permanent':'pts_osd_records','duty_rest':'pts_duty_rest_records'}
PTS_RECORD_FIELDS = ('person_type','person_id','person_name','course_name','platoon','staff_category',
                     'staff_branch','leave_type','start_at','end_at','reason','duty_place','osd_type',
                     'reference_no','remarks','status')

def _pts_rows(table):
    if CLOUD_ENABLED:
        try:return cloud.rows(table,{'order':'id.asc'})
        except Exception as _e:print(f'Cloud read fallback ({table}): {str(_e)[:120]}')
    with connection() as db:
        return rows_as_dict(db.execute(f'SELECT * FROM {table} ORDER BY id ASC').fetchall())

def _pts_active_on(record, day):
    status=str(record.get('status') or '').lower()
    if status not in ('approved','active','confirmed','exempt'):
        return False
    def local_day(value):
        if not value: return ''
        raw=str(value)
        try:
            parsed=datetime.fromisoformat(raw.replace('Z','+00:00'))
            if parsed.tzinfo is None: parsed=parsed.replace(tzinfo=ZoneInfo('Asia/Karachi'))
            return parsed.astimezone(ZoneInfo('Asia/Karachi')).date().isoformat()
        except ValueError: return raw[:10]
    start=local_day(record.get('start_at') or record.get('start_date'))
    end=local_day(record.get('end_at') or record.get('end_date'))
    return (not start or start <= day) and (not end or end >= day)

def _pts_insert(table, values):
    if CLOUD_ENABLED:
        try:
            result=cloud.rest('POST',table,payload=values,headers={'Prefer':'return=representation'})
            if isinstance(result,list) and result:return result[0]
            if result:return result
        except Exception as _e:print(f'Cloud write fallback ({table}): {str(_e)[:120]}')
    # Always write to local SQLite — cloud is best-effort.
    keys=list(values)
    with connection() as db:
        cur=db.execute(f"INSERT INTO {table} ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                       [values[k] for k in keys])
        return dict(db.execute(f'SELECT * FROM {table} WHERE id=?',(cur.lastrowid,)).fetchone())



def sync_pts_trainees_from_mdb(mdb_path):
    """Sync only the verified female-trainee departments into pts_trainees.

    Staff employees, daily attendance and raw punches are never changed here.
    Existing trainee status, father name and course dates are preserved. Repeated
    runs are idempotent by employee number + course/platoon matching.
    """
    classified=extract_trainee_roster(mdb_path)
    roster=classified['roster']
    existing_rows=_pts_rows('pts_trainees')
    plans=[]
    used_ids=set()
    inserted=updated=unchanged=0

    def norm(value):
        return ' '.join(str(value or '').strip().casefold().split())

    for source in roster:
        employee_no=str(source['employee_no']).strip()
        same_employee=[r for r in existing_rows
                       if str(r.get('employee_no') or '').strip().casefold()==employee_no.casefold()]
        exact=[r for r in same_employee
               if norm(r.get('course_name'))==norm(source['course_name'])
               and norm(r.get('platoon'))==norm(source['platoon'])]
        if len(exact)>1:
            raise RuntimeError(f"More than one existing trainee enrollment matches employee {employee_no}; no ambiguous row was changed.")
        match=exact[0] if exact else None
        if match is None:
            same_platoon=[r for r in same_employee if norm(r.get('platoon'))==norm(source['platoon'])]
            if len(same_platoon)==1:
                match=same_platoon[0]
            elif len(same_platoon)>1:
                parent_course=[r for r in same_platoon if norm(r.get('course_name'))==norm(source['course_name'])]
                if len(parent_course)==1:
                    match=parent_course[0]
                else:
                    raise RuntimeError(f"Employee {employee_no} has multiple trainee enrollments in the same platoon; manual review is required.")
        if match is None:
            parent_course=[r for r in same_employee if norm(r.get('course_name'))==norm(source['course_name'])]
            if len(parent_course)==1:
                match=parent_course[0]  # department/platoon changed in MDB
            elif len(parent_course)>1:
                raise RuntimeError(f"Employee {employee_no} has multiple matching course enrollments; no ambiguous row was changed.")

        if match is None:
            plans.append(('insert',source,None))
            inserted+=1
            continue
        match_id=int(match['id'])
        if match_id in used_ids:
            raise RuntimeError(f"Existing trainee row {match_id} matched more than once; no ambiguous row was changed.")
        used_ids.add(match_id)
        changes={}
        if str(match.get('name') or '').strip()!=source['name']:
            changes['name']=source['name']
        # Update the platoon only when the parent course mapping is still source-owned.
        # Manually supplied course name, father name, dates and status are preserved.
        if norm(match.get('course_name'))==norm(source['course_name']) and norm(match.get('platoon'))!=norm(source['platoon']):
            changes['platoon']=source['platoon']
        if not str(match.get('course_name') or '').strip():
            changes['course_name']=source['course_name']
        plans.append(('update',changes,match_id))
        if changes:
            updated+=1
        else:
            unchanged+=1

    if CLOUD_ENABLED:
        # Per-row writes are retry-safe: after a partial network failure, the next
        # scheduler run finds rows already created and only updates differences.
        for action,values,record_id in plans:
            if action=='insert':
                _pts_insert('pts_trainees',values)
            elif values:
                saved=cloud_or_503(lambda rid=record_id,vals=values:cloud.patch(
                    'pts_trainees',{'id':'eq.'+str(rid)},vals))
                if not saved:
                    raise RuntimeError(f"Supabase did not update trainee row {record_id}.")
    else:
        with connection() as db:
            for action,values,record_id in plans:
                if action=='insert':
                    keys=list(values)
                    db.execute(f"INSERT INTO pts_trainees ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                               [values[k] for k in keys])
                elif values:
                    keys=list(values)
                    cur=db.execute('UPDATE pts_trainees SET '+','.join(k+'=?' for k in keys)+
                                   ',updated_at=CURRENT_TIMESTAMP WHERE id=?',
                                   [values[k] for k in keys]+[record_id])
                    if not cur.rowcount:
                        raise RuntimeError(f"Local trainee row {record_id} disappeared during sync.")

    return {'success':True,'source':'MDB department roster',
            'candidate_count':classified['candidate_count'],'inserted':inserted,
            'updated':updated,'unchanged':unchanged,
            'department_counts':classified['department_counts'],
            'message':f"Trainee MDB sync complete: {inserted} inserted, {updated} updated, {unchanged} unchanged."}

@app.get('/api/pts/dashboard')
def pts_dashboard(request:Request, date:Optional[str]=None, shift:str='Morning'):
    user=require_roles(request,'view_only','supervisor','super_admin')
    day=str(date or (yesterday_iso() if user.get('role')=='view_only' else today_iso()))
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',day):
        raise HTTPException(400,'Date must use YYYY-MM-DD format.')
    if user.get('role')=='view_only' and day>today_iso():
        raise HTTPException(403,'View Only accounts cannot view future trainee attendance dates.')
    if shift not in ('Morning','Evening'):
        raise HTTPException(400,'Shift must be Morning or Evening.')
    trainees=_pts_rows('pts_trainees')
    attendance=_pts_rows('pts_trainee_attendance')
    leaves=_pts_rows('pts_leave_records')
    osd_rows=_pts_rows('pts_osd_records')
    is_demo_course=lambda value: re.sub(r'[\s_-]+','',str(value or '')).casefold()=='sdsd'
    visible_trainees=[t for t in trainees if not is_demo_course(t.get('course_name'))]
    active_trainees=[t for t in visible_trainees if str(t.get('status') or 'active').lower() not in ('completed','deleted','repatriated')]
    trainee_by_id={str(t.get('id')):t for t in active_trainees}
    valid_ids=set(trainee_by_id)
    day_attendance=[r for r in attendance if str(r.get('attendance_date') or '')[:10]==day
                    and str(r.get('shift') or 'Morning').lower()==shift.lower()
                    and str(r.get('trainee_id')) in valid_ids]
    by_trainee={str(r.get('trainee_id')):r for r in day_attendance}
    present_ids={str(r.get('trainee_id')) for r in day_attendance if str(r.get('status') or '').lower() in ('present','late','early_arrival')}
    absent_ids={str(r.get('trainee_id')) for r in day_attendance if str(r.get('status') or '').lower()=='absent'}
    active_leave=[r for r in leaves if r.get('person_type')=='trainee' and _pts_active_on(r,day)]
    active_osd=[r for r in osd_rows if r.get('person_type')=='trainee' and _pts_active_on(r,day)]
    leave_ids={str(r.get('person_id')) for r in active_leave}
    long_weekend_ids={str(r.get('person_id')) for r in active_leave if 'long' in str(r.get('leave_type') or '').lower()}
    medical_ids={str(r.get('person_id')) for r in active_leave if 'medical' in str(r.get('leave_type') or '').lower()}
    osd_ids={str(r.get('person_id')) for r in active_osd}
    osd_permanent_ids={str(r.get('person_id')) for r in active_osd if str(r.get('osd_type') or 'temporary').lower()=='permanent'}
    for row in day_attendance:
        trainee=trainee_by_id.get(str(row.get('trainee_id')))
        if not trainee: continue
        employee_no=str(trainee.get('employee_no') or '')
        state=str(row.get('status') or '').lower()
        if state in ('leave','outdoor_leave'): leave_ids.add(employee_no)
        elif state=='long_weekend': long_weekend_ids.add(employee_no); leave_ids.add(employee_no)
        elif state=='medical_rest': medical_ids.add(employee_no); leave_ids.add(employee_no)
        elif state=='osd': osd_ids.add(employee_no)
    repatriate_ids={str(t.get('employee_no')) for t in visible_trainees if str(t.get('status') or '').lower() in ('repatriated','repatriate')}

    live_rows=[]
    distribution={'present':0,'late':0,'early_arrival':0,'absent':0,'leave':0,'osd':0,
                 'medical_rest':0,'long_weekend':0,'not_marked':0}
    course_map={}
    for trainee in active_trainees:
        saved=by_trainee.get(str(trainee.get('id')),{})
        state=str(saved.get('status') or '').lower()
        employee_no=str(trainee.get('employee_no') or '')
        if not state:
            if medical_ids.intersection({employee_no,str(trainee.get('id'))}): state='medical_rest'
            elif long_weekend_ids.intersection({employee_no,str(trainee.get('id'))}): state='long_weekend'
            elif leave_ids.intersection({employee_no,str(trainee.get('id'))}): state='leave'
            elif osd_ids.intersection({employee_no,str(trainee.get('id'))}): state='osd'
            else: state='not_marked'
        distribution_key='leave' if state=='outdoor_leave' else state
        if distribution_key in distribution: distribution[distribution_key]+=1
        course=str(saved.get('course_name') or trainee.get('course_name') or 'Unassigned').strip() or 'Unassigned'
        item=course_map.setdefault(course,{'course':course,'total':0,'present':0,'late':0,'absent':0,
          'leave':0,'osd':0,'medical_rest':0,'long_weekend':0,'not_marked':0})
        item['total']+=1
        if state in ('present','late','early_arrival'):
            item['present']+=1
            if state=='late':item['late']+=1
        elif state=='absent':item['absent']+=1
        elif state in ('leave','outdoor_leave'):item['leave']+=1
        elif state=='osd':item['osd']+=1
        elif state=='medical_rest':item['medical_rest']+=1
        elif state=='long_weekend':item['long_weekend']+=1
        else:item['not_marked']+=1
        live_rows.append({'trainee_id':trainee.get('id'),'employee_no':employee_no,'name':trainee.get('name'),
          'course_name':course,'platoon':trainee.get('platoon'),'shift':shift,'status':state,
          'check_in':saved.get('check_in') or '','check_out':saved.get('check_out') or ''})
    live_rows.sort(key=lambda x:(x['check_in'] or '99:99',str(x['course_name'] or '').casefold(),
                                 str(x['platoon'] or '').casefold(),str(x['name'] or '').casefold()))
    live_activity=[r for r in live_rows if r['status']!='not_marked'][:30]
    repatriated_rows=[{'trainee_id':t.get('id'),'employee_no':str(t.get('employee_no') or ''),'name':t.get('name'),
      'course_name':t.get('course_name') or 'Unassigned','platoon':t.get('platoon') or '',
      'shift':shift,'status':'repatriated','check_in':'','check_out':''}
      for t in visible_trainees if str(t.get('status') or '').lower() in ('repatriated','repatriate')]
    metrics={
      'total_enrolled':len(visible_trainees), 'active_enrolled':len(active_trainees),
      'present':len(present_ids), 'absent':len(absent_ids), 'leave':len(leave_ids),
      'long_weekend':len(long_weekend_ids), 'osd':len(osd_ids),
      'medical_rest':len(medical_ids), 'repatriate':len(repatriate_ids),
      'attendance_records':len(day_attendance)
    }
    return {'date':day,'shift':shift,'metrics':metrics,
            'course_wise':sorted(course_map.values(),key=lambda x:x['course'].lower()),
            'status_distribution':distribution,'attendance_rows':live_rows,'live_activity':live_activity,
            'repatriated_rows':repatriated_rows,'demo_course_count':sum(1 for t in trainees if is_demo_course(t.get('course_name'))),
            'data_ready':bool(visible_trainees),'message':None if visible_trainees else 'No Manawan trainee roster has been imported yet.'}


@app.post('/api/pts/admin/remove-demo-course')
def remove_pts_demo_course(request:Request):
    # Explicit, super-admin-only cleanup for the accidentally-created "sdsd" course.
    # Matching is exact after removing spaces, underscores and hyphens; real courses
    # and unrelated trainees are never touched.
    require_roles(request,'super_admin')
    normalize=lambda value: re.sub(r'[\s_-]+','',str(value or '')).casefold()
    if CLOUD_ENABLED:
        rows=cloud_or_503(lambda:cloud.rows('pts_trainees',{'select':'id,course_name'}))
        targets=[r for r in rows if normalize(r.get('course_name'))=='sdsd']
        deleted_attendance=0
        for row in targets:
            trainee_id=str(row.get('id'))
            removed=cloud_or_503(lambda tid=trainee_id:cloud.rest('DELETE','pts_trainee_attendance',
                params={'trainee_id':'eq.'+tid},headers={'Prefer':'return=representation'})) or []
            deleted_attendance+=len(removed)
            cloud_or_503(lambda tid=trainee_id:cloud.rest('DELETE','pts_trainees',
                params={'id':'eq.'+tid},headers={'Prefer':'return=representation'}))
        return {'success':True,'deleted_trainees':len(targets),'deleted_attendance_records':deleted_attendance,
                'message':f"Removed {len(targets)} exact dummy course enrollment(s)."}
    with connection() as db:
        rows=rows_as_dict(db.execute('SELECT id,course_name FROM pts_trainees').fetchall())
        targets=[r for r in rows if normalize(r.get('course_name'))=='sdsd']
        deleted_attendance=0
        for row in targets:
            cur=db.execute('DELETE FROM pts_trainee_attendance WHERE trainee_id=?',(row['id'],))
            deleted_attendance+=max(0,cur.rowcount)
            db.execute('DELETE FROM pts_trainees WHERE id=?',(row['id'],))
    return {'success':True,'deleted_trainees':len(targets),'deleted_attendance_records':deleted_attendance,
            'message':f"Removed {len(targets)} exact dummy course enrollment(s)."}


@app.get('/api/pts/trainees')
def list_pts_trainees(request:Request, search:str='', course:str='', status:str=''):
    require_roles(request,'view_only','supervisor','super_admin')
    items=_pts_rows('pts_trainees')
    if search:
        q=search.strip().lower()
        items=[r for r in items if q in str(r.get('employee_no') or '').lower() or q in str(r.get('name') or '').lower() or q in str(r.get('father_name') or '').lower()]
    if course: items=[r for r in items if str(r.get('course_name') or '')==course]
    if status: items=[r for r in items if str(r.get('status') or 'active')==status]
    return {'items':items,'total':len(items)}

@app.post('/api/pts/trainees')
async def create_pts_trainee(request:Request):
    actor=require_roles(request,'supervisor','super_admin')
    body=await request.json()
    employee_no=str(body.get('employee_no') or '').strip()
    name=str(body.get('name') or '').strip()
    if not employee_no or not name: raise HTTPException(400,'Employee ID / Cap No. and trainee name are required.')
    status=str(body.get('status') or 'active').lower()
    if status not in ('active','repatriated','completed'): raise HTTPException(400,'Invalid trainee status.')
    values={'employee_no':employee_no,'name':name,'father_name':str(body.get('father_name') or '').strip(),
      'course_name':str(body.get('course_name') or '').strip(),'platoon':str(body.get('platoon') or '').strip(),
      'course_start_date':body.get('course_start_date') or None,'course_end_date':body.get('course_end_date') or None,
      'status':status}
    def same_enrollment(row):
        return (str(row.get('employee_no') or '').strip()==employee_no and
          str(row.get('course_name') or '').strip()==values['course_name'] and
          str(row.get('platoon') or '').strip()==values['platoon'] and
          str(row.get('course_start_date') or '')[:10]==str(values['course_start_date'] or '')[:10] and
          str(row.get('course_end_date') or '')[:10]==str(values['course_end_date'] or '')[:10])
    if CLOUD_ENABLED:
        try:
            duplicate=next((row for row in cloud.rows('pts_trainees',{'employee_no':'eq.'+employee_no}) if same_enrollment(row)),None)
            if duplicate: raise HTTPException(409,'This exact trainee course enrollment already exists.')
        except CloudError as e: raise HTTPException(503,str(e)) from e
    else:
        with connection() as db:
            existing=rows_as_dict(db.execute('SELECT * FROM pts_trainees WHERE employee_no=?',(employee_no,)).fetchall())
            if any(same_enrollment(row) for row in existing):
                raise HTTPException(409,'This exact trainee course enrollment already exists.')
    try: saved=_pts_insert('pts_trainees',values)
    except CloudError as e: raise HTTPException(503,str(e)) from e
    return {'success':True,'item':saved}

@app.patch('/api/pts/trainees/{trainee_id}')
async def update_pts_trainee(trainee_id:int,request:Request):
    require_roles(request,'supervisor','super_admin')
    body=await request.json(); allowed=('employee_no','name','father_name','course_name','platoon','course_start_date','course_end_date','status')
    values={k:body[k] for k in allowed if k in body}
    if not values: raise HTTPException(400,'No trainee fields were supplied.')
    if 'status' in values and values['status'] not in ('active','repatriated','completed'): raise HTTPException(400,'Invalid trainee status.')
    if CLOUD_ENABLED:
        rows=cloud_or_503(lambda:cloud.patch('pts_trainees',{'id':'eq.'+str(trainee_id)},values))
        if not rows: raise HTTPException(404,'Trainee not found.')
        return {'success':True,'item':rows[0]}
    with connection() as db:
        cur=db.execute('UPDATE pts_trainees SET '+','.join(k+'=?' for k in values)+',updated_at=CURRENT_TIMESTAMP WHERE id=?',list(values.values())+[trainee_id])
        if not cur.rowcount: raise HTTPException(404,'Trainee not found.')
        return {'success':True,'item':dict(db.execute('SELECT * FROM pts_trainees WHERE id=?',(trainee_id,)).fetchone())}

@app.delete('/api/pts/trainees/{trainee_id}')
async def delete_pts_trainee(trainee_id:int,request:Request):
    require_roles(request,'super_admin')
    if CLOUD_ENABLED:
        rows=cloud_or_503(lambda:cloud.rows('pts_trainees',{'id':'eq.'+str(trainee_id)}))
        if not rows: raise HTTPException(404,'Trainee not found.')
        cloud_or_503(lambda:cloud.delete('pts_trainees',{'id':'eq.'+str(trainee_id)}))
        return {'success':True,'deleted_id':trainee_id}
    with connection() as db:
        cur=db.execute('DELETE FROM pts_trainees WHERE id=?',(trainee_id,))
        if not cur.rowcount: raise HTTPException(404,'Trainee not found.')
        return {'success':True,'deleted_id':trainee_id}

@app.get('/api/pts/attendance')
def list_pts_attendance(request:Request,date:str='',shift:str='Morning'):
    user=require_roles(request,'view_only','supervisor','super_admin')
    day=str(date or (yesterday_iso() if user.get('role')=='view_only' else today_iso()))
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',day): raise HTTPException(400,'Attendance date must use YYYY-MM-DD.')
    if user.get('role')=='view_only' and day>today_iso(): raise HTTPException(403,'View Only accounts cannot view future trainee attendance dates.')
    if shift not in ('Morning','Evening'): raise HTTPException(400,'Shift must be Morning or Evening.')
    trainees=[t for t in _pts_rows('pts_trainees') if str(t.get('status') or 'active').lower()=='active']
    attendance=[r for r in _pts_rows('pts_trainee_attendance') if str(r.get('attendance_date') or '')[:10]==day and str(r.get('shift') or 'Morning').lower()==shift.lower()]
    by_id={str(r.get('trainee_id')):r for r in attendance}
    items=[]
    for trainee in trainees:
        row=dict(trainee);saved=by_id.get(str(trainee.get('id')),{})
        row.update({'attendance_status':saved.get('status') or '', 'check_in':saved.get('check_in') or '',
                    'check_out':saved.get('check_out') or '', 'attendance_record_id':saved.get('id')})
        items.append(row)
    items.sort(key=lambda r:(str(r.get('course_name') or '').lower(),str(r.get('platoon') or '').lower(),str(r.get('name') or '').lower()))
    return {'date':day,'shift':shift,'items':items,'total':len(items)}

@app.post('/api/pts/attendance/bulk')
async def bulk_pts_attendance(request:Request):
    require_roles(request,'supervisor','super_admin')
    body=await request.json();items=body.get('items') or []
    if not isinstance(items,list) or not items: raise HTTPException(400,'Provide at least one trainee attendance row.')
    clean=[]
    for row in items:
        try: trainee_id=int(row.get('trainee_id'))
        except (TypeError,ValueError): continue
        attendance_date=str(row.get('attendance_date') or '').strip();shift=str(row.get('shift') or 'Morning')
        status=str(row.get('status') or '').lower()
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',attendance_date) or shift not in ('Morning','Evening') or status not in ('present','absent','late','early_arrival','leave','outdoor_leave','osd','medical_rest','long_weekend'):
            continue
        clean.append({'trainee_id':trainee_id,'attendance_date':attendance_date,'shift':shift,'status':status,
          'check_in':str(row.get('check_in') or ''),'check_out':str(row.get('check_out') or ''),
          'course_name':str(row.get('course_name') or '').strip()})
    if not clean: raise HTTPException(400,'No valid trainee attendance rows were supplied.')
    if CLOUD_ENABLED:
        saved=cloud_or_503(lambda:cloud.upsert('pts_trainee_attendance',clean,'trainee_id,attendance_date,shift'))
        count=len(saved)
    else:
        count=0
        with connection() as db:
            valid_ids={int(r[0]) for r in db.execute('SELECT id FROM pts_trainees').fetchall()}
            for row in clean:
                if row['trainee_id'] not in valid_ids: continue
                db.execute('''INSERT INTO pts_trainee_attendance(trainee_id,attendance_date,shift,status,check_in,check_out,course_name)
                  VALUES(?,?,?,?,?,?,?) ON CONFLICT(trainee_id,attendance_date,shift) DO UPDATE SET
                  status=excluded.status,check_in=excluded.check_in,check_out=excluded.check_out,
                  course_name=excluded.course_name,updated_at=CURRENT_TIMESTAMP''',
                  [row[k] for k in ('trainee_id','attendance_date','shift','status','check_in','check_out','course_name')])
                count+=1
    return {'success':True,'saved':count,'message':f'{count} trainee attendance records saved.'}

@app.post('/api/pts/attendance')
async def upsert_pts_attendance(request:Request):
    require_roles(request,'supervisor','super_admin')
    body=await request.json()
    try:
        trainee_id=int(body.get('trainee_id'))
    except (TypeError,ValueError): raise HTTPException(400,'A valid trainee ID is required.')
    attendance_date=str(body.get('attendance_date') or '').strip()
    shift=str(body.get('shift') or 'Morning')
    status=str(body.get('status') or '').lower()
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',attendance_date): raise HTTPException(400,'Attendance date must use YYYY-MM-DD.')
    if shift not in ('Morning','Evening'): raise HTTPException(400,'Shift must be Morning or Evening.')
    if status not in ('present','absent','late','early_arrival','leave','outdoor_leave','osd','medical_rest','long_weekend'):
        raise HTTPException(400,'Invalid trainee attendance status.')
    values={'trainee_id':trainee_id,'attendance_date':attendance_date,'shift':shift,'status':status,
            'check_in':str(body.get('check_in') or ''),'check_out':str(body.get('check_out') or ''),
            'course_name':str(body.get('course_name') or '').strip()}
    if CLOUD_ENABLED:
        saved=cloud_or_503(lambda:cloud.upsert('pts_trainee_attendance',values,'trainee_id,attendance_date,shift'))
        return {'success':True,'item':saved[0] if saved else values}
    with connection() as db:
        trainee=db.execute('SELECT id,course_name FROM pts_trainees WHERE id=?',(trainee_id,)).fetchone()
        if not trainee: raise HTTPException(404,'Trainee not found.')
        if not values['course_name']: values['course_name']=trainee['course_name'] or ''
        db.execute('''INSERT INTO pts_trainee_attendance(trainee_id,attendance_date,shift,status,check_in,check_out,course_name)
          VALUES(?,?,?,?,?,?,?) ON CONFLICT(trainee_id,attendance_date,shift) DO UPDATE SET
          status=excluded.status,check_in=excluded.check_in,check_out=excluded.check_out,
          course_name=excluded.course_name,updated_at=CURRENT_TIMESTAMP''',
          [values[k] for k in ('trainee_id','attendance_date','shift','status','check_in','check_out','course_name')])
        row=db.execute('SELECT * FROM pts_trainee_attendance WHERE trainee_id=? AND attendance_date=? AND shift=?',
                       (trainee_id,attendance_date,shift)).fetchone()
        return {'success':True,'item':dict(row)}

@app.get('/api/pts/templates/trainee-roster')
def download_pts_trainee_template(request:Request):
    require_roles(request,'supervisor','super_admin')
    path=TEMPLATE_DIR/'PTS_Manawan_Trainee_Roster_Template.xlsx'
    if not path.exists(): raise HTTPException(404,'Trainee roster template is not installed.')
    return FileResponse(path,filename='PTS_Manawan_Trainee_Roster_Template.xlsx',
                        media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.post('/api/pts/trainees/import')
async def import_pts_trainees(request:Request,file:UploadFile=File(...)):
    require_roles(request,'supervisor','super_admin')
    name=(file.filename or '').lower()
    raw=await file.read()
    if not raw: raise HTTPException(400,'The uploaded file is empty.')
    rows=[]
    try:
        if name.endswith('.csv'):
            text=raw.decode('utf-8-sig')
            rows=list(csv.DictReader(io.StringIO(text)))
        elif name.endswith('.xlsx'):
            from openpyxl import load_workbook
            wb=load_workbook(io.BytesIO(raw),read_only=True,data_only=True)
            ws=wb.active
            values=list(ws.iter_rows(values_only=True))
            if not values: raise ValueError('The workbook is empty.')
            headers=[str(x or '').strip().lower() for x in values[0]]
            rows=[dict(zip(headers,row)) for row in values[1:] if any(x is not None for x in row)]
        else: raise HTTPException(400,'Upload an .xlsx or .csv roster file.')
    except HTTPException: raise
    except Exception as e: raise HTTPException(400,'Could not read the roster file: '+str(e)[:180]) from e
    def pick(row,*keys):
        norm={re.sub(r'[^a-z0-9]','',str(k).lower()):v for k,v in row.items()}
        for key in keys:
            k=re.sub(r'[^a-z0-9]','',key.lower())
            if norm.get(k) not in (None,''): return str(norm[k]).strip()
        return ''
    clean=[]; skipped=0
    for row in rows:
        employee_no=pick(row,'Employee ID/Cap No.','Employee ID','Cap No.','ID')
        trainee_name=pick(row,'Name','Trainee Name','Full Name')
        if not employee_no or not trainee_name: skipped+=1; continue
        clean.append({'employee_no':employee_no,'name':trainee_name,
          'father_name':pick(row,'Father Name'),'course_name':pick(row,'Course','Course Name'),
          'platoon':pick(row,'Platoon'),'course_start_date':(pick(row,'Course Start Date')[:10] or None),
          'course_end_date':(pick(row,'Course End Date')[:10] or None),
          'status':(pick(row,'Status').lower() if pick(row,'Status').lower() in ('active','repatriated','completed') else 'active')})
    if not clean: raise HTTPException(400,'No valid trainee rows found. Employee ID/Cap No. and Name are required.')
    count=0
    existing_rows=_pts_rows('pts_trainees')
    for row in clean:
        if row['status'] not in ('active','repatriated','completed'): row['status']='active'
        match=next((old for old in existing_rows if
          str(old.get('employee_no') or '').strip()==row['employee_no'] and
          str(old.get('course_name') or '').strip()==row['course_name'] and
          str(old.get('platoon') or '').strip()==row['platoon'] and
          str(old.get('course_start_date') or '')[:10]==str(row['course_start_date'] or '')[:10] and
          str(old.get('course_end_date') or '')[:10]==str(row['course_end_date'] or '')[:10]),None)
        if CLOUD_ENABLED:
            if match:
                cloud_or_503(lambda old=match,row=row:cloud.patch('pts_trainees',{'id':'eq.'+str(old['id'])},row))
            else:
                _pts_insert('pts_trainees',row)
        else:
            with connection() as db:
                if match:
                    keys=[k for k in row if k!='employee_no']
                    db.execute('UPDATE pts_trainees SET '+','.join(k+'=?' for k in keys)+',updated_at=CURRENT_TIMESTAMP WHERE id=?',
                               [row[k] for k in keys]+[match['id']])
                else:
                    keys=list(row)
                    db.execute(f"INSERT INTO pts_trainees ({','.join(keys)}) VALUES ({','.join('?' for _ in keys)})",
                               [row[k] for k in keys])
        count+=1
    return {'success':True,'processed':count,'skipped':skipped,'message':f'{count} trainee rows imported or updated; {skipped} invalid rows skipped.'}

def _pts_parse_import_datetime(value):
    if value in (None,''): raise ValueError('date/time is missing')
    if isinstance(value,datetime): dt=value
    elif isinstance(value,date): dt=datetime.combine(value,datetime.min.time())
    elif isinstance(value,(int,float)):
        from openpyxl.utils.datetime import from_excel
        dt=from_excel(value)
    else:
        raw=str(value).strip()
        dt=None
        for fmt in ('%d-%b-%Y %I:%M %p','%d-%b-%Y %H:%M','%Y-%m-%d %H:%M','%Y-%m-%d','%d/%m/%Y %I:%M %p','%d/%m/%Y %H:%M','%d/%m/%Y'):
            try: dt=datetime.strptime(raw,fmt); break
            except ValueError: pass
        if dt is None:
            try: dt=datetime.fromisoformat(raw.replace('Z','+00:00'))
            except ValueError as e: raise ValueError('use DD-MMM-YYYY hh:mm AM/PM or YYYY-MM-DD') from e
    if dt.tzinfo is None: dt=dt.replace(tzinfo=ZoneInfo('Asia/Karachi'))
    return dt

def _pts_import_rows(raw,filename):
    if filename.lower().endswith('.csv'):
        return list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
    if filename.lower().endswith('.xlsx'):
        from openpyxl import load_workbook
        wb=load_workbook(io.BytesIO(raw),read_only=True,data_only=True)
        ws=wb.active; values=list(ws.iter_rows(values_only=True))
        if not values: return []
        headers=[str(x or '').strip() for x in values[0]]
        return [dict(zip(headers,row)) for row in values[1:] if any(x is not None for x in row)]
    raise HTTPException(400,'Upload an .xlsx or .csv file.')

def _pts_pick_raw(row,*keys):
    normalized={re.sub(r'[^a-z0-9]','',str(k).lower()):v for k,v in row.items()}
    for key in keys:
        value=normalized.get(re.sub(r'[^a-z0-9]','',key.lower()))
        if value not in (None,''): return value
    return ''

@app.get('/api/pts/templates/{template_type}')
def download_pts_import_template(template_type:str,request:Request):
    require_roles(request,'supervisor','super_admin')
    filenames={'leave':'PTS_Leave_Import_Template.xlsx','osd':'PTS_OSD_Import_Template.xlsx','osd_permanent':'PTS_OSD_Import_Template.xlsx','trainee-roster':'PTS_Manawan_Trainee_Roster_Template.xlsx'}
    filename=filenames.get(template_type)
    if not filename: raise HTTPException(404,'Template not found.')
    path=TEMPLATE_DIR/filename
    if not path.exists(): raise HTTPException(404,'Template file is not installed.')
    return FileResponse(path,filename=filename,media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@app.post('/api/pts/records/import')
async def import_pts_records(request:Request,record_type:str='leave',person_type:str='trainee',file:UploadFile=File(...)):
    actor=require_roles(request,'supervisor','super_admin')
    if record_type not in ('leave','osd','osd_permanent'): raise HTTPException(400,'Only Leave and OSD templates can be imported.')
    if person_type not in ('trainee','staff') or (record_type=='osd_permanent' and person_type!='staff'): raise HTTPException(400,'Permanent OSD import is only available for Staff.')
    raw=await file.read()
    if not raw: raise HTTPException(400,'The uploaded file is empty.')
    try: rows=_pts_import_rows(raw,file.filename or '')
    except HTTPException: raise
    except Exception as e: raise HTTPException(400,'Could not read import file: '+str(e)[:180]) from e
    trainees=_pts_rows('pts_trainees') if person_type=='trainee' else []
    if CLOUD_ENABLED:
        staff_rows=cloud_or_503(lambda:cloud.rows('attendpro_employees',{'active':'eq.true'})) if person_type=='staff' else []
    else:
        with connection() as db:
            staff_rows=rows_as_dict(db.execute('SELECT id,badge_number,device_user_id,name,department,active FROM employees WHERE active=1').fetchall()) if person_type=='staff' else []
    existing_osd=_pts_rows('pts_osd_records') if record_type in ('osd','osd_permanent') else []
    imported=0; rejected=[]
    for index,row in enumerate(rows,start=2):
        try:
            employee_no=str(_pts_pick_raw(row,'Employee ID/Cap No.','Employee ID','Cap No.','ID') or '').strip()
            if not employee_no: raise ValueError('Employee ID/Cap No. is required')
            start_local=_pts_parse_import_datetime(_pts_pick_raw(row,'Start Date & Time','Start Date'))
            osd_type_value='permanent' if record_type=='osd_permanent' else str(_pts_pick_raw(row,'OSD Type','OSD Type (Temporary/Permanent)','Duty Type') or 'temporary').strip().lower()
            is_permanent_osd=record_type in ('osd','osd_permanent') and osd_type_value in ('permanent','osd permanent','permanent osd')
            raw_end=_pts_pick_raw(row,'End Date & Time','End Date')
            end_local=_pts_parse_import_datetime(raw_end) if raw_end not in (None,'') else (datetime(2099,12,31,23,59,tzinfo=ZoneInfo('Asia/Karachi')) if is_permanent_osd else None)
            if end_local is None: raise ValueError('End Date & Time is required for temporary records.')
            if is_permanent_osd and person_type!='staff': raise ValueError('Permanent OSD is only available for Staff.')
            if end_local<start_local: raise ValueError('End Date & Time must be after Start Date & Time')
            start_utc=start_local.astimezone(ZoneInfo('UTC')).isoformat()
            end_utc=end_local.astimezone(ZoneInfo('UTC')).isoformat()
            course_input=str(_pts_pick_raw(row,'Course','Course Name') or '').strip()
            platoon_input=str(_pts_pick_raw(row,'Platoon') or '').strip()
            category_input=str(_pts_pick_raw(row,'Staff Category') or '').strip()
            branch_input=str(_pts_pick_raw(row,'Staff Branch','Branch / Posting Place') or '').strip()
            course_name=''; platoon=''; staff_category=''; staff_branch=''; person_name=''
            if person_type=='trainee':
                same_id=[t for t in trainees if str(t.get('employee_no') or '').strip()==employee_no]
                candidates=[]; missing_course_dates=False
                for trainee in same_id:
                    course_start=str(trainee.get('course_start_date') or '')[:10]
                    course_end=str(trainee.get('course_end_date') or '')[:10]
                    if not course_start or not course_end:
                        missing_course_dates=True; continue
                    if not (course_start<=start_local.date().isoformat() and course_end>=end_local.date().isoformat()): continue
                    if course_input and course_input.casefold()!=str(trainee.get('course_name') or '').casefold(): continue
                    if platoon_input and platoon_input.casefold()!=str(trainee.get('platoon') or '').casefold(): continue
                    if str(trainee.get('status') or 'active').lower()!='active': continue
                    candidates.append(trainee)
                if len(candidates)!=1:
                    if len(candidates)>1: raise ValueError('More than one course matches this ID and date; provide Course and/or Platoon.')
                    if same_id and missing_course_dates: raise ValueError('Trainee course has no Start/End Date; set course dates before importing leave/OSD.')
                    raise ValueError('No active trainee course matches this ID and the selected period.')
                matched=candidates[0]; person_name=str(matched.get('name') or '').strip()
                course_name=str(matched.get('course_name') or '').strip(); platoon=str(matched.get('platoon') or '').strip()
            else:
                candidates=[r for r in staff_rows if employee_no in {str(r.get('badge_number') or '').strip(),str(r.get('device_user_id') or '').strip(),str(r.get('id') or '').strip()}]
                if category_input:
                    candidates=[r for r in candidates if category_input.casefold() in (str(r.get('designation') or '').casefold(),str(r.get('staff_category') or '').casefold(),str(r.get('department') or '').casefold())]
                if branch_input:
                    candidates=[r for r in candidates if branch_input.casefold()==str(r.get('department') or '').casefold()]
                if len(candidates)!=1:
                    if len(candidates)>1: raise ValueError('Staff ID maps to multiple records; provide Staff Category and Staff Branch.')
                    raise ValueError('Staff Employee ID was not found in the active PTC staff directory.')
                matched=candidates[0]; person_name=str(matched.get('name') or '').strip()
                staff_category=category_input or str(matched.get('designation') or matched.get('staff_category') or '').strip()
                staff_branch=branch_input or str(matched.get('department') or '').strip()
            reason=str(_pts_pick_raw(row,'Reason') or '').strip()
            reference_no=str(_pts_pick_raw(row,'Order / Reference No.','Reference No.','Reference Number') or '').strip()
            remarks=str(_pts_pick_raw(row,'Remarks') or '').strip()
            values={'person_type':person_type,'person_id':employee_no,'person_name':person_name,
              'course_name':course_name,'platoon':platoon,'staff_category':staff_category,'staff_branch':staff_branch,
              'start_at':start_utc,'end_at':end_utc,'reason':reason or ('Leave' if record_type=='leave' else 'Official duty'),
              'reference_no':reference_no,'remarks':remarks,'status':'approved',
              'created_by':str(actor.get('auth_id') or actor.get('id') or '')}
            if record_type=='leave':
                values['leave_type']=str(_pts_pick_raw(row,'Leave Type') or 'Leave').strip()
                if 'emergency' in values['leave_type'].lower(): values['status']='pending'
            else:
                values['duty_place']=str(_pts_pick_raw(row,'Duty Place') or '').strip()
                values['osd_type']='permanent' if is_permanent_osd else 'temporary'
                overlap=False
                for old in existing_osd:
                    if old.get('person_type')!=person_type or str(old.get('person_id'))!=employee_no: continue
                    if str(old.get('status') or '').lower() not in ('approved','pending'): continue
                    try:
                        old_start=datetime.fromisoformat(str(old.get('start_at')).replace('Z','+00:00'))
                        old_end=datetime.fromisoformat(str(old.get('end_at')).replace('Z','+00:00'))
                        new_start=datetime.fromisoformat(start_utc);new_end=datetime.fromisoformat(end_utc)
                        if new_start<old_end and new_end>old_start: overlap=True;break
                    except (TypeError,ValueError): continue
                if overlap: raise ValueError('An active OSD / Short Permission already overlaps this period.')
            _pts_insert(PTS_TABLES[record_type],values)
            if record_type in ('osd','osd_permanent'): existing_osd.append(dict(values))
            imported+=1
        except HTTPException: raise
        except Exception as e:
            rejected.append({'row':index,'employee_id':str(_pts_pick_raw(row,'Employee ID/Cap No.','Employee ID','Cap No.','ID') or ''),'reason':str(e)[:240]})
    return {'success':True,'imported':imported,'rejected_count':len(rejected),'rejected':rejected,
            'message':f'{imported} {record_type.upper()} records imported; {len(rejected)} rows rejected.'}

@app.patch('/api/pts/records/{record_type}/{record_id}')
async def update_pts_record(record_type:str,record_id:int,request:Request):
    require_roles(request,'supervisor','super_admin')
    if record_type not in PTS_TABLES: raise HTTPException(400,'Invalid record type.')
    body=await request.json(); values={}
    if 'status' in body:
        status=str(body.get('status') or '').lower()
        if status not in ('pending','approved','rejected','cancelled','exempt'):
            raise HTTPException(400,'Invalid record status.')
        values['status']=status
    if 'remarks' in body: values['remarks']=str(body.get('remarks') or '')[:2000]
    if not values: raise HTTPException(400,'No editable record fields were supplied.')
    if CLOUD_ENABLED:
        try:
            rows=cloud.patch(PTS_TABLES[record_type],{'id':'eq.'+str(record_id)},values)
            if rows:return {'success':True,'item':rows[0]}
        except Exception as _e:print(f'Cloud patch fallback ({PTS_TABLES[record_type]}): {str(_e)[:120]}')
    with connection() as db:
        cur=db.execute('UPDATE '+PTS_TABLES[record_type]+' SET '+','.join(k+'=?' for k in values)+',updated_at=CURRENT_TIMESTAMP WHERE id=?',list(values.values())+[record_id])
        if not cur.rowcount: raise HTTPException(404,'Record not found.')
        row=db.execute('SELECT * FROM '+PTS_TABLES[record_type]+' WHERE id=?',(record_id,)).fetchone()
        return {'success':True,'item':dict(row)}

@app.get('/api/pts/records')
def list_pts_records(request:Request, record_type:str='leave', person_type:str='trainee'):
    require_roles(request,'view_only','supervisor','super_admin')
    if record_type not in PTS_TABLES: raise HTTPException(400,'Invalid record type.')
    if person_type not in ('trainee','staff'): raise HTTPException(400,'Invalid person type.')
    items=[r for r in _pts_rows(PTS_TABLES[record_type]) if (record_type=='duty_rest' or r.get('person_type')==person_type)]
    if record_type in ('osd','osd_permanent'):
        wanted='permanent' if record_type=='osd_permanent' else 'temporary'
        items=[r for r in items if str(r.get('osd_type') or 'temporary').lower()==wanted]
    return {'items':items,'total':len(items)}

@app.post('/api/pts/records')
async def create_pts_record(request:Request):
    actor=require_roles(request,'supervisor','super_admin')
    body=await request.json()
    record_type=str(body.get('record_type') or '')
    person_type=str(body.get('person_type') or 'trainee')
    if record_type not in PTS_TABLES: raise HTTPException(400,'Invalid record type.')
    storage_type='osd' if record_type=='osd_permanent' else record_type
    if person_type not in ('trainee','staff') or (storage_type=='duty_rest' and person_type!='staff') or (record_type=='osd_permanent' and person_type!='staff'):
        raise HTTPException(400,'Invalid person type for this record.')
    person_id=str(body.get('person_id') or '').strip(); person_name=str(body.get('person_name') or '').strip()
    start_at=str(body.get('start_at') or '').strip(); end_at=str(body.get('end_at') or '').strip()
    if record_type=='osd_permanent' and not end_at:
        end_at='2099-12-31T23:59:00+05:00'
    reason=str(body.get('reason') or '').strip()
    if not person_id or not person_name or not start_at or not end_at or not reason:
        raise HTTPException(400,'Person ID, name, start, end and reason are required.')
    try:
        start_value=datetime.fromisoformat(start_at.replace('Z','+00:00'))
        end_value=datetime.fromisoformat(end_at.replace('Z','+00:00'))
        if end_value<start_value: raise ValueError('end before start')
    except ValueError: raise HTTPException(400,'Use valid ISO date/time values and ensure the end is after the start.')
    values={'person_type':person_type,'person_id':person_id,'person_name':person_name,
      'course_name':str(body.get('course_name') or '').strip(),'platoon':str(body.get('platoon') or '').strip(),
      'staff_category':str(body.get('staff_category') or '').strip(),'staff_branch':str(body.get('staff_branch') or '').strip(),
      'start_at':start_at,'end_at':end_at,'reason':reason,'reference_no':str(body.get('reference_no') or '').strip(),
      'remarks':str(body.get('remarks') or '').strip(),'status':str(body.get('status') or 'pending').lower(),
      'created_by':str(actor.get('auth_id') or actor.get('id') or '')}
    if storage_type=='leave':
        values['leave_type']=str(body.get('leave_type') or reason).strip()
    if storage_type=='osd':
        values['duty_place']=str(body.get('duty_place') or '').strip()
        values['osd_type']='permanent' if record_type=='osd_permanent' or str(body.get('osd_type') or '').lower()=='permanent' else 'temporary'
    if storage_type=='duty_rest':
        values.pop('course_name',None); values.pop('platoon',None)
        values['reason']=reason or 'Duty Rest'
    if values['status'] not in ('pending','approved','rejected','cancelled','exempt'):
        raise HTTPException(400,'Invalid record status.')
    try: saved=_pts_insert(PTS_TABLES[record_type],values)
    except CloudError as e: raise HTTPException(503,str(e)) from e
    return {'success':True,'item':saved}

@app.get('/api/pts/leave-announcements')
def list_pts_leave_announcements(request:Request):
    require_roles(request,'view_only','supervisor','super_admin')
    if CLOUD_ENABLED:
        items=cloud_or_503(lambda:cloud.rows('pts_leave_announcements',{'active':'eq.true','order':'start_date.desc'}))
    else:
        with connection() as db:
            items=rows_as_dict(db.execute('SELECT * FROM pts_leave_announcements WHERE active=1 ORDER BY start_date DESC,id DESC').fetchall())
    return {'items':items,'total':len(items)}

@app.post('/api/pts/leave-announcements')
async def create_pts_leave_announcement(request:Request):
    actor=require_roles(request,'supervisor','super_admin')
    body=await request.json()
    title=str(body.get('title') or '').strip()
    message=str(body.get('message') or '').strip()
    start_date=str(body.get('start_date') or '').strip()
    end_date=str(body.get('end_date') or '').strip()
    audience=str(body.get('audience') or 'all').lower()
    if not title or not start_date or not end_date: raise HTTPException(400,'Title, start date and end date are required.')
    try:
        start=date.fromisoformat(start_date);end=date.fromisoformat(end_date)
        if end<start: raise ValueError()
    except ValueError: raise HTTPException(400,'Enter valid dates and ensure the end date is not before the start date.')
    if audience not in ('all','staff','trainee'): raise HTTPException(400,'Audience must be all, staff or trainee.')
    values={'title':title[:180],'message':message[:3000],'start_date':start.isoformat(),'end_date':end.isoformat(),
            'audience':audience,'active':True,'created_by':str(actor.get('auth_id') or actor.get('username') or '')}
    saved=_pts_insert('pts_leave_announcements',values)
    return {'success':True,'item':saved}

@app.patch('/api/pts/leave-announcements/{announcement_id}')
async def update_pts_leave_announcement(announcement_id:int,request:Request):
    require_roles(request,'supervisor','super_admin')
    body=await request.json();values={}
    if 'active' in body: values['active']=bool(body.get('active'))
    if 'message' in body: values['message']=str(body.get('message') or '')[:3000]
    if not values: raise HTTPException(400,'No announcement fields were supplied.')
    if CLOUD_ENABLED:
        rows=cloud_or_503(lambda:cloud.patch('pts_leave_announcements',{'id':'eq.'+str(announcement_id)},values))
        if not rows: raise HTTPException(404,'Announcement not found.')
        return {'success':True,'item':rows[0]}
    with connection() as db:
        cur=db.execute('UPDATE pts_leave_announcements SET '+','.join(k+'=?' for k in values)+' WHERE id=?',list(values.values())+[announcement_id])
        if not cur.rowcount: raise HTTPException(404,'Announcement not found.')
        return {'success':True,'item':dict(db.execute('SELECT * FROM pts_leave_announcements WHERE id=?',(announcement_id,)).fetchone())}

@app.get('/api/pts/holidays')
def list_pts_holidays(request:Request):
    require_roles(request,'view_only','supervisor','super_admin')
    if CLOUD_ENABLED:
        items=cloud_or_503(lambda:cloud.rows('pts_holidays',{'order':'holiday_date.asc'}))
    else:
        with connection() as db: items=rows_as_dict(db.execute('SELECT * FROM pts_holidays ORDER BY holiday_date,id').fetchall())
    return {'items':items,'total':len(items)}

@app.post('/api/pts/holidays')
async def create_pts_holiday(request:Request):
    actor=require_roles(request,'supervisor','super_admin')
    body=await request.json()
    title=str(body.get('title') or '').strip();holiday_date=str(body.get('holiday_date') or '').strip()
    category=str(body.get('category') or 'Institutional').strip();description=str(body.get('description') or '').strip()
    if not title or not holiday_date: raise HTTPException(400,'Holiday name and date are required.')
    try: holiday_date=date.fromisoformat(holiday_date).isoformat()
    except ValueError: raise HTTPException(400,'Holiday date must use YYYY-MM-DD.')
    values={'title':title[:180],'holiday_date':holiday_date,'category':category[:80],
            'description':description[:1000],'created_by':str(actor.get('auth_id') or actor.get('username') or '')}
    return {'success':True,'item':_pts_insert('pts_holidays',values)}

@app.delete('/api/pts/holidays/{holiday_id}')
def delete_pts_holiday(holiday_id:int,request:Request):
    require_roles(request,'supervisor','super_admin')
    if CLOUD_ENABLED:
        rows=cloud_or_503(lambda:cloud.rest('DELETE','pts_holidays',params={'id':'eq.'+str(holiday_id)},headers={'Prefer':'return=representation'}))
        if not rows: raise HTTPException(404,'Holiday not found.')
        return {'success':True}
    with connection() as db:
        cur=db.execute('DELETE FROM pts_holidays WHERE id=?',(holiday_id,))
        if not cur.rowcount: raise HTTPException(404,'Holiday not found.')
    return {'success':True}

@app.get('/api/pts/attendance/history')
def pts_attendance_history(request:Request, from_date:str='', to_date:str='', shift:str='',search:str='',course:str='',platoon:str=''):
    user=require_roles(request,'view_only','supervisor','super_admin')
    if not from_date and not to_date: from_date=to_date=(yesterday_iso() if user.get('role')=='view_only' else today_iso())
    elif from_date and not to_date: to_date=from_date
    elif to_date and not from_date: from_date=to_date
    try:
        start=date.fromisoformat(from_date);end=date.fromisoformat(to_date)
    except ValueError: raise HTTPException(400,'Dates must use YYYY-MM-DD.')
    if start>end or (end-start).days>366: raise HTTPException(400,'Select a valid date range of 366 days or less.')
    if user.get('role')=='view_only' and end.isoformat()>today_iso(): raise HTTPException(403,'View Only accounts cannot view future trainee attendance dates.')
    trainees=_pts_rows('pts_trainees'); attendance=_pts_rows('pts_trainee_attendance')
    by_id={str(t.get('id')):t for t in trainees}
    items=[]
    for row in attendance:
        day=str(row.get('attendance_date') or '')[:10]
        if not (start.isoformat()<=day<=end.isoformat()): continue
        if shift and str(row.get('shift') or 'Morning').casefold()!=shift.casefold(): continue
        trainee=by_id.get(str(row.get('trainee_id')))
        if not trainee: continue
        query=search.strip().casefold()
        if query and query not in str(trainee.get('employee_no') or '').casefold() and query not in str(trainee.get('name') or '').casefold():continue
        if course and str(trainee.get('course_name') or '')!=course:continue
        if platoon and str(trainee.get('platoon') or '')!=platoon:continue
        items.append({'trainee_id':row.get('trainee_id'),'employee_no':trainee.get('employee_no'),'name':trainee.get('name'),
          'course_name':row.get('course_name') or trainee.get('course_name'),'platoon':trainee.get('platoon'),
          'attendance_date':day,'shift':row.get('shift') or 'Morning','status':row.get('status'),
          'check_in':row.get('check_in') or '','check_out':row.get('check_out') or ''})
    items.sort(key=lambda x:(x['attendance_date'],str(x['course_name'] or '').casefold(),str(x['platoon'] or '').casefold(),str(x['name'] or '').casefold()))
    return {'from':start.isoformat(),'to':end.isoformat(),'items':items,'total':len(items)}

@app.get('/api/attendance')
def attendance(request:Request,date:Optional[str]=None,status:str='',department:str='',search:str='',shift:str='',page:int=1,per_page:int=30):
 user=require_roles(request,'view_only','supervisor','super_admin')
 with connection() as db:
  selected_date=(date or yesterday_iso()) if user.get('role')=='view_only' else date
  d=requested_date(db,selected_date)
  if user.get('role')=='view_only' and d>today_iso():raise HTTPException(403,'View Only accounts cannot view future attendance dates.')
  page,per_page=safe_pagination(page,per_page)
  frm,args=daily_query(d,status,department,search,shift)
  n=db.execute('SELECT COUNT(*) '+frm,args).fetchone()[0]
  items=rows_as_dict(db.execute('''SELECT e.id employee_id,e.badge_number,e.device_user_id,e.name,e.department,
  d.work_date,d.status,d.clock_in,d.clock_out,d.late_minutes,d.early_minutes,d.work_minutes,d.shift,d.source
  '''+frm+''' ORDER BY CASE d.status WHEN 'late' THEN 0 WHEN 'present' THEN 1 WHEN 'absent' THEN 2 ELSE 3 END,e.name LIMIT ? OFFSET ?''',args+[per_page,(page-1)*per_page]).fetchall())
  if user.get('role')=='view_only':
   state=_staff_attendance_overrides(db,d,'')
   for row in items:
    ident=int(row['employee_id'])
    if ident in state['osd_ids']:row['status']='present';row['source']='approved_osd'
    elif ident in state['leave_ids']:row['status']='on_leave';row['source']='approved_leave'
  return {'date':d,'total':n,'page':page,'per_page':per_page,'items':items}

@app.get('/api/attendance/history')
def attendance_history(request: Request):
 user=require_roles(request,'view_only','supervisor','super_admin')
 params=request.query_params
 if user.get('role')=='view_only':
  default_day=yesterday_iso()
  from_text=params.get('from') or default_day
  to_text=params.get('to') or from_text
 else:
  # Default to the latest available stored attendance date.
  from_text=params.get('from') or ''
  to_text=params.get('to') or ''
 if not from_text and not to_text:
  with connection() as db:
   latest=db.execute('SELECT MAX(work_date) FROM daily').fetchone()[0] or today_iso()
  from_text=to_text=latest
 elif from_text and not to_text:
  to_text=from_text
 elif to_text and not from_text:
  from_text=to_text
 try:
  from_day=date.fromisoformat(from_text)
  to_day=date.fromisoformat(to_text)
 except ValueError:
  raise HTTPException(400,'Dates must be YYYY-MM-DD')
 if from_day>to_day:
  raise HTTPException(400,'From date must be before or equal to To date')
 if user.get('role')=='view_only' and to_day.isoformat()>today_iso():
  raise HTTPException(403,'View Only accounts cannot view future attendance dates.')
 if (to_day-from_day).days>366:
  raise HTTPException(400,'Please select a date range of 366 days or less')
 where=['d.work_date BETWEEN ? AND ?'];args=[from_day.isoformat(),to_day.isoformat()]
 department=params.get('department','').strip()
 status=params.get('status','').strip().lower()
 search=params.get('search','').strip()
 if department and department!='all':where.append('e.department=?');args.append(department)
 if status and status!='all':where.append('d.status=?');args.append(status)
 if search:where.append('(e.name LIKE ? OR e.badge_number LIKE ? OR e.device_user_id LIKE ?)');args.extend([f'%{search}%']*3)
 with connection() as db:
  sql = """SELECT e.id employee_id,e.badge_number,e.device_user_id,e.name,e.department,
   d.work_date,d.status,d.clock_in,d.clock_out,d.late_minutes,d.early_minutes,d.work_minutes,d.shift,d.source
   FROM daily d JOIN employees e ON e.id=d.employee_id WHERE """ + ' AND '.join(where) + ' ORDER BY d.work_date DESC,e.name'
  items=rows_as_dict(db.execute(sql,args).fetchall())
  if user.get('role')=='view_only':
   state_by_day={}
   for row in items:
    work_day=str(row.get('work_date') or from_day.isoformat())
    if work_day not in state_by_day:state_by_day[work_day]=_staff_attendance_overrides(db,work_day,'')
    state=state_by_day[work_day]
    ident=int(row['employee_id'])
    if ident in state['osd_ids']:row['status']='present';row['source']='approved_osd'
    elif ident in state['leave_ids']:row['status']='on_leave';row['source']='approved_leave'
  return {'from':from_day.isoformat(),'to':to_day.isoformat(),'total':len(items),'items':items}

@app.put('/api/attendance/edit')
async def edit_attendance(request:Request):
    user=require_roles(request,'supervisor','super_admin')
    body=await request.json()
    try:employee_id=int(body.get('employee_id'))
    except (TypeError,ValueError):raise HTTPException(400,'Employee ID required')
    work_date=str(body.get('work_date') or today_iso())
    try:work_date=date.fromisoformat(work_date).isoformat()
    except ValueError:raise HTTPException(400,'Date must be YYYY-MM-DD')
    action=str(body.get('action') or 'update').strip().lower()
    if action not in ('update','check_in','check_out'):raise HTTPException(400,'Invalid attendance action')
    def valid_time(value):
        value=str(value or '').strip()
        if not value:return None
        if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',value):raise HTTPException(400,'Time must be HH:MM')
        return value
    # Always save to local SQLite first (interface update).
    # Cloud sync is best-effort — a cloud failure must not block the local save.
    with WRITE_LOCK:
      with connection() as db:
        emp=db.execute('SELECT id,name FROM employees WHERE id=?',(employee_id,)).fetchone()
        if not emp:raise HTTPException(404,'Employee not found')
        old=db.execute('SELECT * FROM daily WHERE employee_id=? AND work_date=?',(employee_id,work_date)).fetchone()
        before=dict(old) if old else None
        cin=valid_time(body.get('clock_in')) if action=='update' else (local_now().strftime('%H:%M') if action=='check_in' else (old['clock_in'] if old else None))
        cout=valid_time(body.get('clock_out')) if action=='update' else (local_now().strftime('%H:%M') if action=='check_out' else (old['clock_out'] if old else None))
        shift=str(body.get('shift') or (old['shift'] if old else setting(db,'office_start','09:00'))).strip()[:40]
        status=str(body.get('status') or ('present' if cin or cout else 'absent')).lower().replace(' ','_')
        allowed={'present','late','absent','on_leave','early_arrival','missing_check_in','not_checked_in'}
        if status not in allowed:raise HTTPException(400,'Invalid attendance status')
        late_minutes=0
        if cin and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',shift):
            late_minutes=max(0,(int(cin[:2])*60+int(cin[3:]))-(int(shift[:2])*60+int(shift[3:])+int(setting(db,'grace_minutes','15'))))
            if late_minutes and status in ('present','early_arrival'):status='late'
        work_minutes=None
        if cin and cout:
            work_minutes=int((datetime.strptime(cout,'%H:%M')-datetime.strptime(cin,'%H:%M')).total_seconds()//60)
            if work_minutes<0:work_minutes+=1440
        db.execute('''INSERT INTO daily(employee_id,work_date,status,clock_in,clock_out,late_minutes,work_minutes,shift,source)
          VALUES(?,?,?,?,?,?,?,?, 'local_edit') ON CONFLICT(employee_id,work_date) DO UPDATE SET
          status=excluded.status,clock_in=excluded.clock_in,clock_out=excluded.clock_out,
          late_minutes=excluded.late_minutes,work_minutes=excluded.work_minutes,shift=excluded.shift,
          source='local_edit',updated_at=CURRENT_TIMESTAMP''',
          (employee_id,work_date,status,cin,cout,late_minutes,work_minutes,shift))
        after=dict(db.execute('SELECT * FROM daily WHERE employee_id=? AND work_date=?',(employee_id,work_date)).fetchone())
        db.execute('INSERT INTO attendance_changes(employee_id,work_date,changed_by,action,before_json,after_json) VALUES(?,?,?,?,?,?)',
          (employee_id,work_date,user.get('username','unknown'),action,json.dumps(before,default=str),json.dumps(after,default=str)))
    # Best-effort cloud sync — does not roll back the local save on failure.
    if CLOUD_ENABLED:
        try:cloud_edit_attendance(user,body,employee_id,work_date,action)
        except Exception as _ce:print(f'Cloud sync warning (attendance edit): {str(_ce)[:200]}')
    return {'success':True,'message':'Attendance updated. Original biometric device was not modified.','record':after}

# ── Discrepancies: a separate, audited local review queue. ────────────────────
# CHECKINOUT does not reveal the biometric modality. Enrollment remains UNKNOWN
# until explicitly confirmed. Only a confirmed Not Configured employee with an
# original MDB check-in is eligible for the separate automatic leave exception.
ISSUE_LABELS={
 'missing_check_out':'Missing Check-out',
 'missing_check_in':'Missing Check-in',
 'single_punch':'Single Punch (In = Out)',
 'biometric_not_configured':'Biometric Not Configured',
 'leave_with_punch':'Leave With Attendance Punch'
}

def candidate_issues(row):
    ci=bool(row['clock_in']);co=bool(row['clock_out'])
    status=str(row['status'] or '').lower()
    issues=[]
    if ci and not co:issues.append('missing_check_out')
    if co and not ci:issues.append('missing_check_in')
    # ADMS devices record a single scan; both fields are set to the same time.
    # Flag as single_punch so supervisors know no check-out was separately recorded.
    if ci and co and row['clock_in']==row['clock_out']:issues.append('single_punch')
    if (ci or co) and row['biometric_enrollment']=='not_configured':
        issues.append('biometric_not_configured')
    if (ci or co) and status=='on_leave':
        issues.append('leave_with_punch')
    return issues


def apply_auto_biometric_exceptions(work_date=None, employee_id=None):
    """Apply the explicit Not Configured rule to today's verified MDB check-ins.

    Unknown enrollment is never treated as Not Configured. Only a confirmed
    not_configured employee with a source MDB check-in is eligible. The original
    raw_daily/punches remain untouched; only the effective attendance overlay and
    discrepancy review are written (to Supabase in cloud mode).
    """
    if not AUTO_BIOMETRIC_LEAVE_ENABLED:
        return {'enabled':False,'applied':0,'items':[]}
    day = str(work_date or today_iso())
    try:
        day = date.fromisoformat(day).isoformat()
    except ValueError:
        raise HTTPException(400,'Invalid work date for automatic biometric rule')
    note = ('Automatic rule: employee is explicitly marked Not Configured for biometric enrollment '
            'and a check-in punch exists in the original MDB. Original biometric source data was preserved.')
    applied=[];warnings=[]
    with WRITE_LOCK:
      with connection() as db:
        sql="""SELECT s.employee_id,s.work_date,s.status,s.clock_in,s.clock_out,s.late_minutes,
                      s.early_minutes,s.work_minutes,s.shift,e.biometric_enrollment,d.source effective_source
               FROM raw_daily s JOIN employees e ON e.id=s.employee_id
               LEFT JOIN daily d ON d.employee_id=s.employee_id AND d.work_date=s.work_date
               WHERE s.work_date=? AND e.biometric_enrollment='not_configured'
                 AND s.clock_in IS NOT NULL
                 AND EXISTS(SELECT 1 FROM punches p WHERE p.employee_id=s.employee_id
                   AND substr(p.happened_at,1,10)=s.work_date AND p.source LIKE 'mdb%')"""
        args=[day]
        if employee_id is not None:
            sql+=' AND s.employee_id=?';args.append(int(employee_id))
        candidates=rows_as_dict(db.execute(sql+' ORDER BY s.employee_id',args).fetchall())
        for source in candidates:
            ident=int(source['employee_id'])
            current=db.execute('SELECT * FROM daily WHERE employee_id=? AND work_date=?',(ident,day)).fetchone()
            if not current:
                continue
            if current['source'] in ('local_edit','cloud_adjustment','auto_rule'):
                continue
            after={
                'status':'on_leave','clock_in':source['clock_in'],'clock_out':source['clock_out'],
                'late_minutes':int(source.get('late_minutes') or 0),
                'early_minutes':int(source.get('early_minutes') or 0),
                'work_minutes':source.get('work_minutes'),'shift':source.get('shift')
            }
            try:
                if CLOUD_ENABLED:
                    remote=cloud.rpc('attendpro_apply_biometric_exception',{
                        'p_employee_id':ident,'p_work_date':day,'p_note':note})
                    if not isinstance(remote,dict) or not remote.get('applied'):
                        continue
                    version=int(remote.get('version') or 1)
                    after_remote=remote.get('after_json') or after
                    if isinstance(after_remote,str):after_remote=json.loads(after_remote)
                    apply_override_local(db,ident,day,after_remote,version)
                    after=after_remote
                else:
                    before=dict(current)
                    db.execute("""UPDATE daily SET status='on_leave',source='auto_rule',
                       late_minutes=?,early_minutes=?,work_minutes=?,shift=?,updated_at=CURRENT_TIMESTAMP
                       WHERE employee_id=? AND work_date=?""",(
                       after['late_minutes'],after['early_minutes'],after['work_minutes'],after['shift'],ident,day))
                    after=dict(db.execute('SELECT * FROM daily WHERE employee_id=? AND work_date=?',(ident,day)).fetchone())
                    db.execute("""INSERT INTO attendance_changes(employee_id,work_date,changed_by,action,before_json,after_json)
                       VALUES(?,?,?,?,?,?)""",(ident,day,'AttendPro Scheduler','auto_biometric_not_configured',
                       json.dumps(before,default=str),json.dumps(after,default=str)))
                for issue_type in ('biometric_not_configured','leave_with_punch'):
                    db.execute("""INSERT INTO discrepancy_reviews(employee_id,work_date,issue_type,resolution,note,reviewed_by)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(employee_id,work_date,issue_type)
                       DO UPDATE SET resolution=excluded.resolution,note=excluded.note,
                         reviewed_by=excluded.reviewed_by,reviewed_at=CURRENT_TIMESTAMP""",
                       (ident,day,issue_type,'on_leave',note,'AttendPro Scheduler'))
                applied.append({'employee_id':ident,'work_date':day,'status':'on_leave'})
            except Exception as exc:
                warnings.append({'employee_id':ident,'error':str(exc)[:220]})
    return {'enabled':True,'applied':len(applied),'items':applied,'warnings':warnings,
            'original_mdb_changed':False,'supabase_only_correction':bool(CLOUD_ENABLED)}

@app.get('/api/discrepancies')
@redis_cached_endpoint('discrepancies')
def list_discrepancies(request: Request, from_date:str='', to_date:str='', state:str='open', issue:str='', search:str='',person_type:str='',device_id:Optional[int]=None,page:int=1,per_page:int=50):
    require_roles(request,'view_only','supervisor','super_admin')
    with connection() as db:
        # Default to the newest imported report, not server's calendar date.
        most_recent=db.execute('SELECT MAX(work_date) FROM daily').fetchone()[0] or today_iso()
        left=from_date or most_recent;right=to_date or left
        try:l=date.fromisoformat(left);r=date.fromisoformat(right)
        except ValueError:raise HTTPException(400,'Dates must be YYYY-MM-DD')
        if l>r or (r-l).days>366:raise HTTPException(400,'Choose a valid date range up to 366 days')
        if state not in ('open','resolved','all'):raise HTTPException(400,'Invalid state filter')
        if issue and issue not in ISSUE_LABELS:raise HTTPException(400,'Invalid issue filter')
        if person_type and person_type not in ('staff','trainee'):raise HTTPException(400,'Invalid person_type filter')
        where=['d.work_date BETWEEN ? AND ?'];args=[l.isoformat(),r.isoformat()]
        if person_type:where.append('e.person_type=?');args.append(person_type)
        if device_id:
            _,srcs=_device_sources(db,device_id)
            if srcs:
                ph=','.join('?'*len(srcs))
                where.append(f'EXISTS(SELECT 1 FROM punches px WHERE px.employee_id=e.id AND px.source IN ({ph}))')
                args.extend(srcs)
        if search:
            where.append('(e.name LIKE ? OR e.badge_number LIKE ? OR e.device_user_id LIKE ?)')
            args.extend([f'%{search.strip()}%']*3)
        rows=db.execute('''SELECT d.employee_id,d.work_date,d.clock_in,d.clock_out,d.status,d.source,d.shift,
          e.name,e.badge_number,e.department,e.biometric_enrollment,
          v.issue_type reviewed_issue,v.resolution,v.note,v.reviewed_by,v.reviewed_at
          FROM daily d JOIN employees e ON e.id=d.employee_id
          LEFT JOIN discrepancy_reviews v ON v.employee_id=d.employee_id AND v.work_date=d.work_date
          WHERE '''+' AND '.join(where)+''' ORDER BY d.work_date DESC,e.name''',args).fetchall()
        by_key={};cases=[]
        for row in rows:
            d=dict(row);key=(d['employee_id'],d['work_date'])
            item=by_key.setdefault(key,{**d,'reviews':{}})
            if d['reviewed_issue']:
                item['reviews'][d['reviewed_issue']]={'resolution':d['resolution'],'note':d['note'],
                 'reviewed_by':d['reviewed_by'],'reviewed_at':d['reviewed_at']}
        for item in by_key.values():
            for kind in candidate_issues(item):
                if issue and kind!=issue:continue
                review=item['reviews'].get(kind)
                # Manually reviewed cases remain visible in the Resolved/All filter,
                # even if a local correction later removes the raw issue.
                cases.append({k:item[k] for k in ('employee_id','work_date','clock_in','clock_out','status','source','shift',
                      'name','badge_number','department','biometric_enrollment')}|
                      {'issue_type':kind,'issue_label':ISSUE_LABELS[kind],
                       'review_state':'resolved' if review else 'open',
                       'resolution':review['resolution'] if review else None,
                       'review_note':review['note'] if review else '',
                       'reviewed_by':review['reviewed_by'] if review else None,
                       'reviewed_at':review['reviewed_at'] if review else None})
            for kind,review in item['reviews'].items():
                if kind in candidate_issues(item) or (issue and kind!=issue):continue
                cases.append({k:item[k] for k in ('employee_id','work_date','clock_in','clock_out','status','source','shift',
                      'name','badge_number','department','biometric_enrollment')}|
                      {'issue_type':kind,'issue_label':ISSUE_LABELS.get(kind,kind),
                       'review_state':'resolved','resolution':review['resolution'],
                       'review_note':review['note'],'reviewed_by':review['reviewed_by'],
                       'reviewed_at':review['reviewed_at']})
        all_count=len(cases)
        open_count=sum(x['review_state']=='open' for x in cases)
        resolved_count=all_count-open_count
        filtered=[x for x in cases if state=='all' or x['review_state']==state]
        page,per_page=safe_pagination(page,per_page)
        return {'from':left,'to':right,'total':len(filtered),'page':page,'per_page':per_page,
             'summary':{'total':all_count,'open':open_count,'resolved':resolved_count,
             'missing_check_out':sum(x['issue_type']=='missing_check_out' for x in cases),
             'missing_check_in':sum(x['issue_type']=='missing_check_in' for x in cases),
             'biometric_not_configured':sum(x['issue_type']=='biometric_not_configured' for x in cases)},
             'items':filtered[(page-1)*per_page:page*per_page]}

@app.put('/api/discrepancies/biometric-status')
async def update_biometric_status(request:Request):
    user=require_roles(request,'supervisor','super_admin')
    body=await request.json()
    try:employee_id=int(body.get('employee_id'))
    except (TypeError,ValueError):raise HTTPException(400,'Choose an employee')
    enrollment=str(body.get('status') or '').strip()
    if enrollment not in ('unknown','configured','not_configured'):
        raise HTTPException(400,'Choose Unknown, Configured, or Not Configured')
    note=str(body.get('note') or '').strip()[:400]
    with WRITE_LOCK:
      with connection() as db:
        old=db.execute('SELECT biometric_enrollment FROM employees WHERE id=?',(employee_id,)).fetchone()
        if not old:raise HTTPException(404,'Employee not found')
        if CLOUD_ENABLED:
          cloud_or_503(lambda:cloud.rpc('attendpro_set_biometric_status',{
              'p_actor':user['auth_id'],'p_employee_id':employee_id,
              'p_status':enrollment,'p_note':note}))
        db.execute('UPDATE employees SET biometric_enrollment=?,updated_at=CURRENT_TIMESTAMP WHERE id=?',(enrollment,employee_id))
        db.execute('''INSERT INTO biometric_status_changes(employee_id,prior_status,new_status,changed_by,note)
             VALUES(?,?,?,?,?)''',(employee_id,old['biometric_enrollment'],enrollment,user['username'],note))
    auto_rule=apply_auto_biometric_exceptions(today_iso(),employee_id) if enrollment=='not_configured' else {'applied':0}
    return {'success':True,'status':enrollment,'auto_rule':auto_rule,
            'message':'Biometric enrollment status saved. Confirmed Not Configured check-ins are automatically marked On Leave in the effective record; original MDB remains unchanged.'}

@app.post('/api/discrepancies/resolve')
async def resolve_discrepancy(request:Request):
    user=require_roles(request,'supervisor','super_admin')
    body=await request.json()
    try:employee_id=int(body.get('employee_id'))
    except (TypeError,ValueError):raise HTTPException(400,'Choose an employee')
    issue=str(body.get('issue_type') or '').strip()
    resolution=str(body.get('resolution') or '').strip()
    if issue not in ISSUE_LABELS:raise HTTPException(400,'Invalid discrepancy type')
    if resolution not in ('reviewed','present','on_leave'):
        raise HTTPException(400,'Choose Reviewed, Present, or On Leave')
    note=str(body.get('note') or '').strip()[:500]
    if resolution in ('present','on_leave') and len(note)<3:
        raise HTTPException(400,'Please explain why you changed attendance (minimum 3 characters)')
    try:work_day=date.fromisoformat(str(body.get('work_date') or '')).isoformat()
    except ValueError:raise HTTPException(400,'Valid date required')
    with WRITE_LOCK:
      with connection() as db:
        row=db.execute('''SELECT d.*, e.biometric_enrollment FROM daily d JOIN employees e ON e.id=d.employee_id
                 WHERE d.employee_id=? AND d.work_date=?''',(employee_id,work_day)).fetchone()
        prior_review=db.execute('SELECT 1 FROM discrepancy_reviews WHERE employee_id=? AND work_date=? AND issue_type=?',
                    (employee_id,work_day,issue)).fetchone()
        if not row:raise HTTPException(404,'No attendance record found for this employee and date')
        if issue not in candidate_issues(row) and not prior_review:
            raise HTTPException(409,'This discrepancy is no longer present; refresh the screen')
        before=dict(row)
        if resolution in ('present','on_leave'):
            db.execute('''UPDATE daily SET status=?,source='local_edit',updated_at=CURRENT_TIMESTAMP
                     WHERE employee_id=? AND work_date=?''',(resolution,employee_id,work_day))
            after=dict(db.execute('SELECT * FROM daily WHERE employee_id=? AND work_date=?',(employee_id,work_day)).fetchone())
            db.execute('''INSERT INTO attendance_changes(employee_id,work_date,changed_by,action,before_json,after_json)
               VALUES(?,?,?,?,?,?)''',(employee_id,work_day,user['username'],'discrepancy_'+resolution,
                           json.dumps(before,default=str),json.dumps(after,default=str)))
        db.execute('''INSERT INTO discrepancy_reviews(employee_id,work_date,issue_type,resolution,note,reviewed_by)
            VALUES(?,?,?,?,?,?) ON CONFLICT(employee_id,work_date,issue_type)
            DO UPDATE SET resolution=excluded.resolution,note=excluded.note,reviewed_by=excluded.reviewed_by,
             reviewed_at=CURRENT_TIMESTAMP''',(employee_id,work_day,issue,resolution,note,user['username']))
    # Best-effort cloud sync — local review is already saved above.
    if CLOUD_ENABLED:
        try:
            after_for_cloud={k:before[k] for k in ('status','clock_in','clock_out','late_minutes','early_minutes','work_minutes','shift') if k in before}
            if resolution in ('present','on_leave'):after_for_cloud['status']=resolution
            cloud.rpc('attendpro_resolve_discrepancy',{
                'p_employee_id':employee_id,'p_work_date':work_day,'p_issue':issue,
                'p_resolution':resolution,'p_note':note,'p_actor':user.get('auth_id'),
                'p_after':after_for_cloud if resolution in ('present','on_leave') else None})
        except Exception as _ce:print(f'Cloud sync warning (discrepancy): {str(_ce)[:200]}')
    return {'success':True,'message':'Discrepancy reviewed and saved. Original biometric device was not modified.'}

@app.post('/api/employees')
async def create_employee(request:Request):
 require_roles(request,'super_admin')
 try: data=await request.json()
 except Exception:raise HTTPException(400,'Valid JSON data required')
 if not isinstance(data,dict):raise HTTPException(400,'Employee object required')
 name=str(data.get('name') or '').strip()
 if len(name)<2 or len(name)>120:raise HTTPException(400,'Full name must contain 2 to 120 characters')
 fields={}
 for key,maximum,default in [('badge_number',80,''),('department',100,'Unassigned'),('designation',100,'Staff'),('shift',100,'General')]:
  val=str(data.get(key) or '').strip() or default
  if len(val)>maximum:raise HTTPException(400,key+' is too long')
  fields[key]=val
 device_id='manual-'+secrets.token_hex(12)
 # Always create in local SQLite first; cloud sync is best-effort.
 with WRITE_LOCK:
  with connection() as db:
   if fields['badge_number'] and db.execute('SELECT 1 FROM employees WHERE badge_number=?',(fields['badge_number'],)).fetchone():
    raise HTTPException(409,'This AC-No. already belongs to another employee')
   cur=db.execute('''INSERT INTO employees (device_user_id,source_userid,badge_number,name,department,designation,shift,active)
     VALUES(?,NULL,?,?,?,?,?,1)''',(device_id,fields['badge_number'] or None,name,fields['department'],fields['designation'],fields['shift']))
   employee=dict(db.execute('SELECT * FROM employees WHERE id=?',(cur.lastrowid,)).fetchone())
 if CLOUD_ENABLED:
  try:
   from .cloud_projection import EMP_COLUMNS
   record={k:employee.get(k) for k in EMP_COLUMNS};record['active']=True
   cloud.upsert('attendpro_employees',record,'id')
  except Exception as _ce:print(f'Cloud sync warning (create_employee): {str(_ce)[:200]}')
 return {'success':True,'employee':employee,'message':'Employee created in local database. Original biometric device unchanged.'}

@app.patch('/api/employees/{employee_id}')
async def update_employee_profile(employee_id:int,request:Request):
    """Save an HR profile override. Never write an MDB or the original source snapshot."""
    actor=require_roles(request,'super_admin')
    body=await request.json()
    if not isinstance(body,dict):raise HTTPException(400,'Employee profile object required')
    allowed=('name','department','designation','shift','phone','email')
    with connection() as db:
        existing=db.execute('SELECT * FROM employees WHERE id=?',(employee_id,)).fetchone()
        if not existing:raise HTTPException(404,'Employee not found')
        values={field:str(body.get(field,existing[field]) or '').strip() for field in allowed}
        if not 2<=len(values['name'])<=120:raise HTTPException(400,'Name must contain 2 to 120 characters')
        if any(len(values[field])>180 for field in allowed):raise HTTPException(400,'Profile field is too long')
        if values['email'] and ('@' not in values['email'] or len(values['email'])>180):
            raise HTTPException(400,'Invalid email address')
        with WRITE_LOCK:
            db.execute('UPDATE employees SET '+','.join(field+'=?' for field in allowed)+
                       ',updated_at=CURRENT_TIMESTAMP WHERE id=?',list(values.values())+[employee_id])
        if CLOUD_ENABLED:
            try:
                cloud.upsert('attendpro_employee_profile_overrides',{
                    'employee_id':employee_id,**values,'updated_by':actor['auth_id']},'employee_id')
            except Exception as _ce:
                print(f'Cloud sync warning (employee_profile): {str(_ce)[:200]}')
    return {'success':True,'employee_id':employee_id,'profile':values,
            'saved_to':'local',
            'original_mdb_changed':False}

@app.get('/api/employees')
@redis_cached_endpoint('employees')
def employees(request:Request,search:str='',department:str='',person_type:str='',device_id:Optional[int]=None,page:int=1,per_page:int=30):
 require_roles(request,'view_only','supervisor','super_admin')
 with connection() as db:
  page,per_page=safe_pagination(page,per_page)
  wh=['active=1'];args=[]
  if search:wh.append('(name LIKE ? OR badge_number LIKE ? OR device_user_id LIKE ?)');args.extend([f'%{search}%']*3)
  if department and department!='all':wh.append('department=?');args.append(department)
  if person_type in ('trainee','staff'):wh.append('person_type=?');args.append(person_type)
  if device_id:
   _,srcs=_device_sources(db,device_id)
   if srcs:
    ph=','.join('?'*len(srcs))
    wh.append(f'EXISTS(SELECT 1 FROM punches p WHERE p.employee_id=employees.id AND p.source IN ({ph}))')
    args.extend(srcs)
  where=' WHERE '+' AND '.join(wh)
  n=db.execute('SELECT COUNT(*) FROM employees'+where,args).fetchone()[0]
  out=rows_as_dict(db.execute('SELECT * FROM employees'+where+' ORDER BY name LIMIT ? OFFSET ?',args+[per_page,(page-1)*per_page]).fetchall())
  return {'total':n,'page':page,'items':out}

@app.get('/api/employee/{employee_id}')
@redis_cached_endpoint('employee-detail')
def employee_detail(employee_id:int,request:Request):
 require_roles(request,'view_only','supervisor','super_admin')
 with connection() as db:
  e=db.execute('SELECT * FROM employees WHERE id=?',(employee_id,)).fetchone()
  if not e:raise HTTPException(404,'Employee not found')
  days=rows_as_dict(db.execute('SELECT * FROM daily WHERE employee_id=? ORDER BY work_date DESC LIMIT 180',(employee_id,)).fetchall())
  punches=rows_as_dict(db.execute('SELECT * FROM punches WHERE employee_id=? ORDER BY happened_at DESC LIMIT 100',(employee_id,)).fetchall())
  return {'employee':dict(e),'history':days,'punches':punches}

@app.get('/api/imports')
def imports(request:Request):
 require_roles(request,'view_only','supervisor','super_admin')
 with connection() as db:return {'items':rows_as_dict(db.execute('SELECT * FROM imports ORDER BY id DESC LIMIT 20').fetchall())}

@app.post('/api/import-excel')
async def upload(request:Request, filename:str='upload.xls'):
 require_roles(request,'super_admin')
 suffix=Path(filename).suffix.lower()
 if suffix not in ('.xls','.xlsx','.csv'):raise HTTPException(400,'Only .xls, .xlsx and .csv supported')
 raw=await request.body()
 if len(raw)>25_000_000:raise HTTPException(413,'File too large (25 MB max)')
 if len(raw)<20:raise HTTPException(400,'Empty file')
 try:
  with WRITE_LOCK:
   with connection() as db:
    result=import_spreadsheet(db,raw,filename)
    if CLOUD_ENABLED:
     capture_original_from_daily(db)
     mark_pending_sync(db)
   if CLOUD_ENABLED:
    try:flush_pending_source_upload()
    except CloudError:result['cloud_pending']=True
   return result
 except (ValueError,UnicodeError,KeyError,IndexError,AssertionError) as exc:raise HTTPException(400,str(exc)) from exc

@app.get('/api/export')
def export(request:Request,date:Optional[str]=None,status:str='',department:str='',search:str=''):
 user=require_roles(request,'view_only','supervisor','super_admin')
 with connection() as db:
  d=requested_date(db,date)
  if user.get('role')=='view_only' and d>today_iso():raise HTTPException(403,'View Only accounts cannot export future attendance dates.')
  frm,args=daily_query(d,status,department,search)
  rows=db.execute('''SELECT e.badge_number,e.name,e.department,d.work_date,d.status,d.clock_in,d.clock_out,
   d.late_minutes,d.work_minutes,d.source '''+frm+' ORDER BY e.name',args).fetchall()
  data=[list(row) for row in rows]
 out=io.StringIO();writer=csv.writer(out);writer.writerow(['AC-No.','Name','Branch','Date','Status','Clock In','Clock Out','Late (min)','Work (min)','Source'])
 for row in data:
  # Guard against spreadsheet formula injection on downloaded CSV
  writer.writerow(["'"+str(v) if isinstance(v,str) and v.startswith(('=','+','-','@','\t','\r')) else v for v in row])
 return Response(out.getvalue(),media_type='text/csv; charset=utf-8',headers={'Content-Disposition':f'attachment; filename="attendance-{d}.csv"'})

@app.post('/api/reports/excel')
async def export_report_excel(request:Request):
    user=require_roles(request,'view_only','supervisor','super_admin')
    body=await request.json()
    from_text=str(body.get('from') or (local_now().date()-timedelta(days=6)).isoformat())
    to_text=str(body.get('to') or from_text)
    try:
        from_day=date.fromisoformat(from_text);to_day=date.fromisoformat(to_text)
    except ValueError:raise HTTPException(400,'Dates must be YYYY-MM-DD')
    if from_day>to_day:raise HTTPException(400,'From date must be before or equal to To date')
    if user.get('role')=='view_only' and to_day.isoformat()>today_iso():raise HTTPException(403,'View Only accounts cannot generate future attendance reports.')
    if (to_day-from_day).days>366:raise HTTPException(400,'Please select a date range of 366 days or less')
    posted_rows=body.get('rows')
    if posted_rows is not None:
        if not isinstance(posted_rows,list) or len(posted_rows)>20000:raise HTTPException(400,'Invalid report rows')
        rows=[]
        for item in posted_rows:
            if not isinstance(item,dict):continue
            rows.append({'badge_number':str(item.get('id') or ''),'name':str(item.get('name') or ''),
              'work_date':str(item.get('date') or from_text),'shift':str(item.get('timetable') or item.get('shift') or ''),
              'clock_in':str(item.get('cin') or ''),'clock_out':str(item.get('cout') or ''),
              'status':str(item.get('status') or ('absent' if str(item.get('absent','')).lower() in ('true','yes','1') else 'present')).lower().replace(' ','_'),
              'department':str(item.get('dept') or item.get('department') or ''),
              'late_minutes':item.get('late_minutes',0),'early_minutes':item.get('early_minutes',0)})
    else:
        where=['d.work_date BETWEEN ? AND ?'];args=[from_day.isoformat(),to_day.isoformat()]
        department=str(body.get('department') or '').strip();status=str(body.get('status') or '').strip().lower()
        search=str(body.get('search') or '').strip()
        if department and department!='all':where.append('e.department=?');args.append(department)
        if status and status!='all':where.append('d.status=?');args.append(status)
        if search:where.append('(e.name LIKE ? OR e.badge_number LIKE ? OR e.device_user_id LIKE ?)');args.extend([f'%{search}%']*3)
        with connection() as db:
            rows=rows_as_dict(db.execute('''SELECT e.badge_number,e.name,e.department,d.work_date,d.status,d.clock_in,d.clock_out,d.shift,d.late_minutes,d.early_minutes
              FROM daily d JOIN employees e ON e.id=d.employee_id WHERE '''+' AND '.join(where)+' ORDER BY d.work_date,e.name',args).fetchall())
    try:
        content=build_report_xlsx(TEMPLATE_DIR/'attendance_report_template.xlsx',rows,from_day.isoformat(),to_day.isoformat())
    except Exception as exc:
        raise HTTPException(500,f'Could not create Excel report: {exc}') from exc
    filename=f'attendpro-report-{from_day.strftime("%Y%m%d")}-{to_day.strftime("%Y%m%d")}.xlsx'
    return StreamingResponse(io.BytesIO(content),media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        headers={'Content-Disposition':f'attachment; filename="{filename}"','Cache-Control':'no-store'})


def _copy_default_app_config():
    return json.loads(json.dumps(DEFAULT_APP_CONFIG))


def _merge_app_config(value):
    config=_copy_default_app_config()
    if not isinstance(value,dict):
        return config
    for section in ('organization','attendance_rules','notifications'):
        incoming=value.get(section)
        if isinstance(incoming,dict):
            config[section].update(incoming)
    for section in ('shifts','departments'):
        incoming=value.get(section)
        if isinstance(incoming,list):
            config[section]=incoming
    return config


def _validate_app_config(value):
    if not isinstance(value,dict):
        raise HTTPException(400,'Settings payload must be a JSON object.')
    config=_merge_app_config(value)
    org=config['organization']
    for field,limit in (('name',160),('short_name',40),('hr_contact',180),('phone',60),('address',300)):
        org[field]=str(org.get(field) or '').strip()
        if len(org[field])>limit:
            raise HTTPException(400,f'Organization field {field} is too long.')
    if not org['name']:
        raise HTTPException(400,'Organization name is required.')
    if org['hr_contact'] and ('@' not in org['hr_contact'] or len(org['hr_contact'])>180):
        raise HTTPException(400,'HR contact email is invalid.')

    shifts=config['shifts']
    if not isinstance(shifts,list) or len(shifts)>50:
        raise HTTPException(400,'Shifts must be a list containing no more than 50 items.')
    seen=set()
    for shift in shifts:
        if not isinstance(shift,dict):
            raise HTTPException(400,'Each shift must be an object.')
        name=str(shift.get('name') or '').strip()
        if not name or len(name)>100:
            raise HTTPException(400,'Every shift needs a name of 1 to 100 characters.')
        key=name.casefold()
        if key in seen:
            raise HTTPException(400,'Shift names must be unique.')
        seen.add(key)
        for field in ('start','end','late_after'):
            if not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',str(shift.get(field) or '')):
                raise HTTPException(400,f'Shift {name}: {field} must use HH:MM.')
        try:
            grace=int(shift.get('grace',0))
        except (TypeError,ValueError):
            raise HTTPException(400,f'Shift {name}: grace period must be a whole number.')
        if not 0<=grace<=120:
            raise HTTPException(400,f'Shift {name}: grace period must be between 0 and 120 minutes.')
        shift.update({'name':name,'start':str(shift['start']),'end':str(shift['end']),
                      'late_after':str(shift['late_after']),'grace':grace})

    departments=config['departments']
    if not isinstance(departments,list) or len(departments)>100:
        raise HTTPException(400,'Branches must be a list containing no more than 100 items.')
    seen=set()
    for department in departments:
        if not isinstance(department,dict):
            raise HTTPException(400,'Each branch must be an object.')
        name=str(department.get('name') or '').strip()
        head=str(department.get('head') or '').strip()
        if not name or len(name)>100 or len(head)>120:
            raise HTTPException(400,'Branch name is required and branch fields must be within allowed lengths.')
        key=name.casefold()
        if key in seen:
            raise HTTPException(400,'Branch names must be unique.')
        seen.add(key)
        department.update({'name':name,'head':head})

    rules=config['attendance_rules']
    numeric_limits={
        'minimum_working_hours':(0.5,24,True),
        'late_arrival_threshold_minutes':(0,120,False),
        'early_departure_threshold_minutes':(0,120,False),
        'overtime_after_minutes':(0,480,False),
    }
    for field,(minimum,maximum,allow_float) in numeric_limits.items():
        try:
            number=float(rules.get(field))
        except (TypeError,ValueError):
            raise HTTPException(400,f'Attendance rule {field} must be numeric.')
        if number<minimum or number>maximum:
            raise HTTPException(400,f'Attendance rule {field} must be between {minimum} and {maximum}.')
        rules[field]=number if allow_float else int(number)

    notifications=config['notifications']
    for field in ('late_arrivals','missing_check_ins','missing_check_outs','daily_summary_email','device_sync_failure'):
        if not isinstance(notifications.get(field),bool):
            raise HTTPException(400,f'Notification setting {field} must be true or false.')
    return config


def _get_app_config(request:Request):
    user=require_roles(request,'view_only','supervisor','super_admin')
    if CLOUD_ENABLED:
        try:
            row=cloud.one('attendpro_app_settings',{'key':'eq.app_config'})
        except CloudError as exc:
            raise HTTPException(503,'Shared settings need Supabase migration 004. Apply backend/supabase/migrations/004_persistent_app_settings.sql, then retry. '+str(exc)) from exc
        if row and isinstance(row.get('value'),dict):
            return _merge_app_config(row['value'])
    with connection() as db:
        row=db.execute("SELECT value FROM app_config WHERE key='app_config'").fetchone()
    if row:
        try:
            return _merge_app_config(json.loads(row['value']))
        except (TypeError,ValueError):
            pass
    return _copy_default_app_config()


@app.get('/api/config')
def get_app_config(request:Request):
    return _get_app_config(request)


@app.put('/api/config')
async def update_app_config(request:Request):
    user=require_roles(request,'super_admin')
    try:
        body=await request.json()
    except Exception:
        raise HTTPException(400,'Invalid JSON settings payload.')
    config=_validate_app_config(body)
    # Local save always; cloud is best-effort.
    if CLOUD_ENABLED:
        try:
            cloud.upsert('attendpro_app_settings',{
                'key':'app_config','value':config,'updated_by':user.get('auth_id')},'key')
        except Exception as _ce:
            print(f'Cloud sync warning (app_config): {str(_ce)[:200]}')
    with WRITE_LOCK:
        with connection() as db:
            db.execute('''INSERT INTO app_config(key,value,updated_by,updated_at)
                VALUES('app_config',?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_by=excluded.updated_by,
                updated_at=CURRENT_TIMESTAMP''',(
                    json.dumps(config,ensure_ascii=False,separators=(',',':')),
                    str(user.get('auth_id') or user.get('id') or '')))
    return {'success':True,'config':config,'saved_to':'supabase' if CLOUD_ENABLED else 'local_database'}


@app.get('/api/settings')
def get_settings(request:Request=None):
 if request is not None: require_roles(request,'supervisor','super_admin')
 with connection() as db:
  selected=active_device_id(db)
  row=db.execute('SELECT * FROM devices WHERE id=?',(selected,)).fetchone()
  if not row: row=db.execute('SELECT * FROM devices ORDER BY id LIMIT 1').fetchone()
  dev_id=int(row['id']) if row else None
  devices=all_devices(db)
  return {'access_path':row['mdb_path'] if row else '',
   'access_auto':bool(row['auto_sync']) if row else False,
   'access_interval':int(row['sync_interval']) if row else 90,
   'office_start':setting(db,'office_start','09:00'),
   'grace_minutes':int(setting(db,'grace_minutes','15')),
   'device':device_status(db,dev_id),'devices':devices['items'],'active_device_id':devices['active_device_id'],
   'last_folder_import':setting(db,'last_folder_import')}

@app.put('/api/settings')
async def change_settings(request:Request):
 require_roles(request,'super_admin')
 body=await request.json()
 allow={'access_path','access_auto','access_interval','office_start','grace_minutes'}
 updates={k:v for k,v in body.items() if k in allow}
 if 'access_path' in updates: updates['access_path']=validate_mdb_path(updates['access_path'])
 if 'access_interval' in updates:
  try:n=int(updates['access_interval'])
  except (TypeError,ValueError):raise HTTPException(400,'Invalid interval')
  if not 30<=n<=86400:raise HTTPException(400,'Interval must be 30–86400 seconds')
  updates['access_interval']=n
 if 'office_start' in updates and not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d',str(updates['office_start'])):raise HTTPException(400,'Office start HH:MM required')
 if 'grace_minutes' in updates:
  try:grace=int(updates['grace_minutes'])
  except (TypeError,ValueError):raise HTTPException(400,'Invalid grace minutes')
  if not 0<=grace<=120:raise HTTPException(400,'Grace must be 0–120')
 with WRITE_LOCK:
  with connection() as db:
   dev_id=active_device_id(db)
   if dev_id and any(k in updates for k in ('access_path','access_auto','access_interval')):
    row=db.execute('SELECT mdb_path FROM devices WHERE id=?',(dev_id,)).fetchone()
    prior=row['mdb_path'] if row else ''
    path=updates.get('access_path',prior)
    auto=updates.get('access_auto');interval=updates.get('access_interval')
    if 'access_path' in updates and prior!=path:
     db.execute("UPDATE devices SET status='not_tested',last_error=NULL,last_sync=NULL WHERE id=?",(dev_id,))
     db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',(f'device_{dev_id}_access_signature',''))
    sets=[];vals=[]
    if 'access_path' in updates:sets.append('mdb_path=?');vals.append(path)
    if auto is not None:sets.append('auto_sync=?');vals.append(1 if auto else 0)
    if interval is not None:sets.append('sync_interval=?');vals.append(interval)
    if sets:db.execute('UPDATE devices SET '+','.join(sets)+' WHERE id=?',vals+[dev_id])
    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('access_path',?)",(path,))
    if auto is not None:db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('access_auto',?)",('true' if auto else 'false',))
    if interval is not None:db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('access_interval',?)",(str(interval),))
   for k in ('office_start','grace_minutes'):
    if k in updates:db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',(k,str(updates[k])))
 return get_settings()

@app.get('/api/devices')
def list_devices(request:Request):
 require_roles(request,'supervisor','super_admin')
 with connection() as db:return all_devices(db)

@app.post('/api/devices')
async def create_device(request:Request):
 require_roles(request,'super_admin')
 body=await request.json();name=str(body.get('name') or '').strip()[:100]
 if not name:raise HTTPException(400,'Device name required')
 path=validate_mdb_path(body.get('mdb_path',''))
 model=str(body.get('model') or 'ZKTeco uFace 800').strip()[:120]
 serial=str(body.get('serial_number') or 'Not configured').strip()[:120]
 adms_sn=str(body.get('adms_sn') or '').strip()[:120]
 location=str(body.get('location') or '').strip()[:200]
 device_ip=str(body.get('device_ip') or '').strip()[:60]
 device_port=str(body.get('device_port') or '4370').strip()[:10]
 adms_port_val=str(body.get('adms_port') or '8080').strip()[:10]
 try:interval=int(body.get('sync_interval',90))
 except (TypeError,ValueError):raise HTTPException(400,'Invalid sync interval')
 if not 30<=interval<=86400:raise HTTPException(400,'Sync interval must be 30–86400 seconds')
 with connection() as db:
  cur=db.execute('''INSERT INTO devices(name,model,serial_number,mdb_path,auto_sync,sync_interval,status,adms_sn,location,device_ip,device_port,adms_port)
   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',(name,model,serial,path,1 if body.get('auto_sync') else 0,interval,'not_tested' if path else ('adms_configured' if adms_sn else 'not_configured'),adms_sn,location,device_ip,device_port,adms_port_val))
  ident=cur.lastrowid
  if not active_device_id(db):db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('active_device_id',?)",(str(ident),))
  return {'success':True,'device':device_status(db,ident),'devices':all_devices(db)}

@app.put('/api/devices/{device_id}')
async def update_device(device_id:int,request:Request):
 require_roles(request,'super_admin');body=await request.json();values={}
 with connection() as db:
  row=db.execute('SELECT * FROM devices WHERE id=?',(device_id,)).fetchone()
  if not row:raise HTTPException(404,'Device not found')
  for key in ('name','model','serial_number'):
   if key in body:
    value=str(body[key] or '').strip()[:120]
    if key=='name' and not value:raise HTTPException(400,'Device name required')
    values[key]=value
  for key in ('adms_sn','location','device_ip','device_port','adms_port'):
   if key in body:values[key]=str(body[key] or '').strip()[:200]
  if 'mdb_path' in body:
   path=validate_mdb_path(body['mdb_path']);values['mdb_path']=path
   if path!=row['mdb_path']:
    values['status']='not_tested' if path else 'not_configured';values['last_error']=None;values['last_sync']=None
    db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',(f'device_{device_id}_access_signature',''))
  if 'auto_sync' in body:values['auto_sync']=1 if body['auto_sync'] else 0
  if 'sync_interval' in body:
   try:interval=int(body['sync_interval'])
   except (TypeError,ValueError):raise HTTPException(400,'Invalid sync interval')
   if not 30<=interval<=86400:raise HTTPException(400,'Sync interval must be 30–86400 seconds')
   values['sync_interval']=interval
  if values:db.execute('UPDATE devices SET '+','.join(f'{k}=?' for k in values)+' WHERE id=?',list(values.values())+[device_id])
  return {'success':True,'device':device_status(db,device_id),'devices':all_devices(db)}

@app.delete('/api/devices/{device_id}')
def delete_device(device_id:int,request:Request):
 require_roles(request,'super_admin')
 with connection() as db:
  if not db.execute('SELECT id FROM devices WHERE id=?',(device_id,)).fetchone():raise HTTPException(404,'Device not found')
  if db.execute('SELECT COUNT(*) FROM devices').fetchone()[0]<=1:raise HTTPException(400,'At least one device must remain configured.')
  db.execute('DELETE FROM devices WHERE id=?',(device_id,))
  if active_device_id(db)==device_id:
   nxt=db.execute('SELECT id FROM devices ORDER BY id LIMIT 1').fetchone()
   db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('active_device_id',?)",(str(nxt['id']),))
  return {'success':True,'devices':all_devices(db)}

@app.post('/api/devices/{device_id}/select')
def select_device(device_id:int,request:Request):
 require_roles(request,'super_admin')
 with connection() as db:
  row=db.execute('SELECT * FROM devices WHERE id=?',(device_id,)).fetchone()
  if not row:raise HTTPException(404,'Device not found')
  db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('active_device_id',?)",(str(device_id),))
  aliases={'access_path':row['mdb_path'],'access_auto':'true' if row['auto_sync'] else 'false','access_interval':str(row['sync_interval']),
   'access_last_sync':row['last_sync'] or '','access_last_test':row['last_test'] or '','access_last_attempt':row['last_attempt'] or '',
   'access_last_error':row['last_error'] or '','access_last_fetched':str(row['last_fetched'] or 0),'access_last_inserted':str(row['last_inserted'] or 0),'access_status':row['status']}
  for key,value in aliases.items():db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',(key,value))
  return {'success':True,'active_device_id':device_id,'device':device_status(db,device_id),'devices':all_devices(db)}

async def test_device(device_id):
 with connection() as db:
  row=db.execute('SELECT mdb_path FROM devices WHERE id=?',(device_id,)).fetchone()
  if not row:raise HTTPException(404,'Device not found')
  path=row['mdb_path']
 try:
  info=await asyncio.to_thread(verify_source,path)
  with connection() as db:db.execute("UPDATE devices SET last_test=?,status='tested',last_error=NULL WHERE id=?",(stamp(),device_id))
  return {'success':True,'message':'MDB file readable; expected tables present.','details':info,'device_id':device_id}
 except Exception as exc:
  with connection() as db:db.execute("UPDATE devices SET status='error',last_error=? WHERE id=?",(str(exc)[:400],device_id))
  return {'success':False,'message':str(exc),'device_id':device_id}

@app.post('/api/devices/{device_id}/test')
async def test_specific_device(device_id:int,request:Request):
 require_roles(request,'super_admin')
 return await test_device(device_id)

@app.post('/api/devices/{device_id}/sync')
async def sync_specific_device(device_id:int,request:Request):
 require_roles(request,'super_admin')
 return await asyncio.to_thread(run_access_sync,True,device_id)

@app.get('/api/users')
def list_users(request:Request):
 require_roles(request,'super_admin')
 if CLOUD_ENABLED:
  users=cloud_or_503(lambda:cloud.rows('attendpro_app_users',{'order':'display_name.asc'}))
  return {'items':[{'id':u['id'],'username':u['email'],'display_name':u['display_name'],
          'role':u['role'],'active':u['active'],'created_at':u['created_at'],
          'role_label':ROLE_LABELS.get(u['role'],u['role'])} for u in users]}
 with connection() as db:
  rows=rows_as_dict(db.execute('SELECT id,username,display_name,role,active,created_at FROM app_users ORDER BY display_name COLLATE NOCASE').fetchall())
  for row in rows:row['role_label']=ROLE_LABELS.get(row['role'],row['role'])
  return {'items':rows}

@app.post('/api/users')
async def create_user(request:Request):
 require_roles(request,'super_admin')
 body=await request.json();username=str(body.get('username') or '').strip()
 display=str(body.get('display_name') or '').strip();role=str(body.get('role') or 'view_only');password=str(body.get('password') or '')
 if CLOUD_ENABLED:
  if '@' not in username or len(username)>250:raise HTTPException(400,'Enter a valid email address.')
  if role not in ROLE_LABELS or len(password)<8 or not display:raise HTTPException(400,'Valid name, role, email and password (8+ chars) required')
  try:
   created=cloud.admin_create(username,password)
   auth_id=created.get('id') or created.get('user',{}).get('id')
   if not auth_id:raise CloudError('Supabase did not return new Auth user id')
   try:
    profile=cloud.upsert('attendpro_app_users',{'auth_id':auth_id,'email':username.lower(),
          'display_name':display,'role':role,'active':True},'auth_id')[0]
   except CloudError:
    cloud.admin_delete(auth_id)
    raise
  except CloudError as e:raise HTTPException(503,str(e)) from e
  return {'success':True,'user':{'id':profile['id'],'username':username,'display_name':display,'role':role,'active':True}}
 if not re.fullmatch(r'[A-Za-z0-9_.-]{3,40}',username):raise HTTPException(400,'Username must be 3–40 characters and contain only letters, numbers, dots, dashes or underscores.')
 if not display:raise HTTPException(400,'Display name required')
 if role not in ROLE_LABELS:raise HTTPException(400,'Invalid user role')
 if len(password)<8:raise HTTPException(400,'Password must contain at least 8 characters.')
 with connection() as db:
  try:cur=db.execute('INSERT INTO app_users(username,display_name,role,password_hash,active) VALUES(?,?,?,?,1)',(username,display,role,hash_password(password)))
  except sqlite3.IntegrityError:raise HTTPException(409,'This username already exists.')
  return {'success':True,'user':dict(db.execute('SELECT id,username,display_name,role,active,created_at FROM app_users WHERE id=?',(cur.lastrowid,)).fetchone())}

@app.put('/api/users/{user_id}')
async def update_user(user_id:int,request:Request):
 require_roles(request,'super_admin');body=await request.json();updates={}
 if CLOUD_ENABLED:
  u=cloud_or_503(lambda:cloud.one('attendpro_app_users',{'id':'eq.'+str(user_id)}))
  if not u:raise HTTPException(404,'User not found')
  for field in ('display_name','role','active'):
   if field in body:updates[field]=body[field]
  if updates.get('role') and updates['role'] not in ROLE_LABELS:raise HTTPException(400,'Invalid role')
  if 'display_name' in updates and not str(updates['display_name']).strip():raise HTTPException(400,'Display name required')
  if u['role']=='super_admin' and (updates.get('role') not in (None,'super_admin') or updates.get('active') is False):
   active_admins=cloud_or_503(lambda:cloud.rows('attendpro_app_users',{'role':'eq.super_admin','active':'eq.true'}))
   if len(active_admins)<=1:raise HTTPException(400,'At least one active Super Admin required')
  if body.get('password'):
   if len(str(body['password']))<8:raise HTTPException(400,'Password must be 8+ chars')
   cloud_or_503(lambda:cloud.admin_update(u['auth_id'],{'password':str(body['password'])}))
  if updates:
   updates['updated_at']=datetime.now(ZoneInfo('UTC')).isoformat()
   cloud_or_503(lambda:cloud.patch('attendpro_app_users',{'id':'eq.'+str(user_id)},updates))
  return {'success':True,'user':cloud_or_503(lambda:cloud.one('attendpro_app_users',{'id':'eq.'+str(user_id)}))}
 with connection() as db:
  row=db.execute('SELECT * FROM app_users WHERE id=?',(user_id,)).fetchone()
  if not row:raise HTTPException(404,'User not found')
  for key in ('display_name','role'):
   if key in body:
    value=str(body[key] or '').strip()
    if key=='display_name' and not value:raise HTTPException(400,'Display name required')
    if key=='role' and value not in ROLE_LABELS:raise HTTPException(400,'Invalid user role')
    updates[key]=value
  if 'active' in body:updates['active']=1 if body['active'] else 0
  if body.get('password'):
   if len(str(body['password']))<8:raise HTTPException(400,'Password must contain at least 8 characters.')
   updates['password_hash']=hash_password(str(body['password']))
  if row['role']=='super_admin' and (updates.get('role') not in (None,'super_admin') or updates.get('active')==0):
   remaining=db.execute("SELECT COUNT(*) FROM app_users WHERE role='super_admin' AND active=1 AND id!=?",(user_id,)).fetchone()[0]
   if remaining==0:raise HTTPException(400,'At least one active Super Admin is required.')
  if updates:db.execute('UPDATE app_users SET '+','.join(f'{k}=?' for k in updates)+',updated_at=CURRENT_TIMESTAMP WHERE id=?',list(updates.values())+[user_id])
  return {'success':True,'user':dict(db.execute('SELECT id,username,display_name,role,active,created_at FROM app_users WHERE id=?',(user_id,)).fetchone())}

@app.delete('/api/users/{user_id}')
def delete_user(user_id:int,request:Request):
 current=require_roles(request,'super_admin')
 if CLOUD_ENABLED:
  u=cloud_or_503(lambda:cloud.one('attendpro_app_users',{'id':'eq.'+str(user_id)}))
  if not u:raise HTTPException(404,'User not found')
  if str(current['auth_id'])==str(u['auth_id']):raise HTTPException(400,'Cannot delete your own account')
  if u['role']=='super_admin':
   admins=cloud_or_503(lambda:cloud.rows('attendpro_app_users',{'role':'eq.super_admin','active':'eq.true'}))
   if len(admins)<=1:raise HTTPException(400,'At least one active Super Admin required')
  cloud_or_503(lambda:cloud.admin_delete(u['auth_id']))
  return {'success':True}
 if current['id']==user_id:raise HTTPException(400,'Cannot delete current account')
 with connection() as db:
  row=db.execute('SELECT role FROM app_users WHERE id=?',(user_id,)).fetchone()
  if not row:raise HTTPException(404,'User not found')
  if row['role']=='super_admin' and db.execute("SELECT COUNT(*) FROM app_users WHERE role='super_admin' AND active=1 AND id!=?",(user_id,)).fetchone()[0]==0:
   raise HTTPException(400,'At least one active Super Admin is required.')
  db.execute('DELETE FROM app_users WHERE id=?',(user_id,))
 return {'success':True}

def run_access_sync(force=False,device_id=None):
    if not SYNC_LOCK.acquire(blocking=False):return {'success':False,'message':'Another database sync is already running'}
    try:
        with connection() as db:
            device_id=int(device_id or active_device_id(db) or 0)
            row=db.execute('SELECT * FROM devices WHERE id=?',(device_id,)).fetchone()
            if not row:return {'success':False,'message':'Device not found'}
            path=row['mdb_path'];office=setting(db,'office_start','09:00');grace=int(setting(db,'grace_minutes','15'))
            db.execute('UPDATE devices SET last_attempt=? WHERE id=?',(stamp(),device_id))
        try:
            with WRITE_LOCK:
                with connection() as db:
                    result=sync_access(db,path,office,grace,force=force,source_tag=f'mdb:{device_id}',signature_key=f'device_{device_id}_access_signature')
                    stats={'last_sync':stamp(),'last_error':None,'status':'online',
                           'last_fetched':int(result.get('scanned_punches',row['last_fetched'] or 0)),
                           'last_inserted':int(result.get('new_punches',row['last_inserted'] or 0))}
                    db.execute('UPDATE devices SET last_sync=?,last_error=NULL,status=?,last_fetched=?,last_inserted=? WHERE id=?',
                        (stats['last_sync'],stats['status'],stats['last_fetched'],stats['last_inserted'],device_id))
                    if active_device_id(db)==device_id:
                        aliases={'access_last_sync':stats['last_sync'],'access_last_error':'','access_status':'online',
                          'access_last_fetched':str(stats['last_fetched']),'access_last_inserted':str(stats['last_inserted'])}
                        for k,v in aliases.items():db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',(k,v))
            result['device_id']=device_id
            if result.get('success') and path:
                try:
                    trainee_sync=sync_pts_trainees_from_mdb(path)
                    result['trainee_sync']=trainee_sync
                    append_monitor_log('MDB female trainee roster sync', 'Success',
                        records=int(trainee_sync.get('candidate_count') or 0),
                        details=trainee_sync.get('message') or 'Female trainee roster synchronized.',
                        trigger='device_sync')
                except Exception as trainee_exc:
                    trainee_error=f'{type(trainee_exc).__name__}: {trainee_exc}'[:350]
                    result['trainee_sync']={'success':False,'message':trainee_error}
                    result['trainee_sync_warning']=trainee_error
                    append_monitor_log('MDB female trainee roster sync', 'Failed',
                        details=trainee_error, trigger='device_sync')
            if CLOUD_ENABLED and result.get('changed'):
                with connection() as db:
                    capture_original_from_daily(db)
                    mark_pending_sync(db)
                try:flush_pending_source_upload();result['cloud_synced']=True
                except CloudError as e:
                    result['cloud_synced']=False
                    result['cloud_warning']=str(e)[:250]
            if result.get('success'):
                auto_rule=apply_auto_biometric_exceptions(today_iso())
                result['automatic_biometric_rule']=auto_rule
            cloud_confirmed=(not CLOUD_ENABLED) or bool(result.get('cloud_synced')) or not result.get('changed')
            if redis_cache.enabled and result.get('success') and result.get('changed') and cloud_confirmed:
                redis_cache.invalidate_api_cache()
                cache_result=refresh_redis_snapshot()
                result['redis_cache_refreshed']=bool(cache_result.get('success'))
            elif result.get('changed') and CLOUD_ENABLED and not cloud_confirmed:
                result['redis_cache_refreshed']=False
                result['redis_cache_deferred']='Waiting for Supabase to confirm source upload.'
            return result
        except Exception as exc:
            msg=f'{type(exc).__name__}: {exc}'[:400]
            with connection() as db:
                db.execute("UPDATE devices SET status='error',last_error=? WHERE id=?",(msg,device_id))
                if active_device_id(db)==device_id:
                    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('access_status','error')")
                    db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('access_last_error',?)",(msg,))
            return {'success':False,'message':msg,'device_id':device_id}

    finally:SYNC_LOCK.release()


def save_scheduler_state(**values):
    with connection() as db:
        for key,value in values.items():
            if not key.startswith('scheduler_'):
                key='scheduler_'+key
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)',
                       (key, json.dumps(value,ensure_ascii=False,default=str) if isinstance(value,(dict,list)) else (str(value) if value is not None else '')))


def append_monitor_log(action, status, records=None, details='', trigger=''):
    """Keep a small local operational history for the Redis/Scheduler monitor.

    This log is diagnostic metadata only. It never stores credentials and never
    writes to the original biometric MDB or to attendance source rows.
    """
    item = {
        'time': stamp(),
        'action': str(action)[:140],
        'status': str(status)[:40],
        'records': records,
        'details': str(details or '')[:500],
        'trigger': str(trigger or '')[:40],
    }
    try:
        with WRITE_LOCK:
            with connection() as db:
                row = db.execute("SELECT value FROM settings WHERE key='monitor_activity_log'").fetchone()
                try:
                    history = json.loads(row['value']) if row and row['value'] else []
                except (TypeError, ValueError):
                    history = []
                if not isinstance(history, list):
                    history = []
                history.insert(0, item)
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('monitor_activity_log',?)",
                           (json.dumps(history[:100], ensure_ascii=False, default=str),))
    except Exception as exc:
        print('AttendPro monitor log warning:', str(exc)[:180])


def run_hourly_sync_cycle(force=False, trigger='scheduler'):
    '''Read enabled MDB devices, apply the safe discrepancy rule, then refresh Redis.

    The interval has a hard one-hour minimum. The original MDB is opened only by
    mdbtools read commands; all corrections are cloud/local overlays, never MDB writes.
    '''
    if not HOURLY_SCHEDULER_ENABLED:
        return {'success':False,'message':'Hourly scheduler is disabled in environment settings.'}
    if not HOURLY_JOB_LOCK.acquire(blocking=False):
        return {'success':False,'skipped':True,'message':'An hourly sync cycle is already running.'}
    token=secrets.token_urlsafe(24)
    distributed_lock=redis_cache.acquire_lock(SCHEDULER_LOCK_KEY,token,
        scheduler_lock_ttl_seconds()) if redis_cache.enabled else None
    if distributed_lock is False:
        HOURLY_JOB_LOCK.release()
        return {'success':False,'skipped':True,'message':'Another AttendPro worker owns the Redis scheduler lock.'}
    started=stamp()
    save_scheduler_state(last_started=started,last_error='',last_trigger=trigger)
    append_monitor_log('Scheduler started', 'Running', details='Hourly MDB sync cycle started.', trigger=trigger)
    device_results=[];warnings=[]
    try:
        if CLOUD_ENABLED:
            try:
                refresh_cloud_projection(force=True)
            except Exception as exc:
                warnings.append('Initial Supabase pull: '+str(exc)[:200])
        with connection() as db:
            devices=rows_as_dict(db.execute('''SELECT id,name,mdb_path,auto_sync,sync_interval,last_sync
                FROM devices WHERE mdb_path!='' ORDER BY id''').fetchall())
        checked=0
        for dev in devices:
            if not force and not bool(dev.get('auto_sync')):
                continue
            if not force and dev.get('last_sync'):
                try:
                    elapsed=(local_now()-datetime.fromisoformat(dev['last_sync'])).total_seconds()
                except (ValueError,TypeError):
                    elapsed=999999
                minimum=scheduler_interval_seconds()
                if elapsed < minimum:
                    device_results.append({'device_id':dev['id'],'name':dev['name'],'skipped':'minimum hourly interval not reached'})
                    continue
            checked+=1
            result=run_access_sync(False,int(dev['id']))
            device_result={'device_id':dev['id'],'name':dev['name'],
                           'success':bool(result.get('success')),
                           'changed':bool(result.get('changed')),
                           'new_punches':int(result.get('new_punches') or 0),
                           'cloud_synced':result.get('cloud_synced', (not CLOUD_ENABLED or not result.get('changed'))),
                           'trainee_sync':result.get('trainee_sync'),
                           'message':result.get('message') or result.get('cloud_warning') or result.get('trainee_sync_warning') or ''}
            device_results.append(device_result)
            trainee_sync_result=result.get('trainee_sync') or {}
            if trainee_sync_result and not trainee_sync_result.get('success'):
                warnings.append(f"{dev['name']}: trainee roster sync failed: {trainee_sync_result.get('message','unknown error')}")
            append_monitor_log(f"MDB read — {dev['name']}", 'Success' if result.get('success') else 'Failed',
                               records=int(result.get('new_punches') or 0),
                               details=result.get('message') or ('New punches: '+str(result.get('new_punches') or 0)),
                               trigger=trigger)
            if CLOUD_ENABLED and result.get('changed'):
                append_monitor_log(f"Supabase source sync — {dev['name']}",
                                   'Success' if result.get('cloud_synced') else 'Pending / Failed',
                                   records=int(result.get('new_punches') or 0),
                                   details=result.get('cloud_warning') or 'Source attendance changes are handled by the cloud projection.',
                                   trigger=trigger)
            if not result.get('success'):
                warnings.append(f"{dev['name']}: {result.get('message','MDB sync failed')}")
            if CLOUD_ENABLED and result.get('changed') and result.get('cloud_synced') is False:
                warnings.append(f"{dev['name']}: source upload to Supabase is pending: {result.get('cloud_warning','upload failed')}")

        auto_rule=apply_auto_biometric_exceptions(today_iso())
        if auto_rule.get('warnings'):
            warnings.extend(x.get('error','Automatic biometric rule warning') for x in auto_rule['warnings'])
        cloud_ready=True
        if CLOUD_ENABLED:
            try:
                refresh_cloud_projection(force=True)
                append_monitor_log('Supabase projection refresh', 'Success', details='Cloud projection refreshed before Redis snapshot.', trigger=trigger)
            except Exception as exc:
                cloud_ready=False
                warnings.append('Supabase refresh: '+str(exc)[:200])
                append_monitor_log('Supabase projection refresh', 'Failed', details=str(exc)[:400], trigger=trigger)
            if cloud_source_upload_pending():
                cloud_ready=False
                warnings.append('Supabase source upload is still pending; Redis refresh deferred.')
        if redis_cache.enabled and cloud_ready:
            cache_result=refresh_redis_snapshot()
        else:
            cache_result={'success':False,'reason':'Redis refresh deferred until source data is confirmed in Supabase' if CLOUD_ENABLED and not cloud_ready else 'Redis disabled'}
        append_monitor_log('Redis snapshot refresh', 'Success' if cache_result.get('success') else 'Skipped / Failed',
                           records=sum((cache_result.get('counts') or {}).values()) if cache_result.get('success') else None,
                           details=cache_result.get('reason') or 'Snapshot rebuilt from the current AttendPro read projection.',
                           trigger=trigger)
        if redis_cache.enabled and cloud_ready and not cache_result.get('success'):
            warnings.append('Redis refresh: '+str(cache_result.get('reason','failed')))
        finished=stamp()
        sync_failed=any(x.get('success') is False for x in device_results if 'success' in x)
        cloud_failed=any(x.get('cloud_synced') is False for x in device_results)
        trainee_failed=any(x.get('trainee_sync') and not x['trainee_sync'].get('success') for x in device_results)
        cache_failed=bool(redis_cache.enabled and cloud_ready and not cache_result.get('success'))
        summary={'success':not (sync_failed or cloud_failed or trainee_failed or not cloud_ready or cache_failed),
                 'trigger':trigger,'started_at':started,'finished_at':finished,
                 'interval_seconds':scheduler_interval_seconds(),'devices_checked':checked,
                 'device_results':device_results,'automatic_biometric_rule':auto_rule,
                 'redis_cache_refreshed':bool(cache_result.get('success')),
                 'redis_snapshot':cache_result.get('counts') or {},'warnings':warnings,
                 'original_mdb_write_enabled':False}
        save_scheduler_state(last_finished=finished,last_success=summary['success'],
                             last_error='; '.join(warnings)[:900],last_result=summary)
        append_monitor_log('Scheduler completed', 'Success' if summary['success'] else 'Warning / Failed',
                           records=sum((cache_result.get('counts') or {}).values()) if cache_result.get('success') else None,
                           details='; '.join(warnings)[:450] or 'MDB, Supabase and Redis cycle completed.',
                           trigger=trigger)
        return summary
    except Exception as exc:
        finished=stamp()
        error=f'{type(exc).__name__}: {exc}'[:900]
        save_scheduler_state(last_finished=finished,last_success=False,last_error=error,
                             last_result={'success':False,'trigger':trigger,'error':error,
                                          'original_mdb_write_enabled':False})
        append_monitor_log('Scheduler failed', 'Failed', details=error, trigger=trigger)
        return {'success':False,'message':error}
    finally:
        if distributed_lock is True:
            redis_cache.release_lock(SCHEDULER_LOCK_KEY,token)
        HOURLY_JOB_LOCK.release()


async def hourly_scheduler_loop():
    interval=scheduler_interval_seconds()
    while True:
        with connection() as db:
            last=db.execute("SELECT value FROM settings WHERE key='scheduler_last_finished'").fetchone()
        delay=interval
        if last and last[0]:
            try:
                elapsed=(local_now()-datetime.fromisoformat(last[0])).total_seconds()
                delay=max(0,interval-elapsed)
            except (ValueError,TypeError):
                delay=interval
        next_run=local_now()+timedelta(seconds=delay)
        save_scheduler_state(next_run=next_run.isoformat(timespec='seconds'))
        if delay:
            try:
                await asyncio.wait_for(SCHEDULER_WAKE_EVENT.wait(),timeout=delay)
                SCHEDULER_WAKE_EVENT.clear()
                continue
            except asyncio.TimeoutError:
                pass
        try:
            await asyncio.to_thread(run_hourly_sync_cycle,False,'scheduler')
        except Exception as exc:
            print('Hourly scheduler warning:',str(exc)[:250])

@app.post('/api/database/test')
async def test_database(request:Request):
    require_roles(request,'super_admin')
    with connection() as db:ident=active_device_id(db)
    return await test_device(ident)

@app.post('/api/database/sync')
async def sync_database(request:Request,force:bool=True):
    require_roles(request,'super_admin')
    with connection() as db:ident=active_device_id(db)
    return await asyncio.to_thread(run_access_sync,force,ident)

@app.get('/api/database/status')
def database_status(request:Request):
    require_roles(request,'supervisor','super_admin')
    with connection() as db:
        ident=active_device_id(db)
        return {'database':device_status(db,ident),'path':setting(db,'access_path'),
            'poll_interval_seconds':int(setting(db,'access_interval','90')),'devices':all_devices(db)}

@app.post('/api/biometric/adms-push')
async def adms_push(request:Request):
 """ZKTeco ADMS real-time push: local server forwards punches here."""
 secret=os.environ.get('ADMS_PUSH_SECRET','').strip()
 if secret:
  provided=request.headers.get('x-adms-secret','')
  if not hmac.compare_digest(secret.encode(),provided.encode()):
   raise HTTPException(401,'Invalid ADMS push secret')
 body=await request.json()
 sn=str(body.get('sn') or 'adms')
 punches=body.get('punches') or []
 employees_in=body.get('employees') or []
 device_ip=str(body.get('device_ip') or '').strip()
 source_tag=f'adms:{sn}'
 if not isinstance(punches,list) or not isinstance(employees_in,list):
  raise HTTPException(400,'punches and employees must be arrays')
 people=0;new_punches=0;updated_days=set()
 with WRITE_LOCK:
  with connection() as db:
   office_start=setting(db,'office_start','09:00')
   grace=int(setting(db,'grace_minutes','15'))
   for emp in employees_in:
    pin=str(emp.get('pin') or '').strip()
    if not pin:continue
    name=str(emp.get('name') or '').strip() or f'User {pin}'
    dept=str(emp.get('department') or 'Unassigned').strip() or 'Unassigned'
    existing=db.execute('SELECT id FROM employees WHERE device_user_id=?',(pin,)).fetchone()
    if existing:
     db.execute("UPDATE employees SET name=CASE WHEN name='' OR name LIKE 'User %' THEN ? ELSE name END,updated_at=CURRENT_TIMESTAMP WHERE id=?",(name,existing['id']))
    else:
     db.execute('INSERT OR IGNORE INTO employees(device_user_id,source_userid,badge_number,name,department) VALUES(?,?,?,?,?)',(pin,pin,pin,name,dept))
    people+=1
   for p in punches:
    pin=str(p.get('pin') or '').strip()
    punch_time=str(p.get('punch_time') or '').strip()
    if not pin or not punch_time:continue
    status_num=p.get('status',0)
    kind={0:'IN',1:'OUT'}.get(status_num,'CHECK')
    emp=db.execute('SELECT id FROM employees WHERE device_user_id=? OR badge_number=?',(pin,pin)).fetchone()
    if not emp:
     db.execute('INSERT OR IGNORE INTO employees(device_user_id,source_userid,badge_number,name,department,active) VALUES(?,?,?,?,?,1)',(pin,pin,pin,f'User {pin}','Unassigned'))
     emp=db.execute('SELECT id FROM employees WHERE device_user_id=?',(pin,)).fetchone()
    eid=emp['id'] if emp else None
    try:
     r=db.execute('INSERT OR IGNORE INTO punches(employee_id,device_user_id,happened_at,kind,source,raw_status) VALUES(?,?,?,?,?,?)',(eid,pin,punch_time,kind,source_tag,str(status_num)))
     if r.rowcount:
      new_punches+=1
      if eid:updated_days.add((eid,punch_time[:10]))
    except Exception:pass
   for eid,day in updated_days:
    prior=db.execute('SELECT source FROM daily WHERE employee_id=? AND work_date=?',(eid,day)).fetchone()
    if prior and prior[0]=='local_edit':continue
    records=db.execute("SELECT happened_at,kind FROM punches WHERE employee_id=? AND source LIKE 'adms:%' AND substr(happened_at,1,10)=? ORDER BY happened_at",(eid,day)).fetchall()
    if not records:continue
    ins=[r[0] for r in records if r[1]=='IN']
    outs=[r[0] for r in records if r[1]=='OUT']
    first=ins[0] if ins else (records[0][0] if not outs else None)
    # ADMS devices only record IN punches; use last IN as estimated clock_out
    last=outs[-1] if outs else (ins[-1] if ins else None)
    start_dt=datetime.fromisoformat(first) if first else None
    end_dt=datetime.fromisoformat(last) if last else None
    work=int((end_dt-start_dt).total_seconds()//60) if start_dt and end_dt and end_dt>start_dt else None
    try:
     due_start=datetime.strptime(office_start,'%H:%M').time()
     due=datetime.combine(date.fromisoformat(day),due_start)+timedelta(minutes=grace)
     late=int((start_dt-due).total_seconds()//60) if start_dt and start_dt>due else 0
    except Exception:late=0
    status_str='late' if late>0 else 'present'
    db.execute('''INSERT INTO daily(employee_id,work_date,status,clock_in,clock_out,late_minutes,work_minutes,shift,source)
     VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(employee_id,work_date) DO UPDATE SET
     status=excluded.status,clock_in=excluded.clock_in,clock_out=excluded.clock_out,
     late_minutes=excluded.late_minutes,work_minutes=excluded.work_minutes,
     source=excluded.source,updated_at=CURRENT_TIMESTAMP''',
     (eid,day,status_str,first[11:16] if first else None,last[11:16] if last else None,late,work,office_start,source_tag))
   db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES ('last_adms_push',?)",(stamp(),))
   # Auto-configure device: match by IP or adms_sn, mark online
   dev=None
   if device_ip:dev=db.execute("SELECT id FROM devices WHERE device_ip=?",(device_ip,)).fetchone()
   if not dev:dev=db.execute("SELECT id FROM devices WHERE adms_sn=?",(sn,)).fetchone()
   if not dev:dev=db.execute("SELECT id FROM devices WHERE adms_sn='' OR adms_sn IS NULL ORDER BY id LIMIT 1").fetchone()
   if dev:
    # Don't stamp this SN onto the device if another device already owns it
    # (prevents duplicate-SN devices from flip-flopping the owner on each push)
    sn_owner=db.execute("SELECT id FROM devices WHERE adms_sn=? AND id!=?",(sn,dev['id'])).fetchone()
    if sn_owner:
     db.execute("UPDATE devices SET status='online',last_sync=? WHERE id=?",(stamp(),dev['id']))
    else:
     db.execute("UPDATE devices SET adms_sn=?,status='online',last_sync=? WHERE id=?",(sn,stamp(),dev['id']))
 return {'success':True,'sn':sn,'employees_seen':people,'new_punches':new_punches,'updated_days':len(updated_days)}

@app.post('/api/employees/cleanup-dummy')
async def cleanup_dummy_employees(request:Request):
 """Deactivate manually-created dummy employees that have zero punches.
 Accepts optional JSON: {"designations": ["sdsds","TW"]} to target specific designations.
 Falls back to auto-detecting short nonsense designations."""
 require_roles(request,'super_admin')
 import re as _re
 try: body=await request.json()
 except Exception: body={}
 explicit_designations=[str(d).strip() for d in (body.get('designations') or []) if str(d).strip()]
 def is_dummy_auto(val):
  v=str(val or '').strip()
  if not v or v.lower() in ('staff','trainee','general','absent','active','admin','unassigned'):return False
  return bool(_re.fullmatch(r'[a-zA-Z0-9]{2,8}',v))
 with WRITE_LOCK:
  with connection() as db:
   rows=rows_as_dict(db.execute("SELECT id,name,designation,department FROM employees WHERE active=1 AND device_user_id LIKE 'manual-%'").fetchall())
   deleted=[]
   for r in rows:
    desig=str(r.get('designation') or '').strip()
    target=(desig in explicit_designations) if explicit_designations else is_dummy_auto(desig)
    if not target:continue
    punch_count=db.execute('SELECT COUNT(*) FROM punches WHERE employee_id=?',(r['id'],)).fetchone()[0]
    if punch_count==0:
     db.execute('UPDATE employees SET active=0 WHERE id=?',(r['id'],))
     deleted.append({'id':r['id'],'name':r['name'],'designation':desig})
 return {'success':True,'deleted':len(deleted),'employees':deleted,
         'message':f"Removed {len(deleted)} dummy test employee(s) with no attendance data."}

if __name__=='__main__':
 import uvicorn
 uvicorn.run('app:app',host='127.0.0.1',port=8000,reload=False)
