"""
TEST ONLY - sends clearly-marked test alerts using REAL Roblox items, run
through the exact same detection code the Oracle server uses.

  1. Back on sale (x3) : Candy Cane Antlers, Snowman Santa, Crown of Festive Lights
                         - old offsale Roblox items that are on sale right now.
                         Treated as if they were offsale before -> "ON SALE again".
  2. Went offsale      : Snowman Santa, pretending its sale ended 2 days later
                         -> "now OFFSALE (it was on sale for 2 days)".
  3. Limited           : Adurite Clockwork Shades - the newest Roblox limited (an old
                         2015 offsale item). Treated as not limited before -> "went LIMITED".
  4. New upload        : Roblox's newest catalog item -> "New item uploaded"
                         (shows the EVENT ITEM label if it's an event item).

No @everyone pings. Every alert says TEST.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import roblox_watcher as W  # noqa: E402

BACK_ON_SALE_IDS = [100981923, 136776051, 1241181117]  # Candy Cane Antlers, Snowman Santa, Crown of Festive Lights
OFFSALE_TEST_ID = 136776051                             # Snowman Santa
LIMITED_ID = 1241181117                                 # Crown of Festive Lights
ONLY_LIMITED = True     # True = send just the limited test alert

TEST_NOTE = "\n\n🧪 *This is only a TEST of your bot - not a real drop.*"
_real_item_alert = W.item_alert


def test_item_alert(webhook, key, d, prefix, desc, color, ping):
    if ONLY_LIMITED and key != f"Asset:{LIMITED_ID}":
        return   # the test only talks about the test item
    _real_item_alert(webhook, key, d, "🧪 TEST: " + prefix, desc + TEST_NOTE, color, "")


W.item_alert = test_item_alert
W.NEW_ITEM_MAX_AGE_DAYS = 100000 # let the newest item count as "new" for the test
W.STATE_FILE = "/tmp/test_state.json"

state = W.load_state()
state["sweep"]["passes"] = 1
state["newest_seeded"] = True
w = W.Watcher(state)
sent = []

keys = [f"Asset:{i}" for i in BACK_ON_SALE_IDS + [LIMITED_ID]]
details = {W.key_of(d): d for d in W.HTTP.catalog_details(keys)}

# 1. back on sale
for i in ([] if ONLY_LIMITED else BACK_ON_SALE_IDS):
    d = details.get(f"Asset:{i}")
    if not d or not W.is_on_sale(d):
        print(f"Asset:{i} is not on sale right now - skipped")
        continue
    w.idx[f"Asset:{i}"] = {"s": False, "l": False, "n": d.get("name")}  # pretend it was offsale
    w.observe(d, "status")
    sent.append(f"Back on sale: {d.get('name')}")

# 2. went offsale (pretend the sale ended 2 days after it started)
key = f"Asset:{OFFSALE_TEST_ID}"
d = details.get(key)
if d and key in w.onsale_since and not ONLY_LIMITED:
    w.onsale_since[key] -= 2 * 86400
    w.s["history"][key][-1][0] -= 2 * 86400  # the sale "started" 2 days ago
    gone = dict(d, isOffSale=True, priceStatus="Off Sale", offSaleDeadline=None)
    w.observe(gone, "status")
    sent.append(f"Went offsale: {d.get('name')}")

# 3. limited - replay what happened today: the item was ON SALE (not limited),
# then went offsale and turned limited. Run the bot's real on-sale list check.
key = f"Asset:{LIMITED_ID}"
d = details.get(key)
if d and W.is_limited(d) and not W.is_on_sale(d):
    # stand-in for the rest of the on-sale list (unchanged), so the test only
    # has to look up this one item and doesn't get rate-limited by Roblox
    others = [f"Asset:{n}" for n in range(1, 150)]
    w.fetch_all = lambda base, max_pages=20: list(others)     # now: the item is gone
    state["onsale_set"] = sorted(set(others) | {key})        # last check: it was on sale
    w.idx[key] = {"s": True, "l": False, "n": d.get("name")}
    w.s["onsale_seen"][key] = W.time.time() - 2 * 86400     # seen on sale 2 days ago
    w.check_onsale_list()
    if key in w.alerted_limited:
        sent.append(f"Went offsale + went LIMITED: {d.get('name')}")
else:
    print("Crown of Festive Lights is not offsale + limited right now")

# 4. new upload
newest = (W.HTTP.get(W.NEWEST_FEED) or {}).get("data") or []
new_pick = next((d for d in newest if W.is_roblox(d)), None) if not ONLY_LIMITED else None
if new_pick:
    w.idx.pop(W.key_of(new_pick), None)  # pretend never seen
    w.observe(new_pick, "newest")
    sent.append(f"New item: {new_pick.get('name')}")

print("TEST ALERTS SENT:")
for s in sent:
    print("  -", s)
if len(sent) < (1 if ONLY_LIMITED else 6):
    sys.exit(1)
