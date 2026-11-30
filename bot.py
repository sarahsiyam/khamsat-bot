"""
بوت متابعة طلبات خمسات (قسم "طلبات الخدمات غير الموجودة") وإرسال الجديد منها
على تليجرام بعد فلترته بالكلمات المفتاحية.

المتغيرات البيئية (تتضبط كـ Secrets في GitHub):
  TELEGRAM_TOKEN   توكن البوت من @BotFather          (إجباري)
  TELEGRAM_CHAT_ID رقم الشات بتاعك                    (إجباري)
  KEYWORDS         كلمات مفصولة بفاصلة للفلترة. لو فاضي (الافتراضي) كل الطلبات بتوصل   (اختياري)
  MAX_NEW          أقصى عدد طلبات جديدة تتعالج في التشغيلة، افتراضي 25 (اختياري)
  FAIL_ALERT_AFTER عدد مرات الفشل المتتالية قبل ما يبعتلك تنبيه، افتراضي 3 (اختياري)
"""
import html
import json
import os
import re
import sys
import time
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
HEALTH_FILE = Path(__file__).with_name("health.json")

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
        # لو فيه تحدي، نستنى لحد ما المحتوى الحقيقي يظهر
        for _ in range(15):
            html_ = page.content()
            if "/community/" in html_ and len(html_) > 5000:
                return html_
            page.wait_for_timeout(1000)
        return page.content()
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
    return _browser_get(url)


RAW_HREF = re.compile(r"/community/requests/(\d+)-([^\"'\s<>\\?#]+)")


def list_requests():
    """بترجّع [(id, title, url)] بالترتيب من الأحدث للأقدم."""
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
        found.append((rid, title, url.split("?")[0]))

    # 2) احتياطي: لو الروابط جوه JSON/سكريبت، نلقطها من النص الخام ونطلّع العنوان من الـ slug
    if not found:
        for m in RAW_HREF.finditer(page):
            rid, slug = m.group(1), m.group(2)
            if rid in ids:
                continue
            ids.add(rid)
            title = unquote(slug).replace("-", " ").strip()
            found.append((rid, title, f"{BASE}/community/requests/{rid}-{slug}"))
        found.sort(key=lambda it: int(it[0]), reverse=True)

    if not found:
        # تشخيص: نطبع اللي رجع فعلاً عشان نعرف السبب (حظر، تحدي JavaScript، تغيير شكل)
        title_tag = soup.title.get_text(strip=True) if soup.title else "(no title)"
        print(f"title: {title_tag}")
        print(f"'/community/requests' occurrences: {page.count('/community/requests')}")
        print("body start:", re.sub(r"\s+", " ", page[:500]))
    return found


def request_details(url):
    """بترجّع (العنوان، الوصف) من صفحة الطلب نفسها."""
    soup = BeautifulSoup(get(url), "html.parser")

    def meta(*names):
        for n in names:
            tag = soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
            if tag and tag.get("content"):
                return tag["content"].strip()
        return ""

    title = meta("og:title") or (soup.h1.get_text(" ", strip=True) if soup.h1 else "")
    desc = meta("og:description", "description")
    return title, desc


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


def build_message(title, desc):
    desc = (desc or "").strip()
    if len(desc) > 600:
        desc = desc[:600].rstrip() + "…"
    msg = f"🆕 <b>{html.escape(title)}</b>"
    if desc:
        msg += f"\n\n{html.escape(desc)}"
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
    # من الأقدم للأحدث عشان الترتيب في تليجرام يبقى صح
    for rid, title, url in reversed(new_items[:MAX_NEW]):
        try:
            full_title, desc = request_details(url)
        except Exception as e:  # requests أو Playwright
            print(f"تعذر جلب تفاصيل {url}: {e}", file=sys.stderr)
            full_title, desc = title, ""
            time.sleep(1)
        full_title = full_title or title

        if matches(f"{full_title} {desc} {title}"):
            send_telegram(build_message(full_title, desc), url)
            sent += 1
            time.sleep(1)
        seen.append(rid)

    # أي طلبات زيادة عن الحد نعتبرها متشافة برضه
    for rid, _, _ in new_items[MAX_NEW:]:
        seen.append(rid)

    save_seen(seen)
    print(f"طلبات جديدة: {len(new_items)} | اتبعت: {sent}")


def main():
    if not TOKEN or not CHAT_ID:
        sys.exit("لازم تضبط TELEGRAM_TOKEN و TELEGRAM_CHAT_ID")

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
            minutes = health["fails"] * 10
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
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
