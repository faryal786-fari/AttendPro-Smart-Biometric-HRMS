"""Static regression checks for the user's specifically requested UI changes."""
from pathlib import Path
from bs4 import BeautifulSoup
ROOT=Path(__file__).resolve().parents[1]
HTML=(ROOT/'frontend'/'index.html').read_text()
JS=(ROOT/'frontend'/'src'/'js'/'attendpro-app.js').read_text()

def test_employee_directory_matches_original_table_and_view_modal():
    doc=BeautifulSoup(HTML,'html.parser')
    screen=doc.find(id='screen-employees')
    assert screen is not None
    assert screen.find(id='empTbody') is not None
    headers=[x.get_text(' ',strip=True) for x in screen.select('table thead th')]
    assert len(headers)==8
    assert 'Employee ID' in headers[1] and headers[2].startswith('Name')
    assert any(x.startswith('Branch / Posting Place') for x in headers) and 'Actions' in headers
    assert doc.find(id='empModal') is not None

def test_chart_is_larger():
    doc=BeautifulSoup(HTML,'html.parser')
    svg=doc.select_one('#screen-dashboard .donut-wrap svg')
    assert int(svg['width'])>=220 and int(svg['height'])>=220
    assert svg['viewbox']=='0 0 110 110'

def test_employee_view_modal_and_flat_attendance_records():
    assert 'function openEmployeeFromList(dbId)' in JS
    assert 'employeeSortKey=\'name\'' in JS
    assert 'openEmpModal(e)' in JS
    # final override is flat, not the old expandable attendance prototype
    final=JS[JS.rindex('async function renderRecords() {'):JS.rindex('function openAttendanceEditorByKey')]
    assert 'toggleRecordDetails' not in final
    assert 'record-detail-row' not in final

def test_backend_hooks_are_retained():
    for endpoint in ['/api/employee/','/api/employees','/api/attendance/history','/api/devices/']:
        assert endpoint in JS


def test_alphabetical_name_search_and_profile_fields():
    assert "employeeSortKey='name'" in JS
    assert "displayEmployeeName(e.name)" in JS and "sortValue(a).localeCompare(sortValue(b)" in JS
    assert 'function onEmployeeSearch()' in JS
    assert 'function clearEmployeeFilters()' in JS
    assert 'emp-profile-fields' in JS
    assert 'openEmployeeFromList' in JS[JS.rindex('function renderEmployees()'):]

def test_half_screen_sidebar_limit_and_same_backend():
    assert 'window.innerWidth*0.5' in JS
    assert 'function toggleSidebar()' in JS
    assert 'function initSidebarResizer()' in JS
    assert '/api/database/sync' in JS


def test_name_display_uses_non_destructive_rank_cleanup():
    assert 'function displayEmployeeName(sourceName)' in JS
    assert 'original database name:' not in JS
    assert 'displayEmployeeName(e.name)' in JS
    assert 'displayEmployeeName(e.name)' in JS


def test_attendance_records_has_no_absent_column_but_keeps_absent_status():
    doc=BeautifulSoup(HTML,'html.parser')
    record=doc.find(id='screen-records')
    headings=[x.get_text(' ',strip=True) for x in record.select('table thead th')]
    assert headings==['AC-No.','Name','Date','Timetable','Clock In','Clock Out','Branch','Status','Action']
    final=JS[JS.rindex('async function renderRecords() {'):JS.rindex('function openAttendanceEditorByKey')]
    assert "<td>${escapeHtml(r.absent||'')}</td>" not in final
    assert "<td>${escapeHtml(r.dept)}</td>" in final
    assert 'colspan="9"' in final
    assert '<option value="Absent">Absent</option>' in str(record)

def test_names_only_not_source_service_numbers_in_profile_title():
    final=JS[JS.rindex('function displayEmployeeName(sourceName) {'):JS.rindex('function clearEmployeeFilters() {')]
    assert 'return name || source' in final
    title=JS[JS.rindex('function employeeProfileHTML(e,data)'):JS.rindex('function openEmployeeModalById(id)')]
    assert 'displayEmployeeName(e.name)' in title
    assert 'original database name:' not in title
    assert 'Full Name' in title
    assert 'AC-No.' in title  # identifiers remain available in expanded DETAILS only

def test_discrepancy_sidebar_and_review_page():
    doc=BeautifulSoup(HTML,'html.parser')
    assert doc.find(id='screen-discrepancies') is not None
    assert doc.find(id='discTbody') is not None
    assert doc.find(id='discrepancyModal') is not None
    assert any('Discrepancies' in x.get_text(' ',strip=True) for x in doc.select('.sb-nav .nav-item'))
    assert '/api/discrepancies/resolve' in JS
    assert '/api/discrepancies/biometric-status' in JS


def test_redis_monitor_defines_cloud_enabled_before_rendering_details():
    start=JS.index('function renderRedisMonitor(cache,scheduler,cloud,logs,apiErrors={}){')
    end=JS.index('\nasync function refreshRedisCache()', start)
    monitor=JS[start:end]
    assert 'const cloudIsEnabled=monitorBool(cloud.enabled);' in monitor
    assert 'cloudEnabled?' not in monitor
    assert 'Promise.allSettled' in JS
    assert 'window.ATTENDPRO_BUILD = "2026-12-02-viewonly-full-readonly-v1"' in JS


def test_view_only_dashboard_has_clickable_read_only_analytics_and_branch_labels():
    doc = BeautifulSoup(HTML, 'html.parser')
    dashboard = doc.find(id='viewOnlyDashboard')
    assert dashboard is not None
    for element_id in (
        'viewOnlyStatusDonut', 'viewOnlyBranchChart', 'viewOnlyShiftChart',
        'viewOnlyHourlyChart', 'viewOnlyAttendanceTbody', 'viewOnlyDetailModal',
        'viewOnlySearch', 'viewOnlyBranchFilter',
    ):
        assert doc.find(id=element_id) is not None
    assert 'openViewOnlyDetail' in JS
    assert 'renderViewOnlyCharts' in JS
    assert "currentUser?.role!=='view_only'" in JS
    assert "String(e.dept||'').toLowerCase().includes(search)" in JS
    assert 'Branch-wise Attendance' in HTML
    assert 'Department-wise Attendance' not in HTML


def test_staff_trainee_branch_and_view_only_dashboard_visual_contract():
    root=Path(__file__).resolve().parents[1]
    html=(root/'frontend'/'index.html').read_text(encoding='utf-8')
    js=(root/'frontend'/'src'/'js'/'attendpro-app.js').read_text(encoding='utf-8')
    for marker in ('staffBranchDonutGrid','staffCategoryDonutGrid','staffRankStrength',
                   'ptsCourseDonutGrid','viewOnlyTraineeDashboard','viewOnlyTraineeCourseDonuts',
                   'viewOnlyBranchDonutGrid','dashboardChartDetailModal'):
        assert marker in html
    for marker in ('renderDashboardDonutCards','renderStaffDashboardAnalytics',
                   'loadViewOnlyTraineeDashboard','openDashboardChartDetails','removePtsDemoCourse'):
        assert marker in js


def test_view_only_uses_full_read_only_business_navigation():
    doc=BeautifulSoup(HTML,'html.parser')
    nav=doc.find(id='standardRoleNavigation')
    assert nav is not None
    expected=['dashboard','live','trainees','pts-trainee-attendance','employees','pts-trainee-leave',
              'pts-trainee-osd','pts-trainee-osd-permission','pts-staff-leave','pts-staff-osd',
              'pts-staff-osd-permanent','pts-duty-rest','leave','records','discrepancies','reports']
    for screen in expected:
        assert nav.select_one(f'[data-screen="{screen}"]') is not None
    assert nav.select_one('[data-screen="settings"][data-permission="super_admin"]') is not None
    assert nav.select_one('[data-screen="users"][data-permission="super_admin"]') is not None
    assert "if(isViewOnly&&!viewOnlyScreens.has(name))" in JS


def test_dashboard_has_branch_shift_visuals_and_inline_employee_search():
    doc=BeautifulSoup(HTML,'html.parser')
    assert doc.find(id='staffBranchDonutGrid') is not None
    assert doc.find(id='staffShiftDonutGrid') is not None
    assert doc.find(id='staffCategoryDonutGrid') is not None
    assert doc.find(id='staffDashboardEmployeeTbody') is not None
    assert doc.find(id='staffDashboardBranchFilter') is not None
    assert doc.find(id='staffDashboardShiftFilter') is not None
    assert doc.find(id='viewOnlyShiftFilter') is not None
    assert 'function renderStaffDashboardEmployeeSearch()' in JS
    assert "groupKind==='shift'" in JS


def test_view_only_reports_and_record_screens_are_enabled_read_only():
    for screen in ["'dashboard','live','trainees','pts-trainee-attendance','employees'",
                   "'pts-trainee-leave','pts-trainee-osd','pts-trainee-osd-permission'",
                   "'pts-staff-osd','pts-staff-osd-permission','pts-staff-leave','pts-staff-osd-permanent','pts-duty-rest','leave','records','discrepancies','reports'"]:
        assert screen in JS
    assert "apiJSON('/api/pts/attendance/history?" in JS
    assert "apiJSON('/api/pts/records?" in JS
    assert "apiJSON('/api/view-only/dashboard?'+query.toString())" in JS
    assert 'data-view-only-hide' in HTML
    assert 'const detail=await apiJSON(`/api/employee/${encodeURIComponent(employeeId)}`)' in JS


def test_department_is_not_a_visible_label():
    doc=BeautifulSoup(HTML,'html.parser')
    visible=doc.get_text(' ',strip=True).casefold()
    assert 'department' not in visible


def test_view_only_reports_resemble_the_pts_attendance_absence_report_screen():
    doc=BeautifulSoup(HTML,'html.parser')
    assert doc.find(id='standardReportsContent') is not None
    view=doc.find(id='viewOnlyReportsContent')
    assert view is not None
    for element_id in ['voReportType','voReportDate','voReportGroupFilter','voReportSubgroupFilter',
                       'voReportStatusFilter','voReportTimingFilter','voReportEmployeeSearch',
                       'voReportSummaryCards','voReportTbody']:
        assert view.find(id=element_id) is not None
    visible=view.get_text(' ',strip=True)
    assert 'Attendance & Absence Reports' in visible
    assert 'Refresh' in visible and 'Print / PDF' in visible and 'Export Excel' in visible
    assert 'Trainee Morning Report' in visible and 'Staff Morning Report' in visible
    assert 'Custom Shift Duty Attendance' in visible
    assert 'Continuous Absence / Return' in visible


def test_view_only_report_filters_load_and_export_historical_data():
    assert 'async function loadViewOnlyReport(force=false)' in JS
    assert "apiJSON('/api/pts/dashboard?'+new URLSearchParams({date,shift})" in JS
    assert "function exportViewOnlyReportXlsx()" in JS
    assert "function printViewOnlyReport()" in JS
    assert "const search=document.getElementById('ptsReportSearch')" in JS
    assert "if(standardReports)standardReports.style.display=''" in JS


def test_view_only_sidebar_is_forced_for_view_only_role_only():
    assert "document.body.classList.toggle('role-view-only',isViewOnly)" in JS
    css=(ROOT/'frontend'/'src'/'styles'/'ptc-ui-enhancements.css').read_text()
    assert 'body.role-view-only #standardRoleNavigation{display:flex!important}' in css
    assert 'body.role-view-only #viewOnlyNavigation{display:none!important}' in css
    assert "body:not(.role-view-only) #viewOnlyNavigation{display:none!important}" in css


def test_view_only_staff_directory_is_read_only_and_uses_real_snapshot_rows():
    doc=BeautifulSoup(HTML,'html.parser')
    nav=doc.find(id='standardRoleNavigation')
    assert nav.select_one('[data-screen="employees"]') is not None
    assert doc.find(id='empShift') is not None
    assert 'function renderViewOnlyStaffDirectory()' in JS
    assert 'viewOnlyRows.filter(r=>' in JS
    assert 'openViewOnlyEmployeeDetail(${id})' in JS
    assert "if(currentUser?.role==='view_only'){renderViewOnlyStaffDirectory();return;}" in JS


def test_trainee_osd_permission_screen_is_available_to_all_roles():
    doc=BeautifulSoup(HTML,'html.parser')
    assert doc.find(id='screen-pts-trainee-leave') is not None
    permission=doc.find(id='screen-pts-trainee-osd-permission')
    assert permission is not None and permission.get('data-view-only-only') is None
    assert permission.find(id='ptsTraineeOsdPermissionTbody') is not None
    standard_nav=doc.find(id='standardRoleNavigation')
    assert standard_nav is not None and standard_nav.select_one('[data-screen="pts-trainee-osd-permission"]') is not None
    assert "loadPtsRecords('leave','trainee',isViewOnly?'leave_only':'')" in JS
    assert "loadPtsRecords('leave','trainee','osd_permission')" in JS
    assert "label.includes('osd permission')" in JS
    assert "if(name==='pts-staff-leave')loadPtsRecords('leave','staff')" in JS


def test_view_only_has_live_and_historical_date_shift_controls():
    doc=BeautifulSoup(HTML,'html.parser')
    assert doc.find(id='viewOnlyDate').get('type')=='date'
    assert doc.find(id='viewOnlyStaffShift') is not None
    assert doc.find(id='viewOnlyTraineeShift') is not None
    assert doc.find(id='liveDate').get('onchange')=='loadSelectedDate()'
    assert doc.find(id='ptsLiveDate').get('onchange')=='loadViewOnlyTraineeLiveDate()'
    assert "const dateKind=data.date===today()?'Live attendance'" in JS
    assert "(liveScreen?today():previousDay())" in JS


def test_view_only_login_switch_and_read_only_trainee_attendance_ui():
    assert "'/api/auth/login','/api/auth/logout','/api/auth/refresh'" in (ROOT/'backend'/'app.py').read_text()
    assert "if(currentUser?.role==='view_only'){" in JS
    assert "ptsStatusBadge(r.attendance_status||'not_marked')" in JS
    assert "if(currentUser?.role==='view_only')" in JS[JS.index('async function loadPtsAttendance()'):JS.index('async function savePtsAttendanceRow(')]
