import json, os, re, sys, threading, time, urllib.parse, urllib.request
from playwright.sync_api import sync_playwright

# Show prints in the CI log immediately instead of buffering them
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

URL = "https://www.micheck123.com/book"
STATE = "state.json"
RUN_MINUTES = 340      # how long one job keeps checking
INTERVAL = 60          # seconds between checks
USER = os.environ.get("CALL_USER") or "deveshsalke"
MAX_SPOKEN = 3         # max slots read out in the voice message
CALL_HARD_LIMIT = 75   # seconds; the voice call can never block the run longer than this

# Booking window, 24h clock, both ends inclusive: 6:30 PM to 9:30 PM
WIN_START = 18 * 60 + 30
WIN_END = 21 * 60 + 30

# Secrets / personal details: set these as GitHub Secrets, never hardcode them.
NAME = os.environ.get("BOOK_NAME", "")
EMAIL = os.environ.get("BOOK_EMAIL", "")
MOBILE = os.environ.get("BOOK_MOBILE", "")
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT = os.environ.get("TG_CHAT", "")

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TIME_RE = re.compile(r"^\d{1,2}:\d{2}\s*[AP]M", re.I)
TIME_FIND = re.compile(r"\d{1,2}:\d{2}\s*[AP]M", re.I)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ---------- scraping ----------
def fetch_text(browser):
    ctx = browser.new_context(user_agent=UA)
    page = ctx.new_page()
    try:
        # "networkidle" can hang forever on pages with polling/analytics
        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(r"text=/\d{1,2}:\d{2}\s*[AP]M/i", timeout=60000)
        return page.inner_text("body")
    finally:
        ctx.close()


def parse(text):
    slots, day, cur = {}, None, None
    for line in (l.strip(" *\t") for l in text.splitlines()):
        if not line:
            continue
        if line.startswith("Total"):
            break
        if line.startswith(DAYS) and len(line) < 30:
            day, cur = line, None
            continue
        if TIME_RE.match(line):
            name = re.sub(r"spots full", "", line, flags=re.I).strip()
            cur = f"{day} {name}"
            slots[cur] = "spots full" not in line.lower()   # True = available
        elif cur and "spots full" in line.lower():
            slots[cur] = False
    return slots


# ---------- time window ----------
def slot_minutes(name):
    m = TIME_FIND.search(name)
    if not m:
        return None
    h, mi, ap = re.match(r"(\d{1,2}):(\d{2})\s*([AP])", m.group(), re.I).groups()
    return (int(h) % 12 + (12 if ap.upper() == "P" else 0)) * 60 + int(mi)


def in_window(name):
    t = slot_minutes(name)
    return t is not None and WIN_START <= t <= WIN_END


# ---------- notifications ----------
def build_message(slots_open):
    if not slots_open:
        return "Spots are available now"
    shown = slots_open[:MAX_SPOKEN]
    extra = len(slots_open) - len(shown)
    msg = "Spots are available now: " + ", ".join(shown)
    if extra > 0:
        msg += f" and {extra} more"
    return msg


def call(slots_open):
    """Place the voice call. Never blocks longer than CALL_HARD_LIMIT and never raises."""
    msg = build_message(slots_open)
    print("Voice message:", msg)
    url = ("https://api.callmebot.com/start.php?user=@" + USER
           + "&text=" + urllib.parse.quote_plus(msg)
           + "&lang=en-US-Standard-B&rpt=1&timeout=30")

    def _do():
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                print(f"Call to @{USER}:", r.status, r.read().decode(errors="ignore")[:300])
        except Exception as e:
            print("Call failed:", e)

    # urlopen's timeout only limits idle socket time, so enforce a total limit via a thread
    t = threading.Thread(target=_do, daemon=True)
    t.start()
    t.join(CALL_HARD_LIMIT)
    if t.is_alive():
        print(f"Call request still pending after {CALL_HARD_LIMIT}s, moving on")


def telegram(text):
    if not (TG_TOKEN and TG_CHAT):
        print("Telegram not configured:", text)
        return
    data = urllib.parse.urlencode({"chat_id": TG_CHAT, "text": text}).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        print("Telegram:", r.status)


def telegram_photo(path, caption=""):
    if not (TG_TOKEN and TG_CHAT):
        return
    b = "----slotbot" + str(int(time.time() * 1000))
    body = b""
    for k, v in (("chat_id", TG_CHAT), ("caption", caption)):
        body += (f"--{b}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
    body += (f"--{b}\r\nContent-Disposition: form-data; name=\"photo\"; "
             f"filename=\"payment.png\"\r\nContent-Type: image/png\r\n\r\n").encode()
    with open(path, "rb") as f:
        body += f.read()
    body += f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{TG_TOKEN}/sendPhoto", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        print("Telegram photo:", r.status)


# ---------- booking ----------
def grab_payment_url(ctx, page, before):
    """Wait up to 40s for a redirect, popup tab, or payment iframe; return its URL."""
    deadline = time.time() + 40
    while time.time() < deadline:
        for pg in ctx.pages:
            if pg.url not in ("about:blank", before):
                return pg.url
        for f in page.frames[1:]:
            if f.url and f.url != "about:blank":
                return f.url
        page.wait_for_timeout(500)
    return None


def book_slots(browser, targets, all_names):
    """Tick every target slot, fill the form once, submit, and return (picked, link)."""
    if not (NAME and EMAIL and MOBILE):
        raise RuntimeError("BOOK_NAME / BOOK_EMAIL / BOOK_MOBILE are not set")

    ctx = browser.new_context(user_agent=UA)
    page = ctx.new_page()
    try:
        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(r"text=/\d{1,2}:\d{2}\s*[AP]M/i", timeout=60000)

        labels = page.locator("label:has(input[type=checkbox])")
        if labels.count() != len(all_names):
            raise RuntimeError(f"Slot count mismatch: page {labels.count()} vs parsed {len(all_names)}")

        picked = []
        for name in targets:
            lab = labels.nth(all_names.index(name))
            want = TIME_FIND.search(name).group().replace(" ", "").lower()
            if want not in lab.inner_text().replace(" ", "").lower():
                print("Skipping, label mismatch:", name)
                continue
            box = lab.locator("input[type=checkbox]")
            if box.is_disabled():
                print("Skipping, already full:", name)
                continue
            lab.click(timeout=5000)
            if box.is_checked():
                picked.append(name)

        if not picked:
            raise RuntimeError("No slot could be selected (probably taken already)")

        page.locator("input[type=text][required]").first.fill(NAME)
        page.locator("input[type=email]").first.fill(EMAIL)
        page.locator("input[type=tel]").first.fill(MOBILE)

        before = page.url
        page.get_by_role("button", name=re.compile(r"proceed to payment", re.I)).click()

        link = grab_payment_url(ctx, page, before)
        page.wait_for_timeout(2000)
        page.screenshot(path="payment.png")
        return picked, link
    finally:
        ctx.close()


def book_all(browser, targets, all_names):
    try:
        picked, link = book_slots(browser, targets, all_names)
        if link:
            telegram("Payment link for:\n" + "\n".join(picked) + f"\n\n{link}")
        else:
            telegram("Slots selected and form submitted for:\n" + "\n".join(picked)
                     + "\n\nNo payment link found (probably a popup). Screenshot below.")
        telegram_photo("payment.png", "Page after Proceed to Payment")
    except Exception as e:
        print("Booking failed:", e)
        try:
            telegram(f"Booking FAILED: {e}\nSlots: {', '.join(targets)}\nBook manually: {URL}")
        except Exception as e2:
            print("Telegram failed:", e2)


# ---------- main ----------
def main():
    if os.environ.get("TEST") == "true":
        print("TEST MODE: forcing a call and a Telegram message")
        call(["Monday 6:30 PM", "Tuesday 7:30 PM"])
        try:
            telegram("Test message from slot checker")
        except Exception as e:
            print("Telegram failed:", e)
        print("TEST MODE done")
        return

    try:
        prev = set(json.load(open(STATE)))
    except Exception:
        prev = set()

    end = time.time() + RUN_MINUTES * 60
    with sync_playwright() as p:
        browser = p.chromium.launch()

        if os.environ.get("TEST_BOOK") == "true":
            print("TEST_BOOK: booking the first open slot, ignoring the time window")
            slots = parse(fetch_text(browser))
            open_now = [k for k, v in slots.items() if v]
            if open_now:
                book_all(browser, open_now[:1], list(slots))
            else:
                print("No open slot to test with")
            browser.close()
            return

        while True:
            started = time.time()
            try:
                slots = parse(fetch_text(browser))
                if not slots:
                    print(time.strftime("%H:%M:%S"), "No slots parsed")
                else:
                    available = {k for k, v in slots.items() if v}
                    new = sorted(available - prev)
                    targets = [s for s in new if in_window(s)]
                    print(time.strftime("%H:%M:%S"),
                          f"{len(available)} open of {len(slots)}; "
                          f"new: {new or 'none'}; in window: {targets or 'none'}")
                    prev = available
                    json.dump(sorted(prev), open(STATE, "w"))
                    if targets:
                        call(targets)
                        book_all(browser, targets, list(slots))
            except Exception as e:
                print(time.strftime("%H:%M:%S"), "Check failed:", e)
            if time.time() + INTERVAL > end:
                break
            time.sleep(max(0, INTERVAL - (time.time() - started)))
        browser.close()


main()