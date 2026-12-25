"""Used by the "Set Spawn Webhook" GitHub action.
Locks the SPAWN_WEBHOOK secret so only your Oracle server can read it, and saves it
as spawn_webhook.enc. The server picks it up within 15 minutes."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import roblox_watcher as W  # noqa: E402

url = (os.environ.get("SPAWN_WEBHOOK_NEW") or "").strip()
if not url.startswith(("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")):
    print("SPAWN_WEBHOOK secret is missing or isn't a Discord webhook link")
    sys.exit(1)
if not W.NEW_ITEMS_WEBHOOK or not W.LIMITED_WEBHOOK:
    print("NEW_ITEMS_WEBHOOK / LIMITED_WEBHOOK secrets are missing")
    sys.exit(1)
if url in (W.NEW_ITEMS_WEBHOOK, W.LIMITED_WEBHOOK):
    print("SPAWN_WEBHOOK is the same as another bot's webhook - make a new one for the spawn channel")
    sys.exit(1)
blob = W.lock(url, W.secret_key(), os.urandom(16))
assert W.unlock(blob, W.secret_key()) == url
with open("spawn_webhook.enc", "w") as f:
    json.dump(blob, f)
print("Saved spawn_webhook.enc - your server will switch within 15 minutes")
