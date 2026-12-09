import os, sys
from playwright.sync_api import sync_playwright

BASE = 'http://127.0.0.1:5000'
OUT = '/home/user/Doubao/chats/38440335741282818/work/repo/ui_v17820'
os.makedirs(OUT, exist_ok=True)

def login(page):
    page.goto(BASE + '/login')
    page.fill('input[name=username]', 'zhang.pm')
    page.fill('input[name=password]', 'admin123')
    page.click('button[type=submit], input[type=submit]')
    page.wait_for_load_state('networkidle')

with sync_playwright() as p:
    b = p.chromium.launch(headless=True, executable_path='/opt/vm/preinstall/ms-playwright/chromium-1169/chrome-linux/chrome')
    page = b.new_page(viewport={'width': 1440, 'height': 1000})
    login(page)

    page.goto(BASE + '/quality_testing/tasks/new')
    page.select_option('select[name=product]', 'NB2')
    page.wait_for_load_state('networkidle')
    page.select_option('select[name=version]', '3.9.0')
    page.wait_for_load_state('networkidle')
    page.wait_for_timeout(400)
    print('version value', page.eval_on_selector('select[name=version]', 'e=>e.value'))
    print('scope text', page.inner_text('text=测试范围').__class__)
    page.screenshot(path=f'{OUT}/final_new_top.png')
    # scroll to scope / transfer sections
    page.locator('h3').filter(has_text='测试范围').scroll_into_view_if_needed()
    page.wait_for_timeout(300)
    page.screenshot(path=f'{OUT}/final_scope.png')
    page.locator('h3').filter(has_text='转测单').scroll_into_view_if_needed()
    page.wait_for_timeout(300)
    page.screenshot(path=f'{OUT}/final_new_transfer.png')

    # WBS delivery gate: planning version of NB3
    page.goto(BASE + '/wbs/version-delivery?product=NB3&version=5.2.0')
    page.wait_for_load_state('networkidle')
    page.screenshot(path=f'{OUT}/final_wbs_gate.png')
    print('done')
    b.close()
