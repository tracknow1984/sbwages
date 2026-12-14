"""Run with PYTHONPATH=.:tests and Playwright. CHROMIUM_PATH may select an installed browser."""
import os
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

from test_binflow_rollout_scans import RolloutScanTests, RUN_DATE


def check_scan_review(case, page, base):
    url = f'{base}/binflow/driver/1/day?date={RUN_DATE}'
    page.goto(url)
    page.get_by_text('Enter bin ID', exact=True).click()

    def submit(code):
        page.locator('[data-scan-code]').fill(code)
        with page.expect_response(lambda r: r.url.endswith('/day/scan-bin') and r.request.method == 'POST') as response:
            page.get_by_role('button', name='Save scan').click()
        return response.value.json()

    def saved_scans():
        return page.evaluate('owner => binflowOutbox.list(owner)', str(case.uid))

    assert not submit('BF000008')['ok']
    retry = page.get_by_role('button', name='Retry')
    expect(retry).to_be_visible()
    original = saved_scans()[0]['id']
    assert not submit('BF000008')['ok']
    expect(retry).to_be_visible()
    assert [row['id'] for row in saved_scans()] == [original]

    for code in ('BF000005', 'BF000006', 'BF000007'):
        assert case.scan('load', code).json['ok']
    case.action('depart')
    case.action('client-arrival', job_id=3)
    page.reload()
    expect(page.get_by_role('heading', name='Deliver empty bins')).to_be_visible()
    expect(page.get_by_text('Other scans to review (1)')).to_be_visible()
    expect(retry).to_have_count(0)
    page.get_by_text('Other scans to review (1)').click()
    expect(page.get_by_text('Warehouse load ·', exact=False)).to_be_visible()

    page.evaluate("""() => {
        navigator.mediaDevices.getUserMedia = async () => { throw new DOMException('Denied', 'NotAllowedError'); };
    }""")
    page.get_by_role('button', name='Scan continuously').click()
    expect(page.locator('[data-scan-code]')).to_be_visible()
    assert submit('BF000007')['ok']
    assert submit('BF000007')['duplicate']
    assert len(case.rows('SELECT id FROM bf_job_bins WHERE job_id=3 AND delivered_at IS NOT NULL')) == 1
    assert [row['id'] for row in saved_scans()] == [original]


def main():
    case = RolloutScanTests()
    case.setUp()
    try:
        case.prepare_run()
        with make_server('127.0.0.1', 0, case.app, threaded=True) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                with sync_playwright() as playwright:
                    browser = playwright.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH'))
                    context = browser.new_context()
                    context.add_cookies([dict(name='session', value=case.client.get_cookie('session').value, url=base)])
                    check_scan_review(case, context.new_page(), base)
                    browser.close()
            finally:
                server.shutdown()
                thread.join()
    finally:
        case.tearDown()
        case.doCleanups()


if __name__ == '__main__':
    main()
