"""
Sends LinkedIn connection requests to the people behind hiring posts that
match your skills -- the same post search and filters as
linkedin_post_mailer.py (outreach: in profile.yaml), but the post doesn't
need an email address.

    python linkedin_connect.py             send requests
    python linkedin_connect.py --dry-run   list who would get one, send nothing

  * Only people (linkedin.com/in/...), never company pages.
  * Each person gets one request, ever (connect_log.csv).
  * At most max_connections_per_run per run (default 15). LinkedIn allows
    roughly 100 invitations a week and restricts accounts that send too
    many -- the run stops as soon as LinkedIn shows its limit warning.
  * Requests go without a note: free accounts get only a few notes a month.
"""
import csv
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

from common import guard
from common.profile import Profile
from naukri_apply import StopRun
from linkedin_apply import open_logged_in_context, page_has_stop_signal, li_settings
from linkedin_post_mailer import outreach_settings, search_url, read_posts, evaluate_post, author_details, \
    extract_role, _clean_role

CONNECT_LOG = "connect_log.csv"
LIMIT_PHRASES = ("weekly invitation limit", "reached the weekly limit", "invitation limit",
                 "too many invitations", "you've reached the limit")


def _profile_key(url: str) -> str:
    return url.split("?")[0].rstrip("/").lower()


def log_connect(row: dict):
    fields = ["timestamp", "status", "name", "company", "role", "profile_url", "reason"]
    new_file = not Path(CONNECT_LOG).exists()
    with open(CONNECT_LOG, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new_file:
            w.writeheader()
        w.writerow({"timestamp": datetime.now(), **row})


def load_requested() -> set[str]:
    """Profiles already sent a request (or already connected / pending)."""
    done = set()
    if Path(CONNECT_LOG).exists():
        with open(CONNECT_LOG, newline="", encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                if row.get("status") in ("sent", "pending", "connected"):
                    done.add(_profile_key(row.get("profile_url") or ""))
    return done


def sent_this_week() -> int:
    """Requests sent in the last 7 days, for the weekly cap."""
    if not Path(CONNECT_LOG).exists():
        return 0
    since = datetime.now() - timedelta(days=7)
    n = 0
    with open(CONNECT_LOG, newline="", encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            try:
                when = datetime.fromisoformat((row.get("timestamp") or "").strip())
            except ValueError:
                continue
            n += row.get("status") == "sent" and when >= since
    return n


def _hit_limit(page) -> bool:
    text = (page.locator("body").inner_text(timeout=3000) or "").lower()
    return any(p in text for p in LIMIT_PHRASES)


def _slug(url: str) -> str:
    """'https://www.linkedin.com/in/sagar-u-0b072439b/?x' -> 'sagar-u-0b072439b'"""
    return url.split("?")[0].rstrip("/").split("/in/")[-1].split("/")[0]


def _first_visible(locator):
    for i in range(min(locator.count(), 6)):
        el = locator.nth(i)
        try:
            if el.is_visible():
                return el
        except Exception:
            pass
    return None


def send_connect(page, url: str) -> str:
    """Returns sent / pending / connected / unavailable / needs email.

    LinkedIn's profile page (since ~late 2026) renders Connect / Pending as
    links, not buttons: <a aria-label="Invite <Name> to connect"
    href="<their profile url>">, either in the top card or inside the "More"
    menu. The same page also lists OTHER people ("People you may know") with
    their own "Invite ... to connect" buttons, so every control here is
    matched by the profile's own URL, never just by its label."""
    page.goto(url, wait_until="domcontentloaded")
    time.sleep(4)
    stop = page_has_stop_signal(page)
    if stop:
        raise StopRun(stop)
    main = page.locator("main")
    own = f"[href*='/in/{_slug(url)}' i]"

    def pending() -> bool:
        return _first_visible(main.locator(f"a[aria-label^='Pending']{own}, "
                                           f"button[aria-label^='Pending']{own}")) is not None

    if pending():
        return "pending"

    invite = f"[aria-label^='Invite'][aria-label$='to connect']{own}"
    # The top card's action links render a few seconds after the page loads.
    connect = None
    for _ in range(16):
        connect = _first_visible(main.locator(invite))
        if connect is not None:
            break
        if pending():
            return "pending"
        time.sleep(0.5)
    if connect is None:
        more = _first_visible(main.locator("button[aria-label='More'], button:has-text('More')"))
        if more is None:
            return "unavailable"
        more.click()
        time.sleep(1.5)
        connect = _first_visible(page.locator(f"[role=menuitem]{invite}, [role=menu] {invite}"))
        if connect is None:
            menu_text = (page.locator("[role=menu]").last.inner_text(timeout=2000) or "").lower() \
                if page.locator("[role=menu]").count() else ""
            page.keyboard.press("Escape")
            return "connected" if "remove connection" in menu_text else "unavailable"
    connect.click()

    # Free accounts get a "Add a note? / Send without a note" dialog; some
    # profiles send straight away and just flip the control to "Pending".
    # It's a native <dialog> with no role, and the page also holds several
    # hidden ad <dialog>s -- so pick the VISIBLE one, never just the last.
    dialog = None
    for _ in range(16):
        dialog = _first_visible(page.locator("dialog, [role=dialog], [role=alertdialog]")
                                .filter(has_text=re.compile(r"invitation|send without a note|send now", re.I)))
        if dialog is not None:
            break
        time.sleep(0.5)
    if dialog is None:
        return "sent" if pending() else "unavailable"
    if dialog.locator("input[type=email]").count():
        page.keyboard.press("Escape")
        return "needs email"
    send = _first_visible(dialog.get_by_role("button", name="Send without a note"))
    if send is None:
        send = _first_visible(dialog.get_by_role("button", name="Send", exact=True))
    if send is None:
        page.keyboard.press("Escape")
        return "unavailable"
    send.click()
    time.sleep(3)
    if _hit_limit(page):
        raise StopRun("LinkedIn invitation limit reached -- try again next week")
    # Only count it once LinkedIn shows the invitation as pending. The top card
    # can take a while to flip (especially after a "More" menu invite), so
    # wait, then reload the profile once before calling it uncertain.
    for _ in range(10):
        if pending():
            return "sent"
        time.sleep(0.5)
    page.reload(wait_until="domcontentloaded")
    for _ in range(16):
        if pending():
            return "sent"
        time.sleep(0.5)
    return "uncertain"


def run(dry_run: bool = False):
    profile = Profile.load()
    cfg = outreach_settings(profile)
    week_left = max(0, int(cfg["max_connections_per_week"]) - sent_this_week())
    max_n = min(int(cfg["max_connections_per_run"]), week_left)
    print(f"Up to {max_n} requests this run (weekly cap {cfg['max_connections_per_week']}, "
          f"{sent_this_week()} sent in the last 7 days).")
    pace = int(cfg["pace_seconds_between_connections"])
    done = load_requested()
    print(f"{len(done)} people already sent a request in earlier runs will be skipped.")
    queries = [f"hiring {role} {loc}" for loc in cfg["search_locations"] for role in cfg["search_roles"]]
    sent = 0
    seen_posts, seen_people = set(), set()

    with sync_playwright() as p:
        mode = li_settings(profile).get("browser_mode") or profile.data.get("browser_mode", "visible")
        browser = p.chromium.launch(headless=(mode == "headless"), slow_mo=100,
                                    args=["--start-minimized"] if mode == "minimized" else [])
        context, page = open_logged_in_context(browser)
        try:
            for query in queries:
                if sent >= max_n:
                    break
                if not guard.take("linkedin", "searches", profile):
                    raise StopRun("today's LinkedIn search budget is used up (safety: in profile.yaml)")
                print(f"\n--- Posts: {query} ---")
                try:
                    page.goto(search_url(query, cfg), wait_until="domcontentloaded")
                    page.wait_for_selector('[role="listitem"][componentkey^="update-card-focus"]', timeout=15000)
                except PWTimeout:
                    print("  (no posts found)")
                    continue
                stop = page_has_stop_signal(page)
                if stop:
                    raise StopRun(stop)

                # Collect first: visiting a profile leaves the search results page.
                targets = []
                for post in read_posts(page, int(cfg["scrolls_per_search"])):
                    url = post.get("authorUrl") or ""
                    key = _profile_key(url)
                    if "/in/" not in url or not post.get("key") or post["key"] in seen_posts:
                        continue
                    seen_posts.add(post["key"])
                    if key in done or key in seen_people:
                        continue
                    ok, reason, _, match = evaluate_post(post, profile, cfg, require_email=False)
                    if not ok:
                        continue
                    seen_people.add(key)
                    name, company = author_details(post)
                    role = _clean_role(extract_role(post.get("text") or "", profile, match.core), profile)
                    targets.append({"name": name, "company": company, "role": role,
                                    "profile_url": url.split("?")[0], "reason": match.summary()})
                print(f"{len(targets)} matching recruiter(s) to connect with.")

                for t in targets:
                    if sent >= max_n:
                        break
                    who = f"{t['name'] or t['profile_url']} ({t['role']}{' at ' + t['company'] if t['company'] else ''})"
                    if dry_run:
                        log_connect({**t, "status": "dry-run"})
                        print(f"Would connect: {who}")
                        sent += 1
                        continue
                    if not guard.take("linkedin", "views", profile):
                        raise StopRun("today's LinkedIn page-view budget is used up (safety: in profile.yaml)")
                    try:
                        status = send_connect(page, t["profile_url"])
                    except StopRun:
                        raise
                    except Exception as e:
                        status = "failed"
                        t = {**t, "reason": str(e)[:200]}
                    log_connect({**t, "status": status})
                    print(f"{status.capitalize()}: {who}")
                    done.add(_profile_key(t["profile_url"]))
                    if status == "sent":
                        sent += 1
                    guard.human_pause(pace)  # profile visits count too, not only sent requests
        except StopRun as e:
            print(f"STOPPING: {e}")
            log_connect({"status": "stopped", "reason": str(e)})
        finally:
            browser.close()

    what = "people would get a request" if dry_run else "connection requests sent"
    print(f"\nDone. {sent} {what} this run. See {CONNECT_LOG} for the full log.")


# ---------------------------------------------------------------- HR / recruiters

HR_DEFAULTS = {
    # People-search keywords. Each results page is one LinkedIn search.
    "enabled": True,
    "keywords": ["technical recruiter", "IT recruiter", "talent acquisition"],
    "geo_urn": "105214831",      # Bengaluru
    "pages_per_keyword": 2,
    "max_per_run": 15,
    # The headline must look like someone who hires...
    "headline_any": ["recruit", "talent acquisition", "talent partner", "hr ", "human resource",
                     "hiring", "staffing", "people partner", " ta "],
    # ...and not a job seeker or someone outside tech hiring.
    "headline_none": ["student", "aspiring", "looking for", "open to work", "seeking", "fresher",
                      " intern ", "internship", "non-it", "non it", "bpo", "healthcare", "nurse", "blue collar"],
}

PEOPLE_CARDS_JS = """
() => {
    // Every "Invite <name> to connect" control in the results list, with the
    // card it sits in (name, headline, profile link). Cards have scrambled
    // classes, so climb from the button to the smallest ancestor that holds
    // a profile link.
    const out = [];
    const btns = [...document.querySelectorAll('main [aria-label^="Invite"][aria-label$="to connect"]')];
    btns.forEach((b, i) => {
        if (!(b.offsetWidth || b.offsetHeight)) return;
        let card = b.parentElement;
        while (card && !card.querySelector('a[href*="/in/"]')) card = card.parentElement;
        if (!card) return;
        const link = card.querySelector('a[href*="/in/"]');
        b.setAttribute('data-hr-connect', String(i));
        out.push({idx: String(i), aria: b.getAttribute('aria-label'),
                  url: link.href.split('?')[0], text: (card.innerText || '').slice(0, 400)});
    });
    return out;
}
"""


def hr_settings(profile) -> dict:
    return {**HR_DEFAULTS, **((outreach_settings(profile).get("hr_connect")) or {})}


def people_search_url(keyword: str, cfg: dict, page_no: int) -> str:
    from urllib.parse import urlencode
    params = {"keywords": keyword, "origin": "FACETED_SEARCH",
              "network": '["S","O"]'}  # 2nd / 3rd degree -- not people you already know
    if cfg.get("geo_urn"):
        params["geoUrn"] = f'["{cfg["geo_urn"]}"]'
    if page_no > 1:
        params["page"] = page_no
    return "https://www.linkedin.com/search/results/people/?" + urlencode(params)


def looks_like_hr(text: str, cfg: dict) -> tuple[bool, str]:
    t = " " + " ".join((text or "").lower().split()) + " "
    bad = next((w for w in cfg["headline_none"] if w in t), None)
    if bad:
        return False, f"headline says '{bad.strip()}'"
    if not any(w in t for w in cfg["headline_any"]):
        return False, "headline isn't a recruiter / HR role"
    return True, ""


def _send_from_card(page, idx: str) -> str:
    """Clicks the Connect control marked data-hr-connect=idx and sends without a note."""
    btn = page.locator(f'[data-hr-connect="{idx}"]').first
    if not btn.count():
        return "unavailable"
    name_label = btn.get_attribute("aria-label") or ""
    btn.scroll_into_view_if_needed(timeout=3000)
    btn.click()
    dialog = None
    for _ in range(16):
        dialog = _first_visible(page.locator("dialog, [role=dialog], [role=alertdialog]")
                                .filter(has_text=re.compile(r"invitation|send without a note|send now", re.I)))
        if dialog is not None:
            break
        time.sleep(0.5)
    if dialog is not None:
        if dialog.locator("input[type=email]").count():
            page.keyboard.press("Escape")
            return "needs email"
        send = _first_visible(dialog.get_by_role("button", name="Send without a note")) \
            or _first_visible(dialog.get_by_role("button", name="Send", exact=True))
        if send is None:
            page.keyboard.press("Escape")
            return "unavailable"
        send.click()
        time.sleep(3)
        if _hit_limit(page):
            raise StopRun("LinkedIn invitation limit reached -- try again next week")
    # Sent invites flip the card's control to "Pending, click to withdraw ... <name>".
    who = name_label.removeprefix("Invite ").removesuffix(" to connect")
    for _ in range(10):
        if page.locator(f'main [aria-label^="Pending"][aria-label*="{who}"]').count():
            return "sent"
        time.sleep(0.5)
    return "uncertain"


def run_hr(dry_run: bool = False):
    """Connection requests to recruiters / HR people in your city, found by
    LinkedIn people search (no hiring post needed). Shares the weekly cap and
    connect_log.csv with the hiring-post requests."""
    profile = Profile.load()
    cfg = hr_settings(profile)
    out = outreach_settings(profile)
    week_left = max(0, int(out["max_connections_per_week"]) - sent_this_week())
    max_n = min(int(cfg["max_per_run"]), week_left)
    print(f"HR / recruiter requests: up to {max_n} this run (weekly cap {out['max_connections_per_week']}, "
          f"{sent_this_week()} sent in the last 7 days).")
    if not max_n:
        return
    pace = int(out["pace_seconds_between_connections"])
    done = load_requested()
    sent = 0

    with sync_playwright() as p:
        mode = li_settings(profile).get("browser_mode") or profile.data.get("browser_mode", "visible")
        browser = p.chromium.launch(headless=(mode == "headless"), slow_mo=100,
                                    args=["--start-minimized"] if mode == "minimized" else [])
        context, page = open_logged_in_context(browser)
        try:
            for keyword in cfg["keywords"]:
                for page_no in range(1, int(cfg["pages_per_keyword"]) + 1):
                    if sent >= max_n:
                        break
                    if not guard.take("linkedin", "searches", profile):
                        raise StopRun("today's LinkedIn search budget is used up (safety: in profile.yaml)")
                    url = people_search_url(keyword, cfg, page_no)
                    print(f"\n--- People: {keyword}, page {page_no} ---")
                    page.goto(url, wait_until="domcontentloaded")
                    time.sleep(5)
                    stop = page_has_stop_signal(page)
                    if stop:
                        raise StopRun(stop)
                    cards = page.evaluate(PEOPLE_CARDS_JS) or []
                    print(f"{len(cards)} people with a Connect button on this page.")
                    if not cards:
                        break
                    for c in cards:
                        if sent >= max_n:
                            break
                        key = _profile_key(c["url"])
                        name = (c.get("aria") or "").removeprefix("Invite ").removesuffix(" to connect")
                        if key in done:
                            continue
                        ok, why = looks_like_hr(c["text"], cfg)
                        headline = " ".join(c["text"].split())[:90]
                        if not ok:
                            print(f"Skipped: {name} — {why}")
                            continue
                        row = {"name": name, "company": "", "role": "HR / recruiter",
                               "profile_url": c["url"], "reason": f"people search '{keyword}': {headline}"}
                        if dry_run:
                            print(f"Would connect: {name} — {headline}")
                            log_connect({**row, "status": "dry-run"})
                            sent += 1
                            continue
                        try:
                            status = _send_from_card(page, c["idx"])
                        except StopRun:
                            raise
                        except Exception as e:
                            status, row = "failed", {**row, "reason": str(e)[:200]}
                        log_connect({**row, "status": status})
                        done.add(key)
                        print(f"{status.capitalize()}: {name} — {headline}")
                        if status == "sent":
                            sent += 1
                        guard.human_pause(pace)
        except StopRun as e:
            print(f"STOPPING: {e}")
            log_connect({"status": "stopped", "reason": str(e)})
        finally:
            browser.close()
    what = "HR people would get a request" if dry_run else "HR / recruiter connection requests sent"
    print(f"\nDone. {sent} {what} this run. See {CONNECT_LOG} for the full log.")


if __name__ == "__main__":
    if "--hr" in sys.argv[1:]:
        run_hr(dry_run="--dry-run" in sys.argv[1:])
    else:
        run(dry_run="--dry-run" in sys.argv[1:])
