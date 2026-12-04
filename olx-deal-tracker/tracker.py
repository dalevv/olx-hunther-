"""
OLX deal tracker -> Telegram.

Checks olx.bg for new listings of consoles / electronics, compares each price
with the normal price it has learned, and sends good deals to Telegram with
thumbs up / thumbs down buttons. Your votes change what it sends next time.

Run once:   python tracker.py
Run forever (old PC / phone):  python tracker.py --loop
Needs env var TELEGRAM_BOT_TOKEN (and optionally TELEGRAM_CHAT_ID).
No extra packages needed (Python 3.9+).
"""

import json
import os
import random
import re
import statistics
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Sofia")
except Exception:  # very old Python
    TZ = timezone.utc

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "data", "state.json")

BGN_PER_EUR = 1.95583
OLX_API = "https://www.olx.bg/api/v1/offers/"
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
HISTORY_PER_MODEL = 200
SEEN_LIMIT = 8000


# ---------------------------------------------------------------- helpers
def now_local():
    return datetime.now(TZ)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def http_json(url, data=None, timeout=25):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json",
               "Accept-Language": "bg-BG,bg;q=0.9,en;q=0.8"}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def words_of(text):
    return [w for w in re.findall(r"[a-zа-я0-9]+", text.lower()) if len(w) >= 3]


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def default_state():
    return {
        "started": False, "chat_id": None, "tg_offset": 0, "paused": False,
        "seen": [], "history": {}, "sent": {}, "feedback": [],
        "cat_bias": {}, "word_weights": {}, "boost_words": [], "ignore_words": [],
        "day": "", "sent_today": 0, "stock": [], "tracking": {}, "sell_days": {}, "fail_runs": 0, "warned_fail": False,
    }


# ---------------------------------------------------------------- telegram
class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, payload):
        try:
            return http_json(self.base + method, payload)
        except Exception as e:  # never crash the run because of Telegram
            print(f"[telegram] {method} failed: {e}")
            return None

    def send(self, chat_id, text, buttons=None, photo=None):
        markup = {"inline_keyboard": buttons} if buttons else None
        if photo:
            p = {"chat_id": chat_id, "photo": photo, "caption": text[:1020],
                 "parse_mode": "HTML"}
            if markup:
                p["reply_markup"] = markup
            r = self.call("sendPhoto", p)
            if r and r.get("ok"):
                return r["result"]["message_id"]
        p = {"chat_id": chat_id, "text": text, "parse_mode": "HTML",
             "disable_web_page_preview": False}
        if markup:
            p["reply_markup"] = markup
        r = self.call("sendMessage", p)
        return r["result"]["message_id"] if r and r.get("ok") else None


def process_telegram(tg, state):
    """Read votes, reasons and commands the user sent since the last run."""
    r = tg.call("getUpdates", {"offset": state["tg_offset"], "timeout": 0,
                               "allowed_updates": ["message", "callback_query"]})
    if not r or not r.get("ok"):
        return
    msg_to_offer = {str(v.get("msg_id")): k for k, v in state["sent"].items()}

    for upd in r["result"]:
        state["tg_offset"] = upd["update_id"] + 1

        if "callback_query" in upd:
            cq = upd["callback_query"]
            chat = cq.get("message", {}).get("chat", {}).get("id")
            if state["chat_id"] and chat != state["chat_id"]:
                continue
            vote, _, offer_id = (cq.get("data") or "").partition(":")
            tg.call("answerCallbackQuery", {"callback_query_id": cq["id"],
                                            "text": {"up": "Got it, learning 👍", "down": "Got it, learning 👎"}.get(vote, "")})
            if offer_id in state["sent"] and vote in ("up", "down"):
                apply_vote(state, offer_id, vote)
                tg.call("editMessageReplyMarkup", {
                    "chat_id": chat, "message_id": cq["message"]["message_id"],
                    "reply_markup": {"inline_keyboard": [[{
                        "text": ("✅ You liked this" if vote == "up" else "❌ You disliked this")
                                + " (reply to say why)", "callback_data": "noop:"}]]}})
            continue

        msg = upd.get("message")
        if not msg or "text" not in msg:
            continue
        chat = msg["chat"]["id"]
        if not state["chat_id"]:
            state["chat_id"] = chat  # first person who writes to the bot owns it
            tg.send(chat, "👋 Hi! I'm your OLX deal hunter. This chat is now linked. "
                          "Deals will arrive here. Send /help to see commands.")
        if chat != state["chat_id"]:
            continue
        text = msg["text"].strip()

        reply_to = msg.get("reply_to_message", {}).get("message_id")
        if reply_to and str(reply_to) in msg_to_offer and text.lower().startswith(("/bought", "/sold")):
            cmd, _, arg = text.partition(" ")
            handle_money(tg, state, chat, cmd.lower().split("@")[0], arg.strip().lower(),
                         state["sent"][msg_to_offer[str(reply_to)]])
            continue
        if reply_to and str(reply_to) in msg_to_offer and not text.startswith("/"):
            oid = msg_to_offer[str(reply_to)]
            for fb in reversed(state["feedback"]):
                if fb["offer_id"] == oid:
                    fb["reason"] = text
                    break
            else:
                state["feedback"].append({"offer_id": oid, "vote": None, "reason": text,
                                          **{k: state["sent"][oid].get(k) for k in ("cat", "title", "price", "ratio")}})
            learn_from_reason(state, text)
            tg.send(chat, "📝 Saved your reason. Thanks, that helps!")
            continue

        handle_command(tg, state, chat, text)


def handle_command(tg, state, chat, text):
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.lower().split("@")[0], arg.strip().lower()
    if cmd in ("/start", "/help"):
        tg.send(chat,
                "<b>Commands</b>\n"
                "👍 / 👎 under a deal: teach me\n"
                "Reply to a deal with text: tell me why\n"
                "/status: what I've learned\n"
                "/ignore word: never send listings with this word\n"
                "/boost word: like listings with this word more\n"
                "/unignore word, /unboost word: undo\n"
                "/pause, /resume: stop / start notifications\n\n"
                "<b>Money</b>\n"
                "/bought psp go 120: you bought something (or reply to a deal with /bought 120)\n"
                "/sold psp 170: you sold it\n"
                "/profit: total profit, money tied up, what you're holding\n"
                "/fast: what sells fastest on OLX")
    elif cmd == "/pause":
        state["paused"] = True
        tg.send(chat, "⏸ Paused. Send /resume to start again.")
    elif cmd == "/resume":
        state["paused"] = False
        tg.send(chat, "▶️ Back on the hunt!")
    elif cmd in ("/ignore", "/boost", "/unignore", "/unboost") and arg:
        key = "ignore_words" if "ignore" in cmd else "boost_words"
        if cmd.startswith("/un"):
            state[key] = [w for w in state[key] if w != arg]
            tg.send(chat, f"Removed “{esc(arg)}”.")
        elif arg not in state[key]:
            state[key].append(arg)
            tg.send(chat, f"OK: will {'skip' if key == 'ignore_words' else 'prefer'} listings with “{esc(arg)}”.")
    elif cmd in ("/bought", "/sold") and arg:
        handle_money(tg, state, chat, cmd, arg, None)
    elif cmd == "/profit":
        tg.send(chat, profit_text(state))
    elif cmd == "/fast":
        tg.send(chat, fast_text(state))
    elif cmd == "/status":
        tg.send(chat, status_text(state))
    else:
        tg.send(chat, "I didn't get that. Send /help for commands.")


def status_text(state):
    ups = sum(1 for f in state["feedback"] if f.get("vote") == "up")
    downs = sum(1 for f in state["feedback"] if f.get("vote") == "down")
    lines = [f"<b>Status</b> {'⏸ paused' if state['paused'] else '▶️ running'}",
             f"Deals sent today: {state['sent_today']}",
             f"Your votes: {ups} 👍, {downs} 👎",
             f"Prices learned for {len(state['history'])} models"]
    bias = {k: v for k, v in state["cat_bias"].items() if v}
    if bias:
        lines.append("Category mood: " + ", ".join(f"{k} {v:+d}" for k, v in sorted(bias.items(), key=lambda x: -x[1])))
    ww = sorted(state["word_weights"].items(), key=lambda x: -abs(x[1]))[:8]
    if ww:
        lines.append("Words I learned: " + ", ".join(f"{esc(k)} {v:+d}" for k, v in ww))
    if state["boost_words"]:
        lines.append("Boosted: " + esc(", ".join(state["boost_words"])))
    if state["ignore_words"]:
        lines.append("Ignored: " + esc(", ".join(state["ignore_words"])))
    reasons = [f for f in state["feedback"] if f.get("reason")][-5:]
    if reasons:
        lines.append("\nYour last reasons:")
        lines += [f"{'👍' if f.get('vote') == 'up' else '👎' if f.get('vote') == 'down' else '•'} "
                  f"{esc((f.get('title') or '')[:35])}: {esc(f['reason'][:80])}" for f in reasons]
    # normal prices of the most watched models
    top = sorted(state["history"].items(), key=lambda x: -len(x[1]))[:8]
    if top:
        lines.append("\nNormal prices right now:")
        lines += [f"{esc(k)}: ~{statistics.median(v):.0f} € ({len(v)} listings)" for k, v in top]
    return "\n".join(lines)



# ---------------------------------------------------------------- money
def handle_money(tg, state, chat, cmd, arg, deal):
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:€|eur|евро|лв)?\s*$", arg)
    if not m:
        tg.send(chat, "Add the price at the end, e.g. /bought psp go 120")
        return
    price = float(m.group(1).replace(",", "."))
    name = arg[:m.start()].strip() or (deal["title"].lower() if deal else "")
    today = now_local().strftime("%Y-%m-%d")
    if cmd == "/bought":
        if not name:
            tg.send(chat, "What did you buy? e.g. /bought psp go 120")
            return
        item = {"name": name, "buy": price, "bought": today, "sold": None, "sell": None,
                "cat": deal["cat"] if deal else None, "est": deal.get("resale") if deal else None}
        state["stock"].append(item)
        left = state_budget_left(state)
        tg.send(chat, f"🛒 Saved: {esc(name)} for {price:.0f} €. Budget left: {left:.0f} €"
                + (f"\nExpected resale ~{item['est']:.0f} €" if item["est"] else ""))
    else:
        words = words_of(name) or [name]
        for item in state["stock"]:
            if item["sold"] is None and all(w in item["name"] for w in words):
                item["sold"], item["sell"] = today, price
                profit = price - item["buy"]
                days = (datetime.fromisoformat(today) - datetime.fromisoformat(item["bought"])).days
                tg.send(chat, f"{'🤑' if profit >= 30 else '✅' if profit > 0 else '😬'} Sold {esc(item['name'])}: "
                              f"bought {item['buy']:.0f} €, sold {price:.0f} € → <b>{profit:+.0f} €</b> in {days} days")
                return
        tg.send(chat, f"I couldn't find “{esc(name)}” in your unsold items. Send /profit to see them.")


def state_budget_left(state, cfg=None):
    budget = (cfg or load_json(CONFIG_PATH, {})).get("budget_eur", 500)
    return budget - sum(i["buy"] for i in state["stock"] if i["sold"] is None)


def profit_text(state):
    sold = [i for i in state["stock"] if i["sold"]]
    held = [i for i in state["stock"] if not i["sold"]]
    total = sum(i["sell"] - i["buy"] for i in sold)
    lines = [f"<b>💰 Total profit: {total:+.0f} €</b> from {len(sold)} flips"]
    if sold:
        best = max(sold, key=lambda i: i["sell"] - i["buy"])
        lines.append(f"Best flip: {esc(best['name'])} ({best['sell'] - best['buy']:+.0f} €)")
        month = now_local().strftime("%Y-%m")
        lines.append(f"This month: {sum(i['sell'] - i['buy'] for i in sold if i['sold'].startswith(month)):+.0f} €")
    lines.append(f"Money in items now: {sum(i['buy'] for i in held):.0f} € · budget left: {state_budget_left(state):.0f} €")
    if held:
        lines.append("\n<b>Holding:</b>")
        today = now_local().date()
        for i in held:
            d = (today - datetime.fromisoformat(i["bought"]).date()).days
            lines.append(f"• {esc(i['name'])}: {i['buy']:.0f} €, {d} days" + (" ⏰ sell it soon?" if d > 21 else ""))
    return "\n".join(lines)


def fast_text(state):
    rows = [(k, statistics.median(v), len(v)) for k, v in state["sell_days"].items() if len(v) >= 3]
    if not rows:
        return "Still measuring how fast things sell. Ask again in a few days."
    rows.sort(key=lambda r: r[1])
    return "<b>⚡ Sells fastest on OLX</b> (days until the listing disappears)\n" + "\n".join(
        f"{esc(k)}: ~{d:.0f} days ({n} seen)" for k, d, n in rows[:15])


def check_sell_speed(cfg, state):
    """Look at a few older listings: if one is gone, it most likely sold."""
    now = time.time()
    old = [(k, v) for k, v in state["tracking"].items() if now - v["t"] > 20 * 3600]
    random.shuffle(old)
    for oid, info in old[:cfg.get("speed_checks_per_run", 8)]:
        gone = False
        try:
            d = http_json(f"{OLX_API}{oid}/").get("data", {})
            gone = d.get("status", "active") != "active"
        except urllib.error.HTTPError as e:
            gone = e.code in (404, 410)
            if not gone:
                continue
        except Exception:
            continue
        days = (now - info["t"]) / 86400
        if gone:
            state["sell_days"].setdefault(info["m"], []).append(round(days, 1))
            state["sell_days"][info["m"]] = state["sell_days"][info["m"]][-60:]
            del state["tracking"][oid]
        elif days > 45:  # nobody wants it
            state["sell_days"].setdefault(info["m"], []).append(45)
            del state["tracking"][oid]
        time.sleep(1.5 + random.random())


def sell_speed(state, model_key):
    v = state["sell_days"].get(model_key) or []
    return statistics.median(v) if len(v) >= 3 else None

# ---------------------------------------------------------------- learning
def apply_vote(state, offer_id, vote):
    info = state["sent"][offer_id]
    if info.get("voted") == vote:
        return
    step = 1 if vote == "up" else -1
    if info.get("voted"):  # changed their mind: undo the old vote first
        step *= 2
    info["voted"] = vote
    cat = info["cat"]
    state["cat_bias"][cat] = max(-20, min(20, state["cat_bias"].get(cat, 0) + 3 * step))
    for w in set(words_of(info["title"])):
        state["word_weights"][w] = max(-6, min(6, state["word_weights"].get(w, 0) + step))
    state["feedback"].append({"offer_id": offer_id, "vote": vote, "reason": None,
                              "cat": cat, "title": info["title"], "price": info["price"],
                              "ratio": info.get("ratio"), "time": now_local().isoformat(timespec="minutes")})
    state["feedback"] = state["feedback"][-500:]


REASON_HINTS = [
    # (pattern in your reason, word to learn, weight)
    (r"no games|без игри|няма игри", "игри", 2),
    (r"no controller|без джойстик|без контролер", "джойстик", 2),
    (r"too expensive|скъп|expensive", None, 0),
    (r"scam|измам|fake|фалшив", None, 0),
]


def learn_from_reason(state, text):
    """Tiny bit of understanding of simple reasons; the rest is saved for later review."""
    t = text.lower()
    for pat, word, w in REASON_HINTS:
        if word and re.search(pat, t):
            state["word_weights"][word] = max(-6, min(6, state["word_weights"].get(word, 0) + w))
    m = re.search(r"(?:don'?t want|не искам|skip|ignore)\s+([a-zа-я0-9]+)", t)
    if m and m.group(1) not in state["ignore_words"]:
        state["ignore_words"].append(m.group(1))


# ---------------------------------------------------------------- olx
def fetch_offers(query):
    params = {"offset": 0, "limit": 40, "query": query, "sort_by": "created_at:desc"}
    data = http_json(OLX_API + "?" + urllib.parse.urlencode(params))
    return data.get("data", [])


def parse_offer(o):
    price, currency, negotiable = None, None, False
    for p in o.get("params", []):
        if p.get("key") == "price" and isinstance(p.get("value"), dict):
            v = p["value"]
            price = v.get("value") or v.get("converted_value")
            currency = (v.get("currency") or "EUR").upper()
            negotiable = bool(v.get("negotiable"))
    if price is None:
        return None
    price = float(price)
    if currency in ("BGN", "LV", "ЛВ"):
        price = price / BGN_PER_EUR
    elif currency not in ("EUR", "€"):
        return None
    if o.get("offer_type", "offer") != "offer":   # "seek" = someone wants to buy
        return None
    loc = o.get("location") or {}
    photo = None
    photos = o.get("photos") or []
    if photos and photos[0].get("link"):
        photo = photos[0]["link"].replace("{width}", "800").replace("{height}", "600")
    return {
        "id": str(o.get("id")),
        "title": (o.get("title") or "").strip(),
        "desc": re.sub(r"<[^>]+>", " ", o.get("description") or "")[:1500],
        "url": o.get("url"),
        "price": round(price, 2),
        "negotiable": negotiable,
        "city": ((loc.get("city") or {}).get("name") or ""),
        "region": ((loc.get("region") or {}).get("name") or ""),
        "photo": photo,
        "created": o.get("created_time") or "",
    }


def classify(cfg, title):
    t = title.lower()
    for c in cfg["categories"]:
        if re.search(c["match"], t):
            model = "std"
            if c.get("model"):
                m = re.search(c["model"], t)
                if m:
                    model = re.sub(r"\s+", " ", (m.group(1) if m.groups() else m.group(0))).strip()
            return c, f"{c['key']}:{model}"
    return None, None


def score_offer(cfg, state, cat, offer, normal, n_samples, model_key):
    """Returns (score, ratio, notes, expected_price). Higher score = better deal for you."""
    text = (offer["title"] + " " + offer["desc"]).lower()
    notes = []
    in_city = cfg["my_city"].lower() in offer["city"].lower()
    in_region = cfg["my_region"].lower() in offer["region"].lower()
    # what you will probably pay after haggling (you get ~18% off in Burgas)
    expected = offer["price"] * (cfg.get("haggle_my_city", 0.85) if in_city else cfg.get("haggle_elsewhere", 0.93))
    ratio = expected / normal
    score = (1 - ratio) * 100
    if in_city:
        score += 15
        notes.append(f"📍 In your city: try offering ~{expected:.0f} €")
    elif in_region:
        score += 6
        notes.append("📍 Near you")

    target = cfg.get("targets", {}).get(model_key)
    if target:
        if expected <= target:
            score += 20
            notes.append(f"🎯 At or under your buy price ({target} €)")
        elif expected > target * 1.3:
            score -= 20

    junk = re.search(cfg.get("junk_games", "$^"), text)
    games = re.search(r"(\d{1,3})\s*(?:бр\.?\s*)?(?:игри|игра|games|диска)", text)
    if junk:
        notes.append("⚠️ Games look like FIFA/sports titles: they add almost no value")
        score -= 5
    elif games and 1 < int(games.group(1)) < 300:
        score += min(12, 2 + int(games.group(1)) // 2)
        notes.append(f"🎮 Comes with {games.group(1)} games")
    elif re.search(cfg["bundle_words"], offer["title"].lower()):
        score += 4
        notes.append("🎁 Bundle / extras")

    score += cat["flip_ease"] * (0.8 if cat["type"] in ("flip", "other") else 0.3)
    if cat["type"] in ("collect", "both"):
        score += 4
    score += state["cat_bias"].get(cat["key"], 0)
    learned = sum(state["word_weights"].get(w, 0) for w in set(words_of(offer["title"])))
    score += max(-15, min(15, learned))
    if any(b in text for b in state["boost_words"]):
        score += 10
        notes.append("⭐ Has a word you boosted")
    if offer["negotiable"]:
        score += 2
    if offer["price"] > 600:
        score -= 8
        notes.append("💸 Big money: slimmer, riskier flip")
    if n_samples < 15:
        notes.append(f"ℹ️ Normal price based on only {n_samples} listings so far")
    if ratio < 0.4:
        notes.append("⚠️ Very cheap: could be a scam or missing parts. Check carefully!")
    if cat["key"].startswith("xbox"):
        notes.append(f"🟩 Xbox tip: similar ones are listed for ~{normal:.0f} €. Buying at ~{expected:.0f} € "
                     f"leaves ~{normal * 0.9 - expected:.0f} € if you resell a bit under the usual price.")
    return score, ratio, notes, expected


def kind_label(cat):
    return {"flip": "💰 FLIP", "collect": "🏛 COLLECTION", "both": "💰🏛 FLIP / COLLECTION",
            "other": "📦 OTHER DEAL"}[cat["type"]]


# ---------------------------------------------------------------- main run
def run_once(cfg, state, tg):
    today = now_local().strftime("%Y-%m-%d")
    if state["day"] != today:
        state["day"], state["sent_today"] = today, 0

    if tg:
        process_telegram(tg, state)

    first_run = not state["started"]
    seen = set(state["seen"])
    seen_order = list(state["seen"])
    found, ok_queries, total_queries = {}, 0, 0
    for c in cfg["categories"]:
        for q in c["queries"]:
            total_queries += 1
            try:
                for raw in fetch_offers(q):
                    o = parse_offer(raw)
                    if o and o["id"] not in found:
                        found[o["id"]] = o
                ok_queries += 1
            except Exception as e:
                print(f"[olx] '{q}' failed: {e}")
            time.sleep(cfg["pause_between_searches_seconds"] + random.random())

    if ok_queries:
        check_sell_speed(cfg, state)

    # warn once if OLX keeps failing (e.g. blocked)
    if ok_queries == 0:
        state["fail_runs"] += 1
        if state["fail_runs"] >= 6 and not state["warned_fail"] and tg and state["chat_id"]:
            tg.send(state["chat_id"], "⚠️ I can't reach OLX for about an hour now. "
                                      "OLX may be blocking me. I'll keep trying.")
            state["warned_fail"] = True
    else:
        if state["warned_fail"] and tg and state["chat_id"]:
            tg.send(state["chat_id"], "✅ OLX works again.")
        state["fail_runs"], state["warned_fail"] = 0, False

    skip_re = re.compile(cfg["skip_words"])
    acc_re = re.compile(cfg["accessory_words"])
    skip_title_re = re.compile(cfg.get("skip_title_words", "$^"))
    candidates = []
    for o in found.values():
        is_new = o["id"] not in seen
        if is_new:
            seen.add(o["id"])
            seen_order.append(o["id"])
        title_l = o["title"].lower()
        text_l = title_l + " " + o["desc"].lower()
        cat, model_key = classify(cfg, o["title"])
        if not cat or o["price"] < max(5, cat.get("min_price", 0)) or o["price"] > cfg["max_price_eur"]:
            continue
        if skip_re.search(text_l) or skip_title_re.search(title_l) or acc_re.search(title_l):
            continue
        hist = state["history"].setdefault(model_key, [])
        prior = list(hist)
        if is_new and len(state["tracking"]) < 400:
            state["tracking"][o["id"]] = {"m": model_key, "t": time.time()}
        if is_new:
            hist.append(o["price"])
            del hist[:-HISTORY_PER_MODEL]
        if first_run or not is_new or state["paused"]:
            continue
        if any(w in text_l for w in state["ignore_words"]):
            continue
        target = cfg.get("targets", {}).get(model_key)
        if len(prior) >= cfg["min_listings_for_normal_price"]:
            normal = statistics.median(prior)
        elif target:            # rare item: use your own price as the yardstick
            normal = target * 1.15
        else:
            continue
        score, ratio, notes, expected = score_offer(cfg, state, cat, o, normal, len(prior), model_key)
        resale = normal * cfg.get("resale_factor", 0.95)
        profit = resale - expected - cfg.get("prep_cost_eur", 5)
        if cat["type"] in ("flip", "other") and profit < cfg.get("min_profit_flip", 20):
            continue
        if cat["type"] == "both" and profit < cfg.get("min_profit_flip", 20) / 2:
            continue
        if profit >= cfg.get("good_profit", 30):
            score += 6 + min(10, (profit - 30) / 5)
        notes.insert(0, f"💵 Possible profit: <b>~{profit:.0f} €</b> (buy ~{expected:.0f}, sell ~{resale:.0f})")
        days = sell_speed(state, model_key)
        if days is not None:
            score += 6 if days <= 4 else -6 if days >= 20 else 0
            notes.append(f"⚡ Usually sells in ~{days:.0f} days" if days <= 7 else f"🐢 Usually takes ~{days:.0f} days to sell")
        left = state_budget_left(state, cfg)
        if expected > left:
            notes.append(f"⚠️ More than your budget left ({left:.0f} €)")
        o["resale"] = resale
        candidates.append((score, ratio, notes, cat, model_key, normal, o))

    state["seen"] = seen_order[-SEEN_LIMIT:]

    if first_run:
        state["started"] = True
        n = sum(len(v) for v in state["history"].values())
        if tg and state["chat_id"]:
            tg.send(state["chat_id"], f"✅ Started! I looked at {n} listings to learn normal prices "
                                      f"for {len(state['history'])} models. New deals will come from now on.")
        return

    limit = cfg["max_notifications_per_day"]
    for score, ratio, notes, cat, model_key, normal, o in sorted(candidates, key=lambda x: -x[0]):
        need = cfg["min_score"] + (20 if state["sent_today"] >= limit else 0)  # after the limit: only 🔥
        if cat["type"] in ("collect", "both"):
            need -= 3
        if score < need or state["sent_today"] >= limit * 2:
            continue
        if not (tg and state["chat_id"]):
            print(f"[deal] {score:.0f} {o['title']} {o['price']}€ {o['url']}")
            continue
        fire = "🔥🔥 " if score >= cfg["min_score"] + 25 else "🔥 " if score >= cfg["min_score"] + 10 else ""
        pct = (1 - ratio) * 100
        price_line = (f"<b>{o['price']:.0f} €</b>{' (negotiable)' if o['negotiable'] else ''}\n"
                      f"Normal: ~{normal:.0f} € → " +
                      (f"<b>{pct:.0f}% cheaper</b>" if pct > 0 else f"{-pct:.0f}% more expensive") +
                      " (after haggling)")
        text = (f"{fire}{kind_label(cat)} · {esc(cat['label'])}\n"
                f"<b>{esc(o['title'])}</b>\n{price_line}\n"
                f"🏙 {esc(o['city'])}\n" + "\n".join(notes) +
                f"\n\n<a href=\"{esc(o['url'])}\">Open on OLX</a>  ·  score {score:.0f}")
        buttons = [[{"text": "👍 Good deal", "callback_data": f"up:{o['id']}"},
                    {"text": "👎 Bad deal", "callback_data": f"down:{o['id']}"}]]
        msg_id = tg.send(state["chat_id"], text, buttons, o["photo"])
        if msg_id:
            state["sent_today"] += 1
            state["sent"][o["id"]] = {"msg_id": msg_id, "cat": cat["key"], "title": o["title"],
                                      "price": o["price"], "ratio": round(ratio, 3),
                                      "model": model_key, "resale": round(o.get("resale", 0)), "time": now_local().isoformat(timespec="minutes")}
    # keep the 'sent' list small
    if len(state["sent"]) > 600:
        for k in list(state["sent"])[:-600]:
            del state["sent"][k]


def main():
    cfg = load_json(CONFIG_PATH, None)
    if not cfg:
        sys.exit("config.json missing or broken")
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    tg = Telegram(token) if token else None
    if not tg:
        print("No TELEGRAM_BOT_TOKEN set: deals will only be printed here.")
    loop = "--loop" in sys.argv
    while True:
        state = {**default_state(), **load_json(STATE_PATH, {})}
        if os.environ.get("TELEGRAM_CHAT_ID", "").strip():
            state["chat_id"] = int(os.environ["TELEGRAM_CHAT_ID"])
        try:
            run_once(cfg, state, tg)
        finally:
            save_json(STATE_PATH, state)
        if not loop:
            break
        time.sleep(600 + random.randint(0, 120))


if __name__ == "__main__":
    main()
