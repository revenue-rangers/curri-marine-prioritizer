"""
Preprocess Clay enrichment export into app-ready scored JSON.

Reads:  clay-export.csv  (raw export from Clay)
Reads:  data/msas.json
Reads:  data/seasonal-urgency.json
Writes: accounts.json  (clean array of scored accounts, ready for Lovable app)

This script does:
  1. Field normalization (Clay's column names → clean schema)
  2. Type coercion (string "200+" → int 200, "True" → bool True)
  3. Guardrail: if business_type == MULTI_LOCATION_DEALER but locations == 1,
     downgrade for scoring purposes (and flag for UI transparency)
  4. Score every account using the locked model
  5. Sort by total score descending
"""

import csv
import json
import math
import re
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
SCRIPT_DIR = Path(__file__).parent
CSV_PATH = SCRIPT_DIR / 'clay-export.csv'
MSAS_PATH = SCRIPT_DIR / 'data' / 'msas.json'
SEASONAL_PATH = SCRIPT_DIR / 'data' / 'seasonal-urgency.json'
OUT_PATH = SCRIPT_DIR / 'accounts.json'

# ---------------------------------------------------------------------------
# Scoring constants (mirrors lib/scoring.js)
# ---------------------------------------------------------------------------
BUSINESS_TYPE_SCORES = {
    'MULTI_LOCATION_DEALER':  20,
    'B2B_DISTRIBUTOR':        18,
    'DEALER':                 15,   # Clay's taxonomy: boat dealer w/ service/parts
    'SINGLE_DEALER_SERVICE':  15,   # alias from earlier prompt iteration
    'MANUFACTURER':           12,
    'RETAIL_CHANDLERY':        8,
    'RETAIL_SUPPLY_SHOP':      8,   # alias produced by Clay classifier
    'SERVICE_REPAIR_ONLY':     7,
    'MARINA_DOCKAGE':          2,
    'UNCLEAR':                 5,
}

# Pretty labels for UI
BUSINESS_TYPE_LABELS = {
    'MULTI_LOCATION_DEALER': 'Multi-Location Dealer',
    'B2B_DISTRIBUTOR': 'B2B Distributor',
    'DEALER': 'Dealer (Service & Parts)',
    'SINGLE_DEALER_SERVICE': 'Dealer (Service & Parts)',
    'MANUFACTURER': 'Manufacturer',
    'RETAIL_CHANDLERY': 'Retail / Chandlery',
    'RETAIL_SUPPLY_SHOP': 'Retail / Supply Shop',
    'SERVICE_REPAIR_ONLY': 'Service & Repair',
    'MARINA_DOCKAGE': 'Marina / Dockage',
    'UNCLEAR': 'Unclassified',
}

TIER_LABELS = {
    'A': 'Call this week',
    'B': 'Call this month',
    'C': 'Nurture',
    'D': 'Deprioritize',
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def parse_location_count(raw):
    """Clay returns location count as strings like '1', '6', '200+'. Parse to int."""
    if raw is None or raw == '':
        return 1
    s = str(raw).strip()
    # Strip non-digit characters (handles "200+", "~125", etc.)
    m = re.search(r'\d+', s)
    if m:
        n = int(m.group())
        return max(1, min(500, n))
    return 1


def parse_bool(raw):
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return str(raw).strip().lower() in ('true', 'yes', '1', 't', 'y')


def parse_float(raw, default=None):
    if raw is None or raw == '':
        return default
    try:
        return float(raw)
    except (ValueError, TypeError):
        return default


def parse_int(raw, default=0):
    if raw is None or raw == '':
        return default
    try:
        return int(float(raw))
    except (ValueError, TypeError):
        return default


def parse_brands(raw):
    if not raw:
        return []
    return [b.strip() for b in str(raw).split(',') if b.strip()]


def clean_angle(raw):
    """Graceful fallback for empty or INSUFFICIENT_DATA angles."""
    if not raw:
        return 'Needs research — insufficient public data to suggest an angle.'
    s = str(raw).strip()
    # Catches "INSUFFICIENT_DATA", "INS UFFICIENT_DATA" (typo), etc.
    if 'INSUFFICIENT' in s.upper().replace(' ', ''):
        return 'Needs research — insufficient public data to suggest an angle.'
    if len(s) < 20:
        return 'Needs research — insufficient public data to suggest an angle.'
    return s


def haversine_miles(lat1, lon1, lat2, lon2):
    R = 3958.8
    to_rad = math.radians
    dlat = to_rad(lat2 - lat1)
    dlon = to_rad(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(to_rad(lat1)) * math.cos(to_rad(lat2)) * math.sin(dlon/2)**2
    return 2 * R * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------
# Scoring components
# ---------------------------------------------------------------------------

def business_type_score(bt):
    return BUSINESS_TYPE_SCORES.get(bt, 5)


def geographic_fit(lat, lon, msas):
    if lat is None or lon is None:
        return {'score': 0, 'band': 'unknown', 'nearest_msa': None, 'distance_miles': None}
    best = {'distance': float('inf'), 'msa': None}
    for m in msas:
        d = haversine_miles(lat, lon, m['lat'], m['lon'])
        if d < best['distance']:
            best = {'distance': d, 'msa': m['name']}
    dist = best['distance']
    if dist <= 25:
        score, band = 15, 'in_metro'
    elif dist <= 50:
        score, band = 12, 'metro_adjacent'
    elif dist <= 100:
        score, band = 8, 'regional'
    elif dist <= 150:
        score, band = 5, 'distant'
    else:
        score, band = 2, 'remote'
    return {
        'score': score,
        'band': band,
        'nearest_msa': best['msa'],
        'distance_miles': round(dist),
    }


def size_proxy_score(review_count, location_count):
    reviews = max(0, review_count or 0)
    locations = max(1, location_count or 1)
    review_score = 0 if reviews == 0 else min(10, round(math.log10(reviews + 1) * 3.5))
    if locations >= 25:
        loc_bonus = 5
    elif locations >= 10:
        loc_bonus = 4
    elif locations >= 5:
        loc_bonus = 3
    elif locations >= 3:
        loc_bonus = 2
    elif locations >= 2:
        loc_bonus = 1
    else:
        loc_bonus = 0
    return min(15, review_score + loc_bonus)


def delivery_complexity_score(has_service, has_parts, has_ecomm, mentions_delivery, brand_count):
    score = 0
    if has_service:           score += 3
    if has_parts:             score += 2
    if has_ecomm:             score += 1
    if mentions_delivery:     score += 2
    if brand_count >= 8:      score += 2
    elif brand_count >= 4:    score += 1
    return min(10, score)


def seasonal_urgency_score(state, today, seasonal):
    sd = seasonal['states'].get(state)
    if not sd:
        return 5
    monthly = sd['monthly_scores'][today.month - 1]
    return round(monthly * (40 / 15))


def tier_for_score(total):
    if total >= 75: return 'A'
    if total >= 50: return 'B'
    if total >= 25: return 'C'
    return 'D'


# ---------------------------------------------------------------------------
# Row normalization
# ---------------------------------------------------------------------------

def normalize_row(row):
    """Map Clay's column names to clean schema + handle the guardrail."""
    raw_business_type = (row.get('Category') or '').strip() or 'UNCLEAR'
    # Use the clean numeric Location Count formula column; fall back to old string column if missing
    location_count = parse_int(row.get('Location Count'), 0)
    if location_count == 0:
        # fallback for any rows where formula column is empty
        location_count = parse_location_count(row.get('Physical Locations Count count'))
    location_count = max(1, location_count)

    # GUARDRAIL: AI said multi-location but location count is 1 → downgrade to DEALER
    guardrail_applied = False
    effective_business_type = raw_business_type
    if raw_business_type == 'MULTI_LOCATION_DEALER' and location_count <= 1:
        effective_business_type = 'DEALER'
        guardrail_applied = True

    return {
        'business_name': row.get('Company Name', '').strip(),
        'street': row.get('Street', '').strip(),
        'city': row.get('City', '').strip(),
        'state': row.get('State', '').strip(),
        'zip': str(row.get('Zip', '')).strip(),
        'phone': row.get('Phone', '').strip(),
        'website': row.get('Website', '').strip(),
        'google_maps_url': row.get('Google Maps Place Link', '').strip(),
        'lat': parse_float(row.get('Latitude')),
        'lon': parse_float(row.get('Longitude')),
        'google_rating': parse_float(row.get('Rating')),
        'review_count': parse_int(row.get('Reviews')),
        'business_type_raw': raw_business_type,
        'business_type_effective': effective_business_type,
        'business_type_label': BUSINESS_TYPE_LABELS.get(effective_business_type, effective_business_type),
        'business_type_reasoning': (row.get('Explanation') or '').strip(),
        'location_count': location_count,
        'location_count_raw': (row.get('Location Count') or row.get('Physical Locations Count count') or '').strip(),
        'location_count_reasoning': (row.get('Physical Locations Count explanation') or '').strip(),
        'has_service_department': parse_bool(row.get('Service Dept')),
        'has_parts_department': parse_bool(row.get('Parts Dept')),
        'has_ecommerce': parse_bool(row.get('Has eComm')),
        'mentions_local_delivery': parse_bool(row.get('Mentions Local Delivery')),
        'signals_reasoning': (row.get('Services Reasoning') or '').strip(),
        'brands_carried': parse_brands(row.get('Brands Listed')),
        'brand_count': parse_int(row.get('Brands count')),
        'first_touch_angle': clean_angle(row.get('Conversation Opener lead With') or row.get('Conversation Opener')),
        'guardrail_applied': guardrail_applied,
    }


# ---------------------------------------------------------------------------
# Score a single normalized account
# ---------------------------------------------------------------------------

def score_account(acc, msas, seasonal, today):
    bt = business_type_score(acc['business_type_effective'])
    geo = geographic_fit(acc['lat'], acc['lon'], msas)
    size = size_proxy_score(acc['review_count'], acc['location_count'])
    delivery = delivery_complexity_score(
        acc['has_service_department'],
        acc['has_parts_department'],
        acc['has_ecommerce'],
        acc['mentions_local_delivery'],
        acc['brand_count'],
    )

    icp = bt + geo['score'] + size + delivery        # 0-60
    seasonal_raw = seasonal_urgency_score(acc['state'], today, seasonal)  # 0-40
    in_market = seasonal_raw                           # 0-40

    total_raw = icp * 0.8 + in_market * 0.2            # 0-56
    total = round((total_raw / 56) * 100)              # 0-100
    tier = tier_for_score(total)

    return {
        'total_score': total,
        'tier': tier,
        'tier_label': TIER_LABELS[tier],
        'icp_subscore': icp,
        'icp_max': 60,
        'in_market_subscore': in_market,
        'in_market_max': 40,
        'components': {
            'business_type': {'score': bt, 'max': 20, 'value': acc['business_type_effective']},
            'geographic_fit': {
                'score': geo['score'],
                'max': 15,
                'nearest_msa': geo['nearest_msa'],
                'distance_miles': geo['distance_miles'],
                'band': geo['band'],
            },
            'size_proxy': {
                'score': size,
                'max': 15,
                'review_count': acc['review_count'],
                'location_count': acc['location_count'],
            },
            'delivery_complexity': {
                'score': delivery,
                'max': 10,
                'has_service': acc['has_service_department'],
                'has_parts': acc['has_parts_department'],
                'has_ecommerce': acc['has_ecommerce'],
                'mentions_delivery': acc['mentions_local_delivery'],
                'brand_count': acc['brand_count'],
            },
            'seasonal_urgency': {
                'score': seasonal_raw,
                'max': 40,
                'state': acc['state'],
                'month': today.strftime('%B'),
            },
        },
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    msas = json.loads(MSAS_PATH.read_text())
    seasonal = json.loads(SEASONAL_PATH.read_text())
    today = datetime.now()

    accounts = []
    with CSV_PATH.open(newline='', encoding='utf-8') as f:
        reader = csv.DictReader(f)
        for row in reader:
            acc = normalize_row(row)
            acc['scoring'] = score_account(acc, msas, seasonal, today)
            accounts.append(acc)

    accounts.sort(key=lambda a: a['scoring']['total_score'], reverse=True)

    # Stamp rank
    for i, acc in enumerate(accounts):
        acc['rank'] = i + 1

    # Summary metadata for the app
    output = {
        'meta': {
            'generated_at': today.isoformat(),
            'total_accounts': len(accounts),
            'tier_counts': {
                'A': sum(1 for a in accounts if a['scoring']['tier'] == 'A'),
                'B': sum(1 for a in accounts if a['scoring']['tier'] == 'B'),
                'C': sum(1 for a in accounts if a['scoring']['tier'] == 'C'),
                'D': sum(1 for a in accounts if a['scoring']['tier'] == 'D'),
            },
            'guardrail_applied_count': sum(1 for a in accounts if a['guardrail_applied']),
            'current_month': today.strftime('%B %Y'),
        },
        'accounts': accounts,
    }

    OUT_PATH.write_text(json.dumps(output, indent=2))
    print(f"Wrote {len(accounts)} accounts to {OUT_PATH}")
    print(f"Tier distribution: {output['meta']['tier_counts']}")
    print(f"Guardrail applied: {output['meta']['guardrail_applied_count']} rows")

    # Print top 10 for sanity
    print("\n--- TOP 10 ACCOUNTS ---")
    for a in accounts[:10]:
        s = a['scoring']
        print(f"  #{a['rank']:3d}  {s['tier']}  {s['total_score']:3d}  {a['business_name'][:40]:40s}  {a['city']}, {a['state']}")

    # And the bottom 5
    print("\n--- BOTTOM 5 ACCOUNTS ---")
    for a in accounts[-5:]:
        s = a['scoring']
        print(f"  #{a['rank']:3d}  {s['tier']}  {s['total_score']:3d}  {a['business_name'][:40]:40s}  {a['city']}, {a['state']}")


if __name__ == '__main__':
    main()
