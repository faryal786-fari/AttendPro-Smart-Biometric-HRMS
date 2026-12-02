"""Regression tests for dashboard filters, OSD overlays, View Only limits and PTS workflows."""
import os
import tempfile
from datetime import date, timedelta
from pathlib import Path

from fastapi.testclient import TestClient


def _app(tmp_path, monkeypatch):
    monkeypatch.setenv("ATTENDANCE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SUPABASE_ENABLED", "false")
    import importlib
    import app
    mod = importlib.reload(app)
    mod.CLOUD_ENABLED = False
    mod.init_db()
    return mod


def _login(client):
    response = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"})
    assert response.status_code == 200, response.text


def _staff(mod, ident, badge, name, shift):
    with mod.connection() as db:
        db.execute(
            """INSERT INTO employees(id,device_user_id,source_userid,badge_number,name,department,
               active,designation,shift) VALUES(?,?,?,?,?,?,1,'Officer',?)""",
            (ident, badge, badge, badge, name, "Training", shift),
        )


def _record(mod, table, columns, values):
    with mod.connection() as db:
        db.execute(f"INSERT INTO {table}({columns}) VALUES({','.join('?' for _ in values)})", values)


def test_staff_dashboard_shift_filters_and_osd_overrides(tmp_path, monkeypatch):
    mod = _app(tmp_path, monkeypatch)
    day = mod.today_iso()
    future = (date.fromisoformat(day) + timedelta(days=10)).isoformat()
    _staff(mod, 91001, "TEST-M-01", "Morning Present", "Morning")
    _staff(mod, 91002, "TEST-M-02", "Morning OSD", "Morning")
    _staff(mod, 91003, "TEST-G-01", "General OSD Permanent", "General")
    _staff(mod, 91004, "TEST-G-02", "General Medical", "General")
    for ident, shift in [(91001, "08:00"), (91002, "08:00"), (91003, "09:00"), (91004, "09:00")]:
        state = "present" if ident == 91001 else "absent"
        _record(mod, "daily", "employee_id,work_date,status,shift,source", (ident, day, state, shift, "test"))
    for badge, name, shift, osd_type in [
        ("TEST-M-02", "Morning OSD", "Morning", "temporary"),
        ("TEST-G-01", "General OSD Permanent", "General", "permanent"),
    ]:
        _record(mod, "pts_osd_records",
                "person_type,person_id,person_name,staff_category,staff_branch,start_at,end_at,reason,duty_place,status,created_by,osd_type",
                ("staff", badge, name, "Officer", "Training", day+"T00:00:00+05:00",
                 future+"T23:59:00+05:00", "Official duty", "Lahore", "approved", "test", osd_type))
    _record(mod, "pts_leave_records",
            "person_type,person_id,person_name,staff_category,staff_branch,leave_type,start_at,end_at,reason,status,created_by",
            ("staff", "TEST-G-02", "General Medical", "Officer", "Training", "Medical Leave",
             day+"T00:00:00+05:00", future+"T23:59:00+05:00", "Medical leave", "approved", "test"))

    client = TestClient(mod.app)
    with client:
        _login(client)
        morning = client.get("/api/dashboard", params={"date": day, "shift": "Morning"})
        assert morning.status_code == 200, morning.text
        mm = morning.json()["metrics"]
        assert (mm["total"], mm["present"], mm["absent"], mm["osd"], mm["osd_permanent"]) == (2, 2, 0, 1, 0)

        general = client.get("/api/dashboard", params={"date": day, "shift": "General"})
        assert general.status_code == 200, general.text
        gm = general.json()["metrics"]
        assert (gm["total"], gm["present"], gm["absent"], gm["on_leave"]) == (2, 1, 0, 1)
        assert gm["osd_permanent"] == 1 and gm["medical_leave"] == 1


def test_osd_temporary_and_permanent_lists_are_separate(tmp_path, monkeypatch):
    mod = _app(tmp_path, monkeypatch)
    day = mod.today_iso()
    client = TestClient(mod.app)
    with client:
        _login(client)
        for kind, person_id, name in [
            ("osd", "ST-100", "Temporary Officer"),
            ("osd_permanent", "ST-101", "Permanent Officer"),
        ]:
            response = client.post("/api/pts/records", json={
                "record_type": kind, "person_type": "staff", "person_id": person_id, "person_name": name,
                "start_at": day+"T08:00:00+05:00",
                "end_at": day+"T18:00:00+05:00" if kind == "osd" else "",
                "reason": "Official duty", "status": "approved",
            })
            assert response.status_code == 200, response.text
        temporary = client.get("/api/pts/records", params={"record_type": "osd", "person_type": "staff"})
        permanent = client.get("/api/pts/records", params={"record_type": "osd_permanent", "person_type": "staff"})
        assert temporary.json()["total"] == 1
        assert permanent.json()["total"] == 1
        assert permanent.json()["items"][0]["osd_type"] == "permanent"


def test_view_only_can_read_all_business_data_and_reports_but_cannot_write_or_open_admin_apis(tmp_path, monkeypatch):
    mod = _app(tmp_path, monkeypatch)
    with mod.connection() as db:
        db.execute("INSERT INTO app_users(username,display_name,role,password_hash,active) VALUES(?,?,?,?,1)",
                   ("observer", "Observer", "view_only", mod.hash_password("securepass123")))
    admin = TestClient(mod.app)
    observer = TestClient(mod.app)
    with admin, observer:
        _login(admin)
        day = mod.yesterday_iso()
        today = mod.today_iso()
        published = admin.post("/api/pts/leave-announcements", json={
            "title": "View Only Announcement", "message": "This notice is visible to observers.",
            "start_date": day, "end_date": today, "audience": "all",
        })
        assert published.status_code == 200
        assert observer.post("/api/auth/login", json={"username": "observer", "password": "securepass123"}).status_code == 200
        # A second login POST with an existing View Only cookie must not be blocked;
        # this is how the same browser can switch to a Supervisor/Super Admin account.
        assert observer.post("/api/auth/login", json={"username": "observer", "password": "securepass123"}).status_code == 200
        view = observer.get("/api/view-only/dashboard")
        assert view.status_code == 200 and view.json()["date"] == day
        assert set(view.json()["metrics"]) == {"total_staff", "osd", "osd_permanent", "medical_leave", "shift_duty", "duty_rest"}
        assert view.json()["announcements"][0]["title"] == "View Only Announcement"
        assert observer.get("/api/pts/leave-announcements").status_code == 200
        assert observer.get("/api/dashboard", params={"date": today}).status_code == 200
        assert observer.get("/api/attendance", params={"date": today}).status_code == 200
        assert observer.get("/api/attendance", params={"date": day}).status_code == 200
        assert observer.get("/api/attendance/history", params={"from": day, "to": today}).status_code == 200
        assert observer.get("/api/employees").status_code == 200
        assert observer.get("/api/employee/999999").status_code == 404
        assert observer.get("/api/imports").status_code == 200
        assert observer.get("/api/export", params={"date": day}).status_code == 200
        assert observer.get("/api/pts/trainees").status_code == 200
        assert observer.get("/api/pts/attendance", params={"date": today, "shift": "Morning"}).status_code == 200
        assert observer.get("/api/pts/records", params={"record_type": "leave", "person_type": "staff"}).status_code == 200
        trainee_view = observer.get("/api/pts/dashboard", params={"date": today, "shift": "Morning"})
        assert trainee_view.status_code == 200, trainee_view.text
        assert trainee_view.json()["date"] == today
        assert observer.get("/api/pts/attendance/history", params={"from_date": day, "to_date": today}).status_code == 200
        assert observer.get("/api/discrepancies").status_code == 200
        assert observer.get("/api/users").status_code == 403
        assert observer.get("/api/settings").status_code == 403
        assert observer.get("/api/pts/dashboard", params={"date": "2099-01-01", "shift": "Morning"}).status_code == 403
        assert observer.post("/api/pts/leave-announcements", json={"title": "No", "start_date": day, "end_date": day}).status_code == 403
        assert observer.post("/api/pts/admin/remove-demo-course").status_code == 403
        report = observer.post("/api/reports/excel", json={"from": day, "to": today, "rows": []})
        assert report.status_code == 200, report.text
        assert "spreadsheetml" in report.headers.get("content-type", "")



def test_view_only_dashboard_exposes_date_and_shift_aware_branch_analytics(tmp_path, monkeypatch):
    mod = _app(tmp_path, monkeypatch)
    day = mod.yesterday_iso()
    with mod.connection() as db:
        db.execute("INSERT INTO employees(id,device_user_id,source_userid,badge_number,name,department,active,designation,shift) VALUES(?,?,?,?,?,?,1,'Officer','Morning')",
                   (92001, 'vo-1', 'vo-1', 'VO-001', 'View Only Present', 'North Branch'))
        db.execute("INSERT INTO employees(id,device_user_id,source_userid,badge_number,name,department,active,designation,shift) VALUES(?,?,?,?,?,?,1,'Officer','Evening')",
                   (92002, 'vo-2', 'vo-2', 'VO-002', 'View Only Late', 'South Branch'))
        db.execute("INSERT INTO employees(id,device_user_id,source_userid,badge_number,name,department,active,designation,shift) VALUES(?,?,?,?,?,?,1,'Officer','Morning')",
                   (92003, 'vo-3', 'vo-3', 'VO-003', 'View Only Absent', 'North Branch'))
        db.execute("INSERT INTO daily(employee_id,work_date,status,clock_in,clock_out,shift,source) VALUES(?,?,?,?,?,?,?)",
                   (92001, day, 'present', '08:02', '17:00', 'Morning', 'test'))
        db.execute("INSERT INTO daily(employee_id,work_date,status,clock_in,clock_out,shift,source) VALUES(?,?,?,?,?,?,?)",
                   (92002, day, 'late', '09:22', '18:00', 'Evening', 'test'))
        db.execute("INSERT INTO daily(employee_id,work_date,status,clock_in,clock_out,shift,source) VALUES(?,?,?,?,?,?,?)",
                   (92003, day, 'absent', '', '', 'Morning', 'test'))
    with mod.connection() as db:
        db.execute("INSERT INTO app_users(username,display_name,role,password_hash,active) VALUES(?,?,?,?,1)",
                   ("observer", "Observer", "view_only", mod.hash_password("securepass123")))
    client = TestClient(mod.app)
    with client:
        response = client.post('/api/auth/login', json={"username":"observer", "password":"securepass123"})
        assert response.status_code == 200, response.text
        result = client.get('/api/view-only/dashboard')
        assert result.status_code == 200, result.text
        payload = result.json()
        assert payload['date'] == day
        assert payload['metrics']['total_staff'] == 3
        assert payload['attendance_metrics']['late'] == 1
        assert payload['attendance_metrics']['absent'] == 1
        assert payload['distribution']['present'] == 1
        assert payload['distribution']['late'] == 1
        assert payload['distribution']['absent'] == 1
        assert {x['branch'] for x in payload['branch_summary']} == {'North Branch', 'South Branch'}
        assert sum(x['total'] for x in payload['branch_summary']) == 3
        assert {x['shift'] for x in payload['shift_summary']} == {'Morning', 'Evening'}
        assert payload['category_summary'][0]['category']=='Officer'
        assert payload['category_summary'][0]['total']==3
        assert payload['checkin_hours'] == [{'hour':'08','count':1},{'hour':'09','count':1}]
        assert client.get('/api/employees').status_code == 200
        trainee_view=client.get('/api/pts/dashboard',params={'date':day,'shift':'Morning'})
        assert trainee_view.status_code == 200, trainee_view.text
        assert trainee_view.json()['date']==day
        assert client.get('/api/pts/dashboard',params={'date':mod.today_iso(),'shift':'Morning'}).status_code==200
        assert client.get('/api/pts/dashboard',params={'date':'2099-01-01','shift':'Morning'}).status_code==403
        assert client.get('/api/discrepancies').status_code==200
        assert client.post('/api/attendance/edit', json={}).status_code in (403, 404, 405)

def test_leave_announcement_and_holiday_management(tmp_path, monkeypatch):
    mod = _app(tmp_path, monkeypatch)
    day = mod.today_iso()
    client = TestClient(mod.app)
    with client:
        _login(client)
        announcement = client.post("/api/pts/leave-announcements", json={
            "title": "Institutional Leave", "message": "Training is suspended.",
            "start_date": day, "end_date": day, "audience": "all",
        })
        assert announcement.status_code == 200, announcement.text
        assert client.get("/api/pts/leave-announcements").json()["total"] == 1
        holiday = client.post("/api/pts/holidays", json={
            "title": "Demo Holiday", "holiday_date": day, "category": "Institutional",
            "description": "Testing only",
        })
        assert holiday.status_code == 200, holiday.text
        assert client.get("/api/pts/holidays").json()["total"] == 1


def test_trainee_dashboard_distribution_live_rows_and_history_report(tmp_path, monkeypatch):
    mod = _app(tmp_path, monkeypatch)
    day = mod.today_iso()
    client = TestClient(mod.app)
    with client:
        _login(client)
        created = client.post("/api/pts/trainees", json={
            "employee_no": "DEMO-OUT-01", "name": "Outdoor Leave Trainee",
            "course_name": "Demo Course", "platoon": "1", "status": "active",
        })
        assert created.status_code == 200, created.text
        trainee_id = created.json()["item"]["id"]
        saved = client.post("/api/pts/attendance", json={
            "trainee_id": trainee_id, "attendance_date": day, "shift": "Morning",
            "status": "outdoor_leave",
        })
        assert saved.status_code == 200, saved.text
        dashboard = client.get("/api/pts/dashboard", params={"date": day, "shift": "Morning"})
        assert dashboard.status_code == 200, dashboard.text
        result = dashboard.json()
        assert result["status_distribution"]["leave"] == 1
        assert result["attendance_rows"][0]["status"] == "outdoor_leave"
        history = client.get("/api/pts/attendance/history", params={"from_date": day, "to_date": day})
        assert history.status_code == 200 and history.json()["total"] == 1


def test_frontend_has_requested_dashboard_and_directory_controls():
    root = Path(__file__).resolve().parents[1]
    html = (root / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (root / "frontend" / "src" / "js" / "attendpro-app.js").read_text(encoding="utf-8")
    assert 'id="staffDashboardDate"' in html and 'id="staffDashboardShift"' in html
    assert 'id="ptsStatusDistribution"' in html and 'id="ptsRecentActivityTbody"' in html
    assert 'id="liveTraineeView"' in html and 'id="ptsLiveTbody"' in html
    assert 'id="ptsStaffOsdPermanentTbody"' in html and 'id="ptsTraineeReportPanel"' in html
    assert 'id="viewOnlyDashboard"' in html and 'id="viewOnlyAttendanceTbody"' in html
    assert '<select id="newEmpDept"' in html and '<select id="newEmpShift"' in html
    assert "openDashboardDiscrepancies('missing_check_in')" in html
    assert "loadPtsLiveAttendance" in js and "loadTraineeReport" in js
    assert "openDiscrepancyPunchEditor" in js and "pendingRealReload" in js


def test_super_admin_can_remove_only_exact_sdsd_dummy_course_and_linked_attendance(tmp_path, monkeypatch):
    mod = _app(tmp_path, monkeypatch)
    client = TestClient(mod.app)
    with client:
        _login(client)
        real = client.post('/api/pts/trainees', json={
            'employee_no':'REAL-01','name':'Real Trainee','course_name':'Recruit Course 1st','platoon':'1','status':'active'
        })
        dummy = client.post('/api/pts/trainees', json={
            'employee_no':'DUMMY-01','name':'Dummy Trainee','course_name':'sd sd','platoon':'1','status':'active'
        })
        assert real.status_code==200 and dummy.status_code==200
        dummy_id=dummy.json()['item']['id']
        attendance=client.post('/api/pts/attendance',json={
            'trainee_id':dummy_id,'attendance_date':mod.yesterday_iso(),'shift':'Morning','status':'present'
        })
        assert attendance.status_code==200
        dashboard=client.get('/api/pts/dashboard',params={'date':mod.yesterday_iso(),'shift':'Morning'}).json()
        assert dashboard['metrics']['total_enrolled']==1
        assert dashboard['demo_course_count']==1
        assert [x['course'] for x in dashboard['course_wise']]==['Recruit Course 1st']
        cleaned=client.post('/api/pts/admin/remove-demo-course')
        assert cleaned.status_code==200,cleaned.text
        assert cleaned.json()['deleted_trainees']==1
        assert cleaned.json()['deleted_attendance_records']==1
        listed=client.get('/api/pts/trainees')
        assert listed.status_code==200
        assert [x['employee_no'] for x in listed.json()['items']]==['REAL-01']


def test_view_only_can_read_only_previous_day_trainee_dashboard(tmp_path, monkeypatch):
    mod=_app(tmp_path,monkeypatch)
    day=mod.yesterday_iso();today=mod.today_iso()
    with mod.connection() as db:
        db.execute("INSERT INTO pts_trainees(employee_no,name,course_name,platoon,status) VALUES(?,?,?,?,?)",
                   ('VO-TR-01','View Trainee','Recruit Course 1st','2','active'))
        trainee_id=db.execute("SELECT id FROM pts_trainees WHERE employee_no='VO-TR-01'").fetchone()[0]
        db.execute("INSERT INTO pts_trainee_attendance(trainee_id,attendance_date,shift,status) VALUES(?,?,?,?)",
                   (trainee_id,day,'Morning','present'))
        db.execute("INSERT INTO app_users(username,display_name,role,password_hash,active) VALUES(?,?,?,?,1)",
                   ('observer','Observer','view_only',mod.hash_password('securepass123')))
    client=TestClient(mod.app)
    with client:
        assert client.post('/api/auth/login',json={'username':'observer','password':'securepass123'}).status_code==200
        result=client.get('/api/pts/dashboard',params={'date':day,'shift':'Morning'})
        assert result.status_code==200,result.text
        payload=result.json()
        assert payload['metrics']['total_enrolled']==1
        assert payload['course_wise'][0]['course']=='Recruit Course 1st'
        assert payload['attendance_rows'][0]['employee_no']=='VO-TR-01'
        assert client.get('/api/pts/dashboard',params={'date':today,'shift':'Morning'}).status_code==200
        assert client.get('/api/pts/trainees').status_code==200
        assert client.get('/api/pts/attendance',params={'date':today,'shift':'Morning'}).status_code==200
        assert client.post('/api/pts/admin/remove-demo-course').status_code==403
