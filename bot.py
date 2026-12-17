#!/usr/bin/env python3
"""Fingerprint bot — Telegram copy of fingerprint.to (owner order
2026-12-13: «دير نسخة منو طبق الاصل هوا ارفدو ديرو بوت»).

Same three search modes as the site: @ Username / Email / Phone.
Username mode checks the handle across 51 platforms (WhatsMyName
check definitions, curated popular sites + custom YouTube/X/GitHub/
Bluesky checks) and returns the profiles that exist, with links.
Email mode resolves the Gravatar profile and searches the email's
username part across the same platforms. Phone mode parses the
number (country, format) and gives WhatsApp/Telegram links.
The site's paid email/phone database cannot be replicated; the bot
never invents personal data.
"""
import concurrent.futures
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

try:
    sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
    from dynamic_credentials import dynamic_credential_entry, read_json_response
except Exception:  # Render: no Muse credential store, env vars instead
    dynamic_credential_entry = None
    def read_json_response(r):
        return json.loads(r.read().decode("utf-8", "replace"))

BASE = os.path.dirname(os.path.abspath(__file__))
CONNECTOR = "custom.telegram-fingerprint-bot"
OWNER_ID = 8973322722
SECOND_OWNER_ID = 6098864857
GATE_CHANNEL = "@sofaineroboot"
GATE_LINK = "https://t.me/sofaineroboot"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

with open(os.path.join(BASE, "sites.json"), encoding="utf-8") as f:
    SITES = json.load(f)

# ------------------------------------------------------------ search engine

def _fetch(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "en-US"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(300000).decode("utf-8", "replace"), r.geturl()
    except urllib.error.HTTPError as e:
        try:
            body = e.read(300000).decode("utf-8", "replace")
        except Exception:
            body = ""
        return e.code, body, url
    except Exception:
        return None, "", url

def check_site(site, username):
    url = site["uri_check"].replace("{account}", urllib.parse.quote(username))
    code, body, _ = _fetch(url)
    if code is None:
        return None
    e_code, e_str = site.get("e_code"), site.get("e_string") or ""
    m_code, m_str = site.get("m_code"), site.get("m_string") or ""
    exists = (code == e_code) and (not e_str or e_str in body)
    missing = (code == m_code) and (not m_str or m_str in body)
    if exists and not missing:
        pretty = (site.get("uri_pretty") or site["uri_check"])
        return pretty.replace("{account}", username)
    return None

def check_youtube(username):
    code, body, _ = _fetch(f"https://www.youtube.com/@{username}")
    if code == 200 and "channelId" in body:
        return f"https://www.youtube.com/@{username}"
    return None

def check_x(username):
    code, body, _ = _fetch(f"https://x.com/{username}")
    if code == 200 and "This account doesn" not in body and \
            "doesn't exist" not in body:
        return f"https://x.com/{username}"
    return None

def check_github(username):
    code, body, _ = _fetch(f"https://api.github.com/users/{username}")
    if code == 200 and '"login"' in body:
        return f"https://github.com/{username}"
    return None

def check_bluesky(username):
    handle = username if "." in username else username + ".bsky.social"
    code, body, _ = _fetch(
        "https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor="
        + urllib.parse.quote(handle))
    if code == 200 and '"did"' in body:
        return f"https://bsky.app/profile/{handle}"
    return None

def check_tiktok(username):
    # WMN oembed check is flaky (400s); the tikip worker profile API
    # is reliable from this server (same source as the TikTok-info
    # bot's country lookup, verified 2026-12-13).
    url = ("https://shinyfrydgdghfddgsgdgdsgsgggdgdgmouse-a6de."
           "issam1996kech.workers.dev/api/v1/profile?username="
           + urllib.parse.quote(username))
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/json",
        "Origin": "https://tikip.us", "Referer": "https://tikip.us/"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        user = ((data or {}).get("data") or {}).get("user") or {}
        if (user.get("uniqueId") or "").lower() == username.lower():
            return f"https://www.tiktok.com/@{username}"
    except Exception:
        pass
    return None

def _check_igfb(platform, username):
    # Meta blocks this VM's IP (login wall/400/429 for real and fake
    # alike, verified 2026-12-13); the check runs from Netlify's IP
    # via the igfb function on the TikTok-info Mini App site.
    url = ("https://resilient-cannoli-e32d70.netlify.app"
           "/.netlify/functions/igfb?platform=" + platform
           + "&username=" + urllib.parse.quote(username))
    code, body, _ = _fetch(url, timeout=15)
    if code != 200:
        return None
    try:
        data = json.loads(body)
    except Exception:
        return None
    if data.get("exists") is True:
        return f"https://www.{platform}.com/{username}"
    if data.get("exists") is False:
        return None
    return "unknown"  # Meta blocked the check; say so, never guess

LAST_IG_DIAG = "not-run"
LAST_FB_DIAG = "not-run"
_IG_CACHE = {}  # username -> (ts, result); spares IG from repeat hits
_IG_KEEP = ("sessionid", "ds_user_id", "csrftoken", "mid", "ig_did",
            "rur", "ig_nrcb", "datr")

def _parse_ig_cookies(raw):
    """Parse an Instagram cookie export in any common format.

    Returns (cookies, source_label). Accepts Cookie Editor JSON
    (list of {name, value, domain}), Netscape cookies.txt lines,
    and a plain "a=b; c=d" header string. Never logs values.
    """
    raw = (raw or "").strip()
    if not raw:
        return {}, "none"
    # Cookie Editor JSON export.
    try:
        data = json.loads(raw)
    except Exception:
        data = None
    if data is not None:
        items = data if isinstance(data, list) else data.get("cookies") \
            if isinstance(data, dict) else None
        cookies = {}
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                name, value = item.get("name"), item.get("value")
                domain = str(item.get("domain") or "")
                if name in _IG_KEEP and value and \
                        (not domain or "instagram" in domain):
                    cookies[name] = str(value)
        elif isinstance(data, dict):
            for name in _IG_KEEP:
                if data.get(name):
                    cookies[name] = str(data[name])
        if cookies:
            return cookies, "IG_COOKIES-json"
    # Netscape cookies.txt (tab-separated; tolerate spaces if the
    # tabs were lost while pasting on a phone).
    cookies = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("# Netscape"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            parts = line.split()
        if len(parts) >= 7 and "instagram" in parts[0] \
                and parts[5] in _IG_KEEP:
            cookies[parts[5]] = parts[6]
    if cookies:
        return cookies, "IG_COOKIES-netscape"
    # Plain header string: sessionid=...; ds_user_id=...; ...
    for pair in raw.split(";"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            if k.strip() in _IG_KEEP and v.strip():
                cookies[k.strip()] = v.strip()
    if cookies:
        return cookies, "IG_COOKIES-header"
    return {}, "IG_COOKIES-unparsed"

def _wayback_exists(domain, username):
    # A recent (last ~2 years) archived 200 of the profile URL is
    # solid evidence the account exists; absence proves nothing
    # (obscure accounts are never archived), so this only ever
    # answers True/None, never False. Verified 2026-12-14:
    # cristiano archived on both Meta domains, a made-up handle
    # returns no rows.
    import datetime
    since = str(datetime.date.today().year - 2)
    url = ("https://web.archive.org/cdx/search/cdx?url=" + domain + "/"
           + urllib.parse.quote(username)
           + "&output=json&from=" + since
           + "&filter=statuscode:200&limit=1")
    code, body, _ = _fetch(url, timeout=15)
    if code != 200:
        return None
    try:
        rows = json.loads(body)
    except Exception:
        return None
    if isinstance(rows, list) and len(rows) > 1:
        return True
    return None

def _igapi_check(username):
    # IGAPI (igapi.app): free plan 100,000 requests/30 days, no
    # card, no Instagram login. The owner signs up himself and
    # puts the key in Render as IGAPI_KEY (never sent to Muse).
    # 200 + exact username = exists, 404 = does not exist.
    global LAST_IG_DIAG
    api_key = os.environ.get("IGAPI_KEY", "").strip()
    if not api_key:
        return "unknown"
    url = ("https://igapi.app/api/v1/profile/"
           + urllib.parse.quote(username.lower()))
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "application/json",
        "Authorization": "Bearer " + api_key})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        if (data.get("username") or "").lower() == username.lower():
            LAST_IG_DIAG = "ok via IGAPI"
            return f"https://www.instagram.com/{username}"
        LAST_IG_DIAG = "IGAPI 200 but username mismatch"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            LAST_IG_DIAG = "ok via IGAPI (404, no such account)"
            return None
        LAST_IG_DIAG = f"IGAPI HTTP {e.code}"
    except Exception as e:
        LAST_IG_DIAG = f"IGAPI {type(e).__name__}"
    return "unknown"

def check_instagram(username):
    # With the owner's own IG session (IG_SESSIONID env var, entered
    # by him in the Render dashboard — never sent to Muse), the
    # web_profile_info API answers normally. Without it Meta blocks
    # every server check, so fall back to the Netlify probe which
    # honestly reports "unknown".
    global LAST_IG_DIAG
    key = username.lower()
    hit = _IG_CACHE.get(key)
    if hit and time.time() - hit[0] < 12 * 3600:
        return hit[1]
    via_api = _igapi_check(username)
    if via_api != "unknown":
        _IG_CACHE[key] = (time.time(), via_api)
        return via_api
    # Prefer the full cookie export (IG_COOKIES, Netscape or
    # "a=b; c=d" form): a lone sessionid from a datacenter IP gets
    # soft-blocked by Instagram. IG_SESSIONID alone still works.
    raw = os.environ.get("IG_COOKIES", "").strip()
    cookies, src = _parse_ig_cookies(raw)
    if "sessionid" not in cookies:
        sessionid = os.environ.get("IG_SESSIONID", "").strip().strip('"').strip("'")
        m = re.search(r"sessionid[=\t ]+([^;\s]+)", sessionid)
        if m:
            sessionid = m.group(1)
        sessionid = re.sub(r"\s+", "", sessionid)
        if sessionid:
            cookies["sessionid"] = sessionid
            src = "IG_SESSIONID-only" + (" (IG_COOKIES unparsed)"
                                          if src == "IG_COOKIES-unparsed"
                                          else "")
    if "sessionid" not in cookies:
        LAST_IG_DIAG = ("IG_COOKIES present but unparsed, no IG_SESSIONID"
                        if src == "IG_COOKIES-unparsed"
                        else "no IG_COOKIES/IG_SESSIONID env var")
        if _wayback_exists("instagram.com", username):
            LAST_IG_DIAG = "ok via Wayback archive"
            result = f"https://www.instagram.com/{username}"
            _IG_CACHE[key] = (time.time(), result)
            return result
        return _check_igfb("instagram", username)
    # Owner-only diag names the cookie source + which cookies were
    # loaded (names only, never values) so a paste/format problem
    # is visible instead of looking like an Instagram block.
    src_label = src + "[" + ",".join(k for k in _IG_KEEP if k in cookies) + "]"
    cookie_hdr = "; ".join(f"{k}={cookies[k]}" for k in _IG_KEEP if k in cookies)
    headers = {"User-Agent": UA, "x-ig-app-id": "936619743392459",
               "Accept": "application/json", "Cookie": cookie_hdr}
    if cookies.get("csrftoken"):
        headers["x-csrftoken"] = cookies["csrftoken"]
    result = "unknown"
    try:
        url = ("https://www.instagram.com/api/v1/users/web_profile_info/"
               "?username=" + urllib.parse.quote(username))
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=12) as r:
            body = r.read().decode("utf-8", "replace")
        try:
            data = json.loads(body)
        except Exception:
            LAST_IG_DIAG = ("200 HTML login-wall" if "login" in body[:2000].lower()
                            else "200 non-JSON reply")
            data = None
        if data is not None:
            user = ((data or {}).get("data") or {}).get("user") or {}
            if (user.get("username") or "").lower() == key:
                LAST_IG_DIAG = "ok"
                result = f"https://www.instagram.com/{username}"
            else:
                LAST_IG_DIAG = "200 but no user in reply"
    except urllib.error.HTTPError as e:
        LAST_IG_DIAG = f"HTTP {e.code}"
        if e.code == 404:
            result = None
        elif e.code in (401, 403, 429):
            # Rate-limited/blocked on the profile endpoint: try the
            # search endpoint once. Exact match = exists; anything
            # else stays honestly "unknown".
            try:
                url = ("https://i.instagram.com/api/v1/users/search/?count=30&q="
                       + urllib.parse.quote(username))
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=12) as r:
                    data = json.loads(r.read().decode("utf-8", "replace"))
                names = [(u.get("username") or "").lower()
                         for u in (data.get("users") or [])]
                if key in names:
                    LAST_IG_DIAG = f"ok via search (profile HTTP {e.code})"
                    result = f"https://www.instagram.com/{username}"
                else:
                    LAST_IG_DIAG = (f"profile HTTP {e.code}, search {len(names)} users"
                                    + (f" e.g. {', '.join(names[:3])}" if names else " (empty)"))
            except urllib.error.HTTPError as e2:
                LAST_IG_DIAG = f"HTTP {e.code} + search HTTP {e2.code}"
            except Exception as e2:
                LAST_IG_DIAG = f"HTTP {e.code} + search {type(e2).__name__}"
    except Exception as e:
        LAST_IG_DIAG = type(e).__name__
    if result == "unknown" and _wayback_exists("instagram.com", username):
        # Meta blocked the live check (429 from Render's IP even
        # with the owner's full cookies, confirmed 2026-12-13),
        # but a recent archived profile proves the account exists.
        LAST_IG_DIAG += " | ok via Wayback archive"
        result = f"https://www.instagram.com/{username}"
    if result == "unknown":
        LAST_IG_DIAG += f" | src={src_label}"
    if result != "unknown":
        _IG_CACHE[key] = (time.time(), result)
    return result

def _socially_fb_check(username):
    # socially.run: free plan 200 credits/month, no card. The
    # owner signs up himself and puts the key in Render as
    # SOCIALLY_KEY (never sent to Muse). POST /v1/profiles/lookup
    # answers an outcome union: found / not_found / undecided.
    global LAST_FB_DIAG
    api_key = (os.environ.get("SOCIALLY_KEY", "").strip()
               or os.environ.get("FB_API_KEY", "").strip())
    if not api_key:
        LAST_FB_DIAG = "no SOCIALLY_KEY env var"
        return "unknown"
    payload = json.dumps({"input": "facebook.com/" + username,
                          "posts": 0}).encode()
    req = urllib.request.Request(
        "https://api.socially.run/v1/profiles/lookup", data=payload,
        headers={"User-Agent": UA, "Accept": "application/json",
                 "Content-Type": "application/json",
                 "Authorization": "Bearer " + api_key})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        LAST_FB_DIAG = f"socially HTTP {e.code}"
        if e.code == 404:
            return None
        return "unknown"
    except Exception as e:
        LAST_FB_DIAG = f"socially {type(e).__name__}"
        return "unknown"
    # The answer may sit in an envelope (data/meta); find the
    # outcome wherever it lives instead of assuming one shape.
    stack = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            outcome = node.get("outcome")
            if outcome == "found":
                LAST_FB_DIAG = "ok via socially"
                return f"https://www.facebook.com/{username}"
            if outcome in ("not_found", "not-found", "notFound"):
                LAST_FB_DIAG = "ok via socially (not found)"
                return None
            if outcome:
                LAST_FB_DIAG = f"socially outcome={outcome}"
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return "unknown"

def check_facebook(username):
    # Graph picture endpoint answers without any login for Pages
    # (verified 2026-12-14: cristiano/meta return picture data, a
    # made-up handle errors). Personal profiles error too, so a
    # negative here proves nothing — fall through to the archive
    # evidence, then the Netlify probe.
    url = ("https://graph.facebook.com/" + urllib.parse.quote(username)
           + "/picture?redirect=false")
    code, body, _ = _fetch(url, timeout=15)
    if code == 200:
        try:
            data = json.loads(body)
        except Exception:
            data = {}
        if (data.get("data") or {}).get("url"):
            return f"https://www.facebook.com/{username}"
    if _wayback_exists("facebook.com", username):
        return f"https://www.facebook.com/{username}"
    # Paid-credit check last, so the free 200/month are only spent
    # on handles the free surfaces could not settle.
    via_api = _socially_fb_check(username)
    if via_api != "unknown":
        return via_api
    return _check_igfb("facebook", username)

CUSTOM = [("TikTok", check_tiktok), ("Instagram", check_instagram),
          ("Facebook", check_facebook), ("YouTube", check_youtube),
          ("X (Twitter)", check_x), ("GitHub", check_github),
          ("Bluesky", check_bluesky)]

def search_username(username):
    """Return ([(platform, url), ...], [unverifiable platform, ...])."""
    jobs = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=24) as ex:
        for site in SITES:
            if site["name"] in ("TikTok", "Instagram", "Facebook"):
                continue  # custom reliable check below
            jobs.append((site["name"], ex.submit(check_site, site, username)))
        for name, fn in CUSTOM:
            jobs.append((name, ex.submit(fn, username)))
        found, unknown = [], []
        for name, fut in jobs:
            try:
                url = fut.result(timeout=25)
            except Exception:
                url = None
            if url == "unknown":
                unknown.append(name)
            elif url:
                found.append((name, url))
    order = ["TikTok", "Instagram", "YouTube", "X (Twitter)", "Facebook",
             "Telegram", "Snapchat", "Threads", "Reddit", "Twitch", "Kick"]
    found.sort(key=lambda x: order.index(x[0]) if x[0] in order else 99)
    return found, unknown

def search_email(email):
    """Gravatar profile + username-part platform search."""
    lines = []
    digest = hashlib.md5(email.strip().lower().encode()).hexdigest()
    code, body, _ = _fetch(f"https://en.gravatar.com/{digest}.json")
    if code == 200:
        try:
            entry = (json.loads(body).get("entry") or [{}])[0]
            name = entry.get("displayName") or entry.get("preferredUsername")
            if name:
                lines.append(f"👤 الاسم (Gravatar): {name}")
            for acc in entry.get("accounts") or []:
                if acc.get("url"):
                    lines.append(f"🔗 {acc.get('shortname', 'حساب')}: {acc['url']}")
        except Exception:
            pass
    username = email.split("@")[0]
    username = re.sub(r"[^A-Za-z0-9._-]", "", username)
    found, _unknown = search_username(username) if len(username) >= 2 else ([], [])
    return lines, username, found

PHONE_CODES = {
    "213": ("الجزائر", "🇩🇿"), "212": ("المغرب", "🇲🇦"),
    "216": ("تونس", "🇹🇳"), "20": ("مصر", "🇪🇬"),
    "966": ("السعودية", "🇸🇦"), "971": ("الإمارات", "🇦🇪"),
    "974": ("قطر", "🇶🇹"), "965": ("الكويت", "🇰🇼"),
    "33": ("فرنسا", "🇫🇷"), "34": ("إسبانيا", "🇪🇸"),
    "39": ("إيطاليا", "🇮🇹"), "44": ("بريطانيا", "🇬🇧"),
    "49": ("ألمانيا", "🇩🇪"), "1": ("أمريكا/كندا", "🇺🇸"),
    "90": ("تركيا", "🇹🇷"), "7": ("روسيا", "🇷🇺"),
}

def search_phone(raw):
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("00"):
        digits = digits[2:]
    country = None
    for length in (3, 2, 1):
        if digits[:length] in PHONE_CODES:
            country = PHONE_CODES[digits[:length]]
            break
    return digits, country

# ------------------------------------------------------------ Telegram API

def bot_url(method):
    token = os.environ.get("BOT_TOKEN", "").strip()
    if token:  # Render deployment: owner entered the token himself
        return f"https://api.telegram.org/bot{token}/{method}"
    entry = dynamic_credential_entry(CONNECTOR, "access_token")
    surrogate = str(entry["surrogate"]).strip()
    return f"https://api.telegram.org/bot{surrogate}/{method}"

def tg(method, params=None, timeout=35):
    data = json.dumps(params or {}).encode() if params is not None else None
    req = urllib.request.Request(
        bot_url(method), data=data,
        headers={"Content-Type": "application/json"} if data else {},
        method="POST" if data else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return read_json_response(r)
    except Exception as e:
        print(f"tg {method} failed: {e}", flush=True)
        return None

def send(chat_id, text, markup=None):
    params = {"chat_id": chat_id, "text": text,
              "disable_web_page_preview": True}
    if markup:
        params["reply_markup"] = markup
    return tg("sendMessage", params)

def gate_ok(uid):
    if uid in (OWNER_ID, SECOND_OWNER_ID):
        return True
    res = tg("getChatMember", {"chat_id": GATE_CHANNEL, "user_id": uid})
    if not res or not res.get("ok"):
        return True
    return res["result"].get("status") in (
        "member", "administrator", "creator", "restricted")

def gate_screen(chat_id):
    send(chat_id,
         "🔒 لاستخدام البوت، اشترك في القناة أولاً:\n"
         f"📢 {GATE_LINK}\n"
         "وبعدها اضغط «✅ اشتركت»",
         {"inline_keyboard": [
             [{"text": "📢 الاشتراك في القناة", "url": GATE_LINK}],
             [{"text": "✅ اشتركت", "callback_data": "gate:check"}]]})

# ------------------------------------------------------------ admin panel
# Owner-only /admin (order 2026-12-13 «ديرلي لوحة ادمن للبوتات لي
# مفيهمش»): stats, broadcast to tracked users, maintenance toggle.
# State lives in admin_state.json (Render disk is ephemeral, so the
# counters restart on redeploy — the panel says so honestly).

ADMIN_STATE_FILE = os.path.join(BASE, "admin_state.json")
_admin_lock = threading.Lock()
_pending_broadcast = set()

def _load_admin_state():
    try:
        with open(ADMIN_STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return {"users": [int(u) for u in d.get("users", [])],
                "searches": int(d.get("searches", 0)),
                "maintenance": bool(d.get("maintenance"))}
    except Exception:
        return {"users": [], "searches": 0, "maintenance": False}

_admin_state = _load_admin_state()

def _save_admin_state():
    try:
        tmp = ADMIN_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_admin_state, f)
        os.replace(tmp, ADMIN_STATE_FILE)
    except Exception:
        pass

def is_owner(uid):
    return uid in (OWNER_ID, SECOND_OWNER_ID)

def track_user(uid):
    if not uid:
        return
    with _admin_lock:
        if uid not in _admin_state["users"]:
            _admin_state["users"].append(uid)
            _save_admin_state()

def maint_on():
    return _admin_state["maintenance"]

def admin_kb():
    maint = "🛠️ الصيانة: مشغّلة ⏸" if maint_on() else "🛠️ الصيانة: متوقفة ▶️"
    return {"inline_keyboard": [
        [{"text": "📊 الإحصائيات", "callback_data": "adm:stats"},
         {"text": "📣 إذاعة", "callback_data": "adm:broadcast"}],
        [{"text": maint, "callback_data": "adm:maint"}],
        [{"text": "🔄 تحديث", "callback_data": "adm:home"}]]}

def admin_home_text():
    return ("🛠️ لوحة الأدمن — Fingerprint 🔍\n\n"
            f"👥 المستخدمون: {len(_admin_state['users'])}\n"
            f"🔍 عمليات البحث: {_admin_state['searches']}\n"
            f"🛠️ الصيانة: {'مشغّلة ⏸' if maint_on() else 'متوقفة ▶️'}")

def _edit_or_send(chat_id, msg_id, text, markup):
    if msg_id:
        res = tg("editMessageText", {"chat_id": chat_id,
                                     "message_id": msg_id,
                                     "text": text,
                                     "reply_markup": markup})
        if res and res.get("ok"):
            return
    send(chat_id, text, markup)

def handle_admin_callback(cb, chat_id, msg_id, data):
    uid = (cb.get("from") or {}).get("id")
    if not is_owner(uid):
        tg("answerCallbackQuery", {"callback_query_id": cb["id"],
                                   "text": "⛔ خاصة بصاحب البوت",
                                   "show_alert": True})
        return
    tg("answerCallbackQuery", {"callback_query_id": cb["id"]})
    if data == "adm:stats":
        _edit_or_send(chat_id, msg_id,
                      "📊 إحصائيات Fingerprint\n\n"
                      f"👥 المستخدمون المتتبَّعون: {len(_admin_state['users'])}\n"
                      f"🔍 عمليات البحث: {_admin_state['searches']}\n"
                      "• العدادات تتصفّر مع كل إعادة نشر في Render.",
                      {"inline_keyboard": [[
                          {"text": "🔙 لوحة الأدمن",
                           "callback_data": "adm:home"}]]})
    elif data == "adm:broadcast":
        _pending_broadcast.add(uid)
        send(chat_id, "📣 أرسل رسالة الإذاعة الآن (نص، صورة، فيديو…) "
                      "وسننسخها إلى جميع المستخدمين المتتبَّعين.\n"
                      "للإلغاء أرسل /cancel")
    elif data == "adm:maint":
        with _admin_lock:
            _admin_state["maintenance"] = not _admin_state["maintenance"]
            _save_admin_state()
        _edit_or_send(chat_id, msg_id, admin_home_text(), admin_kb())
    else:  # adm:home
        _edit_or_send(chat_id, msg_id, admin_home_text(), admin_kb())

def do_broadcast(chat_id, msg):
    users = [u for u in _admin_state["users"]
             if u not in (OWNER_ID, SECOND_OWNER_ID)]
    ok = 0
    for u in users:
        res = tg("copyMessage", {"chat_id": u, "from_chat_id": chat_id,
                                 "message_id": msg["message_id"]})
        if res and res.get("ok"):
            ok += 1
        time.sleep(0.05)
    send(chat_id, f"📣 الإذاعة وصلت إلى {ok} من {len(users)} مستخدم.")

# ------------------------------------------------------------ handling

WELCOME = ("🔍 Fingerprint | البحث على الحسابات\n\n"
           "ابحث باسم المستخدم، البريد الإلكتروني أو رقم الهاتف عبر المنصات:\n"
           "اختر طريقة البحث 👇\n\n"
           "Search by username, email or phone across platforms.")

MODE_KB = {"inline_keyboard": [[
    {"text": "@ Username", "callback_data": "mode:username"},
    {"text": "✉️ Email", "callback_data": "mode:email"},
    {"text": "📞 Phone", "callback_data": "mode:phone"}]]}

PROMPTS = {
    "username": "✍️ أرسل اسم المستخدم (مثال: sofainerobot)",
    "email": "✍️ أرسل البريد الإلكتروني (مثال: name@gmail.com)",
    "phone": "✍️ أرسل رقم الهاتف بالرمز الدولي (مثال: +213600000000)",
}

_modes = {}   # uid -> mode
_busy = set()

def welcome_screen(chat_id):
    send(chat_id, WELCOME, MODE_KB)

def do_search(chat_id, uid, mode, query):
    try:
        if mode == "email":
            lines, username, found = search_email(query)
            head = [f"✉️ الإيميل: {query}"] + lines
            if found:
                head.append(f"\n🔍 حسابات بنفس الاسم «{username}»:")
                head += [f"• {n}: {u}" for n, u in found]
            else:
                head.append(f"\n❌ لم أجد أي حساب باسم «{username}»")
            send(chat_id, "\n".join(head), MODE_KB)
        elif mode == "phone":
            digits, country = search_phone(query)
            lines = [f"📞 الرقم: +{digits}"]
            if country:
                lines.append(f"🌍 الدولة: {country[0]} {country[1]}")
            lines.append(f"💬 واتساب: https://wa.me/{digits}")
            lines.append(f"✈️ تيليغرام: https://t.me/+{digits}")
            send(chat_id, "\n".join(lines), MODE_KB)
        else:
            found, unknown = search_username(query)
            if found:
                lines = [f"🔍 النتائج لـ @{query} ({len(found)} حساب):"]
                lines += [f"• {n}: {u}" for n, u in found]
            else:
                lines = [f"❌ لم أجد أي حساب باسم المستخدم @{query}"]
            if unknown:
                lines.append("⚠️ تعذّر التحقق من: " + "، ".join(unknown)
                             + " (تحجب الفحص)")
            if uid in (OWNER_ID, SECOND_OWNER_ID) and "Instagram" in unknown:
                lines.append(f"🛠️ IG diag: {LAST_IG_DIAG}")
            if uid in (OWNER_ID, SECOND_OWNER_ID) and "Facebook" in unknown:
                lines.append(f"🛠️ FB diag: {LAST_FB_DIAG}")
            send(chat_id, "\n".join(lines), MODE_KB)
    except Exception as e:
        print("search failed:", e, flush=True)
        send(chat_id, "❌ حدثت مشكلة، أعد المحاولة بعد قليل", MODE_KB)
    finally:
        _busy.discard(uid)

def handle_message(msg):
    chat_id = msg["chat"]["id"]
    uid = (msg.get("from") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not uid:
        return
    if msg["chat"].get("type") == "private":
        track_user(uid)
    if maint_on() and not is_owner(uid):
        if msg["chat"].get("type") == "private":
            send(chat_id, "🛠️ البوت متوقف للصيانة، سنعود قريبًا إن شاء الله.")
        return
    if text.startswith("/admin"):
        if is_owner(uid):
            send(chat_id, admin_home_text(), admin_kb())
        else:
            send(chat_id, "⛔ لوحة الأدمن خاصة بصاحب البوت.")
        return
    if is_owner(uid) and uid in _pending_broadcast:
        _pending_broadcast.discard(uid)
        if text.startswith("/cancel"):
            send(chat_id, "❌ أُلغيت الإذاعة.")
        elif not text.startswith("/"):
            threading.Thread(target=do_broadcast, args=(chat_id, msg),
                             daemon=True).start()
        return
    if not text:
        return
    if text.startswith("/start") or text.startswith("/help"):
        if not gate_ok(uid):
            gate_screen(chat_id)
            return
        _modes.pop(uid, None)
        welcome_screen(chat_id)
        return
    if msg["chat"].get("type") != "private":
        return
    if not gate_ok(uid):
        gate_screen(chat_id)
        return
    mode = _modes.get(uid)
    if not mode:
        # No guessing: the user must press a mode button first,
        # and each mode searches only its own kind of input.
        send(chat_id, "👇 اختر أولًا عمّا تبحث: اسم مستخدم، بريد إلكتروني أو رقم هاتف",
             MODE_KB)
        return
    query = text.lstrip("@").split()[0] if mode == "username" else text
    if mode == "username" and not re.fullmatch(r"[A-Za-z0-9._-]{2,30}", query):
        send(chat_id, "✍️ أنت في خانة اسم المستخدم: أرسل اسم مستخدم فقط "
                      "(دون @ ودون مسافات)، أو بدّل الخانة من الأزرار", MODE_KB)
        return
    if mode == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", query):
        send(chat_id, "✍️ أنت في خانة البريد الإلكتروني: أرسل بريدًا إلكترونيًا صحيحًا "
                      "(مثال: name@gmail.com)، أو بدّل الخانة من الأزرار", MODE_KB)
        return
    if mode == "phone" and not re.fullmatch(r"\+?[\d\s-]{7,15}", query):
        send(chat_id, "✍️ أنت في خانة الهاتف: أرسل رقم هاتف بالرمز الدولي "
                      "(مثال: +213600000000)، أو بدّل الخانة من الأزرار", MODE_KB)
        return
    if uid in _busy:
        send(chat_id, "⏳ انتظر قليلًا، البحث الأول ما يزال جاريًا")
        return
    _busy.add(uid)
    with _admin_lock:
        _admin_state["searches"] += 1
        _save_admin_state()
    send(chat_id, "🔍 جارٍ البحث…")
    threading.Thread(target=do_search, args=(chat_id, uid, mode, query),
                     daemon=True).start()

def handle_callback(cb):
    uid = (cb.get("from") or {}).get("id")
    chat_id = ((cb.get("message") or {}).get("chat") or {}).get("id")
    msg_id = (cb.get("message") or {}).get("message_id")
    data = cb.get("data") or ""
    if data.startswith("adm:") and chat_id:
        handle_admin_callback(cb, chat_id, msg_id, data)
        return
    if maint_on() and not is_owner(uid):
        tg("answerCallbackQuery", {"callback_query_id": cb["id"],
                                   "text": "🛠️ البوت في الصيانة",
                                   "show_alert": True})
        return
    tg("answerCallbackQuery", {"callback_query_id": cb["id"]})
    if not chat_id or not uid:
        return
    if data == "gate:check":
        if gate_ok(uid):
            welcome_screen(chat_id)
        else:
            gate_screen(chat_id)
    elif data.startswith("mode:"):
        mode = data.split(":", 1)[1]
        if mode in PROMPTS:
            _modes[uid] = mode
            send(chat_id, PROMPTS[mode])

def _health_server():
    # Render web services must bind $PORT; polling runs in main.
    from http.server import BaseHTTPRequestHandler, HTTPServer
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"fingerprint-bot ok")
        def log_message(self, *a):
            pass
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), H).serve_forever()

def main():
    if os.environ.get("PORT"):
        threading.Thread(target=_health_server, daemon=True).start()
    me = tg("getMe")
    username = ""
    if me and me.get("ok"):
        username = me["result"].get("username", "")
    tg("setMyCommands", {"commands": [
        {"command": "start", "description": "بدء البوت"}]})
    tg("setMyDescription", {"description":
        "🔍 Search by username, email or phone across platforms.\n"
        "ابحث باسم المستخدم، البريد الإلكتروني أو رقم الهاتف عبر المنصات."})
    print(f"fingerprint-bot polling as @{username}", flush=True)
    offset = 0
    while True:
        res = tg("getUpdates", {"offset": offset, "timeout": 30,
                                "allowed_updates": ["message",
                                                    "callback_query"]},
                 timeout=40)
        if not res or not res.get("ok"):
            time.sleep(3)
            continue
        for upd in res["result"]:
            offset = upd["update_id"] + 1
            try:
                if "message" in upd:
                    handle_message(upd["message"])
                elif "callback_query" in upd:
                    handle_callback(upd["callback_query"])
            except Exception as e:
                print("update failed:", e, flush=True)

if __name__ == "__main__":
    main()
