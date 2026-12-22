"""
بوت متابعة طلبات خمسات (قسم "طلبات الخدمات غير الموجودة") وإرسال الجديد منها
على تليجرام بعد فلترته بالكلمات المفتاحية.

المتغيرات البيئية (تتضبط كـ Secrets في GitHub):
  TELEGRAM_TOKEN   توكن البوت من @BotFather          (إجباري)
  TELEGRAM_CHAT_ID رقم الشات بتاعك                    (إجباري)
  KEYWORDS         كلمات مفصولة بفاصلة للفلترة. لو فاضي (الافتراضي) كل الطلبات بتوصل   (اختياري)
  MAX_NEW          أقصى عدد طلبات جديدة تتعالج في التشغيلة، افتراضي 25 (اختياري)
  FAIL_ALERT_AFTER عدد مرات الفشل المتتالية قبل ما يبعتلك تنبيه، افتراضي 3 (اختياري)
  MAX_AGE_HOURS    أقصى عمر للطلب بالساعات، الأقدم منه بيتعدّى. افتراضي 6، و0 = من غير حد (اختياري)
  LOOP_MINUTES     لو أكبر من 0 التشغيلة الواحدة بتفضل شغالة المدة دي وبتفحص كل LOOP_INTERVAL دقايق (افتراضي 0 = فحص واحد)
  LOOP_INTERVAL    الفاصل بين كل فحص والتاني بالدقايق داخل التشغيلة، افتراضي 5
  CHECK_AGES       لو true بيطبع عمر كل طلب في القايمة من غير ما يبعت أو يغيّر حاجة (للفحص بس)
"""
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

import requests
from bs4 import BeautifulSoup

BASE = "https://khamsat.com"
LIST_URL = f"{BASE}/community/requests"
SEEN_FILE = Path(__file__).with_name("seen.json")
SEEN_LIMIT = 3000

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
# "or" مش default في get(): الـ Secret لو مش متضاف بيوصل كنص فاضي مش None
KEYWORDS = [
    k.strip()
    for k in (os.environ.get("KEYWORDS") or "").replace("،", ",").split(",")
    if k.strip()
]
MAX_NEW = int(os.environ.get("MAX_NEW", "25"))
FAIL_ALERT_AFTER = int(os.environ.get("FAIL_ALERT_AFTER") or "3")
MAX_AGE_HOURS = float(os.environ.get("MAX_AGE_HOURS") or "6")
LOOP_MINUTES = float(os.environ.get("LOOP_MINUTES") or "0")
LOOP_INTERVAL = float(os.environ.get("LOOP_INTERVAL") or "5")
HEALTH_FILE = Path(__file__).with_name("health.json")
# نسخة من صفحة القايمة لما متلاقيش فيها طلبات (الـ workflow بيرفعها كـ artifact)
DEBUG_PAGE = Path(__file__).with_name("debug_page.html")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "ar,en;q=0.8",
}

# رابط الطلب شكله: /community/requests/795448-عنوان-الطلب
REQUEST_HREF = re.compile(r"/community/requests/(\d+)(?:-|$|/|\?)")


# ---------- تطبيع النص العربي عشان المطابقة تكون مرنة ----------
_DIACRITICS = re.compile(r"[\u0617-\u061A\u064B-\u0652\u0640]")


def normalize(text: str) -> str:
    text = _DIACRITICS.sub("", text or "")
    text = re.sub("[إأآ]", "ا", text)
    text = text.replace("ة", "ه").replace("ى", "ي")
    return text.lower()


NORM_KEYWORDS = [normalize(k) for k in KEYWORDS]


def matches(text: str) -> bool:
    if not NORM_KEYWORDS:
        return True
    t = normalize(text)
    return any(k in t for k in NORM_KEYWORDS)


# ---------- عمر الطلب ("تاريخ النشر: منذ 11 يوم و5 ساعات") ----------
_AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")

# (الوحدة المطبّعة، قيمتها بالساعات). المثنى (ساعتين/يومين...) معناه 2 من غير رقم.
# الترتيب مهم: الأطول الأول عشان "ساعتين" متتقرأش "ساع" + حاجة.
_UNITS = [
    (r"ثانيه|ثواني|ثوان", 1 / 3600, 1),
    (r"دقيقتين", 1 / 60, 2),
    (r"دقيقه|دقائق|دقايق", 1 / 60, 1),
    (r"ساعتين", 1, 2),
    (r"ساعات|ساعه", 1, 1),
    (r"يومين", 24, 2),
    (r"ايام|يوم", 24, 1),
    (r"اسبوعين", 24 * 7, 2),
    (r"اسابيع|اسبوع", 24 * 7, 1),
    (r"شهرين", 24 * 30, 2),
    (r"اشهر|شهور|شهر", 24 * 30, 1),
    (r"سنتين", 24 * 365, 2),
    (r"سنوات|سنه", 24 * 365, 1),
]
_UNIT_RE = "|".join(f"(?:{u})" for u, _, _ in _UNITS)
_PART = rf"(?:\d+\s*)?(?:{_UNIT_RE})"
# "منذ 11 يوم و5 ساعات" / "منذ ساعتين" / "منذ 3 ساعات و20 دقيقة"
_AGO_RE = re.compile(rf"منذ\s+({_PART}(?:\s*و\s*{_PART})*)")
_PART_RE = re.compile(rf"(\d+)?\s*({_UNIT_RE})")
_JUST_NOW = re.compile(r"منذ\s+(?:لحظات|لحظه|قليل)")
# "آخر تفاعل منذ ساعتين": ده وقت آخر رد مش وقت نشر الطلب، فبنشيله قبل ما نقرا العمر
_LAST_ACTIVITY = re.compile(rf"اخر\s*تفاعل\s*منذ\s+{_PART}(?:\s*و\s*{_PART})*")


def parse_age_hours(text: str):
    """بتحوّل نص زي "منذ 11 يوم و5 ساعات" لعدد ساعات. بترجّع None لو مفهمتش النص."""
    t = normalize(text).translate(_AR_DIGITS)
    t = re.sub(r"\s+", " ", t)
    m = _AGO_RE.search(t)
    if not m:
        return 0.0 if _JUST_NOW.search(t) else None
    hours = 0.0
    for num, unit in _PART_RE.findall(m.group(1)):
        for pattern, per_hour, default_count in _UNITS:
            if re.fullmatch(pattern, unit):
                hours += (int(num) if num else default_count) * per_hour
                break
    return hours


def card_text(a):
    """
    نص كارت الطلب في القايمة ("حازم ه. منذ 3 ساعات و5 دقائق") بعد ما نشيل عنوان الطلب
    و"آخر تفاعل منذ ...". بنطلع من رابط الطلب لأكبر عنصر فيه طلب واحد بس (الكارت).
    بترجّع None لو معرفتش نحدد الكارت.
    """
    node, card = a, None
    for _ in range(6):
        node = node.parent
        if node is None or node.name in ("body", "html"):
            break
        rids = {
            m.group(1)
            for h in node.find_all("a", href=True)
            if (m := REQUEST_HREF.search(h["href"]))
        }
        if len(rids) > 1:
            break
        card = node
    if card is None:
        return None
    text = normalize(card.get_text(" ", strip=True)).translate(_AR_DIGITS)
    title = normalize(a.get_text(" ", strip=True)).translate(_AR_DIGITS)
    if title:
        text = text.replace(title, " ", 1)
    return re.sub(r"\s+", " ", _LAST_ACTIVITY.sub(" ", text)).strip()


# كروت القايمة اللي معرفناش نقرا عمرها (للفحص بس): {id: بداية نص الكارت}
UNREAD_CARDS = {}


def published_age_hours(soup):
    """بتجيب عمر الطلب بالساعات من صفحته. بترجّع None لو معرفتش تحدده."""
    # 1) تاريخ ISO دقيق لو الصفحة بتوفره (meta أو وسم <time>)
    candidates = []
    for name in ("article:published_time", "og:published_time", "datePublished"):
        tag = soup.find("meta", attrs={"property": name}) or soup.find("meta", attrs={"name": name})
        if tag and tag.get("content"):
            candidates.append(tag["content"])
    candidates += [t["datetime"] for t in soup.find_all("time", datetime=True)]
    for value in candidates:
        try:
            dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max((datetime.now(timezone.utc) - dt).total_seconds() / 3600, 0.0)

    # 2) النص الظاهر: "تاريخ النشر ... منذ X"
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    m = re.search(r"تاريخ\s*النشر\s*[:：]?\s*(.{0,60})", text)
    if m:
        return parse_age_hours(m.group(1))
    return None


# ---------- الحالة (الطلبات اللي اتبعتت قبل كده) ----------
def load_seen():
    if SEEN_FILE.exists():
        try:
            return json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return None  # None = أول تشغيل


def save_seen(ids):
    SEEN_FILE.write_text(json.dumps(ids[-SEEN_LIMIT:], ensure_ascii=False), encoding="utf-8")


# ---------- حالة صحة البوت (عدد مرات الفشل المتتالية) ----------
class BotError(Exception):
    """فشل متوقع في جلب أو قراءة صفحات خمسات."""


def load_health():
    default = {"fails": 0, "alerted": False}
    if HEALTH_FILE.exists():
        try:
            data = json.loads(HEALTH_FILE.read_text(encoding="utf-8"))
            return {**default, **data}
        except json.JSONDecodeError:
            pass
    return default


def save_health(health):
    HEALTH_FILE.write_text(json.dumps(health, ensure_ascii=False), encoding="utf-8")


# ---------- جلب الصفحات ----------
_pw = {}


def _browser_get(url):
    """بيفتح الصفحة بمتصفح حقيقي (Chromium) عشان يعدّي تحدي JavaScript بتاع الموقع."""
    if "ctx" not in _pw:
        from playwright.sync_api import sync_playwright

        _pw["p"] = sync_playwright().start()
        _pw["browser"] = _pw["p"].chromium.launch()
        _pw["ctx"] = _pw["browser"].new_context(
            user_agent=HEADERS["User-Agent"], locale="ar-EG", extra_http_headers={"Accept-Language": HEADERS["Accept-Language"]}
        )
    page = _pw["ctx"].new_page()
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=45000)
        # لو فيه تحدي، نستنى لحد ما المحتوى الحقيقي يظهر.
        # الصفحة بتتحوّل (navigate) أثناء التحدي فـ page.content() ممكن يرمي خطأ؛ نتجاهله ونعيد المحاولة.
        html_ = ""
        for _ in range(25):
            try:
                html_ = page.content()
            except Exception as e:  # noqa: BLE001
                if "navigating" not in str(e) and "Execution context" not in str(e):
                    raise
                page.wait_for_timeout(1000)
                continue
            # صفحة القايمة: نستنى روابط الطلبات نفسها، مش أي محتوى
            ready = RAW_HREF.search(html_) if url == LIST_URL else "/community/" in html_
            if ready and len(html_) > 5000:
                return html_
            page.wait_for_timeout(1000)
        if not html_:
            try:
                page.wait_for_load_state("load", timeout=10000)
            except Exception:  # noqa: BLE001
                pass
            html_ = page.content()
        return html_
    finally:
        page.close()


def get(url):
    """requests الأول (أسرع)، ولو الرد فاضي أو متحجب نحوّل للمتصفح."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=30)
        if r.status_code == 200 and len(r.text) > 5000:
            return r.text
        print(f"requests -> {r.status_code}, {len(r.text)} chars; بحوّل للمتصفح")
    except requests.RequestException as e:
        print(f"requests فشل: {e}; بحوّل للمتصفح")
    try:
        return _browser_get(url)
    except Exception as e:  # noqa: BLE001
        print(f"المتصفح فشل ({e}); محاولة تانية")
        time.sleep(3)
        return _browser_get(url)


RAW_HREF = re.compile(r"/community/requests/(\d+)-([^\"'\s<>\\?#]+)")


def list_requests():
    """بترجّع [(id, title, url, age_hours أو None)]. ترتيب الصفحة حسب آخر تفاعل مش حسب النشر."""
    page = get(LIST_URL)
    print(f"الصفحة: {len(page)} حرف")
    soup = BeautifulSoup(page, "html.parser")
    found, ids = [], set()

    # 1) الروابط العادية في الصفحة
    for a in soup.find_all("a", href=True):
        m = REQUEST_HREF.search(a["href"])
        if not m:
            continue
        rid = m.group(1)
        title = a.get_text(" ", strip=True)
        if rid in ids or not title:
            continue
        ids.add(rid)
        url = a["href"] if a["href"].startswith("http") else BASE + a["href"]
        text = card_text(a)
        age = parse_age_hours(text) if text is not None else None
        if age is None:
            UNREAD_CARDS[rid] = (text or "")[:300]
        found.append((rid, title, url.split("?")[0], age))

    # 2) احتياطي: لو الروابط جوه JSON/سكريبت، نلقطها من النص الخام ونطلّع العنوان من الـ slug
    if not found:
        for m in RAW_HREF.finditer(page):
            rid, slug = m.group(1), m.group(2)
            if rid in ids:
                continue
            ids.add(rid)
            title = unquote(slug).replace("-", " ").strip()
            found.append((rid, title, f"{BASE}/community/requests/{rid}-{slug}", None))
        found.sort(key=lambda it: int(it[0]), reverse=True)

    if not found:
        # تشخيص: نطبع اللي رجع فعلاً عشان نعرف السبب (حظر، تحدي JavaScript، تغيير شكل)
        title_tag = soup.title.get_text(strip=True) if soup.title else "(no title)"
        print(f"title: {title_tag}")
        print(f"'/community/requests' occurrences: {page.count('/community/requests')}")
        print("body start:", re.sub(r"\s+", " ", page[:500]))
        DEBUG_PAGE.write_text(page, encoding="utf-8")
        # ملخص للصفحة في اللوج: الروابط والنص الظاهر
        print("links:", sorted({x["href"][:80] for x in soup.find_all("a", href=True)})[:60])
        reqs = [x for x in soup.find_all("a", href=True) if "/requests/" in x["href"]]
        print("request links:", len(reqs), [x["href"] for x in reqs[:10]])
        if reqs:
            node = reqs[0]
            for _ in range(4):
                if node.parent is None or len(str(node.parent)) > 4000:
                    break
                node = node.parent
            print("first card:", re.sub(r"\s+", " ", str(node)))
        for t in soup(["script", "style", "svg"]):
            t.extract()
        print("visible text:", re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:2500])
    return found


def request_details(url):
    """بترجّع (العنوان، الوصف، العمر بالساعات أو None) من صفحة الطلب نفسها."""
    soup = BeautifulSoup(get(url), "html.parser")

    def meta(*names):
        for n in names:
            tag = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
            if tag and tag.get("content"):
                return tag["content"].strip()
        return ""

    title = meta("og:title") or (soup.h1.get_text(" ", strip=True) if soup.h1 else "")
    desc = meta("og:description", "description")
    return title, desc, published_age_hours(soup)


# ---------- تليجرام ----------
def send_telegram(text, url=None):
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if url:
        payload["reply_markup"] = json.dumps(
            {"inline_keyboard": [[{"text": "🌐 عرض الطلب في خمسات", "url": url}]]}
        )
    r = requests.post(f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=payload, timeout=30)
    if not r.ok:
        print("Telegram error:", r.status_code, r.text, file=sys.stderr)
    r.raise_for_status()


def build_message(title, desc, age_unknown=False):
    desc = (desc or "").strip()
    if len(desc) > 600:
        desc = desc[:600].rstrip() + "…"
    msg = f"🆕 <b>{html.escape(title)}</b>"
    if desc:
        msg += f"\n\n{html.escape(desc)}"
    if age_unknown:
        msg += "\n\n⚠️ معرفتش أحدد وقت نشر الطلب، فمتفلترش بالعمر."
    return msg


# ---------- التشغيل ----------
def run():
    seen = load_seen()
    first_run = seen is None
    seen = seen or []
    seen_set = set(seen)

    items = list_requests()
    if not items:
        raise BotError("ملقيتش أي طلبات في الصفحة. غالباً الموقع غيّر شكله أو حظر الطلب.")

    new_items = [it for it in items if it[0] not in seen_set]

    # أول تشغيل: نسجّل الموجود كـ "متشاف" من غير ما نبعته، عشان متتغرقش برسايل قديمة
    if first_run:
        save_seen([it[0] for it in reversed(items)])
        send_telegram(
            "✅ بوت خمسات اشتغل.\n"
            f"بتابع الكلمات: {html.escape('، '.join(KEYWORDS) or 'الكل')}\n"
            "أي طلب جديد هيوصلك هنا."
        )
        print(f"أول تشغيل: تم تسجيل {len(items)} طلب.")
        return

    sent = 0
    too_old = 0

    # ترتيب الصفحة حسب آخر تفاعل: طلب قديم ممكن يطلع فوق لو حد رد عليه. فنفلتر بالعمر
    # من القايمة الأول (قبل حد MAX_NEW عشان القديم مياخدش أماكن الجديد)
    fresh = []
    for item in new_items:
        list_age = item[3]
        if MAX_AGE_HOURS > 0 and list_age is not None and list_age > MAX_AGE_HOURS:
            too_old += 1
            print(f"تعدّيت {item[2]}: عمره {list_age:.2f} ساعة")
            seen.append(item[0])
        else:
            fresh.append(item)

    # الأحدث الأول عشان حد MAX_NEW، ونعالجهم من الأقدم للأحدث عشان الترتيب في تليجرام يبقى صح
    fresh.sort(key=lambda it: int(it[0]), reverse=True)
    for rid, title, url, list_age in reversed(fresh[:MAX_NEW]):
        try:
            full_title, desc, page_age = request_details(url)
        except Exception as e:  # requests أو Playwright
            print(f"تعذر جلب تفاصيل {url}: {e}", file=sys.stderr)
            full_title, desc, page_age = title, "", None
            time.sleep(1)
        full_title = full_title or title
        # عمر القايمة هو الأساس، وصفحة الطلب احتياطي
        age = list_age if list_age is not None else page_age

        # طلب قديم غالباً اتقدّم عليه واتقفل، فنتعداه (ويتسجّل متشاف)
        if MAX_AGE_HOURS > 0 and age is not None and age > MAX_AGE_HOURS:
            too_old += 1
            print(f"تعدّيت {url}: عمره {age:.1f} ساعة")
            seen.append(rid)
            continue

        if matches(f"{full_title} {desc} {title}"):
            # لو معرفناش العمر نبعت الطلب برضه (أحسن من إنه يضيع) مع تنبيه صغير
            unknown = MAX_AGE_HOURS > 0 and age is None
            send_telegram(build_message(full_title, desc, unknown), url)
            sent += 1
            time.sleep(1)
        seen.append(rid)

    # أي طلبات زيادة عن الحد نعتبرها متشافة برضه
    for item in fresh[MAX_NEW:]:
        seen.append(item[0])

    save_seen(seen)
    print(f"طلبات جديدة: {len(new_items)} | اتبعت: {sent} | قديمة اتعدّت: {too_old}")


def check_ages():
    """وضع فحص: بيطبع عمر كل طلب في القايمة وهل كان هيتبعت، من غير إرسال ولا تغيير حالة."""
    items = list_requests()
    if not items:
        sys.exit("ملقيتش أي طلبات في الصفحة.")
    unread = 0
    print(f"\nحد العمر: {MAX_AGE_HOURS:g} ساعة\n")
    for rid, title, _, age in items:
        if age is None:
            unread += 1
            verdict, shown = "؟ معرفتش أقرا العمر", "    ؟"
        else:
            verdict = "يتعدّى" if MAX_AGE_HOURS > 0 and age > MAX_AGE_HOURS else "يتبعت"
            shown = f"{age:7.2f}"
        print(f"{rid} | {shown} ساعة | {verdict} | {title[:50]}")
    print(f"\nالإجمالي: {len(items)} طلب | معرفتش أقرا عمر: {unread}")
    for rid, snippet in list(UNREAD_CARDS.items())[:3]:
        print(f"\nنص كارت {rid} (عشان نشوف ليه معرفتش أقراه):\n{snippet}")


def persist_state():
    """في وضع اللوب على GitHub Actions: نحفظ seen.json و health.json في الريبو بعد كل فحص،
    عشان لو التشغيلة اتقطعت متتبعتش نفس الطلبات تاني. أي خطأ هنا بيتجاهل."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    import subprocess

    def git(*args):
        return subprocess.run(
            ["git", "-c", "user.name=khamsat-bot", "-c", "user.email=khamsat-bot@users.noreply.github.com", *args],
            capture_output=True, text=True, timeout=60,
        )

    try:
        files = [f.name for f in (SEEN_FILE, HEALTH_FILE) if f.exists()]
        if not files:
            return
        git("add", *files)
        if git("diff", "--staged", "--quiet").returncode == 0:
            return
        git("commit", "-m", "update seen")
        r = git("push", "origin", "HEAD:main")
        if r.returncode != 0:  # لو main اتحرك: نعمل rebase ونحاول تاني
            git("pull", "--rebase", "origin", "main")
            r = git("push", "origin", "HEAD:main")
        print("حفظ الحالة:", "تم" if r.returncode == 0 else f"فشل ({r.stderr.strip()[:150]})")
    except Exception as e:  # noqa: BLE001
        print(f"حفظ الحالة فشل: {e}", file=sys.stderr)


def one_cycle():
    """فحص واحد كامل + تحديث عداد الفشل والتنبيهات. بترجّع True لو فشل."""
    health = load_health()
    before = dict(health)
    failed = False

    try:
        run()
    except Exception as e:
        failed = True
        health["fails"] += 1
        reason = str(e).strip() or type(e).__name__
        print(f"فشل التشغيل ({health['fails']} متتالي): {reason}", file=sys.stderr)

        if health["fails"] >= FAIL_ALERT_AFTER and not health["alerted"]:
            minutes = round(health["fails"] * (LOOP_INTERVAL if LOOP_MINUTES > 0 else 10))
            try:
                send_telegram(
                    "⚠️ <b>بوت خمسات واقف</b>\n\n"
                    f"فشل {health['fails']} مرات ورا بعض (حوالي {minutes} دقيقة).\n"
                    f"السبب: {html.escape(reason[:300])}\n\n"
                    "غالباً خمسات غيّرت شكل الصفحة أو حجبت الطلبات. "
                    "مش هتوصلك طلبات جديدة لحد ما يتصلح. "
                    "هبعتلك رسالة تانية أول ما يرجع يشتغل."
                )
                health["alerted"] = True
            except Exception as te:
                print(f"تعذر إرسال التنبيه: {te}", file=sys.stderr)
    else:
        # نجح: لو كنا بعتنا تنبيه قبل كده نبلّغ إنه رجع يشتغل
        health["fails"] = 0
        if health["alerted"]:
            try:
                send_telegram("✅ بوت خمسات رجع يشتغل تاني.")
                health["alerted"] = False
            except Exception as te:
                # نسيب alerted = True عشان نحاول نبعتها في التشغيلة الجاية
                print(f"تعذر إرسال رسالة الرجوع: {te}", file=sys.stderr)

    if health != before:
        save_health(health)
    return failed


def main():
    if os.environ.get("CHECK_AGES", "").strip().lower() in ("1", "true", "yes"):
        check_ages()
        return
    if not TOKEN or not CHAT_ID:
        sys.exit("لازم تضبط TELEGRAM_TOKEN و TELEGRAM_CHAT_ID")

    if LOOP_MINUTES <= 0:
        if one_cycle():
            sys.exit(1)
        return

    # وضع اللوب: التشغيلة بتفضل شغالة LOOP_MINUTES وبتفحص كل LOOP_INTERVAL دقيقة
    start = time.monotonic()
    budget = LOOP_MINUTES * 60
    interval = LOOP_INTERVAL * 60
    n, failed = 0, False
    while True:
        n += 1
        print(f"\n=== فحص رقم {n} (بعد {(time.monotonic() - start) / 60:.1f} دقيقة) ===")
        try:
            failed = one_cycle()
        except Exception as e:  # noqa: BLE001 - اللوب ميقفش على خطأ غير متوقع
            failed = True
            print(f"خطأ غير متوقع: {e}", file=sys.stderr)
        persist_state()
        # مفيش وقت لفحص تاني (محتاجين هامش ~90 ثانية للفحص نفسه)؟ نخرج
        if time.monotonic() - start + interval + 90 > budget:
            break
        time.sleep(interval)
    print(f"\nخلصت {n} فحص.")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
