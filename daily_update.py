#!/usr/bin/env python3
"""
Daily automated update pipeline for the Buy-Line Monitor + Resilience Ranking app.

1. Fetches latest confirmed closing prices from Yahoo Finance (337 tickers + lenses + rotation).
2. Packs master + today's snapshot + most recent prior snapshot (for automatic 新規/継続判定).
3. Rebuilds both the standalone HTML artifact and the FastAPI static/index.html.
4. Writes a concise daily summary JSON and prints a Japanese digest to stdout.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import fetch_market_data
import pack_embed_data

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = BASE_DIR / 'app_template.html'
BUNDLE_PATH = BASE_DIR / 'data' / 'embedded_bundle.json'
MASTER_PATH = BASE_DIR / 'data' / 'master.json'
LATEST_PATH = BASE_DIR / 'data' / 'latest_snapshot.json'
SUMMARY_OUT = BASE_DIR / 'data' / 'latest_summary.json'
LOCAL_HTML_PATH = BASE_DIR / 'static' / 'index.html'
ROOT_HTML_PATH = BASE_DIR / 'index.html'
ARTIFACT_HTML_PATH = Path(
    '/home/antigravity/.gemini/jetski/brain/v1/default/jetski_remote_agents_3p_devbox/'
    '9a3b1792-136a-4dc3-8ab7-8681018f7e80/buy_line_monitor.html'
)

LOCAL_FALLBACK_CSS = '''  <style>
    :root {
      --background: #f8fafc; --card: #ffffff; --border: #e2e8f0;
      --foreground: #0f172a; --muted-foreground: #64748b;
      --primary: #2563eb; --primary-foreground: #ffffff;
      --link: #2563eb; --success: #16a34a; --warning: #d97706; --error: #dc2626;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --background: #0b1120; --card: #111827; --border: #1f2937;
        --foreground: #f1f5f9; --muted-foreground: #94a3b8;
        --primary: #60a5fa; --primary-foreground: #0b1120;
        --link: #60a5fa; --success: #4ade80; --warning: #fbbf24; --error: #f87171;
      }
    }
  </style>
'''


def rebuild_html() -> None:
    tpl = TEMPLATE_PATH.read_text(encoding='utf-8')
    bundle_text = BUNDLE_PATH.read_text(encoding='utf-8').replace('</script>', r'<\/script>')
    assert '/*__EMBEDDED_DATA__*/' in tpl, 'Template missing placeholder'
    filled = tpl.replace('/*__EMBEDDED_DATA__*/', bundle_text, 1)

    if ARTIFACT_HTML_PATH.parent.exists():
        ARTIFACT_HTML_PATH.write_text(filled, encoding='utf-8')

    LOCAL_HTML_PATH.parent.mkdir(parents=True, exist_ok=True)
    local_html = filled.replace('  <style>', LOCAL_FALLBACK_CSS + '  <style>', 1)
    LOCAL_HTML_PATH.write_text(local_html, encoding='utf-8')
    ROOT_HTML_PATH.write_text(local_html, encoding='utf-8')


def calc_dist(close: float | None, line: float | None) -> float | None:
    if close is None or line is None or line == 0:
        return None
    return round((close / line - 1.0) * 100.0, 2)


def is_divergent(t: dict[str, Any]) -> bool:
    sc = t.get('score')
    res = t.get('resilience')
    if sc is None or res is None:
        return False
    return (sc >= 80 and res <= 5) or (sc < 70 and res >= 8)


def build_digest(master: dict[str, Any], snap: dict[str, Any], prev: dict[str, Any] | None) -> dict[str, Any]:
    prices = snap.get('prices', {})
    prev_prices = (prev or {}).get('prices', {})

    def continuity(t: dict[str, Any]) -> str:
        if not prev:
            return '前回不明'
        pp = prev_prices.get(t['ticker'])
        if not pp or not pp.get('available') or pp.get('close') is None or t['line'] is None:
            return '前回不明'
        pdist = calc_dist(pp['close'], t['line'])
        if pdist is None:
            return '前回不明'
        return '継続' if pdist <= 0 else '新規'

    buy_cands = []
    watch_hits = []
    watch_nears = []
    outside_summary = {'テーマ・投機枠': {'hits': 0, 'dilution': 0, 'nears': 0}, 'ARK枠': {'hits': 0, 'dilution': 0, 'nears': 0}, 'セクターETF枠': {'hits': 0, 'dilution': 0, 'nears': 0}}

    for t in master['tickers']:
        p = prices.get(t['ticker'], {})
        cl = p.get('close') if p.get('available') else None
        dist = calc_dist(cl, t['line'])
        b = t['bucket']

        if b == '買い候補':
            buy_cands.append({
                'ticker': t['ticker'],
                'name': t['name'],
                'close': cl,
                'line': t['line'],
                'currency': t['currency'],
                'dist': dist,
                'resilience': t['resilience'],
                'tier': t['tier'],
                'hit': dist is not None and dist <= 0,
                'continuity': continuity(t) if (dist is not None and dist <= 0) else None,
            })
        elif b == '監視':
            if dist is not None and dist <= 0:
                watch_hits.append({
                    'ticker': t['ticker'],
                    'name': t['name'],
                    'close': cl,
                    'line': t['line'],
                    'currency': t['currency'],
                    'dist': dist,
                    'score': t['score'],
                    'category': t['category'],
                    'policy': t['policy'],
                    'resilience': t['resilience'],
                    'tier': t['tier'],
                    'continuity': continuity(t),
                    'divergent': is_divergent(t),
                    'pillarTopTier': t['category'] == '柱' and t['tier'] <= 2,
                })
            elif dist is not None and dist <= 5.0:
                watch_nears.append({
                    'ticker': t['ticker'],
                    'name': t['name'],
                    'close': cl,
                    'line': t['line'],
                    'currency': t['currency'],
                    'dist': dist,
                    'score': t['score'],
                    'category': t['category'],
                    'resilience': t['resilience'],
                    'tier': t['tier'],
                    'divergent': is_divergent(t),
                })
        elif b in outside_summary and dist is not None:
            if dist <= 0:
                outside_summary[b]['hits'] += 1
                if b in ('テーマ・投機枠', 'ARK枠') and t['resilience'] <= 4:
                    outside_summary[b]['dilution'] += 1
            elif dist <= 5.0:
                outside_summary[b]['nears'] += 1

    watch_hits.sort(key=lambda x: (-x['resilience'], -(x['score'] or 0), x['dist']))
    watch_nears.sort(key=lambda x: x['dist'])

    t1 = sum(1 for x in watch_hits if x['tier'] == 1)
    t2 = sum(1 for x in watch_hits if x['tier'] == 2)
    t3p = sum(1 for x in watch_hits if x['tier'] >= 3)

    digest = {
        'snapshotDate': snap['snapshotDate'],
        'fetchedAtJst': snap['fetchedAtJst'],
        'primaryDates': snap['primaryDates'],
        'previousDate': prev['snapshotDate'] if prev else None,
        'summary': snap['summary'],
        'tierBreakdown': {'total': len(watch_hits), 't1': t1, 't2': t2, 't3plus': t3p},
        'pillarTopHits': [x for x in watch_hits if x['pillarTopTier']],
        'watchHits': watch_hits,
        'watchNears': watch_nears,
        'buyCandidates': buy_cands,
        'outsideSummary': outside_summary,
        'inpexWatch': snap.get('inpexWatch', {}),
    }
    SUMMARY_OUT.write_text(json.dumps(digest, ensure_ascii=False, indent=2), encoding='utf-8')
    return digest


def run_daily_update(skip_fetch: bool = False) -> dict[str, Any]:
    if not skip_fetch:
        snap = fetch_market_data.run_fetch()
        if (snap.get('summary') or {}).get('fetchedRows', 0) == 0:
            raise RuntimeError('Yahoo Finance fetch returned 0 rows; aborting rebuild to preserve last good data.')
    pack_embed_data.pack()
    rebuild_html()

    master = json.loads(MASTER_PATH.read_text(encoding='utf-8'))
    snap = json.loads(LATEST_PATH.read_text(encoding='utf-8'))
    prev = pack_embed_data.find_previous_snapshot(snap['snapshotDate'])
    digest = build_digest(master, snap, prev)

    tb = digest['tierBreakdown']
    print('=== 日次自動更新完了 ===')
    print(f"日付: {digest['snapshotDate']} ({digest['fetchedAtJst']})")
    print(f"終値基準日: 米国 {digest['primaryDates']['us']} ／ 東京 {digest['primaryDates']['jp']}")
    print(f"取得件数: {digest['summary']['fetchedRows']}/{digest['summary']['totalRows']} (欠落 {digest['summary']['missingRows']})")
    print(f"前回比較: {digest['previousDate'] or 'なし（前回不明）'}")
    print(f"到達ティア内訳: 到達{tb['total']}件＝ティア1が{tb['t1']}件、ティア2が{tb['t2']}件、ティア3以下が{tb['t3plus']}件")
    if digest['pillarTopHits']:
        print('★柱×ティア1〜2到達:', ', '.join(f"{x['name']}({x['ticker']} 回復力{x['resilience']}/T{x['tier']} {x['dist']:+.2f}% {x['continuity']})" for x in digest['pillarTopHits']))
    print(f"監視接近中(0〜+5%): {len(digest['watchNears'])}件")
    return digest


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--skip-fetch', action='store_true', help='Skip network fetch and rebuild from latest_snapshot.json')
    args = ap.parse_args()
    run_daily_update(skip_fetch=args.skip_fetch)
