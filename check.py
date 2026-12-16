import json, os, re, time, urllib.parse, urllib.request
from playwright.sync_api import sync_playwright

URL = "https://www.micheck123.com/book"
STATE = "state.json"
RUN_MINUTES = 340      # how long one job keeps checking
INTERVAL = 60          # seconds between checks
USER = "deveshsalke"
MAX_SPOKEN = 3         # max slots read out in the voice message
PAY_WAIT = 480         # seconds to keep the payment session open for you

# Booking window, 24h clock, both ends inclusive: 6:30 PM to 9:30 PM
WIN_START = 18 * 60 + 30
WIN_END = 21 * 60 + 30

# Hardcoded for testing. Environment variables / secrets override these if set.
NAME = os.environ.get("BOOK_NAME") or "Devesh Salke"
EMAIL = os.environ.get("BOOK_EMAIL") or "salkedevesh@gmail.com"
MOBILE = os.environ.get("BOOK_MOBILE") or "8369668005"
TG_TOKEN = os.environ.get("TG_TOKEN") or "9233680121:AAF1atm9m3gVylTUhqEY6lsT7y9ym4rtxVQ"
TG_CHAT = os.environ.get("TG_CHAT") or "8842679955"
# UPI ID for the payment request. Set to "" to get a UPI QR screenshot instead.
UPI_ID = os.environ.get("UPI_ID") or "8369668005@upi"

DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
TIME_RE = re.compile(r"^\d{1,2}:\d{2}\s*[AP]M", re.I)
TIME_FIND = re.compile(r"\d{1,2}:\d{2}\s*[AP]M", re.I)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

HIDE_AUTOMATION = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || {runtime: {}};
Object.defineProperty(navigator, 'languages', {get: () => ['en-IN', 'en']});
"""

VISIBLE_TEXT_JS = """
() => {
  const root = document.body || document.documentElement;
  if (!root) return '';
  const out = [];
  const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let n;
  while ((n = w.nextNode())) {
    const p = n.parentElement;
    if (!p) continue;
    const t = p.tagName;
    if (t === 'SCRIPT' || t === 'STYLE' || t === 'NOSCRIPT') continue;
    const s = n.textContent.trim();
    if (s) out.push(s);
  }
  return out.join(' | ');
}
"""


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


# ---------- Razorpay checkout ----------
def vis_text(frame):
    """Visible text of a frame, ignoring script/style content."""
    try:
        return frame.evaluate(VISIBLE_TEXT_JS) or ""
    except Exception:
        return ""


def rz_frames(page):
    return [f for f in page.frames if "razorpay" in (f.url or "")]


def best_rz_frame(page):
    """The Razorpay frame with the most visible content, and its text."""
    best, best_txt = None, ""
    for f in rz_frames(page):
        t = vis_text(f)
        if best is None or len(t) > len(best_txt):
            best, best_txt = f, t
    return best, best_txt


READY_RE = re.compile(r"UPI|Card|Netbanking|Wallet|Pay|Continue|Contact|Mobile|Phone|Email", re.I)


def wait_checkout_ready(page, timeout=45):
    """Wait until the checkout shows real, visible content."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        f, t = best_rz_frame(page)
        if f is not None and len(t) > 40 and READY_RE.search(t):
            return f, t
        page.wait_for_timeout(1500)
    return best_rz_frame(page)


def click_text(frame, pattern, timeout=3000):
    try:
        frame.get_by_text(re.compile(pattern, re.I)).first.click(timeout=timeout)
        return True
    except Exception:
        return False


def shot(page, path):
    """Screenshot the checkout popup, or the whole page if that fails."""
    try:
        page.locator("iframe.razorpay-checkout-frame").first.screenshot(path=path, timeout=5000)
    except Exception:
        page.screenshot(path=path)


def frames_report(page):
    lines = []
    for f in page.frames:
        u = (f.url or "").split("?")[0][:90]
        t = vis_text(f)[:200]
        lines.append(f"- {u}\n  text: {t or '(none)'}")
    return "FRAMES\n" + "\n".join(lines)


def pay_flow(page, picked):
    """Drive the Razorpay popup to UPI, notify you, and wait for the result."""
    frame, text = wait_checkout_ready(page)

    # Always send what the checkout looks like right now
    page.screenshot(path="state.png")
    telegram_photo("state.png", "Checkout state")
    telegram(frames_report(page))

    if frame is None or not (len(text) > 40 and READY_RE.search(text)):
        telegram("Checkout did not render usable content. Check the screenshot and FRAMES above.\n"
                 f"Book manually: {URL}")
        return

    try:
        btns = frame.locator("button, [role=button]").all_inner_texts()
        telegram("Buttons: " + " / ".join(b.strip().replace("\n", " ") for b in btns[:30] if b.strip()))
    except Exception:
        pass

    # If we're on a contact screen rather than the payment options, continue first
    if frame.get_by_text(re.compile(r"\bUPI\b")).count() == 0:
        click_text(frame, r"^\s*Continue\s*$")
        page.wait_for_timeout(3000)

    click_text(frame, r"\bUPI\b")
    page.wait_for_timeout(3000)

    if UPI_ID:
        filled = False
        for _ in range(2):
            try:
                frame.get_by_placeholder(re.compile(r"@|upi", re.I)).first.fill(UPI_ID, timeout=4000)
                filled = True
                break
            except Exception:
                click_text(frame, r"UPI ID|Add new UPI|Enter UPI")
                page.wait_for_timeout(2000)
        if filled:
            click_text(frame, r"^\s*(Verify and Pay|Pay|Continue)")
            page.wait_for_timeout(4000)
            shot(page, "pay.png")
            telegram_photo("pay.png", "UPI request sent. Approve it in your UPI app.")
        else:
            shot(page, "pay.png")
            telegram_photo("pay.png", "Could not find the UPI ID field. See FRAMES above.")
    else:
        click_text(frame, r"UPI QR|Show QR|QR code")
        page.wait_for_timeout(3000)
        shot(page, "pay.png")
        telegram_photo("pay.png",
                       "Save this image, then in PhonePe/GPay choose scan from gallery and pay. "
                       f"Slots: {', '.join(picked)}")

    # Keep the session open and watch for the result
    deadline = time.time() + PAY_WAIT
    while time.time() < deadline:
        page.wait_for_timeout(3000)
        f, ftxt = best_rz_frame(page)
        try:
            ptxt = page.inner_text("body")
        except Exception:
            ptxt = ""
        if re.search(r"payment (is )?successful|booking (is )?confirmed|registration (is )?(confirmed|successful)|thank you",
                     ftxt + " " + ptxt, re.I) and "Proceed to Payment" not in ptxt[:2000] + ftxt:
            page.screenshot(path="done.png")
            telegram_photo("done.png", "Payment looks successful")
            telegram("Payment looks successful for:\n" + "\n".join(picked))
            return
        if re.search(r"payment failed|transaction failed", ftxt, re.I):
            shot(page, "done.png")
            telegram_photo("done.png", "Payment failed")
            telegram("Payment failed for:\n" + "\n".join(picked) + f"\nTry manually: {URL}")
            return
    page.screenshot(path="done.png")
    telegram_photo("done.png", "Timed out waiting for payment")
    telegram(f"Stopped waiting after {PAY_WAIT // 60} minutes. "
             f"If you didn't pay, the slot may be released.\nBook manually: {URL}")


# ---------- booking ----------
def book_slots(browser, targets, all_names):
    """Tick every target slot, fill the form once, submit, then run the payment flow."""
    ctx = browser.new_context(user_agent=UA, locale="en-IN", timezone_id="Asia/Kolkata",
                              viewport={"width": 1280, "height": 900})
    ctx.add_init_script(HIDE_AUTOMATION)
    page = ctx.new_page()
    try:
        load_page(page)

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

        page.get_by_role("button", name=re.compile(r"proceed to payment", re.I)).click()
        telegram("Form submitted for:\n" + "\n".join(picked) + "\nOpening payment...")
        pay_flow(page, picked)
    finally:
        ctx.close()


def book_all(browser, targets, all_names):
    try:
        book_slots(browser, targets, all_names)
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
        browser = p.chromium.launch(args=["--disable-blink-features=AutomationControlled"])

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