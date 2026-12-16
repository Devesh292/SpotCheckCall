import json, os, re, time, urllib.parse, urllib.request
from playwright.sync_api import sync_playwright

URL = "https://www.micheck123.com/book"
STATE = "state.json"
RUN_MINUTES = 340      # how long one job keeps checking
INTERVAL = 60          # seconds between checks
USER = "deveshsalke"
MAX_SPOKEN = 3         # max slots read out in the voice message

# Booking window, 24h clock, both ends inclusive: 6:30 PM to 9:30 PM
WIN_START = 18 * 60 + 30
WIN_END = 21 * 60 + 30

# Hardcoded for testing. Environment variables / secrets override these if set.
NAME = os.environ.get("BOOK_NAME") or "Devesh Salke"
EMAIL = os.environ.get("BOOK_EMAIL") or "salkedevesh@gmail.com"
MOBILE = os.environ.get("BOOK_MOBILE") or "8369668005"
TG_TOKEN = os.environ.get("TG_TOKEN") or "9233680121:AAF1atm9m3gVylTUhqEY6lsT7y9ym4rtxVQ"
TG_CHAT = os.environ.get("TG_CHAT") or "8842679955"

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TIME_RE = re.compile(r"^\d{1,2}:\d{2}\s*[AP]M", re.I)
TIME_FIND = re.compile(r"\d{1,2}:\d{2}\s*[AP]M", re.I)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


# ---------- page loading ----------
def load_page(page):
    """Open the booking page, retrying on timeouts."""
    last = None
    for attempt in range(1, 4):
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_selector(r"text=/\d{1,2}:\d{2}\s*[AP]M/i", timeout=60000)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            return
        except Exception as e:
            last = e
            print(f"Page load attempt {attempt} failed:", str(e).splitlines()[0])
            page.wait_for_timeout(3000)
    raise last


# ---------- scraping ----------
def fetch_text(browser):
    ctx = browser.new_context(user_agent=UA)
    page = ctx.new_page()
    try:
        load_page(page)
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
    msg = build_message(slots_open)
    print("Voice message:", msg)
    url = ("https://api.callmebot.com/start.php?user=@" + USER
           + "&text=" + urllib.parse.quote_plus(msg)
           + "&lang=en-US-Standard-B&rpt=1&timeout=30")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=90) as r:
        print(f"Call to @{USER}:", r.status, r.read().decode(errors="ignore")[:300])


def telegram(text):
    if not (TG_TOKEN and TG_CHAT):
        print("Telegram not configured:", text)
        return
    for i in range(0, len(text), 3800):          # Telegram limit is 4096 chars
        data = urllib.parse.urlencode(
            {"chat_id": TG_CHAT, "text": text[i:i + 3800],
             "disable_web_page_preview": "true"}).encode()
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
    body += open(path, "rb").read() + f"\r\n--{b}--\r\n".encode()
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
    """Tick every target slot, fill the form once, submit.
    Returns (picked, link, diagnostics_text)."""
    ctx = browser.new_context(user_agent=UA)
    page = ctx.new_page()
    net = []

    def on_response(r):
        try:
            rt = r.request.resource_type
            if rt not in ("xhr", "fetch", "document"):
                return
            entry = f"{r.status} {r.request.method} {r.url[:160]}"
            if rt in ("xhr", "fetch"):
                try:
                    entry += "\n   -> " + r.text()[:300].replace("\n", " ")
                except Exception:
                    pass
            net.append(entry)
        except Exception:
            pass

    try:
        load_page(page)
        ctx.on("response", on_response)      # record only what happens after this point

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
        page.wait_for_timeout(4000)
        page.screenshot(path="payment.png")

        # ---- diagnostics: what did the site actually do? ----
        try:
            body = page.inner_text("body")[:400].replace("\n", " | ")
        except Exception:
            body = "(could not read page text)"
        try:
            upi = sorted(set(re.findall(r"upi://[^\"'\s<>]+", page.content())))
        except Exception:
            upi = []
        diag = (
            "DIAGNOSTICS\n"
            f"Main page URL: {page.url}\n"
            "Open tabs: " + ", ".join(pg.url for pg in ctx.pages) + "\n"
            "Frames: " + ", ".join(f.url for f in page.frames if f.url) + "\n"
            "UPI links: " + (", ".join(upi) if upi else "none") + "\n"
            f"Page text: {body}\n\n"
            "Requests after click:\n" + ("\n".join(net) if net else "none")
        )
        return picked, link, diag
    finally:
        ctx.close()


def book_all(browser, targets, all_names):
    try:
        picked, link, diag = book_slots(browser, targets, all_names)
        if link:
            telegram("Payment link for:\n" + "\n".join(picked) + f"\n\n{link}")
        else:
            telegram("Slots selected and form submitted for:\n" + "\n".join(picked)
                     + "\n\nNo payment link found (probably a popup). Screenshot below.")
        telegram_photo("payment.png", "Page after Proceed to Payment")
        telegram(diag)
    except Exception as e:
        print("Booking failed:", e)
        try:
            telegram(f"Booking FAILED: {str(e).splitlines()[0]}\n"
                     f"Slots: {', '.join(targets)}\nBook manually: {URL}")
        except Exception as e2:
            print("Telegram failed:", e2)


# ---------- main ----------
def main():
    if os.environ.get("TEST") == "true":
        print("TEST MODE: forcing a call and a Telegram message")
        call(["Monday 6:30 PM", "Tuesday 7:30 PM"])
        telegram("Test message from slot checker")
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
            try:
                slots = parse(fetch_text(browser))
                open_now = [k for k, v in slots.items() if v]
                if open_now:
                    book_all(browser, open_now[:1], list(slots))
                else:
                    print("No open slot to test with")
                    telegram("Booking test: no open slot right now.")
            except Exception as e:
                print("Test booking failed:", e)
                telegram(f"Booking test FAILED: {str(e).splitlines()[0]}")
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
                        try:
                            call(targets)
                        except Exception as e:
                            print("Call failed:", e)
                        book_all(browser, targets, list(slots))
            except Exception as e:
                print(time.strftime("%H:%M:%S"), "Check failed:", str(e).splitlines()[0])
            if time.time() + INTERVAL > end:
                break
            time.sleep(max(0, INTERVAL - (time.time() - started)))
        browser.close()


main()