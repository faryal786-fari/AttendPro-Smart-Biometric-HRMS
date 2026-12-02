from pathlib import Path
from bs4 import BeautifulSoup

ROOT=Path(__file__).resolve().parents[1]
HTML=(ROOT/'frontend'/'index.html').read_text(encoding='utf-8')
JS=(ROOT/'frontend'/'src'/'js'/'attendpro-app.js').read_text(encoding='utf-8')

def _section_items(nav, title):
    headers=[x for x in nav.find_all('div',class_='sb-section')
             if x.get_text(' ',strip=True)==title]
    assert len(headers)==1, f'Expected one {title} section'
    items=[]
    for sibling in headers[0].next_siblings:
        if getattr(sibling,'name',None)=='div' and 'sb-section' in (sibling.get('class') or []):
            break
        if getattr(sibling,'name',None)=='div' and 'nav-item' in (sibling.get('class') or []):
            items.append(sibling.get('data-screen'))
    return items

def _group_items(nav, group_name):
    group=nav.find('section',attrs={'data-group':group_name})
    assert group is not None, f'Missing {group_name}'
    return [x.get('data-screen') for x in group.select('.nav-item[data-screen]')]

def test_supervisor_and_super_admin_osd_categories():
    doc=BeautifulSoup(HTML,'html.parser')
    nav=doc.find(id='standardRoleNavigation')
    assert nav is not None
    trainee=set(_section_items(nav,'Trainee Management'))
    staff=set(_section_items(nav,'Staff Management'))
    leave=set(_section_items(nav,'Leave & Permissions'))
    assert {'trainees','pts-trainee-attendance','pts-trainee-osd','pts-trainee-osd-permission'} <= trainee
    assert {'employees','pts-staff-osd','pts-staff-osd-permission','pts-staff-osd-permanent'} <= staff
    assert {'pts-trainee-leave','pts-staff-leave','pts-duty-rest','leave'} <= leave
    assert not ({'pts-trainee-osd','pts-trainee-osd-permission','pts-staff-osd',
                 'pts-staff-osd-permission','pts-staff-osd-permanent'} & leave)

def test_view_only_uses_same_management_categories_and_separate_leave_group():
    doc=BeautifulSoup(HTML,'html.parser')
    nav=doc.find(id='viewOnlyNavigation')
    assert nav is not None
    trainee=set(_group_items(nav,'view-only-trainee'))
    staff=set(_group_items(nav,'view-only-staff'))
    leave=set(_group_items(nav,'view-only-leave'))
    assert {'trainees','pts-trainee-attendance','pts-trainee-osd','pts-trainee-osd-permission'} <= trainee
    assert {'employees','pts-staff-osd','pts-staff-osd-permission','pts-staff-osd-permanent'} <= staff
    assert {'pts-trainee-leave','pts-staff-leave','pts-duty-rest','leave'} <= leave
    assert 'pts-staff-leave' not in staff and 'pts-duty-rest' not in staff

def test_staff_osd_permission_has_its_own_filtered_screen_for_all_roles():
    doc=BeautifulSoup(HTML,'html.parser')
    trainee_permission=doc.find(id='screen-pts-trainee-osd-permission')
    staff_permission=doc.find(id='screen-pts-staff-osd-permission')
    assert trainee_permission is not None
    assert not trainee_permission.has_attr('data-view-only-only')
    assert staff_permission is not None
    assert staff_permission.find(id='ptsStaffOsdPermissionTbody') is not None
    assert 'osd_permission-staff' in JS
    assert "loadPtsRecords('leave','staff','osd_permission')" in JS
    assert "updatePtsRecordStatus(recordType,recordId,status,personType,viewFilter='')" in JS

def test_three_role_navigation_switch_is_preserved():
    assert "view_only:'View Only User',supervisor:'Supervisor',super_admin:'Super Admin'" in JS
    assert "document.getElementById(isViewOnly?'viewOnlyNavigation':'standardRoleNavigation')" in JS
    assert "if(isViewOnly&&!viewOnlyScreens.has(name))" in JS
