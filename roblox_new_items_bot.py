"""
BOT 1 - Roblox New Items Bot
----------------------------
Alerts your Discord channel whenever the official Roblox account uploads
a NEW item to the catalog. UGC items are ignored.

Setup:
  1. Discord: Server Settings > Integrations > Webhooks > New Webhook,
     pick the channel, "Copy Webhook URL".
  2. Paste it into WEBHOOK_URL below.
  3. Run:  python roblox_new_items_bot.py   (Python 3.8+, no extra packages)
"""

import json
import os
import time
import urllib.error
import urllib.request

# ===================== SETTINGS =====================
# On GitHub this comes from a secret; on your PC you can paste it here.
WEBHOOK_URL = (os.environ.get("WEBHOOK_URL") or "PASTE_YOUR_DISCORD_WEBHOOK_URL_HERE").strip()
# RUN_ONCE=1 means "check one time and exit" (used by GitHub Actions).
RUN_ONCE = os.environ.get("RUN_ONCE") == "1"
CHECK_EVERY_SECONDS = 45   # don't go much lower or Roblox will rate-limit you
PING = ""                  # e.g. "@everyone", "<@&ROLE_ID>", or "" for no ping
SEEN_FILE = "seen_new_items.json"
# ====================================================

ROBLOX_USER_ID = 1  # the official "Roblox" account
SEARCH_URL = (
    "https://catalog.roblox.com/v1/search/items/details"
    "?Category=1&CreatorType=User&CreatorTargetId=1"
    "&SortType=3&SortAggregation=5&Limit=30&IncludeNotForSale=true"
)
HEADERS = {"User-Agent": "Mozilla/5.0 (RobloxNewItemsBot)", "Accept": "application/json"}


def http_json(url, data=None):
    body = json.dumps(data).encode() if data is not None else None
    headers = dict(HEADERS)
    if body is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def get_with_retry(url):
    """Ask Roblox, and if it says 'slow down' (429), wait and try again."""
    for attempt in range(4):
        try:
            return http_json(url)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                wait = 15 * (attempt + 1)
                print(f"Roblox says slow down, trying again in {wait}s...")
                time.sleep(wait)
                continue
            raise


def key(item):
    return f"{item.get('itemType', 'Asset')}:{item['id']}"


def item_link(item):
    kind = "bundles" if item.get("itemType") == "Bundle" else "catalog"
    return f"https://www.roblox.com/{kind}/{item['id']}"


def thumbnail(item):
    try:
        if item.get("itemType") == "Bundle":
            url = f"https://thumbnails.roblox.com/v1/bundles/thumbnails?bundleIds={item['id']}&size=420x420&format=Png"
        else:
            url = f"https://thumbnails.roblox.com/v1/assets?assetIds={item['id']}&size=420x420&format=Png"
        data = http_json(url).get("data") or []
        return data[0].get("imageUrl") if data else None
    except Exception:
        return None


def price_text(item):
    if item.get("isOffSale") or item.get("priceStatus") == "Off Sale":
        return "Off sale (for now)"
    p = item.get("price")
    if p == 0 or item.get("priceStatus") == "Free":
        return "Free"
    return f"{p:,} Robux" if p else "Unknown"


def send_alert(item):
    embed = {
        "title": item.get("name", "New item"),
        "url": item_link(item),
        "description": "🆕 **New item uploaded by Roblox**",
        "color": 0x2B90FF,
        "fields": [
            {"name": "Price", "value": price_text(item), "inline": True},
            {"name": "Type", "value": str(item.get("itemType", "?")), "inline": True},
        ],
        "footer": {"text": "Made by Roblox"},
    }
    thumb = thumbnail(item)
    if thumb:
        embed["thumbnail"] = {"url": thumb}
    payload = {
        "username": "Roblox New Items",
        "content": PING,
        "embeds": [embed],
        "allowed_mentions": {"parse": ["everyone", "roles", "users"]},
    }
    for attempt in range(3):
        try:
            http_json(WEBHOOK_URL, payload)
            return
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(2 + attempt * 2)
                continue
            print(f"  ! Discord error {e.code}: {e.read()[:200]}")
            return
        except Exception as e:
            print(f"  ! Discord error: {e}")
            return


def main():
    if "PASTE_YOUR" in WEBHOOK_URL:
        print("Put your Discord webhook URL in WEBHOOK_URL first!")
        return

    first_run = not os.path.exists(SEEN_FILE)
    seen = set()
    if not first_run:
        with open(SEEN_FILE, encoding="utf-8") as f:
            seen = set(json.load(f))

    wait = CHECK_EVERY_SECONDS
    print("New Items Bot running. Press Ctrl+C to stop.")
    while True:
        try:
            data = get_with_retry(SEARCH_URL)
            items = [i for i in (data or {}).get("data") or []
                     if i.get("creatorTargetId") == ROBLOX_USER_ID]
            sent = 0
            for item in reversed(items):
                k = key(item)
                if k not in seen:
                    if not first_run:
                        send_alert(item)
                        sent += 1
                        time.sleep(1)
                    seen.add(k)
            with open(SEEN_FILE, "w", encoding="utf-8") as f:
                json.dump(sorted(seen), f)

            stamp = time.strftime("%H:%M:%S")
            if first_run:
                print(f"[{stamp}] First run: remembered {len(items)} existing items (no alerts).")
                first_run = False
            else:
                print(f"[{stamp}] Checked - {sent} new item(s).")
            wait = CHECK_EVERY_SECONDS
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = min(wait * 2, 600)
                print(f"Roblox rate-limited us, waiting {wait}s...")
            else:
                print(f"Roblox error {e.code}, retrying soon.")
        except Exception as e:
            print(f"Error: {e} (retrying soon)")
        if RUN_ONCE:
            break
        time.sleep(wait)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
