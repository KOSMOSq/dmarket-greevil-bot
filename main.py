"""
Watches DMarket for Dota 2 items with a specific gem and sends each new match
to Telegram:
  - Unusual Greevil couriers whose unusual effect is any "... Aura";
  - Bow of the Lone Traveler (any quality) with any Ethereal Gem socketed.

DMarket's public listing API returns each item's gems (dota2.gems: the
unusual effect, ethereal gems...), read from the item's Steam attributes, so
no DMarket account or API keys are needed. Only when an offer comes without
gems do we fall back to its "View at Steam" link and read the description
from the seller's public Steam inventory.

Auto-buy: an Aura Greevil up to AUTOBUY_MAX_CENTS is bought without a tap by
the Cloudflare Worker (which holds the DMarket keys), at most
AUTOBUY_DAILY_LIMIT a day. Turned on by the repo variable AUTOBUY_ENABLED=true.
"""
from datetime import datetime
from zoneinfo import ZoneInfo
import html
import json
import logging
import os
import re
import time
from pathlib import Path

from curl_cffi import requests
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
# Your own DMarket account id (GitHub secret DMARKET_OWNER_ID): your own
# listings are skipped. Optional.
DMARKET_OWNER_ID = os.getenv("DMARKET_OWNER_ID", "").strip()

DOTA2_GAME_ID = "9a92"
SEEN_FILE = Path(__file__).with_name("seen.json")

# One run keeps polling for POLL_SECONDS (a check every POLL_INTERVAL seconds),
# so a run started every minute by cron checks DMarket several times a minute.
# 0 = a single check (local runs).
POLL_SECONDS = float(os.getenv("POLL_SECONDS", "0"))
POLL_INTERVAL = 12

AUTOBUY_ENABLED = os.getenv("AUTOBUY_ENABLED", "").strip().lower() == "true"
AUTOBUY_SECRET = os.getenv("AUTOBUY_SECRET", "").strip()
AUTOBUY_URL = "https://dmarket-buy-button.kosmosq.workers.dev/autobuy"
AUTOBUY_MAX_CENTS = 700  # the Worker enforces the same cap (AUTOBUY_MAX_CENTS)
AUTOBUY_DAILY_LIMIT = 6
AUTOBUY_TIMEZONE = ZoneInfo("Europe/Warsaw")
AUTOBUY_FILE = Path(__file__).with_name("autobuy.json")  # {"YYYY-MM-DD": [offerId, ...]}

MARKET_URL = "https://api.dmarket.com/exchange/v1/market/items/v2"
OFFER_URL = "https://api.dmarket.com/exchange/v1/offers/v2/{offer_id}"
STEAM_INVENTORY_URL = "https://steamcommunity.com/inventory/{steam_id}/570/2"
VIEW_AT_STEAM_RE = re.compile(r"profiles/(\d+)/inventory/#570_2_(\d+)")
# A socketed gem in Steam's description HTML: <span>Gem name</span><br><span>Gem type</span>
ETHEREAL_GEM_RE = re.compile(r">([^<>]+)</span><br><span[^>]*>Ethereal Gem</span>")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
# Steam answers 429 to plain Python HTTP clients, so mimic a real Chrome.
session = requests.Session(impersonate="chrome")


def fetch_offers(search_title: str) -> list[dict]:
    """Returns every DMarket offer matching search_title (all pages)."""
    offers, page_token = [], ""
    while True:
        response = session.get(MARKET_URL, params={
            "title": search_title, "gameId": DOTA2_GAME_ID, "side": "market",
            "orderBy": "updated", "orderDir": "desc", "treeFilters": "",
            "pageSize": 100, "currency": "USD", "platform": "browser",
            "pageToken": page_token,
        }, timeout=30)
        response.raise_for_status()
        data = response.json()
        page = data.get("offers") or []
        offers.extend(page)
        page_token = data.get("pageToken")
        if not page or not page_token or len(page) < 100:
            return offers


def get_view_at_steam(offer_id: str) -> str | None:
    response = session.get(OFFER_URL.format(offer_id=offer_id),
                           params={"gameId": DOTA2_GAME_ID}, timeout=30)
    response.raise_for_status()
    items = response.json().get("offers") or []
    return items[0].get("viewAtSteam") if items else None


_inventories: dict[str, dict] = {}


def get_steam_description(view_at_steam: str) -> list[str] | None:
    """
    Returns the description lines of the item behind a "View at Steam" link,
    or None when Steam can't be read (private inventory, rate limit, item gone)
    so the offer is retried on the next run.
    """
    match = VIEW_AT_STEAM_RE.search(view_at_steam or "")
    if not match:
        return None
    steam_id, asset_id = match.groups()

    if steam_id not in _inventories:
        time.sleep(5)  # be gentle with Steam's rate limit
        response = session.get(STEAM_INVENTORY_URL.format(steam_id=steam_id),
                               params={"l": "english", "count": 2000}, timeout=30)
        if response.status_code != 200:
            # 429 = Steam rate limit, 403 = private inventory; retried next run
            logging.warning(f"Steam inventory {steam_id}: HTTP {response.status_code}")
            return None
        _inventories[steam_id] = response.json() or {}
    inventory = _inventories[steam_id]

    asset = next((a for a in inventory.get("assets", []) if a["assetid"] == asset_id), None)
    if asset is None:
        return None
    for description in inventory.get("descriptions", []):
        if (description["classid"], description["instanceid"]) == (asset["classid"], asset["instanceid"]):
            return [line.get("value", "").strip() for line in description.get("descriptions", [])]
    return None


def is_aura(effect: str) -> bool:
    return effect.lower().split()[-1:] == ["aura"]


def dmarket_gems(offer: dict, gem_type: str) -> list[str] | None:
    """
    Names of the offer's gems of gem_type, from DMarket's listing (built from
    the item's Steam attributes, so sellers' custom descriptions can't fake
    them). None when DMarket sent no gems at all, so Steam is asked instead.
    """
    gems = (offer.get("dota2") or {}).get("gems")
    if not gems:
        return None
    return [g.get("name", "").strip() for g in gems if g.get("type") == gem_type]


# Steam fallback: each matcher reads an item's Steam description lines and
# returns what to report ("" when the item doesn't qualify). Sellers' custom
# descriptions can't fake either: Steam shows them in quotes
# (e.g. "''Aura de Sanct''") and escapes any HTML in them.

def greevil_aura_effect(lines: list[str]) -> str:
    """The "Effect: ..." attribute, only when it is some "... Aura"."""
    for value in lines:
        if value.startswith("Effect:"):
            effect = value.removeprefix("Effect:").strip()
            return effect if is_aura(effect) else ""
    return ""


def ethereal_gems(lines: list[str]) -> str:
    """Names of every Ethereal Gem socketed in the item."""
    return ", ".join(html.unescape(name).strip()
                     for value in lines for name in ETHEREAL_GEM_RE.findall(value))


WATCHES = [
    {
        "name": "Unusual Greevil", "search": "Unusual Greevil",
        "emoji": "🐲", "label": "Effect", "autobuy": True,
        "gem_type": "Unusual Effect Gem", "gem_wanted": is_aura, "steam_match": greevil_aura_effect,
        "accept": lambda o: "greevil" in o["title"].lower()
                            and (o.get("dota2") or {}).get("quality") == "unusual",
    },
    {
        "name": "Bow of the Lone Traveler", "search": "Bow of the Lone Traveler",
        "emoji": "🏹", "label": "Ethereal Gem",
        "gem_type": "Ethereal Gem", "gem_wanted": lambda name: True, "steam_match": ethereal_gems,
        "accept": lambda o: "bow of the lone traveler" in o["title"].lower(),
    },
]


def buy_button(offer: dict) -> dict:
    """Inline "Купить" button, handled by the Cloudflare Worker in worker/."""
    price_cents = offer.get("priceCents", 0)
    return {"inline_keyboard": [[{
        "text": f"🛒 Купить ${price_cents / 100:.2f}",
        "callback_data": f"b:{offer['offerId']}:{price_cents}",
    }]]}


def send_telegram_message(text: str, reply_markup: dict | None = None) -> bool:
    data = {"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"}
    if reply_markup:
        data["reply_markup"] = json.dumps(reply_markup)
    response = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                             data=data, timeout=30)
    if not response.ok:
        logging.error(f"Telegram error: {response.text}")
    return response.ok


def try_autobuy(offer: dict, found: str, view_at_steam: str, bought: dict[str, list[str]]) -> bool:
    """
    Asks the Worker to buy the offer. Returns True when the Worker handled it
    (and reported the result in Telegram), False to fall back to a normal alert.
    """
    price_cents = offer.get("priceCents", 0)
    today = datetime.now(AUTOBUY_TIMEZONE).date().isoformat()
    if not (AUTOBUY_ENABLED and AUTOBUY_SECRET) or price_cents > AUTOBUY_MAX_CENTS:
        return False
    if len(bought.get(today, [])) >= AUTOBUY_DAILY_LIMIT:
        logging.info(f"Auto-buy: daily limit of {AUTOBUY_DAILY_LIMIT} reached, sending an alert instead")
        return False
    try:
        response = requests.post(AUTOBUY_URL, headers={"X-Autobuy-Secret": AUTOBUY_SECRET}, json={
            "offerId": offer["offerId"], "priceCents": price_cents, "title": offer["title"],
            "effect": found, "steamUrl": view_at_steam,
        }, timeout=60)
        result = response.json().get("result")
    except (requests.RequestsError, ValueError) as error:
        logging.error(f"Auto-buy request failed: {error}")
        return False
    logging.info(f"Auto-buy {offer['title']} ${price_cents / 100:.2f}: {result}")
    if result in ("bought", "pending"):
        bought.setdefault(today, []).append(offer["offerId"])
    return result in ("bought", "pending", "sold", "failed")


def find_match(watch: dict, offer: dict) -> tuple[str | None, str | None]:
    """
    Returns (what matched or "" for no match, the "View at Steam" link), or
    (None, None) when it can't be told this run, so the offer is retried.
    The link is only looked up when it's needed (a match, or the Steam fallback).
    """
    names = dmarket_gems(offer, watch["gem_type"])
    if names is not None:
        found = ", ".join(name for name in names if watch["gem_wanted"](name))
        return found, (get_view_at_steam(offer["offerId"]) or "") if found else ""
    view_at_steam = get_view_at_steam(offer["offerId"])
    lines = get_steam_description(view_at_steam)
    if lines is None:
        return None, None
    return watch["steam_match"](lines), view_at_steam


def build_message(watch: dict, offer: dict, found: str, view_at_steam: str) -> str:
    price = offer.get("priceCents", 0) / 100
    url = f"https://dmarket.com/ingame-items/item-list/dota2-skins?userOfferId={offer['offerId']}"
    return (
        f"{watch['emoji']} DMarket\n\n"
        f"🔍 <b>{html.escape(offer['title'])}</b>\n\n"
        f"✨ {watch['label']}: <b>{html.escape(found)}</b>\n"
        f"💰 ${price:.2f}\n\n"
        f"🔗 {url}"
        + (f"\n🎮 {view_at_steam}" if view_at_steam else "")
    )


class RateLimited(Exception):
    """DMarket answered 429: stop polling until the next run."""


def check_once(seen: dict[str, str], bought: dict[str, list[str]]) -> dict[str, str]:
    """One pass over every watch; returns the updated seen offers."""
    listed: set[str] = set()
    all_fetched = True

    for watch in WATCHES:
        try:
            offers = [o for o in fetch_offers(watch["search"])
                      if watch["accept"](o) and not (DMARKET_OWNER_ID and o.get("owner") == DMARKET_OWNER_ID)]
        except requests.RequestsError as error:
            if error.response is not None and error.response.status_code == 429:
                raise RateLimited() from error
            logging.warning(f"{watch['name']}: DMarket search failed: {error}")
            all_fetched = False
            continue
        listed |= {o["offerId"] for o in offers}
        logging.info(f"{watch['name']}: {len(offers)} offers on DMarket, "
                     f"{sum(o['offerId'] in seen for o in offers)} already checked")

        if watch.get("autobuy"):
            # Check auto-buy candidates first: cheap ones sell fast, and the
            # Steam fallback can only read a few inventories per run.
            offers.sort(key=lambda o: o.get("priceCents", 0) > AUTOBUY_MAX_CENTS)
        for offer in offers:
            offer_id = offer["offerId"]
            if offer_id in seen:
                continue
            try:
                found, view_at_steam = find_match(watch, offer)
            except requests.RequestsError as error:
                logging.warning(f"{offer_id}: {error}")
                continue
            if found is None:
                continue  # couldn't read Steam this time — retry on the next run

            logging.info(f"{offer['title']} ${offer.get('priceCents', 0) / 100:.2f} — "
                         f"{watch['label']}: {found or 'no match'}")
            if found and not (watch.get("autobuy") and try_autobuy(offer, found, view_at_steam, bought)):
                if not send_telegram_message(build_message(watch, offer, found, view_at_steam),
                                             buy_button(offer)):
                    continue  # not delivered — try again on the next run
            seen[offer_id] = found

    # Forget offers that are no longer listed, so the file doesn't grow forever
    # (skipped when a search failed, or its offers would be re-sent next run).
    if all_fetched:
        seen = {k: v for k, v in seen.items() if k in listed}
    return seen


def main() -> None:
    seen: dict[str, str] = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    bought: dict[str, list[str]] = json.loads(AUTOBUY_FILE.read_text()) if AUTOBUY_FILE.exists() else {}
    deadline = time.monotonic() + POLL_SECONDS
    checks = 0
    while True:
        started = time.monotonic()
        try:
            seen = check_once(seen, bought)
        except RateLimited:
            logging.warning("DMarket rate limit (429): no more checks this run")
            break
        checks += 1
        # Save after every check, so a killed run loses nothing.
        SEEN_FILE.write_text(json.dumps(seen, indent=1, sort_keys=True))
        # Only the last week of purchases is needed for the daily limit.
        bought = {day: ids for day, ids in sorted(bought.items())[-7:]}
        AUTOBUY_FILE.write_text(json.dumps(bought, indent=1, sort_keys=True))
        next_check = started + POLL_INTERVAL
        if next_check > deadline:
            break
        time.sleep(max(0.0, next_check - time.monotonic()))
    logging.info(f"{checks} check(s) this run")


if __name__ == "__main__":
    main()
