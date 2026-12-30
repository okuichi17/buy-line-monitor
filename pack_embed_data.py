#!/usr/bin/env python3
"""
Produce a compact, lossless JSON payload combining master.json, latest_snapshot.json,
and the most recent prior snapshot (if one exists) for automatic 新規/継続 comparison.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
MASTER_PATH = BASE_DIR / 'data' / 'master.json'
LATEST_PATH = BASE_DIR / 'data' / 'latest_snapshot.json'
SNAPSHOT_DIR = BASE_DIR / 'data' / 'snapshots'
OUT_PATH = BASE_DIR / 'data' / 'embedded_bundle.json'

BUCKETS = ['買い候補', '監視', 'テーマ・投機枠', 'ARK枠', 'セクターETF枠']
CATS = [None, '柱', '価格待ち']
POLS = [None, '中立', '追い風', '中国依存', '補助金依存']


def pack_price_map(price_map: dict[str, Any]) -> dict[str, Any]:
    packed = {}
    for k, v in (price_map or {}).items():
        if v and v.get('available'):
            packed[k] = [
                round(v['close'], 4) if v['close'] is not None else None,
                v['date'],
                round(v['prevClose'], 4) if v.get('prevClose') is not None else None,
                v.get('changePct'),
            ]
        else:
            packed[k] = None
    return packed


def find_previous_snapshot(current_date: str) -> dict[str, Any] | None:
    if not SNAPSHOT_DIR.exists():
        return None
    candidates = sorted([p for p in SNAPSHOT_DIR.glob('*.json') if p.stem < current_date], reverse=True)
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if (data.get('summary') or {}).get('fetchedRows', 0) > 0:
                return data
        except Exception:
            continue
    return None


def pack() -> dict[str, Any]:
    master = json.loads(MASTER_PATH.read_text(encoding='utf-8'))
    snap = json.loads(LATEST_PATH.read_text(encoding='utf-8'))
    prev = find_previous_snapshot(snap['snapshotDate'])

    packed_tickers = []
    for t in master['tickers']:
        packed_tickers.append([
            t['id'],
            BUCKETS.index(t['bucket']),
            t['name'],
            t['ticker'],
            t['yfSymbol'],
            t['market'],
            t['currency'],
            t['line'],
            t['score'],
            CATS.index(t['category']),
            POLS.index(t['policy']),
            t['resilience'],
            t['tier'],
        ])

    prev_compact = None
    if prev:
        prev_compact = {
            'snapshotDate': prev['snapshotDate'],
            'primaryDates': prev.get('primaryDates', {}),
            'prices': pack_price_map(prev.get('prices', {})),
        }

    bundle = {
        'meta': {
            'versionDate': master['versionDate'],
            'edition': master.get('edition', ''),
            'totalRows': master['totalRows'],
            'bucketCounts': master['bucketCounts'],
            'resilienceMeta': master.get('resilienceMeta', {}),
            'rules': master['rules'],
            'dividendTriggers': master['dividendTriggers'],
            'growthMarketLens': master['growthMarketLens'],
            'inpexWatch': master['inpexWatch'],
            'marketIndices': master['marketIndices'],
            'sectorRotation': master['sectorRotation'],
        },
        'buckets': BUCKETS,
        'cats': CATS,
        'pols': POLS,
        'tickers': packed_tickers,
        'snapshot': {
            'snapshotDate': snap['snapshotDate'],
            'fetchedAtUtc': snap['fetchedAtUtc'],
            'fetchedAtJst': snap['fetchedAtJst'],
            'source': snap['source'],
            'primaryDates': snap['primaryDates'],
            'marketSessionFilter': snap.get('marketSessionFilter', {}),
            'summary': snap['summary'],
            'missingTickers': snap['missingTickers'],
            'splitChecks': snap['splitChecks'],
            'marketIndices': snap['marketIndices'],
            'inpexWatch': snap['inpexWatch'],
            'sectorRotation': snap['sectorRotation'],
            'prices': pack_price_map(snap.get('prices', {})),
            'extraPrices': pack_price_map(snap.get('extraPrices', {})),
        },
        'previousSnapshot': prev_compact,
    }

    text = json.dumps(bundle, ensure_ascii=False, separators=(',', ':'))
    OUT_PATH.write_text(text, encoding='utf-8')
    prev_label = prev_compact['snapshotDate'] if prev_compact else 'なし（前回不明）'
    print(f'Packed bundle -> {OUT_PATH.name} ({len(text):,} bytes, prev={prev_label})')
    return bundle


if __name__ == '__main__':
    pack()
