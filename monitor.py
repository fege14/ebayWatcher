import os
import pathlib
import random
import re
import signal
import sys
import time
from urllib.parse import quote_plus

import requests
from playwright.sync_api import sync_playwright

_BLOCKED_RESOURCE_TYPES = {"image", "font", "media"}
_JITTER_SECONDS = 5
_BROWSER_RECYCLE_SECONDS = 30 * 60

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "60"))
# Local portable Chrome works around Akamai's headless-Chromium fingerprint
# block. If the path doesn't exist (e.g. on a GH runner), fall back to
# Playwright's bundled chromium.
BROWSER_PATH = os.environ.get(
    "EBAY_BROWSER_PATH",
    r"C:\Users\rock2\Downloads\GoogleChromePortable\App\Chrome-bin\chrome.exe",
)
HEADLESS = os.environ.get("EBAY_HEADLESS", "1") == "1"
# Residential proxy pool (optional). Required on GH Actions because cloud-
# runner IPs get 403'd by eBay's Akamai edge. Comma-separated host:port
# entries; http:// is implied. Locally leave unset → direct connect.
# Single-proxy EBAY_PROXY_SERVER is still honored for backwards-compat.
PROXY_SERVERS = [
    p.strip() for p in os.environ.get("EBAY_PROXY_SERVERS", "").split(",") if p.strip()
]
if not PROXY_SERVERS:
    _single = os.environ.get("EBAY_PROXY_SERVER", "").strip()
    if _single:
        PROXY_SERVERS = [_single]
PROXY_USER = os.environ.get("EBAY_PROXY_USER", "").strip()
PROXY_PASS = os.environ.get("EBAY_PROXY_PASS", "").strip()

# proxy host:port → unix-ts when usable again. Cleared on natural expiry.
_proxy_cooldown: dict[str, float] = {}


def pick_proxy(avoid: str | None = None) -> str | None:
    """Pick a non-cooling proxy from the pool. If all are cooling, fall back
    to the one whose cooldown expires soonest. Avoids `avoid` when possible."""
    if not PROXY_SERVERS:
        return None
    now = time.time()
    eligible = [p for p in PROXY_SERVERS if _proxy_cooldown.get(p, 0) <= now]
    if not eligible:
        eligible = [min(_proxy_cooldown, key=_proxy_cooldown.get)]
    pool = [p for p in eligible if p != avoid] or eligible
    return random.choice(pool)


def cooldown_proxy(p: str | None, seconds: int = 1800):
    if p:
        _proxy_cooldown[p] = time.time() + seconds
        log(f"proxy cooldown | {p} | {seconds}s")


def proxy_slug(p: str | None) -> str:
    if not p:
        return "direct"
    return re.sub(r"[^a-z0-9]+", "_", p.lower()).strip("_") or "direct"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

PROFILE_DIR = pathlib.Path(__file__).resolve().parent / "profile"


def load_searches():
    path = pathlib.Path(__file__).with_name("searches.txt")
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append(line)
    return out


_NORMALIZE_RE = re.compile(r"[^\w\d]+", re.UNICODE)


def _normalize(s: str) -> str:
    # Lowercase + collapse any run of non-alphanumerics (incl. ®, ™, -, /, _, .)
    # to a single space. Makes "LEGO® 40893", "Lego-40893", "LEGO_40893" all
    # normalize to "lego 40893" so substring/phrase matching is robust.
    return _NORMALIZE_RE.sub(" ", (s or "").lower()).strip()


def title_matches(title: str, query: str) -> bool:
    """eBay's SRP returns 'related' items. Filter client-side: title must
    contain every token of the query (case-insensitive, order doesn't matter,
    punctuation/symbols ignored)."""
    norm_title = _normalize(title)
    return all(tok in norm_title for tok in _normalize(query).split() if tok)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def notify(title, message, url=None, priority="default", tags="package"):
    if not NTFY_TOPIC:
        log(f"NOTIFY (dry-run) | {title} | {message}")
        return
    headers = {
        "Title": title.encode("utf-8"),
        "Priority": priority,
        "Tags": tags,
    }
    if url:
        headers["Click"] = url
    try:
        requests.post(
            f"{NTFY_SERVER}/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers=headers,
            timeout=10,
        )
    except Exception as e:
        log(f"notify error: {e}")


def search_url(query):
    # _sop=10 = newly listed first.
    #
    # NOTE: no LH_PrefLoc here on purpose. LH_PrefLoc=3 (Europäische Union)
    # is a SHIPPING-preference filter, not a seller-location filter — it
    # actively surfaces US sellers who ship to the EU. Probe data: with
    # =3, 60/60 results were located in the US; without it, 21/29 were
    # already EU. Location is filtered client-side via is_eu() instead.
    return f"https://www.ebay.de/sch/i.html?_nkw={quote_plus(query)}&_sop=10"


# Card structure on the modern SRP:
#   .s-card__title  — listing title (one per real card)
#   .s-card__price  — listing price
#   a.s-card__link[href*="/itm/<numeric-id>"]  — the canonical link
# Placeholder ad slot uses ID 123456 with title "Shop on eBay" — skipped.
# Title's innerText sometimes appends the "Wird in neuem Fenster geöffnet"
# aria-label from a sibling; we keep only the first non-empty line.
_EXTRACT_JS = r"""
() => {
    const out = [];
    const seen = new Set();
    const titleEls = document.querySelectorAll('.s-card__title');
    for (const titleEl of titleEls) {
        let node = titleEl;
        let link = null;
        let card = null;
        for (let i = 0; i < 6 && node; i++) {
            link = link || node.querySelector('a[href*="/itm/"]') || node.closest('a[href*="/itm/"]');
            if (!card && (node.classList?.contains('su-card-container') || /\bs-card\b/.test(node.className || ''))) {
                card = node;
            }
            if (link && card) break;
            node = node.parentElement;
        }
        if (!link) continue;
        const m = (link.href || '').match(/\/itm\/(\d+)/);
        if (!m) continue;
        const id = m[1];
        if (id === '123456') continue;
        if (seen.has(id)) continue;
        seen.add(id);
        const rawTitle = (titleEl.innerText || titleEl.textContent || '').trim();
        const title = rawTitle.split('\n')[0].trim();
        let priceText = '';
        node = titleEl;
        for (let i = 0; i < 6 && node; i++) {
            const p = node.querySelector('.s-card__price');
            if (p) { priceText = (p.innerText || p.textContent || '').trim(); break; }
            node = node.parentElement;
        }
        // Location: cards from non-Germany sellers show 'aus <Country>' as
        // its own line. Germany (the site default) shows no such line, so
        // an empty location implies Germany.
        let location = '';
        if (card) {
            const cardText = card.innerText || '';
            const loc = cardText.match(/(?:^|\n)aus ([^\n]+)/);
            if (loc) location = loc[1].replace(/[⁣\s]+$/, '').trim();
        }
        out.push({
            id: id,
            title: title,
            price: priceText,
            location: location,
            link: 'https://www.ebay.de/itm/' + id,
        });
    }
    return out;
}
"""

# EU-27 country names as eBay.de renders them on SRP cards, lowercased to
# substring stems. Cards from Germany show NO 'aus X' line, so an empty
# location is treated as implicit Germany (allowed).
_EU_LOCATION_STEMS = (
    "deutschland",
    "österreich", "belgien", "bulgarien", "kroatien", "zypern",
    "tschech",   # Tschechien / Tschechische Republik
    "dänemark", "estland", "finnland",
    "frankreich", "griechenland", "ungarn", "irland",
    "italien", "lettland", "litauen", "luxemburg", "malta",
    "niederland",  # Niederlande / den Niederlanden
    "polen", "portugal", "rumänien",
    "slowak",    # Slowakei
    "slowenien", "spanien", "schweden",
)


def is_eu(location: str) -> bool:
    if not location:
        return True  # implicit Germany
    s = location.lower()
    return any(stem in s for stem in _EU_LOCATION_STEMS)


def dismiss_consent(page):
    for sel in (
        "button:has-text('Alle akzeptieren')",
        "button:has-text('Accept all')",
        "#gdpr-banner-accept",
    ):
        try:
            btn = page.locator(sel).first
            if btn.is_visible(timeout=1500):
                btn.click(timeout=2000)
                return
        except Exception:
            pass


def warm_homepage(page):
    """Visit ebay.de homepage to seed Akamai cookies — cold-loading /sch/ directly returns 403."""
    page.goto("https://www.ebay.de/", wait_until="domcontentloaded", timeout=30_000)
    dismiss_consent(page)
    page.wait_for_timeout(1500)


def read_listings(page, query):
    page.goto(search_url(query), wait_until="domcontentloaded", timeout=30_000)
    try:
        page.wait_for_selector(".s-card__title", timeout=8000)
    except Exception:
        pass
    items = page.evaluate(_EXTRACT_JS)
    return [it for it in items if it.get("id")]


def main():
    searches = load_searches()
    if not searches:
        log("ERROR: searches.txt is empty")
        return 1
    if not NTFY_TOPIC:
        log("WARN: NTFY_TOPIC not set — running in dry-run mode")

    PROFILE_DIR.mkdir(exist_ok=True)

    # None = needs baseline; otherwise set of seen IDs
    seen = {q: None for q in searches}
    stop = {"flag": False}

    def _stop(*_):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    def _route(route):
        if route.request.resource_type in _BLOCKED_RESOURCE_TYPES:
            route.abort()
        else:
            route.continue_()

    use_portable = pathlib.Path(BROWSER_PATH).exists()
    pool_label = f"{len(PROXY_SERVERS)} proxies" if PROXY_SERVERS else "direct"
    log(
        f"started | searches={len(searches)} | poll={POLL_SECONDS}s | "
        f"chrome={'portable' if use_portable else 'bundled'} | proxy={pool_label}"
    )
    notify(
        "eBay monitor started",
        f"Watching {len(searches)} searches",
        priority="low",
        tags="bell",
    )

    current_proxy: str | None = None
    session_attempt = 0
    while not stop["flag"]:
        session_attempt += 1
        # Rotate away from the proxy that ran the previous session — if it
        # was blocked we want a fresh IP; if it was fine, rotation still
        # keeps load distributed across the pool.
        current_proxy = pick_proxy(avoid=current_proxy)
        session_label = current_proxy or "direct"
        log(f"session #{session_attempt} | proxy={session_label}")
        try:
            with sync_playwright() as pw:
                def _new_context():
                    # Per-proxy profile dir: Akamai's _abck cookie binds to
                    # the IP it was issued from, so reusing one proxy's
                    # cookies on a different IP looks anomalous. Keep them
                    # segregated so each proxy builds its own reputation.
                    pdir = PROFILE_DIR / proxy_slug(current_proxy)
                    pdir.mkdir(parents=True, exist_ok=True)
                    kwargs = dict(
                        user_data_dir=str(pdir),
                        headless=HEADLESS,
                        user_agent=UA,
                        locale="de-DE",
                        viewport={"width": 1366, "height": 900},
                        args=[
                            "--no-first-run",
                            "--no-default-browser-check",
                            "--disable-popup-blocking",
                            "--disable-blink-features=AutomationControlled",
                        ],
                    )
                    if use_portable:
                        kwargs["executable_path"] = BROWSER_PATH
                    if current_proxy:
                        proxy = {"server": f"http://{current_proxy}"}
                        if PROXY_USER:
                            proxy["username"] = PROXY_USER
                        if PROXY_PASS:
                            proxy["password"] = PROXY_PASS
                        kwargs["proxy"] = proxy
                    c = pw.chromium.launch_persistent_context(**kwargs)
                    c.add_init_script(
                        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                    )
                    c.route("**/*", _route)
                    p = c.pages[0] if c.pages else c.new_page()
                    warm_homepage(p)
                    return c, p

                ctx, page = _new_context()
                browser_started = time.time()
                consecutive_errors = 0
                # Counts consecutive empty SRPs across queries within this
                # session. Akamai blocks typically zero ALL queries at once,
                # so a streak is a strong block signal. Escalation ladder:
                #   3 → re-warm homepage (cookie refresh)
                #   5 → recreate context (new Akamai session, same proxy)
                #   8 → cooldown proxy + ntfy + raise to outer loop (rotate)
                empty_streak = 0

                while not stop["flag"]:
                    if time.time() - browser_started > _BROWSER_RECYCLE_SECONDS:
                        log("recycling browser")
                        try:
                            ctx.close()
                        except Exception as e:
                            log(f"ctx close error: {e}")
                        ctx, page = _new_context()
                        browser_started = time.time()

                    for q in searches:
                        if stop["flag"]:
                            break
                        try:
                            raw_items = read_listings(page, q)
                            consecutive_errors = 0
                        except Exception as e:
                            consecutive_errors += 1
                            log(f"error | {q} | {e} (consec={consecutive_errors})")
                            if consecutive_errors >= 2:
                                log("recreating page after consecutive errors")
                                try:
                                    page.close()
                                except Exception:
                                    pass
                                page = ctx.new_page()
                                warm_homepage(page)
                            if consecutive_errors >= 5:
                                raise RuntimeError(f"consecutive_errors={consecutive_errors}")
                            continue

                        if not raw_items:
                            empty_streak += 1
                            log(f"empty SRP | {q} | streak={empty_streak}")
                            if empty_streak == 3:
                                log("3 empty in a row — re-warming homepage")
                                try:
                                    warm_homepage(page)
                                except Exception as e:
                                    log(f"warm failed: {e}")
                            elif empty_streak == 5:
                                log("5 empty in a row — recreating context")
                                try:
                                    ctx.close()
                                except Exception:
                                    pass
                                ctx, page = _new_context()
                                browser_started = time.time()
                            elif empty_streak >= 8:
                                log(f"8 empty in a row — cooling proxy {session_label} and rotating")
                                notify(
                                    "eBay monitor degraded",
                                    f"Sustained empty SRPs on {session_label} — rotating proxy",
                                    priority="high",
                                    tags="warning",
                                )
                                cooldown_proxy(current_proxy, 1800)
                                raise RuntimeError(f"empty_streak={empty_streak}, rotating proxy")
                            continue
                        empty_streak = 0

                        title_hits = [it for it in raw_items if title_matches(it.get("title", ""), q)]
                        items = [it for it in title_hits if is_eu(it.get("location", ""))]
                        non_eu = len(title_hits) - len(items)
                        ids = {it["id"] for it in items}

                        if seen[q] is None:
                            seen[q] = ids
                            log(f"baseline {q} | {len(ids)} EU / {len(title_hits)} title-match / {len(raw_items)} total (non-EU dropped: {non_eu})")
                            continue

                        new_items = [it for it in items if it["id"] not in seen[q]]
                        if new_items:
                            for it in new_items:
                                title = it["title"][:80]
                                price = it.get("price") or ""
                                log(f"NEW | {q} | {it['id']} | {price} | {title}")
                                body = it["title"]
                                if price:
                                    body = f"{price} — {body}"
                                body = f"{body}\n{it['link']}"
                                notify(
                                    f"eBay: {q}",
                                    body,
                                    url=it["link"],
                                )
                            seen[q] = seen[q] | ids
                        else:
                            log(f"{q} | {len(ids)} EU / {len(raw_items)} total, no new (non-EU dropped: {non_eu})")

                    if stop["flag"]:
                        break
                    time.sleep(max(5.0, POLL_SECONDS + random.uniform(-_JITTER_SECONDS, _JITTER_SECONDS)))

                try:
                    ctx.close()
                except Exception:
                    pass
        except Exception as e:
            if stop["flag"]:
                break
            log(f"session #{session_attempt} crashed, restarting in 10s: {type(e).__name__}: {e}")
            time.sleep(10)
    log("shutdown")
    return 0


if __name__ == "__main__":
    sys.exit(main())
