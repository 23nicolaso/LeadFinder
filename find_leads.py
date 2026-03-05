"""
Lead Finder - Scrape Google Maps to find businesses without websites.

Uses a headless browser (Playwright) to search Google Maps for businesses
by category + location, then checks each listing for phone/website info.
Filters for businesses with a phone but NO website — ideal web dev prospects.

Setup:
  pip install -r requirements.txt
  playwright install chromium

Usage:
  python find_leads.py -q "plumbers" -l "Austin, TX"
  python find_leads.py -q "hair salons" -l "Miami, FL" --max 40 -o leads.json
"""

import argparse
import csv
import json
import re
import sys
import time
import random
from urllib.parse import quote_plus

from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PwTimeout

# --- Configuration -----------------------------------------------------------

STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
window.chrome = {runtime: {}};
"""

DETAIL_DELAY = (1.5, 3)  # Delay between visiting each business detail


# --- Google Maps Scraper -----------------------------------------------------

def collect_place_links(page, query: str, location: str, max_results: int) -> list[dict]:
    """Search Google Maps and collect place links from the results feed."""
    search_term = f"{query} in {location}"
    url = f"https://www.google.com/maps/search/{quote_plus(search_term)}"

    print(f"  Loading search results...", flush=True)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        time.sleep(4)
    except PwTimeout:
        print("  Page load timed out.")
        return []

    # Dismiss consent dialog if present
    try:
        page.click('button:has-text("Accept all")', timeout=3000)
        time.sleep(1)
    except Exception:
        pass

    # Scroll the results feed to load more businesses
    print(f"  Scrolling to load results (target: {max_results})...", flush=True)
    last_count = 0
    scroll_attempts = 0

    while scroll_attempts < 15:
        page.evaluate("""
            const feed = document.querySelector("div[role='feed']");
            if (feed) feed.scrollTo(0, feed.scrollHeight);
        """)
        time.sleep(2)

        links = page.query_selector_all('a[href*="/maps/place/"]')
        # Deduplicate by aria-label
        seen = set()
        unique = []
        for link in links:
            label = link.get_attribute("aria-label") or ""
            if label and label not in seen:
                seen.add(label)
                unique.append(label)

        current_count = len(unique)

        if current_count >= max_results:
            break
        if current_count == last_count:
            scroll_attempts += 1
            # Check if we hit "end of results"
            end_text = page.query_selector('span:has-text("end of results")')
            no_more = page.query_selector('span:has-text("No more results")')
            if end_text or no_more:
                break
        else:
            scroll_attempts = 0

        last_count = current_count

    # Collect all unique place links
    links = page.query_selector_all('a[href*="/maps/place/"]')
    places = []
    seen = set()
    for link in links:
        label = link.get_attribute("aria-label") or ""
        href = link.get_attribute("href") or ""
        if label and label not in seen and "/maps/place/" in href:
            seen.add(label)
            places.append({"name": label, "url": href})
            if len(places) >= max_results:
                break

    print(f"  Found {len(places)} businesses in search results.")
    return places


def get_place_details(page, place: dict) -> dict | None:
    """Visit a Google Maps place page and extract phone, address, website."""
    try:
        page.goto(place["url"], wait_until="domcontentloaded", timeout=20000)
        time.sleep(2)
    except PwTimeout:
        return None
    except Exception:
        return None

    html = page.content()
    soup = BeautifulSoup(html, "lxml")

    # Website
    website_el = soup.select_one('a[data-item-id="authority"]')
    website = website_el.get("href", "") if website_el else ""

    # Phone
    phone_el = soup.select_one('button[data-item-id*="phone:"]')
    phone = ""
    if phone_el:
        raw = phone_el.get("data-item-id", "")
        phone = raw.replace("phone:tel:", "").replace("phone:", "")

    # Address
    addr_el = soup.select_one('button[data-item-id="address"]')
    address = ""
    if addr_el:
        address = addr_el.get("aria-label", "").replace("Address: ", "")

    # Rating & review count (useful context for outreach)
    rating = ""
    reviews = ""
    rating_el = soup.select_one('div[role="img"][aria-label*="stars"]')
    if rating_el:
        label = rating_el.get("aria-label", "")
        m = re.search(r"([\d.]+)\s*stars?", label)
        if m:
            rating = m.group(1)
    review_el = soup.select_one('button[aria-label*="reviews"]')
    if review_el:
        m = re.search(r"([\d,]+)\s*reviews?", review_el.get("aria-label", ""))
        if m:
            reviews = m.group(1)

    # Category / type
    category = ""
    cat_el = soup.select_one('button[jsaction*="category"]')
    if cat_el:
        category = cat_el.get_text(strip=True)

    # Google Maps link (clean, shareable version)
    maps_link = place["url"].split("?")[0] if "?" in place["url"] else place["url"]

    return {
        "name": place["name"],
        "phone": phone,
        "address": address,
        "website": website,
        "has_website": bool(website),
        "rating": rating,
        "reviews": reviews,
        "category": category,
        "google_maps": maps_link,
    }


def scrape_google_maps(
    query: str,
    location: str,
    max_results: int = 20,
    headed: bool = False,
) -> list[dict]:
    """Full Google Maps scrape: search -> collect links -> get details."""
    all_leads = []

    with sync_playwright() as pw:
        print("Launching browser...")
        browser = pw.chromium.launch(headless=not headed)
        context = browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            locale="en-US",
        )
        context.add_init_script(STEALTH_JS)
        page = context.new_page()

        # Step 1: Collect place links from search
        places = collect_place_links(page, query, location, max_results)

        if not places:
            browser.close()
            return []

        # Step 2: Visit each place to get details
        print(f"\n  Checking each business for website/phone info...")
        for i, place in enumerate(places):
            print(
                f"  [{i + 1}/{len(places)}] {place['name'][:50]}... ",
                end="", flush=True,
            )

            details = get_place_details(page, place)
            if details:
                status = "HAS WEBSITE" if details["has_website"] else "NO WEBSITE"
                phone_status = details["phone"] or "no phone"
                print(f"{status}, {phone_status}")
                all_leads.append(details)
            else:
                print("skipped")

            time.sleep(random.uniform(*DETAIL_DELAY))

        browser.close()

    return all_leads


# --- Output -------------------------------------------------------------------

def filter_leads(leads: list[dict]) -> list[dict]:
    """Keep only businesses WITHOUT a website that have a phone number."""
    filtered = []
    seen = set()

    for lead in leads:
        key = lead["name"].lower().strip()
        if key in seen:
            continue
        seen.add(key)

        if lead.get("phone") and not lead.get("has_website"):
            filtered.append(lead)

    return filtered


def save_output(leads: list[dict], filename: str):
    """Save leads to CSV or JSON."""
    if not leads:
        print("No leads to save.")
        return

    # Remove internal field
    clean = [{k: v for k, v in l.items() if k != "has_website"} for l in leads]

    if filename.endswith(".json"):
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(clean, f, indent=2, ensure_ascii=False)
    else:
        fieldnames = ["name", "phone", "address", "category", "rating", "reviews", "google_maps"]
        with open(filename, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(clean)

    print(f"Saved {len(clean)} leads to {filename}")


# --- Main ---------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Scrape Google Maps to find businesses without websites.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python find_leads.py -q "plumbers" -l "Austin, TX"
  python find_leads.py -q "hair salons" -l "Miami, FL" --max 40
  python find_leads.py -q "auto repair" -l "Tulsa, OK" -o leads.json
  python find_leads.py -q "restaurants" -l "Denver, CO" --all
        """,
    )
    parser.add_argument(
        "--query", "-q", required=True,
        help='Business type: "plumbers", "restaurants", "hair salons", etc.',
    )
    parser.add_argument(
        "--location", "-l", required=True,
        help='City/area: "Austin, TX", "Chicago, IL", etc.',
    )
    parser.add_argument(
        "--max", "-m", type=int, default=20,
        help="Max number of businesses to check (default: 20)",
    )
    parser.add_argument(
        "--output", "-o", default="leads.csv",
        help="Output file (.csv or .json, default: leads.csv)",
    )
    parser.add_argument(
        "--all", action="store_true",
        help="Include ALL businesses (don't filter out ones with websites)",
    )
    parser.add_argument(
        "--headed", action="store_true",
        help="Show the browser window (useful for debugging)",
    )
    args = parser.parse_args()

    print(f'\nSearching Google Maps for "{args.query}" in "{args.location}"...\n')
    all_leads = scrape_google_maps(args.query, args.location, args.max, args.headed)

    if not all_leads:
        print("\nNo businesses found. Try different search terms or location.")
        sys.exit(1)

    if args.all:
        final = all_leads
        print(f"\nTotal: {len(final)} businesses (unfiltered).")
    else:
        final = filter_leads(all_leads)
        total_checked = len(all_leads)
        print(f"\nChecked {total_checked} businesses, found {len(final)} WITHOUT a website (with phone).")

    save_output(final, args.output)

    if final:
        print(f"\n{'='*60}")
        print(f"  TOP LEADS — businesses ready for a website")
        print(f"{'='*60}")
        for i, lead in enumerate(final[:10], 1):
            rating_str = f" ({lead['rating']}* / {lead['reviews']} reviews)" if lead.get("rating") else ""
            print(f"\n  {i}. {lead['name']}{rating_str}")
            print(f"     Phone:    {lead['phone']}")
            if lead.get("address"):
                print(f"     Address:  {lead['address']}")
            if lead.get("category"):
                print(f"     Category: {lead['category']}")
            print(f"     Maps:     {lead['google_maps']}")


if __name__ == "__main__":
    main()
