import atexit, json, os, re, shutil, subprocess, sys, threading, time, urllib.parse, urllib.request
from playwright.sync_api import sync_playwright

URL = "https://www.micheck123.com/book"
SPOTS_API = "https://micheck123.com/api/spots/"
STATE = "state.json"
RUN_MINUTES = 340      # how long one job keeps checking
INTERVAL = 60          # seconds between checks (lower = faster detection, more load on the site)
USER = "deveshsalke"
MAX_SPOKEN = 3         # max slots read out in the voice message

TEST_BOOK = os.environ.get("TEST_BOOK") == "true"
PAY_WAIT = 180 if TEST_BOOK else 480   # seconds to keep the payment sessions open for you
ONE_QR_PER_SLOT = True                 # False = one combined booking and one QR for all slots
MAX_QR = 4                             # max slots booked per round
TEST_SLOTS = 3                         # slots booked in booking-test mode

# Booking window, 24h clock, both ends inclusive: 6:30 PM to 9:30 PM
# (calls go out for ANY newly opened slot; only these are auto-booked)
WIN_START = 18 * 60 + 30
WIN_END = 21 * 60 + 30

# Hardcoded for testing. Environment variables / secrets override these if set.
NAME = os.environ.get("BOOK_NAME") or "Devesh Salke"
EMAIL = os.environ.get("BOOK_EMAIL") or "salkedevesh@gmail.com"
MOBILE = os.environ.get("BOOK_MOBILE") or "8369668005"
TG_TOKEN = os.environ.get("TG_TOKEN") or "9233680121:AAF1atm9m3gVylTUhqEY6lsT7y9ym4rtxVQ"
TG_CHAT = os.environ.get("TG_CHAT") or "8842679955"

TIME_FIND = re.compile(r"\d{1,2}:\d{2}\s*[AP]M", re.I)
SECRET_RE = re.compile(r"[A-Za-z0-9_\-]{40,}")
READY_RE = re.compile(r"UPI|Card|Netbanking|Wallet|Pay|Continue|Contact|Mobile|Phone|Email", re.I)
SUCCESS_RE = re.compile(r"payment (is )?successful|booking (is )?confirmed|registration (is )?(confirmed|successful)", re.I)
FAIL_RE = re.compile(r"payment failed|transaction failed", re.I)
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

HIDE_AUTOMATION = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
window.chrome = window.chrome || {runtime: {}};
Object.defineProperty(navigator, 'languages', {get: () => ['en-IN', 'en']});
"""

# Visible text, including text inside shadow DOM.
VISIBLE_TEXT_JS = """
() => {
  const out = [];
  const skip = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT']);
  const walk = (node) => {
    if (!node) return;
    if (node.nodeType === 3) {
      const s = node.textContent.trim();
      if (s && node.parentElement && !skip.has(node.parentElement.tagName)) out.push(s);
      return;
    }
    if (node.nodeType === 1 && skip.has(node.tagName)) return;
    if (node.shadowRoot) walk(node.shadowRoot);
    node.childNodes.forEach(walk);
  };
  walk(document.body || document.documentElement);
  return out.join(' | ');
}
"""

# Reads every slot checkbox in page order, with the day heading it sits under.
SLOTS_JS = """
() => {
  const days = ['monday','tuesday','wednesday','thursday','friday','saturday','sunday'];
  const labels = Array.from(document.querySelectorAll('label'))
    .filter(l => l.querySelector('input[type=checkbox]'));
  const heads = Array.from(document.querySelectorAll('*')).filter(e => {
    if (e.children.length !== 0) return false;
    const t = (e.textContent || '').trim().toLowerCase();
    return t.length > 0 && t.length < 30 && days.some(d => t.startsWith(d));
  });
  const all = [];
  labels.forEach((el, i) => all.push({el: el, kind: 'slot', i: i}));
  heads.forEach(el => all.push({el: el, kind: 'day'}));
  all.sort((a, b) =>
    (a.el.compareDocumentPosition(b.el) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);
  let day = null;
  const out = [];
  all.forEach(x => {
    if (x.kind === 'day') { day = x.el.textContent.trim(); }
    else {
      const box = x.el.querySelector('input[type=checkbox]');
      out.push({
        day: day,
        text: (x.el.innerText || '').replace(/\\s+/g, ' ').trim(),
        disabled: !!(box && box.disabled),
        index: x.i
      });
    }
  });
  return out;
}
"""


# ---------- environment setup ----------
def ensure_qrcode():
    try:
        import qrcode  # noqa: F401
    except ImportError:
        try:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "qrcode[pil]"],
                           check=True, timeout=120)
            print("Installed qrcode")
        except Exception as e:
            print("Could not install qrcode:", e)


def start_display():
    """Start a virtual screen so Chrome can run headed (the payment popup needs it)."""
    if os.environ.get("DISPLAY"):
        return
    if not shutil.which("Xvfb"):
        print("Xvfb not found; running headless")
        return
    try:
        proc = subprocess.Popen(["Xvfb", ":99", "-screen", "0", "1280x1024x24"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        atexit.register(proc.terminate)
        time.sleep(2)
        os.environ["DISPLAY"] = ":99"
    except Exception as e:
        print("Could not start Xvfb:", e)


def launch(p, headed):
    return p.chromium.launch(headless=not headed,
                             args=["--disable-blink-features=AutomationControlled"])


def short(s, n=200):
    return SECRET_RE.sub("<redacted>", (s or "").replace("\n", " "))[:n]


# ---------- page loading ----------
def load_page(page, settle=True):
    """Open the booking page, retrying on timeouts. settle=False skips the extra wait (faster)."""
    last = None
    for attempt in range(1, 4):
        try:
            page.goto(URL, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_selector(r"text=/\d{1,2}:\d{2}\s*[AP]M/i", timeout=60000)
            if settle:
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


# ---------- reading slots ----------
def read_slots(page):
    """Returns (slots, order): slots[name] = True if open, order[name] = checkbox position."""
    rows = page.evaluate(SLOTS_JS)
    slots, order = {}, {}
    for r in rows:
        text = r["text"]
        name = re.sub(r"spots full", "", text, flags=re.I)
        name = re.sub(r"\s+", " ", name).strip()
        key = f"{r['day']} {name}" if r["day"] else name
        base, n = key, 2
        while key in slots:                      # keep duplicates distinct
            key = f"{base} #{n}"
            n += 1
        slots[key] = not (r["disabled"] or "spots full" in text.lower())
        order[key] = r["index"]
    return slots, order


def fetch_slots(browser):
    ctx = browser.new_context(user_agent=UA)
    page = ctx.new_page()
    try:
        load_page(page, settle=False)
        return read_slots(page)[0]
    finally:
        ctx.close()


# ---------- the site's own spot counts (used to check the hold) ----------
def fmt_time(t):
    """'17:00:00' -> '5:00 PM'"""
    try:
        h, m = int(t[0:2]), int(t[3:5])
    except Exception:
        return str(t)
    return f"{(h % 12) or 12}:{m:02d} {'PM' if h >= 12 else 'AM'}"


def parse_spots(txt):
    try:
        data = json.loads(txt)
    except Exception:
        return None
    if isinstance(data, dict):
        data = data.get("results") or data.get("spots") or data.get("data") or []
    return data if isinstance(data, list) else None


def spots_snapshot(req):
    """Read the spot list straight from the site's API. `req` is page.request or ctx.request."""
    try:
        resp = req.get(SPOTS_API, timeout=30000,
                       headers={"Accept": "application/json",
                                "Origin": "https://www.micheck123.com",
                                "Referer": URL})
        return parse_spots(resp.text())
    except Exception as e:
        print("Spots snapshot failed:", str(e)[:100])
        return None


def spot_matches(name, e):
    day = str(e.get("show_label", "")).lower()
    t = fmt_time(str(e.get("time", "")))
    return (name.lower().startswith(day)
            and re.search(r"(?<!\d)" + re.escape(t) + r"(?!\d)", name) is not None)


def snap_for(snapshot, picked):
    """Match the slots we booked to entries in the site's spot list."""
    out = {}
    for e in snapshot or []:
        if not isinstance(e, dict):
            continue
        for name in picked:
            if name not in out and spot_matches(name, e):
                out[name] = (e.get("spots_remaining"), e.get("max_slots"), e.get("is_full"))
    return out


def hold_lines(before, after, picked):
    """Compare spot counts before and after. Returns (lines, all_held)."""
    b, a = snap_for(before, picked), snap_for(after, picked)
    lines, all_held = [], True
    for name in picked:
        if name in b and name in a:
            rb, ra = b[name][0], a[name][0]
            held = rb is not None and ra is not None and ra < rb
            all_held = all_held and held
            lines.append(f"{name}\n  remaining {rb} -> {ra} (max {a[name][1]}) => "
                         f"{'HELD' if held else 'NOT HELD'}")
        else:
            all_held = False
            lines.append(f"{name}: not found in the site's spot list")
    return lines, all_held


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


def alert_async(slots_open):
    """Place the call in the background (with one retry) so scanning and booking never wait on it."""
    def run():
        for attempt in (1, 2):
            try:
                call(slots_open)
                return
            except Exception as e:
                print(f"Call attempt {attempt} failed:", e)
                time.sleep(2)
    t = threading.Thread(target=run)
    t.start()
    return t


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
    """Visible text of a frame, ignoring script/style content, piercing shadow DOM."""
    try:
        return frame.evaluate(VISIBLE_TEXT_JS) or ""
    except Exception:
        return ""


def best_rz_frame(page):
    """The Razorpay frame with the most visible content, and its text."""
    best, best_txt = None, ""
    for f in page.frames:
        if "razorpay" not in (f.url or ""):
            continue
        t = vis_text(f)
        if best is None or len(t) > len(best_txt):
            best, best_txt = f, t
    return best, best_txt


def click_text(frame, pattern, timeout=3000):
    try:
        frame.get_by_text(re.compile(pattern, re.I)).first.click(timeout=timeout)
        return True
    except Exception:
        return False


def attach_sniffers(ctx, info):
    """Record the site's write calls and any upi:// payment link in Razorpay's responses."""
    def on_response(r):
        try:
            u = r.url
            rt = r.request.resource_type
            if "micheck123.com" in u:
                if rt in ("xhr", "fetch") and r.request.method != "GET":
                    body = ""
                    try:
                        body = short(r.text(), 1500 if "pre-booking" in u else 300)
                    except Exception:
                        pass
                    path = u.split("?")[0].split("micheck123.com")[-1]
                    info["writes"].append((r.status, r.request.method, path, body))
                return
            if "razorpay" not in u:
                return
            if "checkout-static" in u or re.search(r"\.(js|css|woff2?|png|svg|jpg|gif)(\?|$)", u):
                return
            ct = (r.headers.get("content-type") or "").lower()
            if "json" in ct or "text" in ct or "javascript" in ct:
                t = r.text().replace("\\u0026", "&").replace("\\/", "/").replace("&amp;", "&")
                for m in re.findall(r"upi://pay\?[^\"'\s\\<>]+", t):
                    if m not in info["upi"]:
                        info["upi"].append(m)
        except Exception:
            pass

    ctx.on("response", on_response)


def wait_for_upi(page, info, timeout=45):
    end = time.time() + timeout
    while time.time() < end:
        if info["upi"]:
            return info["upi"][0]
        page.wait_for_timeout(1000)
    return None


def send_upi_qr(link, label, idx):
    """Turn the upi:// link into a QR image and send it with the slot name and amount."""
    amt = re.search(r"[?&]am=([\d.]+)", link)
    cap = f"Slot: {label}" + (f" - Rs {amt.group(1)}" if amt else "")
    try:
        import qrcode
        path = f"qr_{idx}.png"
        qrcode.make(link).save(path)
        telegram_photo(path, "Scan in any UPI app. " + cap)
    except Exception as e:
        print("QR generation failed:", e)
    telegram(f"UPI link for {label}:\n{link}")


# ---------- booking ----------
def book_session(browser, names, idx):
    """Open one browser session, tick `names`, fill the form, open Razorpay, send the QR.
    Returns a session dict that is kept open so the spot stays held."""
    ctx = browser.new_context(user_agent=UA, locale="en-IN", timezone_id="Asia/Kolkata",
                              viewport={"width": 1280, "height": 900})
    ctx.add_init_script(HIDE_AUTOMATION)
    page = ctx.new_page()
    info = {"writes": [], "upi": []}
    try:
        load_page(page)
        attach_sniffers(ctx, info)

        # Fresh read of the page we are about to click, so positions always match
        slots, order = read_slots(page)
        labels = page.locator("label:has(input[type=checkbox])")
        before = spots_snapshot(page.request)      # spot counts before we hold anything

        picked = []
        for name in names:
            if name not in order:
                print("Skipping, slot not on page anymore:", name)
                continue
            if not slots[name]:
                print("Skipping, already full:", name)
                continue
            lab = labels.nth(order[name])
            box = lab.locator("input[type=checkbox]")
            lab.click(timeout=5000)
            if box.is_checked():
                picked.append(name)

        if not picked:
            raise RuntimeError("slot could not be selected (probably taken already)")

        page.locator("input[type=text][required]").first.fill(NAME)
        page.locator("input[type=email]").first.fill(EMAIL)
        page.locator("input[type=tel]").first.fill(MOBILE)
        page.get_by_role("button", name=re.compile(r"proceed to payment", re.I)).click()

        # Did the site accept the pre-booking?
        for _ in range(20):
            pre = [w for w in info["writes"] if "pre-booking" in w[2]]
            if pre:
                if pre[0][0] >= 400:
                    raise RuntimeError(f"site refused the pre-booking: {pre[0][3][:200]}")
                break
            page.wait_for_timeout(1000)

        # The site then shows a "Pay Rs.X with Razorpay" button; "Cancel Payment" doesn't match
        pay_btn = page.get_by_role("button", name=re.compile(r"^\s*Pay\b.*Razorpay", re.I)).first
        pay_btn.wait_for(state="visible", timeout=30000)
        pay_btn.click()

        link = wait_for_upi(page, info)
        if not link:
            # Fallback: click through the checkout to UPI QR
            frame, _ = best_rz_frame(page)
            if frame:
                click_text(frame, r"\bUPI\b")
                page.wait_for_timeout(2000)
                click_text(frame, r"UPI QR|Show QR|Scan|QR code")
            link = wait_for_upi(page, info, timeout=12)
        if not link:
            page.screenshot(path=f"nolink_{idx}.png")
            telegram_photo(f"nolink_{idx}.png", f"No UPI link found for {', '.join(picked)}")
            raise RuntimeError("no UPI link found")

        label = ", ".join(picked)
        send_upi_qr(link, label, idx)
        return {"ctx": ctx, "page": page, "info": info, "picked": picked,
                "before": before, "label": label, "done": False, "held": None, "seen": 0}
    except Exception:
        ctx.close()
        raise


def hold_sessions(sessions):
    """Keep every payment session open (this keeps the spots held) and watch for the results."""
    try:
        for s in sessions:
            s["seen"] = len(s["info"]["writes"])
        snap = spots_snapshot(sessions[0]["page"].request)
        for s in sessions:
            if snap is None:
                telegram("HOLD CHECK: could not read the site's spot list.")
                break
            lines, held = hold_lines(s["before"], snap, s["picked"])
            s["held"] = held
            telegram("HOLD CHECK (checkout open)\n" + "\n".join(lines))

        start = time.time()
        deadline = start + PAY_WAIT
        last = start
        while time.time() < deadline and not all(s["done"] for s in sessions):
            live = next(s for s in sessions if not s["done"])
            live["page"].wait_for_timeout(3000)

            for s in sessions:
                if s["done"]:
                    continue
                w = s["info"]["writes"]
                new, s["seen"] = w[s["seen"]:], len(w)
                for st, mth, path, body in new:
                    telegram(f"[{s['label']}] site call: {st} {mth} {path}\n{body[:300]}")
                    if st in (200, 201) and re.search(r"verify|confirm|capture|success", path.lower()):
                        telegram(f"Site confirmed payment for: {s['label']}")
                        s["done"] = True
                if s["done"]:
                    continue
                f, ftxt = best_rz_frame(s["page"])
                try:
                    ptxt = s["page"].inner_text("body")
                except Exception:
                    ptxt = ""
                text = ftxt + " " + ptxt
                if SUCCESS_RE.search(text) and "Proceed to Payment" not in ptxt[:2000]:
                    telegram(f"Payment looks successful for: {s['label']}")
                    s["done"] = True
                elif FAIL_RE.search(ftxt):
                    telegram(f"Payment failed for: {s['label']}\nTry manually: {URL}")
                    s["done"] = True

            if time.time() - last >= 30:
                last = time.time()
                snap = spots_snapshot(live["page"].request)
                if snap is not None:
                    for s in sessions:
                        if s["done"] or not s["held"]:
                            continue
                        lines, still = hold_lines(s["before"], snap, s["picked"])
                        if not still:
                            s["held"] = False
                            telegram(f"HOLD RELEASED after {int(time.time() - start)}s\n"
                                     + "\n".join(lines))

        for s in sessions:
            if not s["done"]:
                telegram(f"Stopped waiting after {PAY_WAIT}s for: {s['label']}\n"
                         f"If you didn't pay, the spot may be released.\nBook manually: {URL}")
    finally:
        for s in sessions:
            try:
                s["ctx"].close()
            except Exception:
                pass


def book_all(browser, targets):
    if ONE_QR_PER_SLOT:
        groups = [[t] for t in targets[:MAX_QR]]
        if len(targets) > MAX_QR:
            telegram(f"{len(targets)} slots opened; booking the first {MAX_QR}. "
                     f"Others: {', '.join(targets[MAX_QR:])}\nBook manually: {URL}")
    else:
        groups = [targets]

    sessions = []
    for i, g in enumerate(groups, 1):
        try:
            sessions.append(book_session(browser, g, i))
        except Exception as e:
            print("Booking failed:", e)
            try:
                telegram(f"Booking FAILED for {', '.join(g)}: {str(e).splitlines()[0]}\n"
                         f"Book manually: {URL}")
            except Exception as e2:
                print("Telegram failed:", e2)

    if not sessions:
        return
    try:
        telegram(f"{len(sessions)} payment QR(s) sent. Pay within {PAY_WAIT // 60} minutes; "
                 "the spots stay held while this session is open.")
    except Exception:
        pass
    hold_sessions(sessions)

    # Test mode only: does the hold survive after the sessions close?
    if TEST_BOOK:
        try:
            time.sleep(5)
            ctx = browser.new_context(user_agent=UA)
            try:
                snap = spots_snapshot(ctx.request)
            finally:
                ctx.close()
            if snap is None:
                telegram("HOLD CHECK (after sessions closed): could not read the site's spot list.")
            else:
                out = []
                for s in sessions:
                    out += hold_lines(s["before"], snap, s["picked"])[0]
                telegram("HOLD CHECK (after the script closed its sessions)\n" + "\n".join(out)
                         + "\n\nNote: if you paid during the test, HELD just means the spot is booked.")
        except Exception as e:
            print("Final hold check failed:", e)


# ---------- booking worker (runs as its own process so scanning never pauses) ----------
def run_booking_worker(targets):
    start_display()
    headed = bool(os.environ.get("DISPLAY"))
    print("Booking worker for:", targets, "| browser:", "headed" if headed else "headless")
    with sync_playwright() as p:
        browser = launch(p, headed)
        try:
            book_all(browser, targets)
        finally:
            browser.close()


def spawn_booking(targets):
    try:
        return subprocess.Popen([sys.executable, "-u", os.path.abspath(__file__),
                                 "--book", json.dumps(targets)])
    except Exception as e:
        print("Could not start booking worker:", e)
        try:
            telegram(f"Could not start auto-booking: {e}\nBook manually: {URL}")
        except Exception:
            pass
        return None


# ---------- main ----------
def main():
    if "--book" in sys.argv:
        run_booking_worker(json.loads(sys.argv[sys.argv.index("--book") + 1]))
        return

    if os.environ.get("TEST") == "true":
        print("TEST MODE: forcing a call and a Telegram message")
        call(["Monday 6:30 PM", "Tuesday 7:30 PM"])
        telegram("Test message from slot checker")
        return

    ensure_qrcode()
    start_display()

    if TEST_BOOK:
        print(f"TEST_BOOK: booking up to {TEST_SLOTS} open slots, ignoring the time window")
        headed = bool(os.environ.get("DISPLAY"))
        with sync_playwright() as p:
            browser = launch(p, headed)
            try:
                slots = fetch_slots(browser)
                open_now = [k for k, v in slots.items() if v]
                print(f"{len(open_now)} open of {len(slots)}")
                if open_now:
                    book_all(browser, open_now[:TEST_SLOTS])
                else:
                    print("No open slot to test with")
                    telegram("Booking test: no open slot right now.")
            except Exception as e:
                print("Test booking failed:", e)
                telegram(f"Booking test FAILED: {str(e).splitlines()[0]}")
            browser.close()
        return

    try:
        prev = set(json.load(open(STATE)))
    except Exception:
        prev = set()

    print("Scanner: fast headless browser; bookings run in separate headed workers")
    procs = []
    end = time.time() + RUN_MINUTES * 60
    with sync_playwright() as p:
        browser = launch(p, headed=False)          # scanning never needs a visible browser
        while True:
            started = time.time()
            try:
                slots = fetch_slots(browser)
                if not slots:
                    print(time.strftime("%H:%M:%S"), "No slots found")
                else:
                    available = {k for k, v in slots.items() if v}
                    new = sorted(available - prev)
                    targets = [s for s in new if in_window(s)]
                    print(time.strftime("%H:%M:%S"),
                          f"{len(available)} open of {len(slots)}; "
                          f"new: {new or 'none'}; in window: {targets or 'none'}")
                    prev = available
                    json.dump(sorted(prev), open(STATE, "w"))
                    if new:
                        alert_async(new)                       # call for ANY new slot, right away
                    if targets:
                        procs.append(spawn_booking(targets))   # book without pausing the scan
                    procs = [pr for pr in procs if pr and pr.poll() is None]
            except Exception as e:
                print(time.strftime("%H:%M:%S"), "Check failed:", str(e).splitlines()[0])
            if time.time() + INTERVAL > end:
                break
            time.sleep(max(0, INTERVAL - (time.time() - started)))
        browser.close()

    # Let any running booking finish before the job ends
    for pr in procs:
        if pr and pr.poll() is None:
            try:
                pr.wait(timeout=PAY_WAIT + 300)
            except Exception:
                pr.kill()


main()