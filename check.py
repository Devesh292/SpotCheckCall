import atexit, json, os, re, shutil, subprocess, sys, time, urllib.parse, urllib.request
from playwright.sync_api import sync_playwright

URL = "https://www.micheck123.com/book"
SPOTS_API = "https://micheck123.com/api/spots/"
STATE = "state.json"
RUN_MINUTES = 340      # how long one job keeps checking
INTERVAL = 60          # seconds between checks
USER = "deveshsalke"
MAX_SPOKEN = 3         # max slots read out in the voice message
PAY_WAIT = 120 if os.environ.get("TEST_BOOK") == "true" else 480   # seconds to hold the payment session

# Booking window, 24h clock, both ends inclusive: 6:30 PM to 9:30 PM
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

FRAME_DOM_JS = """
() => ({
  htmlLen: document.documentElement.outerHTML.length,
  bodyKids: document.body ? document.body.children.length : -1,
  shadowRoots: Array.from(document.querySelectorAll('*')).filter(e => e.shadowRoot).length,
  title: document.title
})
"""

IFRAME_STYLE_JS = """
() => Array.from(document.querySelectorAll('iframe'))
  .filter(f => (f.src || '').includes('razorpay') || (f.className || '').includes('razorpay'))
  .map(f => {
    const cs = getComputedStyle(f);
    const p = f.parentElement;
    const pcs = p ? getComputedStyle(p) : null;
    return {cls: f.className, display: cs.display, visibility: cs.visibility,
            opacity: cs.opacity, w: cs.width, h: cs.height,
            parentClass: p ? p.className : null, parentDisplay: pcs ? pcs.display : null};
  })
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
    """Start a virtual screen so Chrome can run headed (payment widgets prefer it)."""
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


def short(s, n=200):
    return SECRET_RE.sub("<redacted>", (s or "").replace("\n", " "))[:n]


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
        load_page(page)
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


def wait_checkout_ready(page, timeout=40):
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


def iframe_info(page):
    """Is the checkout iframe element present, visible, and how is it styled?"""
    try:
        loc = page.locator("iframe.razorpay-checkout-frame, iframe[src*='razorpay']")
        n = loc.count()
        if n == 0:
            return "iframe elements: 0"
        parts = []
        for i in range(min(n, 3)):
            el = loc.nth(i)
            parts.append(f"#{i} visible={el.is_visible()} box={el.bounding_box()}")
        style = page.evaluate(IFRAME_STYLE_JS)
        return "iframe elements: " + "; ".join(parts) + f"\niframe CSS: {style}"
    except Exception as e:
        return f"iframe info failed: {str(e)[:100]}"


def main_page_state(page):
    """What the booking page itself says after the clicks."""
    out = []
    try:
        out.append("Razorpay object on page: " + str(page.evaluate("typeof window.Razorpay")))
    except Exception:
        pass
    try:
        btns = [b.strip().replace("\n", " ") for b in page.locator("button").all_inner_texts() if b.strip()]
        out.append("Page buttons: " + " / ".join(btns[:12]))
    except Exception:
        pass
    try:
        alerts = page.locator("[role=alert], [class*=toast i], [class*=error i], [class*=Toastify]").all_inner_texts()
        alerts = [a.strip().replace("\n", " ") for a in alerts if a.strip()]
        out.append("Alerts/errors on page: " + (" | ".join(alerts)[:300] or "none"))
    except Exception:
        pass
    return "\n".join(out)


def attach_sniffers(ctx, page, info):
    """Record the site's own API calls, Razorpay API traffic and any upi:// link."""
    def on_response(r):
        try:
            u = r.url
            rt = r.request.resource_type
            if "micheck123.com" in u:
                if rt in ("xhr", "fetch") and (r.request.method != "GET" or "_rsc" not in u):
                    body = ""
                    try:
                        body = short(r.text(), 1500 if "pre-booking" in u else 300)
                    except Exception:
                        pass
                    path = u.split("?")[0].split("micheck123.com")[-1]
                    info["site"].append(f"{r.status} {r.request.method} {path} -> {body}")
                    if r.request.method != "GET":
                        info["writes"].append((r.status, r.request.method, path, body))
                return
            if "razorpay" not in u:
                return
            if "checkout-static" in u or re.search(r"\.(js|css|woff2?|png|svg|jpg|gif)(\?|$)", u):
                info["static"] += 1
                return
            info["log"].append(f"{r.status} {r.request.method} {u.split('?')[0][-80:]}")
            ct = (r.headers.get("content-type") or "").lower()
            if "json" in ct or "text" in ct or "javascript" in ct:
                t = r.text().replace("\\u0026", "&").replace("\\/", "/").replace("&amp;", "&")
                for m in re.findall(r"upi://pay\?[^\"'\s\\<>]+", t):
                    if m not in info["upi"]:
                        info["upi"].append(m)
        except Exception:
            pass

    def on_failed(req):
        try:
            if "razorpay" in req.url or "micheck123" in req.url:
                info["log"].append(f"FAILED {req.url.split('?')[0][-70:]} {req.failure}")
        except Exception:
            pass

    def on_console(msg):
        try:
            if msg.type in ("error", "warning") and len(info["console"]) < 12:
                info["console"].append(f"{msg.type}: {short(msg.text, 160)}")
        except Exception:
            pass

    def on_pageerror(err):
        try:
            if len(info["console"]) < 12:
                info["console"].append("pageerror: " + short(str(err), 160))
        except Exception:
            pass

    ctx.on("response", on_response)
    ctx.on("requestfailed", on_failed)
    page.on("console", on_console)
    page.on("pageerror", on_pageerror)


def send_upi_qr(links, picked):
    """Turn each upi:// link into a QR image and send it, plus the link text."""
    sent = 0
    for link in links[:2]:
        try:
            import qrcode
            qrcode.make(link).save("qr.png")
            telegram_photo("qr.png", "Scan this QR in any UPI app. Slots: " + ", ".join(picked))
            sent += 1
        except Exception as e:
            print("QR generation failed:", e)
        telegram("UPI payment link:\n" + link)
    return sent > 0


def pay_flow(page, picked, info, before):
    """Open the Razorpay checkout, send you a QR, hold the session, and report the hold status."""
    frame, text = wait_checkout_ready(page)
    ready = frame is not None and len(text) > 40 and bool(READY_RE.search(text))

    page.screenshot(path="state.png")
    telegram_photo("state.png", "Checkout state (full page)")

    try:
        dom = frame.evaluate(FRAME_DOM_JS) if frame else "no razorpay frame"
    except Exception as e:
        dom = f"could not read: {str(e)[:100]}"
    telegram("CHECKOUT DIAGNOSTICS\n"
             f"Chrome: {'headed (virtual display)' if os.environ.get('DISPLAY') else 'headless'}\n"
             f"{iframe_info(page)}\n"
             f"Frame DOM: {dom}\n"
             f"Static files loaded: {info['static']}\n"
             f"Text found in checkout: {len(text)} chars\n"
             f"{main_page_state(page)}")
    telegram("SITE API CALLS\n" + ("\n".join(info["site"][:15]) or "none")
             + "\n\nRAZORPAY API CALLS\n" + ("\n".join(info["log"][:25]) or "none")
             + "\n\nCONSOLE\n" + ("\n".join(info["console"]) or "none"))

    # Is the spot actually held on the site right now?
    after = spots_snapshot(page.request)
    if after is None:
        was_held = None
        telegram("HOLD CHECK: could not read the site's spot list.")
    else:
        lines, was_held = hold_lines(before, after, picked)
        telegram("HOLD CHECK (checkout open)\n" + "\n".join(lines))

    qr_sent = False
    if info["upi"]:
        qr_sent = send_upi_qr(info["upi"], picked)

    if ready:
        shot(page, "frame.png")
        telegram_photo("frame.png", "Checkout frame")
        # Contact screen first, if the checkout asks for one
        if frame.get_by_text(re.compile(r"\bUPI\b")).count() == 0:
            click_text(frame, r"^\s*Continue\s*$")
            page.wait_for_timeout(3000)
        click_text(frame, r"\bUPI\b")
        page.wait_for_timeout(3000)
        click_text(frame, r"UPI QR|Show QR|Scan|QR code")
        page.wait_for_timeout(4000)
        shot(page, "pay.png")
        telegram_photo("pay.png", "Payment screen. If this shows a QR, save the image and scan it "
                                  "from the gallery in PhonePe/GPay.")
        if info["upi"] and not qr_sent:
            send_upi_qr(info["upi"], picked)
    elif not info["upi"]:
        telegram("Checkout did not open and no UPI link was found. "
                 f"Check the diagnostics above.\nBook manually: {URL}")
        return

    # Keep the session open (pay while this is running) and watch for the result
    started_wait = time.time()
    deadline = started_wait + PAY_WAIT
    last_check = time.time()
    seen = len(info["writes"])
    while time.time() < deadline:
        page.wait_for_timeout(3000)

        # Anything the site itself does while we wait (payment verification, cancellation, ...)
        for st, mth, path, body in info["writes"][seen:]:
            telegram(f"Site call: {st} {mth} {path}\n{body[:300]}")
            if st in (200, 201) and re.search(r"verify|confirm|capture|success", path.lower()):
                telegram("The site confirmed the payment for:\n" + "\n".join(picked))
                return
        seen = len(info["writes"])

        # Is the hold still there?
        if time.time() - last_check >= 30:
            last_check = time.time()
            now = spots_snapshot(page.request)
            if now is not None and was_held:
                lines, still = hold_lines(before, now, picked)
                if not still:
                    was_held = False
                    telegram(f"HOLD RELEASED after {int(time.time() - started_wait)}s\n"
                             + "\n".join(lines))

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
    telegram(f"Stopped waiting after {PAY_WAIT}s. "
             f"If you didn't pay, the slot may be released.\nBook manually: {URL}")


# ---------- booking ----------
def book_slots(browser, targets):
    """Tick every target slot, fill the form once, submit, open Razorpay, then run the payment flow.
    Returns (picked, spot counts from before the hold)."""
    ctx = browser.new_context(user_agent=UA, locale="en-IN", timezone_id="Asia/Kolkata",
                              viewport={"width": 1280, "height": 900})
    ctx.add_init_script(HIDE_AUTOMATION)
    page = ctx.new_page()
    info = {"log": [], "site": [], "writes": [], "upi": [], "console": [], "static": 0}
    try:
        load_page(page)
        attach_sniffers(ctx, page, info)

        # Fresh read of the page we are about to click, so positions always match
        slots, order = read_slots(page)
        labels = page.locator("label:has(input[type=checkbox])")
        before = spots_snapshot(page.request)      # spot counts before we hold anything

        picked = []
        for name in targets:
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
            raise RuntimeError("No slot could be selected (probably taken already)")

        page.locator("input[type=text][required]").first.fill(NAME)
        page.locator("input[type=email]").first.fill(EMAIL)
        page.locator("input[type=tel]").first.fill(MOBILE)

        page.get_by_role("button", name=re.compile(r"proceed to payment", re.I)).click()
        telegram("Form submitted for:\n" + "\n".join(picked) + "\nLooking for the Razorpay pay button...")

        # Step 2: the site shows a "Pay Rs.X with Razorpay" button that opens the popup.
        # The pattern can't match "Cancel Payment".
        pay_btn = page.get_by_role("button", name=re.compile(r"^\s*Pay\b.*Razorpay", re.I)).first
        try:
            pay_btn.wait_for(state="visible", timeout=30000)
            label = " ".join(pay_btn.inner_text().split())
            pay_btn.click()
            telegram(f"Clicked: {label}\nOpening checkout...")
        except Exception as e:
            telegram("Could not find or click the 'Pay with Razorpay' button: "
                     + str(e).splitlines()[0])

        pay_flow(page, picked, info, before)
        return picked, before
    finally:
        ctx.close()


def book_all(browser, targets):
    try:
        picked, before = book_slots(browser, targets)
    except Exception as e:
        print("Booking failed:", e)
        try:
            telegram(f"Booking FAILED: {str(e).splitlines()[0]}\n"
                     f"Slots: {', '.join(targets)}\nBook manually: {URL}")
        except Exception as e2:
            print("Telegram failed:", e2)
        return

    # Test mode only: does the hold survive after the script's browser session closes?
    if os.environ.get("TEST_BOOK") == "true":
        try:
            time.sleep(5)
            ctx = browser.new_context(user_agent=UA)
            try:
                after = spots_snapshot(ctx.request)
            finally:
                ctx.close()
            if after is None:
                telegram("HOLD CHECK (after the session closed): could not read the site's spot list.")
            else:
                lines, _ = hold_lines(before, after, picked)
                telegram("HOLD CHECK (after the script closed its session)\n" + "\n".join(lines)
                         + "\n\nNote: if you paid during the test, HELD here just means the spot is booked.")
        except Exception as e:
            print("Final hold check failed:", e)


# ---------- main ----------
def main():
    if os.environ.get("TEST") == "true":
        print("TEST MODE: forcing a call and a Telegram message")
        call(["Monday 6:30 PM", "Tuesday 7:30 PM"])
        telegram("Test message from slot checker")
        return

    ensure_qrcode()
    start_display()

    try:
        prev = set(json.load(open(STATE)))
    except Exception:
        prev = set()

    headed = bool(os.environ.get("DISPLAY"))
    print("Browser mode:", "headed (virtual display)" if headed else "headless")

    end = time.time() + RUN_MINUTES * 60
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=not headed,
            args=["--disable-blink-features=AutomationControlled"])

        if os.environ.get("TEST_BOOK") == "true":
            print("TEST_BOOK: booking the first open slot, ignoring the time window")
            try:
                slots = fetch_slots(browser)
                open_now = [k for k, v in slots.items() if v]
                print(f"{len(open_now)} open of {len(slots)}")
                if open_now:
                    book_all(browser, open_now[:1])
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
                    if targets:
                        try:
                            call(targets)
                        except Exception as e:
                            print("Call failed:", e)
                        book_all(browser, targets)
            except Exception as e:
                print(time.strftime("%H:%M:%S"), "Check failed:", str(e).splitlines()[0])
            if time.time() + INTERVAL > end:
                break
            time.sleep(max(0, INTERVAL - (time.time() - started)))
        browser.close()


main()
