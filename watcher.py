#!/usr/bin/env python3
"""Watch a myhome.ge search and send new listings to Telegram.

Each run: fetch the first pages of the search, compare listing IDs with
state.json, send a Telegram message for every ID not seen before.

    python3 watcher.py            normal run
    python3 watcher.py --dry-run  fetch and print, send nothing, save nothing
    python3 watcher.py --test     send one test message to Telegram

Bot commands (sent to the bot in Telegram, acted on at the next run):
    /stop  /start  /status
"""
import gzip
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ---- settings -------------------------------------------------------------
SEARCH_URL = "https://www.myhome.ge/udzravi-qoneba/qiravdeba/bina/tbilisi/"
SEARCH_QUERY = {
    "deal_types": "2",         # rent
    "real_estate_types": "1",  # apartment
    "currency_id": "2",        # USD
    "owner_type": "physical",  # listed by owner
    "cities": "1",             # Tbilisi
    "price_to": "600",
}
PAGES = 3               # how many result pages to check each run (24 per page)
MAX_ALERTS_PER_RUN = 15  # anything beyond this waits for the next run
FAILURES_BEFORE_ALERT = 10  # consecutive failed runs before telling you
# ---------------------------------------------------------------------------

HERE = Path(__file__).resolve().parent
ENV_FILE = HERE / ".env"
STATE_FILE = HERE / "state.json"
KNOWN_FLATS_FILE = HERE / "known_flats.json"  # flats posted before 28 Nov
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S
)


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ---- .env -----------------------------------------------------------------
def read_env():
    """Settings from the environment (server) or the .env file (this Mac)."""
    keys = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
            "TELEGRAM_OWNER_CHAT_ID")
    env = {k: os.environ[k].strip() for k in keys if os.environ.get(k)}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                env.setdefault(key.strip(), value.strip().strip("'\""))
    return env


def save_env_value(key, value):
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith(key + "="):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


# ---- Telegram -------------------------------------------------------------
class TelegramError(Exception):
    pass


def telegram(token, method, **params):
    """Call a Telegram Bot API method. Errors never include the token."""
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = urllib.parse.urlencode(params).encode()
    try:
        with urllib.request.urlopen(url, data=data, timeout=30) as resp:
            return json.load(resp)["result"]
    except urllib.error.HTTPError as e:
        try:
            detail = json.load(e).get("description", "")
        except Exception:
            detail = ""
        raise TelegramError(f"{method}: HTTP {e.code} {detail}") from None
    except Exception as e:
        raise TelegramError(f"{method}: {type(e).__name__}") from None


def find_chat_id(token):
    """Chat ID of the most recent person who messaged the bot."""
    updates = telegram(token, "getUpdates", timeout=0)
    for update in reversed(updates):
        chat = (update.get("message") or {}).get("chat")
        if chat and chat.get("type") == "private":
            return str(chat["id"])
    return None


def send_listing(token, chat_id, item):
    caption = format_listing(item)
    photo = next(
        (i["large"] for i in item.get("images") or [] if i.get("is_main")),
        None,
    ) or next((i["large"] for i in item.get("images") or []), None)
    if photo:
        try:
            telegram(token, "sendPhoto", chat_id=chat_id, photo=photo,
                     caption=caption, parse_mode="HTML")
            return
        except TelegramError as e:
            log(f"photo failed ({e}), sending text instead")
    telegram(token, "sendMessage", chat_id=chat_id, text=caption,
             parse_mode="HTML")


def handle_commands(token, allowed_chats, state):
    """Act on /stop, /start and /status sent from an allowed chat.

    Works for private chats, groups and channels; the reply goes to the
    chat the command came from.
    """
    params = {"timeout": 0,
              "allowed_updates": json.dumps(["message", "channel_post"])}
    first_time = "tg_offset" not in state
    if not first_time:
        params["offset"] = state["tg_offset"]
    try:
        updates = telegram(token, "getUpdates", **params)
    except TelegramError as e:
        log(f"could not read bot commands: {e}")
        return
    for update in updates:
        state["tg_offset"] = update["update_id"] + 1
        if first_time:
            continue  # messages from before this feature existed
        msg = update.get("message") or update.get("channel_post") or {}
        source = str((msg.get("chat") or {}).get("id"))
        if source not in allowed_chats:
            continue  # strangers who find the bot cannot control it
        say = lambda text: telegram(token, "sendMessage", chat_id=source,
                                    text=text)
        words = (msg.get("text") or "").split()
        command = words[0].split("@")[0].lower() if words else ""
        if command == "/stop":
            state["paused"] = True
            log("paused by /stop")
            say("⏸ Stopped. No alerts until you send /start.")
        elif command == "/start":
            if state.get("paused"):
                state["paused"] = False
                state["resync"] = True
                log("resumed by /start")
                say("▶️ Started. You'll hear about listings posted "
                    "from now on.")
            else:
                say("▶️ Already running.")
        elif command == "/status":
            say("⏸ Stopped. Send /start to resume." if state.get("paused")
                else "▶️ Running. Send /stop to pause.")
    state.setdefault("tg_offset", 0)


# ---- myhome.ge ------------------------------------------------------------
def fetch_page(page):
    query = dict(SEARCH_QUERY, page=str(page))
    url = SEARCH_URL + "?" + urllib.parse.urlencode(query)
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept-Language": "ka,en;q=0.8",
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(req, timeout=40) as resp:
        body = resp.read()
        if resp.headers.get("Content-Encoding") == "gzip":
            body = gzip.decompress(body)
    page_html = body.decode("utf-8", "replace")
    match = NEXT_DATA_RE.search(page_html)
    if not match:
        raise RuntimeError("listing data not found in page (site changed?)")
    data = json.loads(match.group(1))
    queries = data["props"]["pageProps"]["dehydratedState"]["queries"]
    for q in queries:
        if q["queryKey"][0] == "statements":
            return q["state"]["data"]["data"]["data"]
    raise RuntimeError("listing data not found in page (site changed?)")


def fetch_listings():
    """Listings from the first PAGES pages, de-duplicated, in site order."""
    listings = {}
    for page in range(1, PAGES + 1):
        items = fetch_page(page)
        if page == 1 and not items:
            raise RuntimeError("page 1 returned no listings")
        for item in items:
            listings.setdefault(str(item["id"]), item)
        time.sleep(1)
    return listings


# The site's owner filter trusts what the poster ticked, and some agents tick
# "owner". These phrases are how such listings give themselves away.
AGENT_PHRASES = re.compile(
    r"აგენტის განცხადება"            # "agent's listing"
    r"|(?<!არ )ვარ (უძრავი ქონების )?აგენტი"  # "I am a (real estate) agent"
    r"|სააგენტოს ექსკლუზივი"         # "agency exclusive"
    r"|სააგენტოს (პროცენტი|საკომისიო)"  # "agency's percentage / commission"
    r"|(?<!не )я (агент|риелтор)"
    r"|(?<!not )\bi am an? (agent|realtor|broker)",
    re.I,
)
AGENT_NAMES = re.compile(r"აგენტ|agent|агент|exclusive|ექსკლუზივ", re.I)


def is_agent(item):
    """True if a listing marked 'owner' says itself that it is an agent's."""
    if AGENT_NAMES.search(item.get("user_title") or ""):
        return True
    return bool(AGENT_PHRASES.search(item.get("comment") or ""))


def fingerprint(item):
    """Identify the flat itself, whatever listing ID or account posts it.

    The same flat is often listed again under a new ID, by the owner or by
    agents copying it. Same price, size, rooms, floor and street = same flat.
    A re-listing at a different price counts as news and is sent.
    """
    usd = ((item.get("price") or {}).get("2") or {}).get("price_total")
    where = item.get("street_id") or " ".join(
        (item.get("address") or "").lower().split())
    if usd is None or not item.get("area") or not where:
        return None  # too little detail to compare safely
    parts = (usd, item.get("area"), item.get("room"), item.get("floor"),
             item.get("total_floors"), where)
    return "|".join(str(p) for p in parts)


def load_known_flats():
    if KNOWN_FLATS_FILE.exists():
        return json.loads(KNOWN_FLATS_FILE.read_text(encoding="utf-8"))
    return {}


def format_listing(item):
    esc = lambda v: html.escape(str(v))
    prices = item.get("price") or {}
    usd = (prices.get("2") or {}).get("price_total")
    gel = (prices.get("1") or {}).get("price_total")
    price = f"${usd}" if usd is not None else "price n/a"
    if gel is not None:
        price += f" ({gel} ₾)"
    if item.get("price_negotiable"):
        price += " · negotiable"

    facts = []
    if item.get("room"):
        facts.append(f"{esc(item['room'])} rooms")
    if item.get("bedroom"):
        facts.append(f"{esc(item['bedroom'])} bedrooms")
    if item.get("area"):
        facts.append(f"{esc(item['area'])} m²")
    if item.get("floor") is not None:
        floor = f"floor {esc(item['floor'])}"
        if item.get("total_floors"):
            floor += f"/{esc(item['total_floors'])}"
        facts.append(floor)

    place = ", ".join(
        esc(p) for p in (item.get("urban_name"), item.get("address")) if p
    )
    lines = [f"<b>{esc(price)}</b>", " · ".join(facts), f"📍 {place}"]
    if item.get("dynamic_title"):
        lines.append(esc(item["dynamic_title"]))

    comment = re.sub(r"<[^>]+>", " ", item.get("comment") or "")
    comment = re.sub(r"\s+", " ", html.unescape(comment)).strip()
    if comment:
        short = comment[:300] + ("…" if len(comment) > 300 else "")
        lines.append(f"<i>{esc(short)}</i>")

    lines.append(f"https://www.myhome.ge/pr/{esc(item['id'])}/")
    return "\n".join(line for line in lines if line)


# ---- state ----------------------------------------------------------------
def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return None


def save_state(state):
    # keep the 5000 most recently seen IDs
    seen = state["seen"]
    if len(seen) > 5000:
        keep = sorted(seen, key=seen.get)[-5000:]
        state["seen"] = {k: seen[k] for k in keep}
    flats = state.get("flats", {})
    if len(flats) > 5000:  # dicts keep insertion order: drop the oldest
        state["flats"] = dict(list(flats.items())[-5000:])
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    tmp.replace(STATE_FILE)


# ---- main -----------------------------------------------------------------
def main():
    dry_run = "--dry-run" in sys.argv
    test = "--test" in sys.argv

    if dry_run:
        listings = fetch_listings()
        state = load_state() or {"seen": {}}
        new = [i for k, i in listings.items() if k not in state["seen"]]
        log(f"fetched {len(listings)} listings, {len(new)} not seen before")
        for item in new[:3]:
            print("-" * 40)
            print(format_listing(item))
        return 0

    env = read_env()
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = env.get("TELEGRAM_CHAT_ID", "")
    if not token:
        log("TELEGRAM_BOT_TOKEN is empty in .env - nothing to do")
        return 1
    if not chat_id:
        chat_id = find_chat_id(token)
        if not chat_id:
            log("no chat yet - open your bot in Telegram and send it a message")
            return 1
        if ENV_FILE.exists():
            save_env_value("TELEGRAM_CHAT_ID", chat_id)
            log("chat ID found and saved to .env")

    if test:
        telegram(token, "sendMessage", chat_id=chat_id,
                 text="✅ myhome watcher can reach you.")
        log("test message sent")
        return 0

    state = load_state()
    first_run = state is None
    if first_run:
        state = {"seen": {}, "failures": 0}

    # alerts go to TELEGRAM_CHAT_ID; commands are also accepted from the
    # owner's private chat (TELEGRAM_OWNER_CHAT_ID), if set
    allowed = {chat_id, env.get("TELEGRAM_OWNER_CHAT_ID", "")} - {""}
    handle_commands(token, allowed, state)
    if state.get("paused"):
        save_state(state)
        log("paused - send /start to the bot to resume")
        return 0

    try:
        listings = fetch_listings()
    except Exception as e:
        state["failures"] = state.get("failures", 0) + 1
        log(f"fetch failed ({state['failures']} in a row): "
            f"{type(e).__name__}: {e}")
        if state["failures"] == FAILURES_BEFORE_ALERT and not first_run:
            telegram(token, "sendMessage", chat_id=chat_id,
                     text="⚠️ myhome watcher: the site could not be read "
                          f"{FAILURES_BEFORE_ALERT} times in a row. "
                          "Check watcher.log.")
        if not first_run:
            save_state(state)
        return 1

    if state.get("failures", 0) >= FAILURES_BEFORE_ALERT:
        telegram(token, "sendMessage", chat_id=chat_id,
                 text="✅ myhome watcher: reading the site works again.")
    state["failures"] = 0
    now = int(time.time())

    # flats already posted, by fingerprint -> listing ID that was posted
    flats = state.setdefault("flats", {})
    known = load_known_flats()
    for key, item in listings.items():
        fp = fingerprint(item)
        if fp and (first_run or key in state["seen"]) and not is_agent(item):
            if fp not in known:
                flats.setdefault(fp, key)

    if first_run:
        state["seen"] = {k: now for k in listings}
        save_state(state)
        telegram(token, "sendMessage", chat_id=chat_id,
                 text=f"👀 myhome watcher started. {len(listings)} current "
                      "listings recorded; you'll hear about new ones "
                      "(Tbilisi, rent, owner, up to $600).")
        log(f"first run: recorded {len(listings)} listings")
        return 0

    if state.pop("resync", False):
        # just resumed: whatever appeared while stopped is not announced
        state["seen"].update({k: now for k in listings
                              if k not in state["seen"]})
        save_state(state)
        log(f"resumed: recorded {len(listings)} current listings")
        return 0

    new = [(k, i) for k, i in listings.items() if k not in state["seen"]]
    agents = [k for k, i in new if is_agent(i)]
    for key in agents:
        state["seen"][key] = now
    if agents:
        log(f"skipped {len(agents)} agent listings: {', '.join(agents)}")
    new = [(k, i) for k, i in new if k not in agents]
    # oldest first, so the newest ends up at the bottom of the chat
    new.sort(key=lambda pair: pair[1].get("last_updated") or "")
    sent = reposts = 0
    for key, item in new[:MAX_ALERTS_PER_RUN]:
        fp = fingerprint(item)
        original = fp and (flats.get(fp) or known.get(fp))
        if original and original != key:
            state["seen"][key] = now
            reposts += 1
            log(f"skipped {key}: same flat as {original}, already posted")
            continue
        try:
            send_listing(token, chat_id, item)
        except TelegramError as e:
            log(f"could not send {key}: {e} - will retry next run")
            break
        state["seen"][key] = now
        if fp:
            flats[fp] = key
        sent += 1
        time.sleep(1.1)
    save_state(state)
    log(f"checked {len(listings)} listings, {len(new)} new, {sent} sent, "
        f"{reposts} repeats skipped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
