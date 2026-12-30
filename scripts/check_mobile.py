"""Run against a local frontend with Playwright and Chromium installed.

    python scripts/check_mobile.py http://localhost:8080

No data is submitted.
"""

import os
import sys

from playwright.sync_api import expect, sync_playwright


def check_upload(page, base_url):
    page.goto(base_url.rstrip("/") + "/upload")
    page.get_by_text("Add Data From a Published Paper").wait_for()
    page.get_by_placeholder("e.g. 10.3847").fill("10.0000/otter.sample.1")

    toolbar = page.locator("header .q-toolbar")
    menu = toolbar.get_by_role("button", name="Navigation")
    desktop = toolbar.locator("a.q-btn:visible")
    links = page.locator(".q-menu a")
    targets = desktop.evaluate_all("items => items.map(item => item.href)")
    assert len(targets) == 6

    for width in (320, 360, 390, 540, 768, 1023, 1024, 1440):
        page.set_viewport_size({"width": width, "height": 844})
        assert toolbar.evaluate("el => el.scrollWidth <= el.clientWidth"), width
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
        fields = page.locator(".nicegui-grid .q-field")
        expect(fields).to_have_count(3)
        assert fields.evaluate_all(
            "els => els.every(el => el.getBoundingClientRect().right <= innerWidth)"
        ), width

        if width < 1024:
            expect(desktop).to_have_count(0)
            menu.click()
            expect(links).to_have_count(6)
            assert links.evaluate_all("items => items.map(item => item.href)") == targets
            if width == 1023:
                page.set_viewport_size({"width": 1024, "height": 844})
                expect(page.locator(".q-menu")).to_have_count(0)
            page.keyboard.press("Escape")
            expect(links).to_have_count(0)
        else:
            expect(menu).to_be_hidden()
            expect(desktop).to_have_count(6)

    expect(page.get_by_placeholder("e.g. 10.3847")).to_have_value("10.0000/otter.sample.1")


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        check_upload(browser.new_page(), sys.argv[1])
        browser.close()
