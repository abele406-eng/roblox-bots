"""
TEST ONLY - sends 3 clearly-marked test alerts using REAL Roblox items,
run through the exact same detection code the Oracle server uses.

  1. Back on sale : an old Roblox item that's a top seller today, treated as
                    if it was offsale before -> "ON SALE again" alert
  2. Limited      : a real Roblox item that went limited, treated as if it
                    wasn't limited before -> "just went LIMITED" alert
  3. New upload   : Roblox's newest catalog item, treated as unseen -> "New item" alert

No @everyone pings. Every alert says TEST.
"""
import os
import sys
import urllib.parse
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import roblox_watcher as W  # noqa: E402

TEST_NOTE = "\n\n🧪 *This is only a TEST of your bot - not a real drop.*"
_real_item_alert = W.item_alert


def test_item_alert(webhook, key, d, prefix, desc, color, ping):
    _real_item_alert(webhook, key, d, "🧪 TEST: ", desc + TEST_NOTE, color, "")


W.item_alert = test_item_alert
W.NEW_ITEM_MAX_AGE_DAYS = 3650  # let the newest item count as "new" for the test
W.STATE_FILE = "/tmp/test_state.json"

state = W.load_state()
state["sweep"]["passes"] = 1
state["newest_seeded"] = True
w = W.Watcher(state)
sent = []


def old_enough(d, days=365):
    c = d.get("itemCreatedUtc")
    if not c:
        return False
    t = W.datetime.fromisoformat(c.replace("Z", "+00:00"))
    return W.now_utc() - t > timedelta(days=days)


# 1. Back on sale
top = (W.HTTP.get(W.TOP_SELLERS_FEED) or {}).get("data") or []
pick = next((d for d in top if W.is_roblox(d) and W.is_on_sale(d) and not W.is_limited(d)
             and (d.get("price") or 0) >= 500 and old_enough(d)), None) or \
       next((d for d in top if W.is_roblox(d) and W.is_on_sale(d) and not W.is_limited(d)), None)
if pick:
    key = W.key_of(pick)
    w.idx[key] = {"s": False, "l": False, "n": pick.get("name")}   # pretend it was offsale
    fresh = W.HTTP.catalog_details([key])
    w.observe(fresh[0] if fresh else pick, "status")
    sent.append(f"Back on sale: {pick.get('name')}")
else:
    print("No on-sale example found")

# 2. Limited (real Roblox item that was offsale and went limited)
lim_pick = None
for name in ("Poisoned Horns of the Toxic Wasteland", "Sinister S.", "Tentacles Junior"):
    url = (W.CATALOG + "/v1/search/items/details?Category=1&CreatorType=User&CreatorTargetId=1"
           "&IncludeNotForSale=true&Limit=10&Keyword=" + urllib.parse.quote(name))
    try:
        for d in (W.HTTP.get(url) or {}).get("data") or []:
            if W.is_roblox(d) and W.is_limited(d) and d.get("name", "").lower().startswith(name.lower()[:10]):
                lim_pick = d
                break
    except Exception as e:
        print(f"search {name} failed: {e}")
    if lim_pick:
        break
if not lim_pick:  # fall back to any Roblox limited from Rolimons
    ids = list(((W.HTTP.get(W.ROLIMONS_URL, gap=2) or {}).get("items") or {}).keys())[:120]
    lim_pick = next((d for d in W.HTTP.catalog_details([f"Asset:{i}" for i in ids])
                     if W.is_roblox(d) and W.is_limited(d)), None)
if lim_pick:
    key = W.key_of(lim_pick)
    w.idx[key] = {"s": False, "l": False, "n": lim_pick.get("name")}  # pretend it wasn't limited
    fresh = W.HTTP.catalog_details([key])
    w.observe(fresh[0] if fresh else lim_pick, "status")
    sent.append(f"Limited: {lim_pick.get('name')}")
else:
    print("No limited example found")

# 3. New upload
newest = (W.HTTP.get(W.NEWEST_FEED) or {}).get("data") or []
new_pick = next((d for d in newest if W.is_roblox(d)), None)
if new_pick:
    w.idx.pop(W.key_of(new_pick), None)                              # pretend never seen
    w.observe(new_pick, "newest")
    sent.append(f"New item: {new_pick.get('name')}")

print("TEST ALERTS SENT:", sent)
if len(sent) < 3:
    sys.exit(1)
