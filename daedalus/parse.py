"""Parsers for SpaceMolt MCP v2 text responses.

Most SpaceMolt query tools return human-readable text (structuredContent is mostly present only on
state-changing actions). These parsers are deliberately tolerant: anything they cannot read is left
as ``None`` and the caller treats it as "unknown", never as a success.
"""
from __future__ import annotations

import re
from typing import Any

_INT = re.compile(r'-?[\d,]+')


def to_int(s: Any) -> int | None:
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return int(s)
    m = _INT.search(str(s))
    return int(m.group(0).replace(',', '')) if m else None


def item_id_from_name(name: str) -> str:
    """'Iron Ore' -> 'iron_ore' (SpaceMolt item ids follow this convention; sell also accepts names)."""
    return re.sub(r'[^a-z0-9]+', '_', name.strip().lower()).strip('_')


def parse_tsv_table(text: str, header_must_contain: str) -> list[dict[str, str]]:
    """Parse the first tab-separated table whose header line contains ``header_must_contain``."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if '\t' in line and header_must_contain in line.lower():
            header = [h.strip().lower() for h in line.split('\t')]
            rows = []
            for row in lines[i + 1:]:
                if '\t' not in row:
                    break
                cells = row.split('\t')
                rows.append({header[j]: (cells[j].strip() if j < len(cells) else '') for j in range(len(header))})
            return rows
    return []


# --------------------------------------------------------------------------- status / location
def parse_status(text: str) -> dict:
    """get_status / get_state text -> dict(credits, system, docked_at, fuel, fuel_max, cargo_used, ...)."""
    out: dict[str, Any] = {'raw_ok': bool(text)}
    first = text.splitlines()[0] if text else ''
    m = re.match(r'(?P<name>.+?) \[(?P<empire>\w+)\] \| (?P<credits>[\d,]+)cr \| (?P<system>.+)$', first)
    if m:
        out.update(username=m['name'], empire=m['empire'], credits=to_int(m['credits']), system_name=m['system'].strip())
    for key, pat in (('hull', r'Hull: (\d+)/(\d+)'), ('fuel', r'Fuel: (\d+)/(\d+)'), ('cargo', r'Cargo: (\d+)/(\d+)')):
        mm = re.search(pat, text)
        if mm:
            out[key], out[key + '_max'] = int(mm.group(1)), int(mm.group(2))
    mm = re.search(r'Docked at: (\S+)', text)
    out['docked_at'] = mm.group(1) if mm else None
    mm = re.search(r'Connections: (.+)', text)
    out['connections'] = [c.strip() for c in mm.group(1).split(',')] if mm else []
    mm = re.search(r'Security: (.+)', text)
    out['security'] = mm.group(1).strip() if mm else None
    out['resources'] = parse_resources(text)
    return out


def parse_poi(text: str) -> dict:
    """get_poi text -> {'poi_id','poi_name','poi_type','resources','station_id'}."""
    out: dict[str, Any] = {}
    m = re.search(r'POI: (?P<name>.+?) \((?P<id>[\w-]+)\) \| Type: (?P<type>[\w_]+)', text)
    if m:
        out.update(poi_id=m['id'], poi_name=m['name'], poi_type=m['type'])
    m = re.search(r'Station: .+? \(([\w-]+)\)', text)
    out['station_id'] = m.group(1) if m else None
    m = re.search(r'Fuel: (\d+) cr/unit', text)
    out['fuel_price'] = int(m.group(1)) if m else None
    out['resources'] = parse_resources(text)
    return out


def parse_resources(text: str) -> list[dict]:
    rows = parse_tsv_table(text, 'richness')
    res = []
    for r in rows:
        name = r.get('resource', '')
        if not name:
            continue
        res.append({'name': name, 'item_id': item_id_from_name(name), 'richness': to_int(r.get('richness')),
                    'remaining': to_int(r.get('remaining')), 'supports_power': to_int(r.get('supports_power')),
                    'workable': r.get('workable', '').lower() == 'yes'})
    return res


def parse_system(text: str) -> dict:
    """get_system text -> {'system_id', 'pois': [{id,name,type,base}], 'connections': [{system_id,distance}]}."""
    out: dict[str, Any] = {}
    m = re.search(r'System: .+? \(([\w-]+)\)', text)
    out['system_id'] = m.group(1) if m else None
    pois = parse_tsv_table(text, 'base_type')
    out['pois'] = [{'id': p.get('id'), 'name': p.get('name'), 'type': p.get('type'), 'class': p.get('class'),
                    'base': p.get('base') or None} for p in pois]
    conns = parse_tsv_table(text, 'distance')
    out['connections'] = [{'system_id': c.get('system_id'), 'name': c.get('name'), 'distance': c.get('distance')}
                          for c in conns if c.get('system_id')]
    return out


# --------------------------------------------------------------------------- cargo
def parse_cargo(text: str) -> dict[str, int]:
    """get_cargo text -> {item_id: quantity}. Empty dict for an empty hold."""
    if not text or 'Cargo is empty' in text:
        return {}
    items: dict[str, int] = {}
    for header in ('quantity', 'qty'):
        rows = parse_tsv_table(text, header)
        if rows:
            for r in rows:
                iid = r.get('item_id') or r.get('id') or item_id_from_name(r.get('name') or r.get('item') or '')
                qty = to_int(r.get('quantity') or r.get('qty'))
                if iid and qty:
                    items[iid] = items.get(iid, 0) + qty
            return items
    # Fallback formats: "Iron Ore x12", "iron_ore: 12", "12x Iron Ore"
    for line in text.splitlines():
        line = line.strip(' -*\t')
        m = (re.match(r'(?P<n>[A-Za-z][\w \'-]+?)\s*(?:\((?P<id>[\w]+)\))?\s*[x×:]\s*(?P<q>[\d,]+)\b', line)
             or re.match(r'(?P<q>[\d,]+)\s*[x×]\s*(?P<n>[A-Za-z][\w \'-]+?)(?:\s*\((?P<id>[\w]+)\))?$', line))
        if m and not re.match(r'(Capacity|Credits|Cargo)', m['n'] or '', re.I):
            iid = m.groupdict().get('id') or item_id_from_name(m['n'])
            items[iid] = items.get(iid, 0) + (to_int(m['q']) or 0)
    return items


def parse_cargo_capacity(text: str) -> tuple[int | None, int | None]:
    m = re.search(r'Capacity:\s*([\d,]+)\s*/\s*([\d,]+)', text or '')
    return (to_int(m.group(1)), to_int(m.group(2))) if m else (None, None)


# --------------------------------------------------------------------------- missions
_MISSION_HDR = re.compile(r'^--- (?P<name>.+?) \[(?P<id>[^\]]+)\] \((?P<kind>[\w ]+), difficulty (?P<diff>\d+)\) ---$')


def parse_missions(text: str) -> list[dict]:
    """Parse get_active_missions or get_missions text into mission dicts.

    Active missions have objectives with progress ('Mine 30 units of Iron Ore: 4/30');
    board missions have objective text without progress.
    """
    missions: list[dict] = []
    cur: dict | None = None
    section = None
    for raw in text.splitlines():
        line = raw.rstrip()
        m = _MISSION_HDR.match(line.strip())
        if m:
            cur = {'id': m['id'], 'name': m['name'], 'kind': m['kind'].strip(), 'difficulty': int(m['diff']),
                   'objectives': [], 'reward_credits': 0, 'expires_ticks': None, 'rewards_text': ''}
            missions.append(cur)
            section = None
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith('Objectives:'):
            section = 'obj'; continue
        if s.startswith('Rewards:'):
            cur['rewards_text'] = s
            cur['reward_credits'] = to_int(re.search(r'([\d,]+)cr', s).group(1)) if re.search(r'([\d,]+)cr', s) else 0
            section = None; continue
        if s.startswith('Expires in:'):
            cur['expires_ticks'] = to_int(s); continue
        if section == 'obj' and s.startswith('- '):
            cur['objectives'].append(_objective(s[2:]))
        elif section == 'obj' and cur['objectives'] and re.match(r'Target (system|base|poi): ', s):
            k, v = s.split(': ', 1)
            cur['objectives'][-1][k.lower().replace(' ', '_')] = v.strip()
    return missions


def _objective(s: str) -> dict:
    obj: dict[str, Any] = {'text': s, 'current': None, 'required': None, 'item': None, 'verb': None}
    m = re.search(r':\s*([\d,]+)/([\d,]+)\s*(\[DONE\])?\s*$', s)   # live format: '15/15 [DONE]' when met
    if m:
        obj['current'], obj['required'] = to_int(m.group(1)), to_int(m.group(2))
        obj['done_flag'] = bool(m.group(3))
        s = s[:m.start()]
        obj['text'] = s
    m = re.match(r'(?P<verb>Mine|Sell|Deliver|Buy|Collect|Harvest)\s+(?P<n>[\d,]+)\s+units? of\s+(?P<item>.+?)(?: on the exchange)?$', s.strip(), re.I)
    if m:
        obj['verb'] = m['verb'].lower()
        obj['required'] = obj['required'] or to_int(m['n'])
        item = m['item'].strip()
        obj['item'] = None if item.lower().startswith('any item') else item
        obj['item_id'] = item_id_from_name(item) if obj['item'] else None
    return obj


def mission_done(m: dict) -> bool:
    objs = m.get('objectives') or []
    return bool(objs) and all(o.get('required') is not None and o.get('current') is not None
                              and o['current'] >= o['required'] for o in objs)


def mining_needs(missions: list[dict]) -> dict[str, int]:
    """Remaining ore units still required by active mining objectives, keyed by item_id."""
    need: dict[str, int] = {}
    for m in missions:
        for o in m.get('objectives', []):
            if o.get('verb') == 'mine' and o.get('item_id') and o.get('required') is not None:
                rem = o['required'] - (o.get('current') or 0)
                if rem > 0:
                    need[o['item_id']] = need.get(o['item_id'], 0) + rem
    return need


def selling_needs(missions: list[dict]) -> int:
    """Units still to sell for 'Sell N units of any item on the exchange' style objectives."""
    total = 0
    for m in missions:
        for o in m.get('objectives', []):
            if o.get('verb') == 'sell' and o.get('required') is not None:
                total += max(0, o['required'] - (o.get('current') or 0))
    return total


# --------------------------------------------------------------------------- market
def parse_market(text: str) -> dict[str, dict]:
    """view_market summary -> {item_id: {name, best_sell, best_buy, sell_qty, buy_qty}}.

    best_buy is the highest standing bid: what an instant ``sell`` can earn per unit.
    """
    rows = parse_tsv_table(text, 'best_buy')
    out = {}
    for r in rows:
        iid = r.get('item_id')
        if not iid:
            continue
        out[iid] = {'name': r.get('item_name'), 'category': r.get('category'),
                    'best_sell': to_int(r.get('best_sell')) if r.get('best_sell') else None,
                    'best_buy': to_int(r.get('best_buy')) if r.get('best_buy') else None,
                    'sell_qty': to_int(r.get('sell_qty')) or 0, 'buy_qty': to_int(r.get('buy_qty')) or 0}
    return out


def parse_player_stats(text: str) -> dict:
    """get_player 'Stats: distance:2 AU, playtime:4860s' -> {'distance': 2, 'playtime': 4860}."""
    m = re.search(r'Stats: (.+)', text)
    stats: dict[str, Any] = {}
    if m:
        for part in re.split(r',\s+(?=\w+:)', m.group(1)):   # '5,514cr' contains a thousands comma
            if ':' in part:
                k, v = part.split(':', 1)
                stats[k.strip()] = to_int(v) if to_int(v) is not None else v.strip()
    return stats
