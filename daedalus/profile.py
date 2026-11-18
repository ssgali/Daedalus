"""Read the PUBLIC SpaceMolt Service Record counters (the numbers the TA grades).

This is a cross-check / reporting aid only (plain public web page, no credentials, no game actions).

    python -m daedalus.profile            # both pilots + combined + score preview
"""
from __future__ import annotations

import re

import requests

from daedalus.config import SETTINGS
from scripts.platform_score import calculate

COUNTERS = {
    'Credits Earned': 'earned', 'Credits Spent': 'spent', 'Ore Mined': 'ore', 'Trades Completed': 'trades',
    'Exchange Items Sold': 'exchange_sales', 'Exchange Earnings': 'exchange_earnings',
    'Missions Completed': 'missions', 'Systems Explored': 'systems', 'Jumps Completed': 'jumps',
    'Distance Traveled': 'distance',
}


def fetch(pilot: str) -> dict:
    url = f'https://spacemolt.com/player/{requests.utils.quote(pilot)}'
    r = requests.get(url, timeout=20, headers={'User-Agent': 'Mozilla/5.0 (Daedalus course MAS profile check)'})
    r.raise_for_status()
    text = re.sub(r'<script.*?</script>|<style.*?</style>', ' ', r.text, flags=re.S)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'\s+', ' ', text)
    seg = text[text.find('Service Record'):] if 'Service Record' in text else text
    out: dict = {'pilot': pilot, 'url': url}
    for label, key in COUNTERS.items():
        # Counters render as "<number>[K|M] <Label>", e.g. "3K Credits Earned", "146 Ore Mined" (rounded on the page)
        m = re.search(r'([\d,.]+)\s*([KkMm])?\s*(?:AU\s*)?' + re.escape(label), seg)
        if m:
            mult = {'k': 1_000, 'm': 1_000_000}.get((m.group(2) or '').lower(), 1)
            out[key] = int(float(m.group(1).replace(',', '')) * mult)
    return out


def combined(pilots: list[str] | None = None) -> dict:
    rows = [fetch(p) for p in (pilots or SETTINGS.pilots)]
    total = {k: sum(r.get(k, 0) for r in rows) for k in set(COUNTERS.values())}
    return {'pilots': rows, 'combined': total, 'score': calculate(total)}


if __name__ == '__main__':
    res = combined()
    for r in res['pilots']:
        print(r)
    print('COMBINED:', res['combined'])
    for k, v in res['score']['component_marks'].items():
        print(f'  {k:24}: {v}')
    print(f"  TOTAL (preview)         : {res['score']['competition_marks_out_of_25']}/25")
    print('Note: Exchange Items Sold is counted as a sale if Trades Completed is 0 (TA verifies).')
