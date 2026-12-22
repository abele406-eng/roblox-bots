"""
BOT 3 - Spawn Effect Announcement Watcher
-----------------------------------------
Watches Roblox's official DevForum Announcements for anything about
Spawn Effects, and sends a big alert to Discord when Roblox says
creators (UGC) can make / upload / sell their own spawn effects.

Runs on GitHub Actions together with the other two bots.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

WEBHOOK_URL = (os.environ.get("WEBHOOK_URL") or "PASTE_YOUR_DISCORD_WEBHOOK_URL_HERE").strip()
RUN_ONCE = os.environ.get("RUN_ONCE") == "1"
CHECK_EVERY_SECONDS = 300
PING_BIG = "@everyone"     # ping when creators can upload spawn effects
PING_SMALL = ""            # ping for other spawn-effect news
SEEN_FILE = "seen_spawn_effect_posts.json"

# Official Roblox DevForum "Announcements" category (staff posts only)
ANNOUNCEMENTS_URL = "https://devforum.roblox.com/c/updates/announcements/36.json"
TOPIC_URL = "https://devforum.roblox.com/t/{id}.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (SpawnEffectWatchBot)", "Accept": "application/json"}

SPAWN_WORDS = re.compile(r"spawn[\s-]*effects?", re.I)
CREATOR_WORDS = re.compile(
    r"\b(ugc|creators? can|available to (all )?creators|upload|publish(ing)?|"
    r"create and sell|sell your own|marketplace creators?|avatar creators?)\b", re.I)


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
    for attempt in range(4):
        try:
            return http_json(url)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(15 * (attempt + 1))
                continue
            raise


def strip_html(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html or "")).strip()


def topic_text(topic_id):
    """Title isn't always enough, so read the first post of the announcement."""
    try:
        data = get_with_retry(TOPIC_URL.format(id=topic_id))
        posts = (data or {}).get("post_stream", {}).get("posts") or []
        return strip_html(posts[0].get("cooked", "")) if posts else ""
    except Exception:
        return ""


def send_alert(topic, big, snippet):
    url = f"https://devforum.roblox.com/t/{topic.get('slug', 'topic')}/{topic['id']}"
    if big:
        desc = ("🚨 **Roblox just announced something about creators and Spawn Effects!**\n"
                "This could be UGC spawn effects opening up. Read it now and get ready to upload.")
    else:
        desc = "✨ New Roblox announcement mentioning **Spawn Effects**."
    if snippet:
        desc += f"\n\n> {snippet[:300]}…"
    payload = {
        "username": "Spawn Effect Watch",
        "content": PING_BIG if big else PING_SMALL,
        "embeds": [{
            "title": topic.get("title", "Roblox announcement"),
            "url": url,
            "description": desc,
            "color": 0xFF4FA3 if big else 0x9B59B6,
            "footer": {"text": "Roblox DevForum • Announcements"},
        }],
        "allowed_mentions": {"parse": ["everyone", "roles", "users"]},
    }
    try:
        http_json(WEBHOOK_URL, payload)
    except Exception as e:
        print(f"  ! Discord error: {e}")


def snippet_around(text):
    m = SPAWN_WORDS.search(text)
    if not m:
        return text[:200]
    start = max(0, m.start() - 80)
    return text[start:start + 300]


def main():
    if "PASTE_YOUR" in WEBHOOK_URL:
        print("No webhook set!")
        return

    first_run = not os.path.exists(SEEN_FILE)
    seen = set()
    if not first_run:
        with open(SEEN_FILE, encoding="utf-8") as f:
            seen = set(json.load(f))

    print("Spawn Effect Watch running.")
    while True:
        try:
            data = get_with_retry(ANNOUNCEMENTS_URL)
            topics = (data or {}).get("topic_list", {}).get("topics") or []
            sent = 0
            for t in topics:
                tid = t.get("id")
                if tid is None or tid in seen:
                    continue
                seen.add(tid)
                if first_run:
                    continue
                title = t.get("title", "")
                body = topic_text(tid)
                text = f"{title} {t.get('excerpt', '')} {body}"
                if SPAWN_WORDS.search(text):
                    big = bool(CREATOR_WORDS.search(text))
                    send_alert(t, big, snippet_around(body or text))
                    sent += 1
                time.sleep(1)
            with open(SEEN_FILE, "w", encoding="utf-8") as f:
                json.dump(sorted(seen), f)
            stamp = time.strftime("%H:%M:%S")
            if first_run:
                print(f"[{stamp}] First run: remembered {len(topics)} announcements (no alerts).")
                first_run = False
            else:
                print(f"[{stamp}] Checked - {sent} spawn effect alert(s).")
        except Exception as e:
            print(f"Error: {e} (will try again next run)")
        if RUN_ONCE:
            break
        time.sleep(CHECK_EVERY_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
