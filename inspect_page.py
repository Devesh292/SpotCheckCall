from playwright.sync_api import sync_playwright

with sync_playwright() as p:
    b = p.chromium.launch()
    page = b.new_page()
    page.goto("https://www.micheck123.com/book", wait_until="networkidle")
    page.wait_for_selector(r"text=/\d{1,2}:\d{2}\s*[AP]M/i", timeout=60000)

    print("=== SLOT AREA ===")
    print(page.locator(r"text=/\d{1,2}:\d{2}\s*[AP]M/i").first.evaluate(
        "e => e.closest('div, li, button, a').outerHTML")[:600])

    page.locator(r"text=/\d{1,2}:\d{2}\s*[AP]M/i").first.click()
    page.wait_for_timeout(2500)

    print("=== URL AFTER CLICK ===")
    print(page.url)
    print("=== FIELDS AND BUTTONS ===")
    for el in page.locator("input, select, textarea, button").all():
        print(el.evaluate("e => e.outerHTML")[:250])
    b.close()
