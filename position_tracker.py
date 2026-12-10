#!/usr/bin/env python3
"""
TaskRabbit Position Tracker

Scans categories in a fixed order (general_mounting, tv_mounting,
furniture_assembly) and finds the ranking position of taskers listed in a
CSV file ("my taskers"). For each category it stops parsing as soon as all
target taskers have been located (or the results are exhausted), then moves
to the next category.

Usage:
    python position_tracker.py [path/to/my_taskers.csv] [max_pages]

The CSV must have at least a 'name' column. Old exports work, e.g.:
    name,hourly_rate,review_rating,review_count,...

Address is selected interactively at startup, same as taskrabbit_parser.py.
"""

import csv
import logging
import os
import re
import sys
import time
from datetime import datetime
from typing import Dict, List, Optional, Tuple

from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException

from taskrabbit_parser import TaskRabbitParser, ADDRESSES, SLEEP_PAGE_NAVIGATION
from taskrabbit import scraper
from taskrabbit.cli import interactive_address_selection

# Categories scanned in this order
CATEGORY_ORDER = ['general_mounting', 'tv_mounting', 'furniture_assembly']

# Set to an int to cap pages per category, None = scan until all found / end
MAX_PAGES = None

DEFAULT_TARGETS_CSV = 'my_taskers.csv'
POSITION_HISTORY_CSV = 'position_history.csv'
HISTORY_FIELDNAMES = ['date_time'] + CATEGORY_ORDER

logging.basicConfig(level=logging.WARNING, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


# Positional fallback for headerless CSVs: the first four columns are
# always name, hourly_rate, review_rating, review_count in every export
# format this project has produced.
FALLBACK_FIELDNAMES = [
    'name', 'hourly_rate', 'review_rating', 'review_count',
    'furniture_tasks', 'overall_tasks', 'col7', 'col8',
    'two_hour_minimum', 'elite_status', 'col11', 'avatar_id',
]


def load_targets(csv_path: str) -> List[Dict[str, str]]:
    """Load target taskers from a CSV file (with or without a header row)."""
    targets = []
    with open(csv_path, newline='', encoding='utf-8') as f:
        first_line = f.readline()
        f.seek(0)
        has_header = 'name' in first_line.lower().split(',')
        reader = csv.DictReader(f, fieldnames=None if has_header else FALLBACK_FIELDNAMES)
        for row in reader:
            name = (row.get('name') or '').strip()
            if not name:
                continue
            target = {
                'name': name,
                'hourly_rate': (row.get('hourly_rate') or '').strip(),
                'review_rating': (row.get('review_rating') or '').strip(),
                'review_count': (row.get('review_count') or '').strip(),
            }
            for field in ('avatar_id', 'tasker_id', 'profile_url', 'tasker_url',
                          'profile_id', 'cloudinary_id'):
                target[field] = (row.get(field) or '').strip()
            targets.append(target)
    return targets


def _norm_name(name: str) -> str:
    return re.sub(r'\s+', ' ', (name or '').strip().lower())


def _norm_number(value: str) -> str:
    """Extract digits/dots from a value like '$51.62' or '1,234' -> '5162'/'1234'."""
    digits = re.sub(r'[^\d.]', '', value or '')
    if '.' in digits:
        try:
            return str(int(float(digits)))
        except ValueError:
            return digits
    return digits


def _to_int(value: str):
    """Parse an integer-ish value ('1,234', '735', 'Not found') -> int or None."""
    digits = re.sub(r'[^\d]', '', value or '')
    return int(digits) if digits else None


def _count_score(scraped_val, target_val) -> int:
    """Score 0-40 based on how close a cumulative counter is.

    Counters (reviews, tasks completed) only grow over time, so the best
    match is the smallest value >= the target's stored value. Values below
    the target are penalized but not rejected (data may be stale/corrected).
    """
    cur = _to_int(scraped_val)
    tgt = _to_int(target_val)
    if cur is None or tgt is None:
        return 0
    diff = cur - tgt
    if diff < 0:
        return max(0, 10 + diff)  # below target: weak, decays fast
    return max(0, 40 - min(diff, 40))  # at/above target: closer is better


IDENTITY_FIELDS = (
    'avatar_id', 'tasker_id', 'profile_url', 'tasker_url',
    'profile_id', 'cloudinary_id', 'avatar_src',
)


def _norm_id(value: str) -> str:
    value = (value or '').strip()
    if not value or value.lower() in ('not found', 'none'):
        return ''
    return value.lower().rstrip('/')


def _identity_values(tasker: Dict[str, str]) -> set:
    return {
        norm for field in IDENTITY_FIELDS
        if (norm := _norm_id(tasker.get(field, '')))
    }


def has_target_name_match(tasker: Dict[str, str], targets: List[Dict[str, str]],
                          target_names: Optional[List[str]] = None) -> bool:
    """Return True when the tasker name matches at least one target name."""
    t_name = _norm_name(tasker.get('name', ''))
    if not t_name:
        return False
    names = target_names if target_names is not None else [_norm_name(tgt['name']) for tgt in targets]
    return t_name in names


def match_target(tasker: Dict[str, str], targets: List[Dict[str, str]],
                 target_ids: Optional[List[set]] = None,
                 target_names: Optional[List[str]] = None) -> Optional[int]:
    """Return index of the best matching target for a scraped tasker, or None.

    Stable identifiers (avatar/profile/tasker IDs) are decisive. Name is the
    fallback; when several targets share a name, rate and cumulative counters
    are used to disambiguate once full card data is available.
    """
    tasker_ids = _identity_values(tasker)
    if tasker_ids:
        ids = target_ids if target_ids is not None else [_identity_values(tgt) for tgt in targets]
        for i, tgt_ids in enumerate(ids):
            if tasker_ids & tgt_ids:
                return i

    t_name = _norm_name(tasker.get('name', ''))
    if not t_name or t_name in ('name not found',):
        return None

    names = target_names if target_names is not None else [_norm_name(tgt['name']) for tgt in targets]
    candidates = [i for i, target_name in enumerate(names) if target_name == t_name]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    # Multiple same-name targets: score each candidate. With only lightweight
    # identity data every score stays 0, so the caller can extract full data.
    t_rate = _norm_number(tasker.get('hourly_rate', ''))

    best, best_score = None, 0
    for i in candidates:
        tgt = targets[i]
        score = 0
        tgt_rate = _norm_number(tgt.get('hourly_rate', ''))
        if tgt_rate and t_rate and tgt_rate == t_rate:
            score += 50
        # Cumulative counters: reviews + any task-count columns present
        # in both the target row and the scraped tasker.
        score += _count_score(tasker.get('review_count'), tgt.get('review_count'))
        for key in ('furniture_tasks', 'overall_tasks',
                    'general_mounting_tasks', 'overall_mounting_tasks',
                    'tv_mounting_tasks'):
            if tgt.get(key):
                score += _count_score(tasker.get(key), tgt.get(key))
        if score > best_score:
            best, best_score = i, score
    return best


def run_category_scan(parser: TaskRabbitParser, targets: List[Dict[str, str]],
                      found: Dict[int, Dict]) -> int:
    """
    Drive the booking flow for the parser's category, then page through results.
    Records positions into `found` (target index -> {position, tasker}).
    Returns number of taskers scanned.
    """
    parser.setup_driver()
    try:
        parser.navigate_to_category_page()
        parser.enter_address_details()
        parser.select_category_options()

        scanned = _paginate_and_match(parser, targets, found)
        return scanned
    finally:
        if parser.driver:
            parser.driver.quit()


def _paginate_and_match(parser: TaskRabbitParser, targets: List[Dict[str, str]],
                        found: Dict[int, Dict]) -> int:
    """Page through results (numbered pages, then scroll/next fallback)."""
    driver = parser.driver
    seen_keys = set()
    rank = 0
    pages_processed = 0
    target_ids = [_identity_values(t) for t in targets]
    target_names = [_norm_name(t.get('name', '')) for t in targets]

    def process_batch(items: List[Tuple[Dict[str, str], int]]):
        nonlocal rank
        added = 0
        for identity, card_index in items:
            key = scraper._identity_key(identity)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            rank += 1
            added += 1

            idx = match_target(identity, targets, target_ids, target_names)
            tasker = identity
            if idx is not None or has_target_name_match(identity, targets, target_names):
                full_items = scraper.extract_taskers_from_current_page(
                    parser, only_card_index=card_index
                )
                if full_items:
                    tasker = dict(full_items[0])
                    for field in IDENTITY_FIELDS + ('signature',):
                        if not _norm_id(tasker.get(field, '')) and identity.get(field):
                            tasker[field] = identity[field]
                if idx is None:
                    idx = match_target(tasker, targets, target_ids, target_names)

            if idx is not None and idx not in found:
                found[idx] = {
                    'position': rank,
                    'tasker': tasker,
                }
                logger.warning(
                    f"FOUND target #{idx} '{targets[idx]['name']}' "
                    f"at position {rank}"
                )
        return added

    def all_found() -> bool:
        return all(i in found for i in range(len(targets)))

    # --- Phase 1: numbered pagination ---
    available_pages = scraper.get_available_page_numbers(parser)
    if not available_pages:
        available_pages = [1]
    logger.warning(f"Pages to process: {available_pages}")

    for page_num in available_pages:
        if all_found() or (MAX_PAGES and pages_processed >= MAX_PAGES):
            break
        if page_num > 1:
            if not scraper.navigate_to_page_number(parser, page_num):
                logger.warning(f"Failed to navigate to page {page_num}, skipping")
                continue
            time.sleep(SLEEP_PAGE_NAVIGATION)
        _wait_for_cards(parser)
        process_batch(scraper.extract_lightweight_taskers_from_current_page(parser))
        pages_processed += 1

    # --- Phase 2: scroll / load-more / next-page fallback ---
    stall = 0
    max_iterations = 60 if MAX_PAGES is None else max(1, MAX_PAGES - pages_processed + 2)
    for _ in range(max_iterations):
        if all_found() or (MAX_PAGES and pages_processed >= MAX_PAGES):
            break
        for _ in range(3):
            try:
                driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            except Exception:
                break
            time.sleep(1.2)
        clicked = scraper._click_load_more_or_next(parser)
        if clicked:
            time.sleep(3)
        _wait_for_cards(parser, timeout=10)
        added = process_batch(scraper.extract_lightweight_taskers_from_current_page(parser))
        if added:
            stall = 0
            pages_processed += 1
        else:
            stall += 1
            if stall >= 2:
                break

    return rank


def _wait_for_cards(parser: TaskRabbitParser, timeout: int = 20):
    try:
        WebDriverWait(parser.driver, timeout).until(
            EC.presence_of_element_located(
                (By.XPATH, "//div[@data-testid='tasker-card-mobile']")
            )
        )
        time.sleep(0.6)
    except TimeoutException:
        pass


def interactive_category_choice() -> Optional[List[str]]:
    """Let the user pick which categories to scan (space-separated numbers, 'all', or 'q')."""
    print("\nCategories to scan (in order):")
    for i, cat in enumerate(CATEGORY_ORDER, 1):
        print(f"  {i}. {cat.replace('_', ' ').title()}")
    print(f"  {len(CATEGORY_ORDER) + 1}. All")

    while True:
        try:
            raw = input(
                f"\nSelect categories (1-{len(CATEGORY_ORDER) + 1}), "
                "space-separated, or 'q' to quit: "
            ).strip()
            if raw.lower() == 'q':
                return None
            if raw.lower() in ('all', str(len(CATEGORY_ORDER) + 1)):
                return list(CATEGORY_ORDER)
            chosen = []
            for token in raw.split():
                num = int(token)
                if 1 <= num <= len(CATEGORY_ORDER):
                    cat = CATEGORY_ORDER[num - 1]
                    if cat not in chosen:
                        chosen.append(cat)
                else:
                    raise ValueError
            # Preserve CATEGORY_ORDER regardless of input order
            chosen = [c for c in CATEGORY_ORDER if c in chosen]
            if chosen:
                return chosen
            print("No valid selection.")
        except ValueError:
            print("Invalid input. Enter numbers separated by spaces, 'all', or 'q'.")
        except KeyboardInterrupt:
            print("\nCancelled.")
            return None


def print_statistics(results: Dict[str, Dict], address_name: str):
    print("\n" + "=" * 78)
    print("POSITION TRACKING RESULTS")
    print(f"Address used: {address_name}")
    print("=" * 78)
    ordered = [c for c in CATEGORY_ORDER if c in results]
    for category in ordered:
        cat_results = results[category]
        print(f"\n{category.replace('_', ' ').title()}:")
        print("-" * 78)
        if not cat_results.get('found'):
            print("  (no targets found in this category)")
            continue
        for idx in sorted(cat_results['found']):
            info = cat_results['found'][idx]
            tgt = cat_results['targets'][idx]
            print(f"  #{info['position']:>4}  {tgt['name']:<25} "
                  f"{info['tasker'].get('hourly_rate', '')}")
    print("\n" + "=" * 78)


def save_position_history(results: Dict[str, Dict]) -> None:
    """Append one row per completed run to the position history CSV."""
    row = {'date_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    for category in CATEGORY_ORDER:
        row[category] = ''
        cat_results = results.get(category)
        if not cat_results:
            continue
        found = cat_results.get('found') or {}
        positions = [str(found[idx]['position']) for idx in sorted(found)]
        if positions:
            row[category] = ','.join(positions)

    file_exists = (
        os.path.exists(POSITION_HISTORY_CSV)
        and os.path.getsize(POSITION_HISTORY_CSV) > 0
    )
    try:
        with open(POSITION_HISTORY_CSV, 'a', newline='', encoding='utf-8') as f:
            writer = csv.DictWriter(f, fieldnames=HISTORY_FIELDNAMES)
            if not file_exists:
                writer.writeheader()
            writer.writerow(row)
    except OSError as e:
        logger.error(f"Could not write position history: {e}")


def main() -> int:
    global MAX_PAGES
    csv_path = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_TARGETS_CSV
    if len(sys.argv) > 2 and sys.argv[2].lower() != 'none':
        MAX_PAGES = int(sys.argv[2])
    try:
        targets = load_targets(csv_path)
    except FileNotFoundError:
        print(f"Targets CSV not found: {csv_path}")
        print("Create it with at least a 'name' column (and optionally "
              "hourly_rate, review_rating, review_count, avatar_id).")
        return 1

    if not targets:
        print("No targets loaded from CSV.")
        return 1

    print(f"Loaded {len(targets)} target tasker(s) from {csv_path}")
    for t in targets:
        print(f"  - {t['name']} ({t['hourly_rate']}, {t['review_count']} reviews)")

    selected_address, selected_address_name = interactive_address_selection()
    if selected_address is None:
        return 0

    categories = interactive_category_choice()
    if categories is None:
        return 0
    print(f"Scanning categories: {', '.join(categories)}")

    results = {}

    for category in categories:
        # Every category searches for all targets: a tasker may appear in
        # multiple categories and we want their position in each one.
        print(f"\n{'=' * 78}\nScanning category: {category}\n{'=' * 78}")
        parser = TaskRabbitParser(
            category=category,
            address=selected_address,
            address_name=selected_address_name,
            max_pages=MAX_PAGES,
        )
        found: Dict[int, Dict] = {}
        try:
            scanned = run_category_scan(parser, targets, found)
        except Exception as e:
            logger.error(f"Category {category} failed: {e}")
            scanned = 0
        results[category] = {
            'targets': targets,
            'found': found,
            'scanned': scanned,
        }
        print(f"Category {category}: scanned {scanned} taskers, "
              f"found {len(found)}/{len(targets)} targets")

    print_statistics(results, selected_address_name)
    save_position_history(results)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
