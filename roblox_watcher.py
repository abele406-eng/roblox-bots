"""
Roblox Watcher - runs all 3 Discord bots on one always-on server.

  BOT 1  New items      -> NEW_ITEMS_WEBHOOK
         * any new item uploaded by Roblox (on sale OR offsale)
         * any Roblox-made offsale item that comes back ON SALE, however old
  BOT 2  Limiteds       -> LIMITED_WEBHOOK
         * any Roblox-made item that becomes Limited / Limited U / Collectible,
           including old offsale items
  BOT 3  Spawn effects  -> SPAWN_WEBHOOK (falls back to NEW_ITEMS_WEBHOOK)
         * checks Roblox's official DevForum announcements every hour
         * big alert if creators/UGC can upload spawn effects
         * otherwise posts "no announcement yet"

How it finds old items: a slow background "discovery" search keeps a list of
every Roblox-made item it can find, and a "status check" re-reads those items
120 at a time, so it notices when any of them goes on sale or turns limited.
Fast feeds (newest uploads, Rolimons' limited list, today's top sellers) are
checked every minute so the big stuff is caught quickly.

Settings come from environment variables (see roblox-bots.env).
"""

import hashlib
import hmac
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
NEW_ITEMS_WEBHOOK = (os.environ.get("NEW_ITEMS_WEBHOOK") or "").strip()
LIMITED_WEBHOOK = (os.environ.get("LIMITED_WEBHOOK") or "").strip()
SPAWN_WEBHOOK = (os.environ.get("SPAWN_WEBHOOK") or "").strip() or NEW_ITEMS_WEBHOOK
# A separate spawn-effect channel can also be set from GitHub (Actions -> "Set Spawn Webhook").
# The webhook is stored encrypted in the repo; only this server can unlock it.
SPAWN_WEBHOOK_ENC_URL = os.environ.get(
    "SPAWN_WEBHOOK_ENC_URL",
    "https://raw.githubusercontent.com/abele406-eng/roblox-bots/main/spawn_webhook.enc")
STATE_FILE = os.environ.get("STATE_FILE", "watcher_state.json")
LOOP_SECONDS = int(os.environ.get("LOOP_SECONDS", "60"))
SPAWN_EVERY_MINUTES = int(os.environ.get("SPAWN_EVERY_MINUTES", "60"))
PING_LIMITED = os.environ.get("PING_LIMITED", "@everyone")
PING_BACK_ON_SALE = os.environ.get("PING_BACK_ON_SALE", "@everyone")
PING_NEW_ITEM = os.environ.get("PING_NEW_ITEM", "")
PING_SPAWN_BIG = os.environ.get("PING_SPAWN_BIG", "@everyone")
ROBLOX_GAP = float(os.environ.get("ROBLOX_GAP", "1.5"))  # seconds between Roblox requests

ROBLOX_ID = 1
LIMITED_TAGS = {"Limited", "LimitedUnique", "Collectible"}
NEW_ITEM_MAX_AGE_DAYS = 7
CATALOG = "https://catalog.roblox.com"
HEADERS = {"User-Agent": "Mozilla/5.0 (RobloxWatcher; personal Discord alerts)",
           "Accept": "application/json"}

NEWEST_FEED = (CATALOG + "/v1/search/items/details?Category=1&CreatorType=User"
               "&CreatorTargetId=1&SortType=3&SortAggregation=5&Limit=30&IncludeNotForSale=true")
TOP_SELLERS_FEED = (CATALOG + "/v1/search/items/details?Category=1&CreatorType=User"
                    "&CreatorTargetId=1&SortType=2&SortAggregation=1&MinPrice=1&Limit=30")
# backup limited detector: today's top-selling Roblox collectibles/limiteds
COLLECTIBLES_FEED = (CATALOG + "/v1/search/items/details?Category=1&CreatorType=User"
                     "&CreatorTargetId=1&SalesTypeFilter=2&SortType=2&SortAggregation=1"
                     "&IncludeNotForSale=true&Limit=30")
# every Roblox item that's on sale right now (about 1000) - re-read every ~2 minutes
ONSALE_LIST = (CATALOG + "/v1/search/items?Category=1&CreatorType=User&CreatorTargetId=1"
               "&Limit=120&SortType=3")
# Roblox search stops at 1000 results, so read the list cheapest-first AND priciest-first:
# together they cover everything on sale (up to 2000 items)
ONSALE_LISTS = [CATALOG + "/v1/search/items?Category=1&CreatorType=User&CreatorTargetId=1"
                f"&Limit=120&SortType={st}" for st in (4, 5)]
ONSALE_EVERY_LOOPS = 2


def build_limited_queries():
    cats = ["Category=1", "Category=11", "Category=3", "Category=12"]
    cats += [f"Category=11&Subcategory={s}" for s in (9, 19, 20, 21, 22, 23, 24, 25, 26)]
    sorts = ["SortType=1&SortAggregation=5", "SortType=2&SortAggregation=5",
             "SortType=3", "SortType=4", "SortType=5", "SortType=0"]
    return [f"{c}&{s}" for c in cats for s in sorts]


LIMITED_LIST_QUERIES = build_limited_queries()
ROLIMONS_URL = "https://www.rolimons.com/itemapi/itemdetails"
SELF_UPDATE_URL = os.environ.get(
    "SELF_UPDATE_URL",
    "https://raw.githubusercontent.com/abele406-eng/roblox-bots/main/roblox_watcher.py")
UPDATE_EVERY_MINUTES = int(os.environ.get("UPDATE_EVERY_MINUTES", "60"))
HEALTH_WEBHOOK = (os.environ.get("HEALTH_WEBHOOK") or "").strip() or LIMITED_WEBHOOK
FAILS_BEFORE_WARNING = 5      # a source must fail this many loops in a row
VERSION = "2026-12-26 back-on-sale only if seen offsale"
ANNOUNCEMENTS_URL = "https://devforum.roblox.com/c/updates/announcements/36.json"
TOPIC_URL = "https://devforum.roblox.com/t/{id}.json"

SPAWN_WORDS = re.compile(r"spawn[\s-]*effects?", re.I)
CREATOR_WORDS = re.compile(
    r"\b(ugc|creators? can|available to (all )?creators|upload(ing)?|publish(ing)?|"
    r"create and sell|sell your own|marketplace creators?|avatar creators?)\b", re.I)


def build_sweep_queries():
    cats = ["Category=1", "Category=11", "Category=3", "Category=12"]
    cats += [f"Category=11&Subcategory={s}" for s in (9, 19, 20, 21, 22, 23, 24, 25, 26)]
    sorts = ["SortType=0", "SortType=1&SortAggregation=5", "SortType=2&SortAggregation=5",
             "SortType=3", "SortType=4", "SortType=5"]
    qs = [f"{c}&{s}" for c in cats for s in sorts]
    # Roblox's own limited list, so the bot knows every old limited even if Rolimons is blocked
    qs += [f"Category=1&SalesTypeFilter=2&{s}" for s in sorts]
    return qs


SWEEP_QUERIES = build_sweep_queries()


def log(msg):
    print(time.strftime("[%Y-%m-%d %H:%M:%S] ") + msg, flush=True)


def now_utc():
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
class Http:
    def __init__(self):
        self.last = {}
        self.csrf = None

    def _wait(self, host, gap):
        t = self.last.get(host, 0)
        d = time.time() - t
        if d < gap:
            time.sleep(gap - d)
        self.last[host] = time.time()

    def request(self, url, data=None, headers=None, gap=ROBLOX_GAP, tries=4):
        host = urllib.parse.urlparse(url).netloc
        h = dict(HEADERS)
        if headers:
            h.update(headers)
        body = None
        if data is not None:
            body = json.dumps(data).encode()
            h["Content-Type"] = "application/json"
        for attempt in range(tries):
            self._wait(host, gap)
            req = urllib.request.Request(url, data=body, headers=h)
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    wait = 10 * (2 ** attempt)
                    log(f"{host} said {e.code}, waiting {wait}s")
                    time.sleep(wait)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError) as e:
                log(f"{host} network error: {e}")
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"gave up on {url}")

    def get(self, url, **kw):
        return self.request(url, **kw)

    def catalog_details(self, keys):
        """keys like 'Asset:123' / 'Bundle:45' -> list of detail dicts (max 120)."""
        items = []
        for k in keys:
            t, i = k.split(":")
            items.append({"itemType": t, "id": int(i)})
        url = CATALOG + "/v1/catalog/items/details"
        for _ in range(3):
            hdr = {"x-csrf-token": self.csrf} if self.csrf else {}
            try:
                res = self.request(url, data={"items": items}, headers=hdr)
                return (res or {}).get("data") or []
            except urllib.error.HTTPError as e:
                if e.code == 403 and e.headers.get("x-csrf-token"):
                    self.csrf = e.headers.get("x-csrf-token")
                    continue
                raise
        return []


HTTP = Http()


def secret_key():
    """Key made from the two webhooks this server already has (never stored in the repo)."""
    return hashlib.sha256((LIMITED_WEBHOOK + "|" + NEW_ITEMS_WEBHOOK).encode()).digest()


def unlock(blob, key):
    nonce, ct, tag = (bytes.fromhex(blob[k]) for k in ("nonce", "ct", "tag"))
    good = hmac.new(key, b"tag" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(good, tag):
        return None
    stream = b"".join(hmac.new(key, b"ks" + nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
                      for i in range(len(ct) // 32 + 1))
    return bytes(a ^ b for a, b in zip(ct, stream)).decode()


def lock(text, key, nonce):
    raw = text.encode()
    stream = b"".join(hmac.new(key, b"ks" + nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
                      for i in range(len(raw) // 32 + 1))
    ct = bytes(a ^ b for a, b in zip(raw, stream))
    tag = hmac.new(key, b"tag" + nonce + ct, hashlib.sha256).digest()
    return {"nonce": nonce.hex(), "ct": ct.hex(), "tag": tag.hex()}


# --------------------------------------------------------------------------
# Discord
# --------------------------------------------------------------------------
def thumbnail_for(key):
    try:
        t, i = key.split(":")
        if t == "Bundle":
            url = f"https://thumbnails.roblox.com/v1/bundles/thumbnails?bundleIds={i}&size=420x420&format=Png"
        else:
            url = f"https://thumbnails.roblox.com/v1/assets?assetIds={i}&size=420x420&format=Png"
        data = (HTTP.get(url, gap=0.5, tries=2) or {}).get("data") or []
        return data[0].get("imageUrl") if data else None
    except Exception:
        return None


def send_discord(webhook, payload):
    if not webhook:
        return
    payload.setdefault("allowed_mentions", {"parse": ["everyone", "roles", "users"]})
    body = json.dumps(payload).encode()
    for _ in range(5):
        req = urllib.request.Request(webhook, data=body, headers={
            "Content-Type": "application/json", "User-Agent": "RobloxWatcher"})
        try:
            urllib.request.urlopen(req, timeout=20).read()
            time.sleep(1.2)  # stay under Discord's rate limit
            return
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try:
                    wait = float(json.loads(e.read() or b"{}").get("retry_after", 2))
                except Exception:
                    wait = 2
                time.sleep(wait + 0.5)
                continue
            log(f"Discord error {e.code}")
            return
        except Exception as e:
            log(f"Discord error {e}")
            time.sleep(3)


def item_link(key):
    t, i = key.split(":")
    return f"https://www.roblox.com/{'bundles' if t == 'Bundle' else 'catalog'}/{i}"


def price_text(d):
    if is_on_sale(d) is False:
        return "Off sale"
    if d.get("priceStatus") == "Free" or d.get("price") == 0:
        return "Free"
    p = d.get("price") or d.get("lowestPrice")
    return f"{p:,} Robux" if p else "Unknown"


def deadline_text(d):
    dl = d.get("offSaleDeadline")
    if not dl:
        return None
    try:
        t = parse_time(dl)
        return f"<t:{int(t.timestamp())}:R>"  # Discord shows "in 5 hours"
    except Exception:
        return dl


def duration_text(seconds):
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} day{'s' if days != 1 else ''}" + (f" {hours} hr" if hours else "")
    if hours:
        return f"{hours} hr" + (f" {minutes} min" if minutes else "")
    return f"{max(minutes, 1)} min"


CODE_HINT = re.compile(r"\b(redeem|code|toy|gift ?card|promo)\b", re.I)
EVENT_HINT = re.compile(r"\b(event|quest|earn|complete|unlock|award(ed)?|prize|reward|hunt|"
                        r"play(ing)?|experience|game)\b", re.I)
PLUS_HINT = re.compile(r"\b(roblox plus|premium|plus members?|subscribers?)\b", re.I)


def how_to_get(d):
    """Plain-English 'how do I get this?' built from Roblox's own item data."""
    lines = []
    sale = is_on_sale(d)
    price = d.get("price")
    loc = d.get("saleLocationType") or ""
    lim = is_limited(d)
    stock, total = d.get("unitsAvailableForConsumption"), d.get("totalQuantity")

    if lim:
        if sale and stock:
            lines.append(f"🛍️ Buy it from Roblox now - only **{stock:,}** of {total:,} left!")
        elif d.get("hasResellers") or d.get("lowestResalePrice") or d.get("lowestPrice"):
            low = d.get("lowestResalePrice") or d.get("lowestPrice")
            extra = f" (cheapest right now: {low:,} Robux)" if low else ""
            lines.append(f"🔁 Sold out from Roblox - buy from resellers{extra} or trade for it.")
        else:
            lines.append("🔁 Not sold by Roblox anymore - you can only get it by trading or from resellers.")
    elif sale:
        if d.get("priceStatus") == "Free" or price == 0:
            lines.append("🆓 **Free** - open it in the Avatar Shop and click **Get**.")
        elif price:
            lines.append(f"💰 Buy it in the Avatar Shop for **{price:,} Robux**.")
    else:
        lines.append("🔒 Not buyable right now. It could be an event/game prize, a code item, "
                     "or it may go on sale later - you'll get an ON SALE alert if it does.")

    where = {"ShopOnly": "the **Avatar Shop only** (not inside games)",
             "ShopAndAllExperiences": "the **Avatar Shop** and in games",
             "ShopAndExperiencesById": "the Avatar Shop and **inside certain games** (see the item page)",
             "ExperiencesById": "**inside certain games** (see the item page)"}.get(loc)
    if loc == "ExperiencesDevApiOnly":
        lines.append("📍 **Only available inside a game/event**, not in the Avatar Shop.")
    elif where and sale:
        lines.append(f"📍 Sold in {where}.")
    elif where and not lim:
        lines.append(f"📍 When it's on sale, it's sold in {where}.")

    dl = d.get("offSaleDeadline")
    if dl and sale:
        try:
            t = int(parse_time(dl).timestamp())
            lines.append(f"⏳ **Limited time!** Leaves sale <t:{t}:R> (<t:{t}:f>).")
        except Exception:
            pass

    text = d.get("description") or ""
    if CODE_HINT.search(text):
        lines.append("🎟️ The description mentions a **code** - this may come from a toy, gift card or promo.")
    elif EVENT_HINT.search(text) and not sale:
        lines.append("🎮 The description mentions an **event or game** - read it below for how to earn it.")
    if PLUS_HINT.search(text):
        lines.append("⭐ May need **Roblox Plus**.")
    snippet = re.sub(r"\s+", " ", text).strip()
    if snippet:
        lines.append(f"> {snippet[:220]}{'…' if len(snippet) > 220 else ''}")
    return "\n".join(lines)[:1020]


def classify(d):
    """'event' (earned, not bought), 'limited_time' (sale with an end), or 'regular'."""
    sale = is_on_sale(d)
    lim = is_limited(d)
    text = d.get("description") or ""
    if d.get("saleLocationType") == "ExperiencesDevApiOnly":
        return "event"
    if not sale and not lim:
        placeholder_price = (d.get("price") or 0) <= 1
        no_stock_collectible = bool(d.get("collectibleItemId")) and not d.get("totalQuantity")
        if placeholder_price or no_stock_collectible or EVENT_HINT.search(text):
            return "event"
    if sale and d.get("offSaleDeadline"):
        return "limited_time"
    return "regular"


KIND_LABEL = {"event": "🎁 EVENT ITEM: ", "limited_time": "⏳ LIMITED-TIME SALE: ", "regular": ""}
HISTORY_ICONS = {"uploaded": "🆕 Uploaded", "uploaded_offsale": "🆕 Uploaded (offsale)",
                 "on_sale": "🛒 On sale", "offsale": "❌ Went offsale", "limited": "🚨 Went limited"}


BOX_RE = re.compile(
    r"\b(?:came out of|came from|found in|pulled from|inside|from)\s+(?:the|a|an)?\s*"
    r"((?:[A-Z0-9][\w'’\-]*\s+){0,5}?(?:Gift|Box|Crate|Present|Chest|Egg|Bag|Package|Capsule|Case|Stocking)s?)\b")
SERIES_STOP = {"the", "of", "a", "an", "and", "with", "for", "in", "on", "to", "my", "your",
               "roblox", "hat", "hair", "face", "shirt", "pants", "head", "back"}


def box_origin(d):
    m = BOX_RE.search(d.get("description") or "")
    return m.group(1).strip() if m else None


def series_info(d, cache):
    """Find other Roblox items that share a name phrase (e.g. '... Clockwork Shades')."""
    name = (d.get("name") or "").strip()
    if not name:
        return None
    key = name.lower()
    hit = cache.get(key)
    if hit and time.time() - hit.get("t", 0) < 7 * 86400:
        return hit.get("v")
    words = re.findall(r"[\w'’\-]+", name)
    phrases = []
    if " - " in name:                      # bundle part like "Octo Chef Tako-Kun - Hat"
        phrases.append(name.split(" - ")[0].strip())
    if len(words) >= 3:
        for pair in (words[-2:], words[:2]):
            if all(len(w) >= 3 and w.lower() not in SERIES_STOP for w in pair):
                phrases.append(" ".join(pair))
    best = None
    for phrase in dict.fromkeys(phrases):
        url = (CATALOG + "/v1/search/items/details?Category=1&CreatorType=User&CreatorTargetId=1"
               "&IncludeNotForSale=true&Limit=30&Keyword=" + urllib.parse.quote(phrase))
        try:
            found = (HTTP.get(url, tries=2) or {}).get("data") or []
        except Exception:
            continue
        others = sorted({(x.get("name") or "").strip() for x in found
                         if phrase.lower() in (x.get("name") or "").lower()
                         and (x.get("name") or "").strip().lower() != key})
        if len(others) >= 2 and (best is None or len(others) > len(best["others"])):
            best = {"phrase": phrase, "others": others, "bundle": " - " in name and phrase == phrases[0]}
    cache[key] = {"t": time.time(), "v": best}
    return best


def origin_lines(d, cache):
    lines = []
    box = box_origin(d)
    if box:
        lines.append(f"📦 Came out of the **{box}**")
    s = series_info(d, cache) if cache is not None else None
    if s:
        shown = ", ".join(s["others"][:5])
        more = f" +{len(s['others']) - 5} more" if len(s["others"]) > 5 else ""
        kind = "set" if s.get("bundle") else "series"
        lines.append(f"🧩 Part of the **{s['phrase']}** {kind}: {shown}{more}")
    return lines


def history_text(hist, d, extra=None):
    lines = list(extra or [])
    c = d.get("itemCreatedUtc")
    if c:
        try:
            lines.append(f"📅 Released <t:{int(parse_time(c).timestamp())}:D>")
        except Exception:
            pass
    for ts, ev, price in (hist or [])[-8:]:
        label = HISTORY_ICONS.get(ev, ev)
        extra = f" ({price:,} Robux)" if ev == "on_sale" and price else ""
        lines.append(f"<t:{int(ts)}:d> {label}{extra}")
    fav = d.get("favoriteCount")
    if fav:
        lines.append(f"❤️ {fav:,} favorites")
    if hist:
        lines.append("*History starts when your bot began watching this item.*")
    return "\n".join(lines)[:1020]


def item_alert(webhook, key, d, title_prefix, desc, color, ping):
    fields = [{"name": "Price", "value": price_text(d), "inline": True},
              {"name": "Type", "value": str(d.get("itemType", key.split(":")[0])), "inline": True}]
    if is_limited(d):
        fields.append({"name": "Limited type", "value": ", ".join(d.get("itemRestrictions") or []),
                       "inline": True})
        total = d.get("totalQuantity")
        if total:
            stock = d.get("unitsAvailableForConsumption") or 0
            fields.append({"name": "Stock", "value": f"{stock:,} / {total:,}", "inline": True})
    dl = deadline_text(d)
    if dl:
        fields.append({"name": "Leaves sale", "value": dl, "inline": True})
    how = how_to_get(d)
    if how:
        fields.append({"name": "How to get it", "value": how, "inline": False})
    try:
        extra = origin_lines(d, d.get("_series_cache"))
    except Exception:
        extra = []
    hist = history_text(d.get("_history"), d, extra)
    if hist:
        fields.append({"name": "📜 History", "value": hist, "inline": False})
    embed = {"title": f"{title_prefix}{d.get('name') or 'Roblox item'}", "url": item_link(key),
             "description": desc, "color": color, "fields": fields,
             "footer": {"text": "Made by Roblox"}}
    thumb = thumbnail_for(key)
    if thumb:
        embed["thumbnail"] = {"url": thumb}
    send_discord(webhook, {"username": "Roblox Alerts", "content": ping, "embeds": [embed]})


# --------------------------------------------------------------------------
# Item rules
# --------------------------------------------------------------------------
def key_of(d):
    return f"{d.get('itemType', 'Asset')}:{d['id']}"


def is_roblox(d):
    return d.get("creatorTargetId") == ROBLOX_ID and d.get("creatorType", "User") == "User"


def is_on_sale(d):
    if d.get("isOffSale") is True or d.get("priceStatus") == "Off Sale":
        return False
    if d.get("priceStatus") in ("Free",) or d.get("price") is not None:
        return True
    return None  # unknown


def is_limited(d):
    return bool(LIMITED_TAGS & set(d.get("itemRestrictions") or []))


def parse_time(value):
    """Read Roblox timestamps like 2026-10-21T21:47:43.92Z on any Python 3 version."""
    v = value.strip().replace("Z", "+00:00")
    m = re.match(r"^(.*T\d\d:\d\d:\d\d)(?:\.(\d+))?(.*)$", v)
    if m:
        frac = (m.group(2) or "").ljust(6, "0")[:6]
        v = m.group(1) + ("." + frac if m.group(2) else "") + m.group(3)
    return datetime.fromisoformat(v)


def created_recently(d):
    c = d.get("itemCreatedUtc")
    if not c:
        return True
    try:
        t = parse_time(c)
        return now_utc() - t < timedelta(days=NEW_ITEM_MAX_AGE_DAYS)
    except Exception:
        return False  # can't tell -> don't call it new


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
def load_state():
    s = {}
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, encoding="utf-8") as f:
                s = json.load(f)
        except Exception as e:
            log(f"Could not read state ({e}), starting fresh")
    s.setdefault("index", {})            # key -> {"s": on_sale, "l": limited, "n": name}
    s.setdefault("newest_seeded", False)
    s.setdefault("rolimons_ids", [])
    s.setdefault("rolimons_seeded", False)
    s.setdefault("alerted_limited", [])
    s.setdefault("sweep", {"q": 0, "cursor": "", "passes": 0, "bad": []})
    s.setdefault("check_pos", 0)
    s.setdefault("spawn_seen", {})       # topic id -> "big" / "small" / "no"
    s.setdefault("spawn_last", 0)
    s.setdefault("welcomed", False)
    s.setdefault("coll_seen", [])        # keys seen in the backup limited feed
    s.setdefault("coll_seeded", False)
    s.setdefault("health", {})           # source -> {"fails": n, "warned": bool, "err": str}
    s.setdefault("update_last", 0)
    s.setdefault("daily_last", 0)
    s.setdefault("version_announced", "")
    s.setdefault("alerted_new", [])      # keys we sent a new-item alert for
    s.setdefault("onsale_seen", {})      # key -> first time we saw it on sale (start unknown)
    s.setdefault("limset", {"q": 0, "cursor": "", "known": [], "seeded": False, "bad": []})
    s.setdefault("loop_n", 0)
    return s


def save_state(s):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f)
    os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------
# The watcher
# --------------------------------------------------------------------------
class Watcher:
    def __init__(self, state):
        self.s = state
        self.idx = state["index"]
        self.alerted_limited = set(state["alerted_limited"])
        # items we told you are on sale -> when they came on sale (unix time).
        # Only these get a "went offsale" alert, so the channel doesn't flood.
        self.onsale_since = state.setdefault("onsale_since", {})

    @property
    def index_ready(self):
        return self.s["sweep"]["passes"] >= 1

    # ---- shared update: decides every alert from an item's fresh details ----
    def observe(self, d, source):
        if not d or "id" not in d or not is_roblox(d):
            return
        key = key_of(d)
        sale, lim = is_on_sale(d), is_limited(d)
        old = self.idx.get(key)

        if old is None:
            self.idx[key] = {"s": sale, "l": lim, "n": d.get("name")}
            known_ok = (source == "newest" and self.s["newest_seeded"]) or \
                       (source != "newest" and self.index_ready)
            recent = created_recently(d)
            if known_ok and recent:
                self.alert_new_item(key, d)
            # a brand-new item that's limited from the start is a new release (it gets a
            # new-item alert), not an item that "went limited" - no limited alert
            return

        if sale is True and old.get("s") is False and not old.get("l"):
            self.alert_back_on_sale(key, d)
        if sale is False and old.get("s") is True and not lim and key in self.onsale_since:
            self.alert_went_offsale(key, d)
        if lim and old.get("l") is False and key not in self.alerted_limited:
            self.alert_limited(key, d, was_known=True)
        if sale is not None:
            old["s"] = sale
        old["l"] = lim
        old["n"] = d.get("name") or old.get("n")

    # ---- alerts ----
    def record(self, key, event, d):
        """Remember what happened to an item, so alerts can show its history."""
        hist = self.s.setdefault("history", {}).setdefault(key, [])
        price = d.get("price") if event == "on_sale" else None
        hist.append([int(time.time()), event, price])
        del hist[:-12]
        return hist

    def kind_of(self, key, d=None, default="regular"):
        kinds = self.s.setdefault("kinds", {})
        if d is not None and key not in kinds:
            kinds[key] = classify(d) if classify(d) != "regular" else default
        return kinds.get(key, default)

    def alert_new_item(self, key, d):
        an = self.s["alerted_new"]
        if key in an:
            return
        an.append(key)
        del an[:-500]
        on = is_on_sale(d)
        kind = self.kind_of(key, d)
        hist = self.record(key, "uploaded" if on else "uploaded_offsale", d)
        if on:
            self.onsale_since[key] = time.time()
            self.record(key, "on_sale", d)
        if kind == "event":
            desc = ("🎁 **New EVENT item from Roblox** - you earn this from an event or game, "
                    "it isn't sold in the Avatar Shop.")
        elif kind == "limited_time":
            desc = "🆕 **New item uploaded by Roblox** - on sale for a **limited time** only!"
        else:
            status = "on sale now" if on else "uploaded **offsale** (not buyable yet)"
            desc = f"🆕 **New item uploaded by Roblox** - {status}"
        log(f"NEW ITEM ({kind}) {key} {d.get('name')}")
        item_alert(NEW_ITEMS_WEBHOOK, key, dict(d, _history=hist, _series_cache=self.s.setdefault("series_cache", {})), KIND_LABEL[kind], desc,
                   0xF1C40F if kind == "event" else 0x2B90FF, PING_NEW_ITEM)

    def alert_back_on_sale(self, key, d):
        self.onsale_since[key] = time.time()
        kinds = self.s.setdefault("kinds", {})
        hist = self.record(key, "on_sale", d)
        fresh_release = False
        try:
            c = d.get("itemCreatedUtc")
            fresh_release = bool(c) and now_utc() - parse_time(c) < timedelta(days=30) \
                and not d.get("offSaleDeadline")
        except Exception:
            pass
        if fresh_release:
            # uploaded offsale recently and now released for real
            kinds[key] = "regular"
            label = ""
            desc = "🛒 **Now ON SALE!** This new Roblox item was uploaded offsale and just got released."
        else:
            # an old offsale item coming back is (almost always) a limited-time sale
            kinds[key] = "limited_time"
            label = KIND_LABEL["limited_time"]
            desc = ("🛒 **This Roblox item is ON SALE again!** It was offsale before - this is "
                    "usually a **limited-time sale**, so don't wait.")
        log(f"BACK ON SALE {key} {d.get('name')}")
        item_alert(NEW_ITEMS_WEBHOOK, key, dict(d, _history=hist, _series_cache=self.s.setdefault("series_cache", {})), label, desc,
                   0x2ECC71, PING_BACK_ON_SALE)

    def alert_went_offsale(self, key, d):
        since = self.onsale_since.pop(key, None)
        seen = self.s["onsale_seen"].pop(key, None)
        if since:
            how_long = f" It was on sale for **{duration_text(time.time() - since)}**."
        elif seen:
            how_long = f" It was on sale for at least **{duration_text(time.time() - seen)}**."
        else:
            how_long = ""
        kind = self.kind_of(key)
        hist = self.record(key, "offsale", d)
        if kind == "limited_time":
            desc = f"⏳ **Limited-time sale ENDED** - this item is offsale again.{how_long}"
        elif kind == "event":
            desc = f"🎁 **Event item is no longer available.**{how_long}"
        else:
            desc = f"❌ **This Roblox item is now OFFSALE.**{how_long} You can't buy it anymore."
        log(f"WENT OFFSALE ({kind}) {key} {d.get('name')}")
        item_alert(NEW_ITEMS_WEBHOOK, key, dict(d, _history=hist, _series_cache=self.s.setdefault("series_cache", {})),
                   "❌ " + KIND_LABEL[kind], desc, 0x95A5A6, "")

    def alert_limited(self, key, d, was_known):
        self.alerted_limited.add(key)
        self.s["alerted_limited"] = sorted(self.alerted_limited)
        hist = self.record(key, "limited", d)
        log(f"LIMITED {key} {d.get('name')}")
        desc = ("🚨 **This Roblox item just went LIMITED!**" if was_known
                else "🚨 **Roblox LIMITED spotted!**")
        item_alert(LIMITED_WEBHOOK, key, dict(d, _history=hist, _series_cache=self.s.setdefault("series_cache", {})), "", desc, 0xE53935, PING_LIMITED)

    # ---- fast feeds ----
    def check_newest(self):
        data = (HTTP.get(NEWEST_FEED) or {}).get("data") or []
        seeding = not self.s["newest_seeded"]
        for d in data:
            if seeding:
                key = key_of(d)
                if key not in self.idx and is_roblox(d):
                    self.idx[key] = {"s": is_on_sale(d), "l": is_limited(d), "n": d.get("name")}
            else:
                self.observe(d, "newest")
        if seeding:
            self.s["newest_seeded"] = True
            log(f"Newest feed: remembered {len(data)} items")

    def check_top_sellers(self):
        for d in (HTTP.get(TOP_SELLERS_FEED) or {}).get("data") or []:
            self.observe(d, "top")

    def went_limited_check(self, key, d, strict=False):
        """True only for an item that was NOT limited and just became limited.
        Items released as limiteds from the start (new limited drops) don't count."""
        if not is_limited(d):
            return False
        known = self.idx.get(key)
        if known is not None and "l" in known:
            return known["l"] is False        # we saw it as a normal item before
        if strict:
            return False   # backup feed: only items we've seen before (old limiteds sell well daily)
        # never seen: only count old items (a 2014 hat going limited, like
        # Festive Sword Valkyrie) - a brand-new limited is a new release.
        try:
            created = parse_time(d.get("itemCreatedUtc") or "")
        except Exception:
            return False
        return now_utc() - created > timedelta(days=30)

    # ---- the full on-sale list: exact back-on-sale / offsale detection ----
    def fetch_all(self, base, max_pages=20, partial_ok=False):
        keys, cur = [], ""
        for _ in range(max_pages):
            url = base + ("&Cursor=" + urllib.parse.quote(cur) if cur else "")
            res = HTTP.get(url) or {}
            keys += [f"{d.get('itemType', 'Asset')}:{d['id']}" for d in res.get("data") or []]
            cur = res.get("nextPageCursor") or ""
            if not cur:
                return keys
        return keys if partial_ok else None

    def details_for(self, keys):
        keys = list(keys)
        out = []
        for i in range(0, len(keys), 120):
            out += HTTP.catalog_details(keys[i:i + 120])
        return out

    def remember(self, key, d):
        e = self.idx.setdefault(key, {})
        sale = is_on_sale(d)
        if sale is not None:
            e["s"] = sale
        e["l"] = is_limited(d)
        e["n"] = d.get("name") or e.get("n")
        e["t"] = int(time.time())

    def check_onsale_list(self):
        now_set = set()
        for base in ONSALE_LISTS:
            # Roblox stops at ~1000 per list - the other sort covers the rest
            now_set |= set(self.fetch_all(base, max_pages=9, partial_ok=True) or [])
        if len(now_set) < 100:
            raise RuntimeError(f"on-sale list incomplete ({len(now_set)} items)")
        prev = self.s.get("onsale_set")
        if prev is None or "onsale_ever" not in self.s:
            # first look: remember everything on sale right now, no alerts
            for d in self.details_for(now_set):
                k = key_of(d)
                self.remember(k, d)
                self.s["onsale_seen"].setdefault(k, time.time())
            self.s["onsale_set"] = sorted(now_set)
            self.s["onsale_ever"] = sorted(now_set)
            log(f"On-sale list: remembered {len(now_set)} Roblox items on sale")
            return
        ever = set(self.s["onsale_ever"])
        prev = set(prev)
        appeared, gone = now_set - prev, prev - now_set
        # Roblox's search can lag a minute: only trust the item's own details
        for d in self.details_for(appeared):
            k = key_of(d)
            if not is_roblox(d) or not is_on_sale(d):
                now_set.discard(k)
                continue
            old = self.idx.get(k) or {}
            if k in self.onsale_since or old.get("s") is True:
                self.remember(k, d)             # already on sale - Roblox's search just shuffled
                continue
            if k not in self.s["alerted_new"] and created_recently(d):
                self.alert_new_item(k, d)
            elif old.get("s") is False:
                self.alert_back_on_sale(k, d)   # we READ it as offsale before - it really came back
            else:
                # never seen offsale: Roblox's search just hadn't shown it before
                log(f"On-sale list: {k} {d.get('name')} - not known to be offsale, no alert")
            self.remember(k, d)
        for d in self.details_for(gone):
            k = key_of(d)
            if is_on_sale(d):
                now_set.add(k)                  # still on sale, search just missed it
                continue
            old = self.idx.get(k) or {}
            was_limited = old.get("l")
            if old.get("s") is True:            # we knew it was on sale, and it's gone now
                self.alert_went_offsale(k, d)
            if is_limited(d) and was_limited is False and k not in self.alerted_limited:
                self.alert_limited(k, d, was_known=True)
            self.remember(k, d)
            ever.discard(k)                     # really offsale now
        self.s["onsale_set"] = sorted(now_set)
        self.s["onsale_ever"] = sorted(ever | now_set)

    # ---- the full limited list: catches offsale items that turn limited ----
    def limited_list_step(self):
        ls = self.s["limset"]
        known = set(ls["known"])
        if ls["q"] >= len(LIMITED_LIST_QUERIES):
            ls["q"], ls["cursor"] = 0, ""
            if not ls["seeded"]:
                ls["seeded"] = True
                log(f"Limited list: remembered {len(known)} Roblox limiteds")
        q = LIMITED_LIST_QUERIES[ls["q"]]
        if q in ls["bad"]:
            ls["q"] += 1
            ls["cursor"] = ""
            return
        url = (CATALOG + "/v1/search/items?CreatorType=User&CreatorTargetId=1&Limit=120"
               f"&SalesTypeFilter=2&IncludeNotForSale=true&{q}")
        if ls["cursor"]:
            url += "&Cursor=" + urllib.parse.quote(ls["cursor"])
        try:
            res = HTTP.get(url) or {}
        except urllib.error.HTTPError as e:
            if e.code == 400:
                ls["bad"].append(q)
                ls["q"] += 1
                ls["cursor"] = ""
                return
            raise
        fresh = []
        for d in res.get("data") or []:
            k = f"{d.get('itemType', 'Asset')}:{d['id']}"
            if k not in known:
                known.add(k)
                fresh.append(k)
        if fresh:
            for d in self.details_for(fresh):
                k = key_of(d)
                if (ls["seeded"] and k not in self.alerted_limited
                        and self.went_limited_check(k, d, strict=True)):
                    self.alert_limited(k, d, was_known=True)
                if is_roblox(d):
                    self.remember(k, d)
        ls["known"] = sorted(known)
        ls["cursor"] = res.get("nextPageCursor") or ""
        if not ls["cursor"]:
            ls["q"] += 1

    def check_collectibles(self):
        """Backup limited detector (doesn't need Rolimons).
        Today's top-selling Roblox limiteds - anything here we didn't already
        know was limited just went limited."""
        data = (HTTP.get(COLLECTIBLES_FEED) or {}).get("data") or []
        seen = set(self.s["coll_seen"])
        rol = set(self.s["rolimons_ids"])
        if not self.s["coll_seeded"]:
            # first look: remember what's there without alerting, except items
            # Rolimons didn't have when we started (those went limited since).
            for d in data:
                seen.add(key_of(d))
            self.s["coll_seen"] = sorted(seen)
            self.s["coll_seeded"] = True
            log(f"Backup limited feed: remembered {len(data)} items")
            return
        for d in data:
            key = key_of(d)
            if key in seen:
                continue
            seen.add(key)
            if not (is_roblox(d) and is_limited(d)) or key in self.alerted_limited:
                continue
            if not self.went_limited_check(key, d, strict=True):
                continue
            self.alert_limited(key, d, was_known=True)
            self.idx.setdefault(key, {})
            self.idx[key].update({"s": is_on_sale(d), "l": True, "n": d.get("name")})
        self.s["coll_seen"] = sorted(seen)

    def check_rolimons(self):
        data = HTTP.get(ROLIMONS_URL, gap=30) or {}
        ids = list((data.get("items") or {}).keys())
        if not ids:
            return
        known = set(self.s["rolimons_ids"])
        if not self.s["rolimons_seeded"]:
            self.s["rolimons_ids"] = ids
            self.s["rolimons_seeded"] = True
            log(f"Rolimons: remembered {len(ids)} limiteds")
            return
        fresh = [i for i in ids if i not in known]
        if fresh:
            log(f"Rolimons: {len(fresh)} new limited id(s)")
            for chunk in range(0, len(fresh), 120):
                for d in HTTP.catalog_details([f"Asset:{i}" for i in fresh[chunk:chunk + 120]]):
                    if is_roblox(d):
                        key = key_of(d)
                        if key not in self.alerted_limited and self.went_limited_check(key, d):
                            self.alert_limited(key, d, was_known=key in self.idx)
                        self.idx.setdefault(key, {})
                        self.idx[key].update({"s": is_on_sale(d), "l": True, "n": d.get("name")})
        self.s["rolimons_ids"] = ids

    # ---- slow background work ----
    def next_query(self):
        sw = self.s["sweep"]
        sw["q"] += 1
        sw["cursor"] = ""
        if sw["q"] >= len(SWEEP_QUERIES):
            sw["q"] = 0
            sw["passes"] += 1
            sw["lim_passes"] = sw.get("lim_passes", 0) + 1   # passes that included Roblox's limited list
            log(f"Discovery pass {sw['passes']} done: tracking {len(self.idx)} Roblox items")

    def sweep_step(self):
        sw = self.s["sweep"]
        if sw["q"] >= len(SWEEP_QUERIES):
            sw["q"], sw["cursor"] = 0, ""
        q = SWEEP_QUERIES[sw["q"]]
        if q in sw["bad"]:
            self.next_query()
            return
        url = (CATALOG + "/v1/search/items?CreatorType=User&CreatorTargetId=1&Limit=120"
               f"&IncludeNotForSale=true&{q}")
        if sw["cursor"]:
            url += "&Cursor=" + urllib.parse.quote(sw["cursor"])
        try:
            res = HTTP.get(url) or {}
        except urllib.error.HTTPError as e:
            if e.code == 400:
                sw["bad"].append(q)
                self.next_query()
                return
            raise
        new_keys = []
        for d in res.get("data") or []:
            k = f"{d.get('itemType', 'Asset')}:{d['id']}"
            if k not in self.idx:
                new_keys.append(k)
        # look up new ones right away (so a freshly-found item gets judged fairly)
        for i in range(0, len(new_keys), 120):
            for d in HTTP.catalog_details(new_keys[i:i + 120]):
                self.observe(d, "sweep")
        cur = res.get("nextPageCursor") or ""
        if cur:
            sw["cursor"] = cur
        else:
            self.next_query()

    def status_step(self):
        keys = list(self.idx.keys())
        if not keys:
            return
        pos = self.s["check_pos"] % len(keys)
        batch = keys[pos:pos + 120]
        self.s["check_pos"] = pos + len(batch)
        for d in HTTP.catalog_details(batch):
            self.observe(d, "status")

    # ---- spawn effects ----
    def check_spawn(self):
        data = HTTP.get(ANNOUNCEMENTS_URL, gap=2) or {}
        topics = (data.get("topic_list") or {}).get("topics") or []
        seen = self.s["spawn_seen"]
        found_big = []
        for t in topics:
            tid = str(t.get("id"))
            if tid in seen:
                continue
            body = ""
            try:
                posts = (HTTP.get(TOPIC_URL.format(id=tid), gap=2) or {}).get("post_stream", {}).get("posts") or []
                if posts:
                    body = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", posts[0].get("cooked", "")))
            except Exception as e:
                log(f"DevForum topic {tid} error {e}")
                continue
            text = f"{t.get('title', '')} {body}"
            if SPAWN_WORDS.search(text) and CREATOR_WORDS.search(text):
                seen[tid] = "big"
                found_big.append((t, body))
            elif SPAWN_WORDS.search(text):
                seen[tid] = "small"
                self.spawn_post(t, body, big=False)
            else:
                seen[tid] = "no"
        for t, body in found_big:
            self.spawn_post(t, body, big=True)
            self.s.setdefault("spawn_big_links", []).append(
                f"https://devforum.roblox.com/t/{t.get('slug', 'topic')}/{t.get('id')}")
        if not found_big:
            earlier = self.s.get("spawn_big_links") or []
            if earlier:
                text = ("🕒 Checked Roblox announcements: nothing new. The creator Spawn Effects "
                        f"announcement was already posted here: {earlier[-1]}")
            else:
                text = ("🕒 Checked Roblox announcements: **no announcement yet** "
                        "that lets UGC creators upload Spawn Effects.")
            send_discord(SPAWN_WEBHOOK, {
                "username": "Spawn Effect Watch",
                "embeds": [{"description": text, "color": 0x7F8C8D,
                            "footer": {"text": f"{len(topics)} latest announcements checked"}}]})
        log(f"Spawn check: {len(found_big)} creator announcement(s)")

    def spawn_post(self, t, body, big):
        m = SPAWN_WORDS.search(body or "")
        snippet = body[max(0, m.start() - 80):m.start() + 220].strip() if m else (body or "")[:250]
        url = f"https://devforum.roblox.com/t/{t.get('slug', 'topic')}/{t.get('id')}"
        desc = ("🚨 **Roblox announced something about creators and Spawn Effects!**\n"
                "This could be UGC spawn effects opening up. Read it now and get ready to upload."
                if big else "✨ New Roblox announcement that mentions **Spawn Effects**.")
        if snippet:
            desc += f"\n\n> {snippet[:300]}…"
        send_discord(SPAWN_WEBHOOK, {"username": "Spawn Effect Watch",
                                     "content": PING_SPAWN_BIG if big else "",
                                     "embeds": [{"title": t.get("title", "Roblox announcement"),
                                                 "url": url, "description": desc,
                                                 "color": 0xFF4FA3 if big else 0x9B59B6,
                                                 "footer": {"text": "Roblox DevForum - Announcements"}}]})

    # ---- main loop ----
    def run_task(self, name, fn, watch=False):
        try:
            fn()
            ok, err = True, ""
        except Exception as e:
            log(f"{name} error: {e}")
            ok, err = False, str(e)[:200]
        if watch:
            self.health_mark(name, ok, err)

    def health_mark(self, name, ok, err):
        h = self.s["health"].setdefault(name, {"fails": 0, "warned": False, "err": ""})
        if ok:
            if h["warned"]:
                send_discord(HEALTH_WEBHOOK, {"username": "Bot Health", "embeds": [{
                    "description": f"✅ **{name}** is working again.", "color": 0x2ECC71}]})
            h.update(fails=0, warned=False, err="")
            return
        h["fails"] += 1
        h["err"] = err
        if h["fails"] >= FAILS_BEFORE_WARNING and not h["warned"]:
            h["warned"] = True
            send_discord(HEALTH_WEBHOOK, {"username": "Bot Health", "embeds": [{
                "title": f"⚠️ Can't reach {name}",
                "description": (f"The bot has failed to check **{name}** {h['fails']} times in a row.\n"
                                f"Error: `{err}`\nOther checks keep running. "
                                "You'll get a ✅ message when it works again."),
                "color": 0xF39C12}]})

    def health_text(self):
        lines = []
        for name in ("on-sale list", "newest uploads", "Rolimons limiteds", "top sellers",
                     "backup limited feed", "Roblox announcements"):
            h = self.s["health"].get(name)
            if not h:
                lines.append(f"⏳ {name}: not checked yet")
            elif h["fails"]:
                lines.append(f"⚠️ {name}: failing ({h['err'][:80]})")
            else:
                lines.append(f"✅ {name}: OK")
        sw = self.s["sweep"]
        lines.append(f"📦 Tracking **{len(self.idx)}** Roblox items "
                     f"({sw['passes']} full catalog passes done)")
        lines.append(f"🛒 Watching **{len(self.s.get('onsale_set') or [])}** Roblox items on sale right now")
        ls = self.s["limset"]
        lines.append(f"💎 Knows **{len(ls['known'])}** Roblox limiteds"
                     + ("" if ls["seeded"] else " (still learning)")
                     + f", {len(self.s['rolimons_ids'])} from Rolimons")
        return "\n".join(lines)

    def post_status(self, title):
        send_discord(HEALTH_WEBHOOK, {"username": "Bot Health", "embeds": [{
            "title": title, "description": self.health_text(), "color": 0x3498DB,
            "footer": {"text": f"version {VERSION}"}}]})

    # ---- separate spawn-effect channel (set from GitHub) ----
    def load_spawn_webhook(self):
        global SPAWN_WEBHOOK
        if os.environ.get("SPAWN_WEBHOOK"):
            return                      # set on the server itself
        try:
            req = urllib.request.Request(SPAWN_WEBHOOK_ENC_URL + f"?t={int(time.time())}", headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                blob = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return                  # not set up: spawn posts stay in #new-items
            raise
        url = unlock(blob, secret_key())
        if not url or not url.startswith("https://"):
            raise RuntimeError("spawn webhook in GitHub couldn't be unlocked - the "
                               "NEW_ITEMS_WEBHOOK / LIMITED_WEBHOOK secrets don't match the server")
        url = url.strip()
        if url != SPAWN_WEBHOOK:
            SPAWN_WEBHOOK = url
            log("Spawn effect alerts now go to their own channel")
            mark = hashlib.sha256(url.encode()).hexdigest()[:16]
            if self.s.get("spawn_hook_mark") != mark:
                self.s["spawn_hook_mark"] = mark
                send_discord(SPAWN_WEBHOOK, {"username": "Spawn Effect Watch", "content":
                    "✅ Spawn Effect Watch will post here from now on. Every hour it checks Roblox "
                    "announcements and tells you if UGC creators can upload Spawn Effects."})

    # ---- self-update (so fixes reach the server within an hour) ----
    def self_update(self):
        try:
            req = urllib.request.Request(SELF_UPDATE_URL + f"?t={int(time.time())}", headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30) as r:
                new = r.read().decode("utf-8")
        except Exception as e:
            log(f"self-update: download failed {e}")
            return
        here = os.path.abspath(__file__)
        try:
            cur = open(here, encoding="utf-8").read()
        except Exception:
            cur = ""
        if new == cur or "class Watcher" not in new:
            return
        try:
            compile(new, "roblox_watcher.py", "exec")
        except SyntaxError as e:
            log(f"self-update: new version has an error, skipping ({e})")
            return
        target = os.path.join(os.path.dirname(os.path.abspath(STATE_FILE)), "roblox_watcher_live.py")
        with open(target + ".tmp", "w", encoding="utf-8") as f:
            f.write(new)
        os.replace(target + ".tmp", target)
        save_state(self.s)
        log("self-update: restarting into the new version")
        os.execv(sys.executable, [sys.executable, "-u", target])

    def loop_once(self):
        start = time.time()
        self.run_task("newest uploads", self.check_newest, watch=True)
        self.run_task("Rolimons limiteds", self.check_rolimons, watch=True)
        self.run_task("top sellers", self.check_top_sellers, watch=True)
        self.run_task("backup limited feed", self.check_collectibles, watch=True)
        self.s["loop_n"] += 1
        if self.s["loop_n"] % ONSALE_EVERY_LOOPS == 1 or self.s.get("onsale_set") is None:
            self.run_task("on-sale list", self.check_onsale_list, watch=True)
        if time.time() - self.s["spawn_last"] >= SPAWN_EVERY_MINUTES * 60:
            # line up with the top of the hour so the time doesn't drift
            self.s["spawn_last"] = (time.time() // 3600) * 3600
            self.run_task("Roblox announcements", self.check_spawn, watch=True)
        if time.time() - self.s["daily_last"] >= 24 * 3600:
            self.s["daily_last"] = time.time()
            self.run_task("daily status", lambda: self.post_status("🟢 Daily check: bots are running"))
        if time.time() - self.s.get("spawn_hook_last", 0) >= 15 * 60:
            self.s["spawn_hook_last"] = time.time()
            self.run_task("spawn channel setting", self.load_spawn_webhook, watch=True)
        if time.time() - self.s["update_last"] >= UPDATE_EVERY_MINUTES * 60:
            self.s["update_last"] = time.time()
            self.run_task("self-update", self.self_update)
        # fill the rest of the minute with background work
        budget = LOOP_SECONDS - 8
        n = 0
        while time.time() - start < budget:
            if n % 3 == 0:
                self.run_task("limited list", self.limited_list_step)
            elif n % 3 == 1:
                self.run_task("status", self.status_step)
            else:
                self.run_task("discovery", self.sweep_step)
            n += 1
        save_state(self.s)
        left = LOOP_SECONDS - (time.time() - start)
        if left > 0:
            time.sleep(left)


def main():
    if not NEW_ITEMS_WEBHOOK or not LIMITED_WEBHOOK:
        log("Missing NEW_ITEMS_WEBHOOK or LIMITED_WEBHOOK - check /etc/roblox-bots.env")
        sys.exit(1)
    state = load_state()
    w = Watcher(state)
    if not state["welcomed"]:
        for hook, name in ((NEW_ITEMS_WEBHOOK, "New items + back-on-sale bot"),
                           (LIMITED_WEBHOOK, "Limited bot")):
            send_discord(hook, {"username": "Roblox Alerts",
                                "content": f"✅ {name} is online on your Oracle server. "
                                           "It's learning the catalog first (about 2 hours) - "
                                           "alerts for brand-new uploads and Rolimons limiteds work right away."})
        if SPAWN_WEBHOOK not in (NEW_ITEMS_WEBHOOK, LIMITED_WEBHOOK):
            send_discord(SPAWN_WEBHOOK, {"username": "Spawn Effect Watch",
                                         "content": "✅ Spawn effect watcher is online."})
        state["welcomed"] = True
        save_state(state)
    w.run_task("spawn channel setting", w.load_spawn_webhook)
    if state.get("version_announced") != VERSION:
        state["version_announced"] = VERSION
        state["daily_last"] = time.time()
        save_state(state)
        # do one round first so the status shows real results
        w.loop_once()
        w.run_task("status", lambda: w.post_status("🔄 Bots updated - health check"))
    log(f"Roblox Watcher running ({VERSION})")
    while True:
        w.loop_once()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Stopped")
