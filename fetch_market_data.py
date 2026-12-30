#!/usr/bin/env python3
"""
Fast, reliable Yahoo Finance confirmed-close fetcher for the Buy-Line Monitor app.

- Uses Yahoo Finance v8/finance/spark in batches of 20 symbols (fetches ~380 symbols in ~3 seconds).
- Forces IPv4 socket resolution to avoid IPv6 fallback stalls in container/VM environments.
- Fetches market-session metadata via v8/finance/chart for benchmark tickers per exchange (US/JP/HK/EU)
  so any in-progress intraday bar during regular trading hours is strictly excluded (confirmed closes only).
- Fetches split events via v8/finance/chart for the 3 recent split tickers (3371, 6490, 6856).
- Computes Sector Rotation relative returns vs SPY (1D, 5D, 21D, 252D) with calendar-date alignment for FANG+ (316A.T).
"""

from __future__ import annotations

import datetime as dt
import json
import math
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

# Prefer IPv4 to avoid intermittent IPv6 EUNREACH delays
_orig_getaddrinfo = socket.getaddrinfo
def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    return _orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
socket.getaddrinfo = _ipv4_getaddrinfo

BASE_DIR = Path(__file__).resolve().parent
MASTER_PATH = BASE_DIR / 'data' / 'master.json'
SNAPSHOT_DIR = BASE_DIR / 'data' / 'snapshots'
LATEST_PATH = BASE_DIR / 'data' / 'latest_snapshot.json'

USER_AGENT = 'Mozilla/5.0'

MARKET_TZ_OFFSET = {
    'US': -5 * 3600,
    'JP': 9 * 3600,
    'HK': 8 * 3600,
    'EU': 1 * 3600,
}


import shutil
import subprocess

HAS_CURL = bool(shutil.which('curl'))


def http_get_json(url: str, timeout: int = 10, retries: int = 1) -> Any:
    for attempt in range(retries + 1):
        try:
            if HAS_CURL:
                proc = subprocess.run(
                    [
                        'curl', '-4', '-sS', '-f', '--compressed',
                        '--connect-timeout', '4', '-m', str(timeout),
                        '-H', f'User-Agent: {USER_AGENT}',
                        url,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=timeout + 2,
                )
                if proc.returncode == 0 and proc.stdout:
                    return json.loads(proc.stdout)
                if '404' in proc.stderr or '400' in proc.stderr:
                    return None
            else:
                req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode('utf-8'))
        except urllib.error.HTTPError as e:
            if e.code in (400, 404):
                return None
        except Exception:
            pass
        if attempt < retries:
            time.sleep(0.3 * (attempt + 1))
    return None


def fetch_chart(symbol: str, range_str: str = '1mo', include_events: bool = True) -> dict[str, Any] | None:
    qs = f'range={range_str}&interval=1d'
    if include_events:
        qs += '&events=splits'
    url = f'https://query2.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?{qs}'
    data = http_get_json(url)
    if not data:
        return None
    res = (data.get('chart') or {}).get('result')
    return res[0] if res else None


def fetch_spark_batch(symbols: list[str], range_str: str = '1mo') -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    batch_size = 20
    for i in range(0, len(symbols), batch_size):
        chunk = symbols[i : i + batch_size]
        joined = ','.join(urllib.parse.quote(s) for s in chunk)
        url = f'https://query2.finance.yahoo.com/v8/finance/spark?symbols={joined}&range={range_str}&interval=1d'
        data = http_get_json(url, timeout=8, retries=1)
        if isinstance(data, dict):
            for k, v in data.items():
                if isinstance(v, dict) and v.get('timestamp') and v.get('close'):
                    out[k] = v
        elif len(chunk) > 1:
            # One bad symbol in batch can fail the batch; fallback per-symbol for this chunk only
            for sym in chunk:
                single = http_get_json(
                    f'https://query2.finance.yahoo.com/v8/finance/spark?symbols={urllib.parse.quote(sym)}&range={range_str}&interval=1d',
                    timeout=6,
                    retries=0,
                )
                if isinstance(single, dict) and sym in single:
                    v = single[sym]
                    if isinstance(v, dict) and v.get('timestamp') and v.get('close'):
                        out[sym] = v
    return out


def infer_market_from_symbol(sym: str) -> str:
    if sym.endswith('.T') or sym in ('^N225', '^TOPX'):
        return 'JP'
    if sym.endswith('.HK'):
        return 'HK'
    if sym.endswith('.AS') or sym.endswith('.PA'):
        return 'EU'
    return 'US'


def build_series_from_spark(
    spark_item: dict[str, Any],
    market: str,
    market_open_info: dict[str, tuple[bool, int | None, int]],
) -> dict[str, Any] | None:
    timestamps = spark_item.get('timestamp') or []
    closes = spark_item.get('close') or []
    if not timestamps or not closes:
        return None

    is_open, reg_start, tz_offset = market_open_info.get(
        market, (False, None, MARKET_TZ_OFFSET.get(market, 0))
    )
    tz = dt.timezone(dt.timedelta(seconds=tz_offset))

    by_date: dict[str, tuple[float, int]] = {}
    for ts, cl in zip(timestamps, closes):
        if cl is None or (isinstance(cl, float) and math.isnan(cl)):
            continue
        # Strictly exclude any live/intraday candle from an active regular session
        if is_open and reg_start and ts >= reg_start:
            continue
        local_date = dt.datetime.fromtimestamp(ts, tz=tz).strftime('%Y-%m-%d')
        by_date[local_date] = (float(cl), int(ts))

    if not by_date:
        return None

    dates = sorted(by_date.keys())
    series = [{'date': d, 'close': round(by_date[d][0], 6)} for d in dates]
    latest = series[-1]
    prev = series[-2] if len(series) >= 2 else None
    change = round(latest['close'] - prev['close'], 6) if prev else None
    change_pct = round((latest['close'] / prev['close'] - 1.0) * 100.0, 2) if (prev and prev['close']) else None

    return {
        'symbol': spark_item.get('symbol'),
        'close': latest['close'],
        'date': latest['date'],
        'prevClose': prev['close'] if prev else None,
        'prevDate': prev['date'] if prev else None,
        'change': change,
        'changePct': change_pct,
        'marketOpenFiltered': is_open,
        'series': series,
    }


def calc_period_return(series: list[dict[str, Any]], offset_bars: int) -> float | None:
    if len(series) <= offset_bars:
        return None
    end_p = series[-1]['close']
    start_p = series[-1 - offset_bars]['close']
    if not start_p:
        return None
    return (end_p / start_p - 1.0) * 100.0


def calc_calendar_aligned_rel(
    target_series: list[dict[str, Any]],
    spy_series: list[dict[str, Any]],
    offset_bars: int,
) -> float | None:
    """Align target (e.g. FANG+ 316A.T) and SPY on identical calendar date bounds."""
    if len(target_series) <= offset_bars or not spy_series:
        return None
    t_end = target_series[-1]
    t_start = target_series[-1 - offset_bars]
    if not t_start['close']:
        return None
    t_ret = (t_end['close'] / t_start['close'] - 1.0) * 100.0

    def spy_on_or_before(d: str) -> float | None:
        val = None
        for pt in spy_series:
            if pt['date'] <= d:
                val = pt['close']
            else:
                break
        return val

    s_end = spy_on_or_before(t_end['date'])
    s_start = spy_on_or_before(t_start['date'])
    if not s_end or not s_start:
        return None
    s_ret = (s_end / s_start - 1.0) * 100.0
    return round(t_ret - s_ret, 2)


def run_fetch() -> dict[str, Any]:
    master = json.loads(MASTER_PATH.read_text(encoding='utf-8'))
    t0 = time.time()
    now_ts = time.time()
    fetched_at_utc = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    jst = dt.timezone(dt.timedelta(hours=9))
    fetched_at_jst = dt.datetime.now(jst).strftime('%Y-%m-%d %H:%M JST')

    # 1. Check live regular trading session status per exchange via 4 benchmark symbols
    benchmarks = {'US': 'SPY', 'JP': '7269.T', 'HK': '2618.HK', 'EU': 'ADYEN.AS'}
    market_open_info: dict[str, tuple[bool, int | None, int]] = {}
    for mkt, bsym in benchmarks.items():
        ch = fetch_chart(bsym, range_str='5d', include_events=False)
        if ch:
            meta = ch.get('meta') or {}
            tz_off = int(meta.get('gmtoffset') or MARKET_TZ_OFFSET[mkt])
            reg = ((meta.get('currentTradingPeriod') or {}).get('regular') or {})
            rs, re_ = reg.get('start'), reg.get('end')
            is_open = bool(rs and re_ and rs <= now_ts < re_)
            market_open_info[mkt] = (is_open, rs, tz_off)
        else:
            market_open_info[mkt] = (False, None, MARKET_TZ_OFFSET[mkt])

    # 2. Collect symbols
    short_symbols: set[str] = set()
    for t in master['tickers']:
        short_symbols.add(t['yfSymbol'])
    for d in master['dividendTriggers']:
        short_symbols.add(d['yfSymbol'])
    inpex = master['inpexWatch']
    short_symbols.update([inpex['yfSymbol'], inpex['brentSymbol'], inpex['usdjpySymbol'], inpex['companion']['yfSymbol']])
    for idx in master['marketIndices']:
        short_symbols.add(idx['yfSymbol'])

    rot = master['sectorRotation']
    long_symbols: set[str] = {rot['benchmark']}
    for s in rot['sectors']:
        long_symbols.add(s['ticker'])
    for s in rot['subsectors']:
        long_symbols.add(s['ticker'])
    for p in rot['proxies']:
        if p.get('yfSymbol'):
            long_symbols.add(p['yfSymbol'])
        if p.get('components'):
            long_symbols.update(p['components'])

    only_short = sorted(short_symbols - long_symbols)
    long_list = sorted(long_symbols)

    print(f'Fetching {len(long_list)} symbols (2y) + {len(only_short)} symbols (1mo) via spark...', flush=True)
    raw_long = fetch_spark_batch(long_list, range_str='2y')
    raw_short = fetch_spark_batch(only_short, range_str='1mo')

    all_spark = {**raw_short, **raw_long}

    # Retry any missing tickers individually via chart API (catches occasional spark misses)
    missing_syms = [s for s in (short_symbols | long_symbols) if s not in all_spark]
    for s in missing_syms:
        if s == '^TOPX':
            continue
        rng = '2y' if s in long_symbols else '1mo'
        ch = fetch_chart(s, range_str=rng, include_events=False)
        if ch:
            ts = ch.get('timestamp') or []
            cl = (((ch.get('indicators') or {}).get('quote') or [{}])[0]).get('close') or []
            if ts and cl:
                all_spark[s] = {'symbol': s, 'timestamp': ts, 'close': cl}

    # Convert to confirmed series
    all_results: dict[str, dict[str, Any] | None] = {}
    for s in (short_symbols | long_symbols):
        item = all_spark.get(s)
        if not item:
            all_results[s] = None
        else:
            mkt = infer_market_from_symbol(s)
            all_results[s] = build_series_from_spark(item, mkt, market_open_info)

    # 3. Fetch split events for the 3 recent split tickers
    split_events_map: dict[str, list[dict[str, Any]]] = {}
    for sp in master['rules']['splits']:
        ch = fetch_chart(sp['yfSymbol'], range_str='3mo', include_events=True)
        evs = []
        if ch:
            tz = dt.timezone(dt.timedelta(seconds=MARKET_TZ_OFFSET['JP']))
            splits_raw = ((ch.get('events') or {}).get('splits') or {})
            for _, sv in sorted(splits_raw.items(), key=lambda kv: int(kv[0])):
                evs.append({
                    'date': dt.datetime.fromtimestamp(sv['date'], tz=tz).strftime('%Y-%m-%d'),
                    'numerator': sv.get('numerator'),
                    'denominator': sv.get('denominator'),
                    'ratio': sv.get('splitRatio'),
                })
        split_events_map[sp['ticker']] = evs

    # 4. Build 337 ticker price map
    prices: dict[str, dict[str, Any]] = {}
    fetched_count = 0
    missing_tickers: list[dict[str, str]] = []
    us_dates: dict[str, int] = {}
    jp_dates: dict[str, int] = {}

    for t in master['tickers']:
        res = all_results.get(t['yfSymbol'])
        if res is None:
            prices[t['ticker']] = {
                'available': False,
                'yfSymbol': t['yfSymbol'],
                'close': None,
                'date': None,
                'prevClose': None,
                'changePct': None,
                'splits': split_events_map.get(t['ticker'], []),
            }
            missing_tickers.append({
                'ticker': t['ticker'],
                'name': t['name'],
                'bucket': t['bucket'],
                'yfSymbol': t['yfSymbol'],
            })
        else:
            fetched_count += 1
            prices[t['ticker']] = {
                'available': True,
                'yfSymbol': t['yfSymbol'],
                'close': res['close'],
                'date': res['date'],
                'prevClose': res['prevClose'],
                'change': res['change'],
                'changePct': res['changePct'],
                'splits': split_events_map.get(t['ticker'], []),
            }
            if t['market'] == 'US':
                us_dates[res['date']] = us_dates.get(res['date'], 0) + 1
            elif t['market'] == 'JP':
                jp_dates[res['date']] = jp_dates.get(res['date'], 0) + 1

    primary_us_date = max(us_dates.items(), key=lambda x: x[1])[0] if us_dates else None
    primary_jp_date = max(jp_dates.items(), key=lambda x: x[1])[0] if jp_dates else None

    # Extra prices (dividend triggers not in 337)
    extra_prices: dict[str, dict[str, Any]] = {}
    for d in master['dividendTriggers']:
        if d['ticker'] not in prices:
            res = all_results.get(d['yfSymbol'])
            extra_prices[d['ticker']] = (
                {
                    'available': True,
                    'yfSymbol': d['yfSymbol'],
                    'close': res['close'],
                    'date': res['date'],
                    'prevClose': res['prevClose'],
                    'changePct': res['changePct'],
                }
                if res
                else {'available': False, 'yfSymbol': d['yfSymbol'], 'close': None, 'date': None}
            )

    # INPEX watch bundle
    inpex_res = all_results.get(inpex['yfSymbol'])
    brent_res = all_results.get(inpex['brentSymbol'])
    usdjpy_res = all_results.get(inpex['usdjpySymbol'])
    inpex_data = {
        'inpex': (
            {
                'available': True,
                'close': inpex_res['close'],
                'date': inpex_res['date'],
                'prevClose': inpex_res['prevClose'],
                'change': inpex_res['change'],
                'changePct': inpex_res['changePct'],
            }
            if inpex_res
            else {'available': False}
        ),
        'brent': (
            {
                'available': True,
                'symbol': inpex['brentSymbol'],
                'label': 'ICE Brent Crude 期近 (BZ=F / Yahoo Finance)',
                'close': brent_res['close'],
                'date': brent_res['date'],
                'prevClose': brent_res['prevClose'],
                'changePct': brent_res['changePct'],
                'history': brent_res['series'][-10:],
            }
            if brent_res
            else {'available': False}
        ),
        'usdjpy': (
            {
                'available': True,
                'close': usdjpy_res['close'],
                'date': usdjpy_res['date'],
                'changePct': usdjpy_res['changePct'],
            }
            if usdjpy_res
            else {'available': False}
        ),
    }

    # Market indices
    indices_data = []
    for idx in master['marketIndices']:
        res = all_results.get(idx['yfSymbol'])
        used_sym = idx['yfSymbol']
        note = ''
        if idx['id'] == 'TOPIX':
            alt = all_results.get(idx.get('altYfSymbol', ''))
            if alt:
                res = alt
                used_sym = idx['altYfSymbol']
            elif res:
                note = 'TOPIX連動ETF(1306.T)参考値（^TOPX取得不可）'
        if res:
            indices_data.append({
                'id': idx['id'],
                'name': idx['name'],
                'yfSymbol': used_sym,
                'available': True,
                'close': res['close'],
                'date': res['date'],
                'change': res['change'],
                'changePct': res['changePct'],
                'note': note,
            })
        else:
            indices_data.append({
                'id': idx['id'],
                'name': idx['name'],
                'yfSymbol': used_sym,
                'available': False,
                'close': None,
                'date': None,
                'change': None,
                'changePct': None,
                'note': '取得不可',
            })

    # Sector Rotation relative returns vs SPY
    spy_res = all_results.get('SPY')
    periods = [('d1', 1), ('w1', 5), ('m1', 21), ('y1', 252)]
    sector_rotation: dict[str, Any] = {
        'available': bool(spy_res),
        'spyDate': spy_res['date'] if spy_res else None,
        'spyReturns': {},
        'sectors': [],
        'subsectors': [],
        'proxies': [],
    }
    if spy_res:
        spy_series = spy_res['series']
        spy_rets = {k: calc_period_return(spy_series, bars) for k, bars in periods}
        sector_rotation['spyReturns'] = {k: (round(v, 2) if v is not None else None) for k, v in spy_rets.items()}

        def build_rel_row(ticker: str, name: str, calendar_align: bool = False) -> dict[str, Any]:
            r = all_results.get(ticker)
            if not r:
                return {'ticker': ticker, 'name': name, 'available': False, 'rel': {k: None for k, _ in periods}}
            rel = {}
            for k, bars in periods:
                if calendar_align:
                    rel[k] = calc_calendar_aligned_rel(r['series'], spy_series, bars)
                else:
                    tr = calc_period_return(r['series'], bars)
                    sr = spy_rets[k]
                    rel[k] = round(tr - sr, 2) if (tr is not None and sr is not None) else None
            return {'ticker': ticker, 'name': name, 'available': True, 'date': r['date'], 'close': r['close'], 'rel': rel}

        for s in rot['sectors']:
            sector_rotation['sectors'].append(build_rel_row(s['ticker'], s['name']))
        for s in rot['subsectors']:
            sector_rotation['subsectors'].append(build_rel_row(s['ticker'], s['name']))

        for p in rot['proxies']:
            if p['id'] == 'MEGA10':
                comps = p['components']
                comp_series = [all_results.get(c) for c in comps]
                if all(comp_series):
                    rel = {}
                    for k, bars in periods:
                        cretes = [calc_period_return(cs['series'], bars) for cs in comp_series]
                        sr = spy_rets[k]
                        if all(x is not None for x in cretes) and sr is not None:
                            avg_ret = sum(cretes) / len(cretes)
                            rel[k] = round(avg_ret - sr, 2)
                        else:
                            rel[k] = None
                    sector_rotation['proxies'].append({
                        'ticker': 'MEGA10',
                        'name': p['name'],
                        'available': True,
                        'date': spy_res['date'],
                        'rel': rel,
                    })
                else:
                    sector_rotation['proxies'].append({
                        'ticker': 'MEGA10',
                        'name': p['name'],
                        'available': False,
                        'rel': {k: None for k, _ in periods},
                    })
            else:
                sector_rotation['proxies'].append(
                    build_rel_row(p['yfSymbol'], p['name'], calendar_align=bool(p.get('calendarAlign')))
                )

    # Split verification info
    split_checks = []
    for sp in master['rules']['splits']:
        pr = prices.get(sp['ticker'], {})
        yf_splits = pr.get('splits') or []
        split_checks.append({
            **sp,
            'close': pr.get('close'),
            'date': pr.get('date'),
            'yfSplits': yf_splits,
            'hasRecentYfSplitEvent': any(s['date'] >= '2026-12-01' for s in yf_splits),
        })

    snapshot = {
        'snapshotDate': dt.datetime.now(jst).strftime('%Y-%m-%d'),
        'fetchedAtUtc': fetched_at_utc,
        'fetchedAtJst': fetched_at_jst,
        'source': 'Yahoo Finance (確定終値 / v8 spark & chart API)',
        'primaryDates': {
            'us': primary_us_date,
            'jp': primary_jp_date,
        },
        'marketSessionFilter': {k: v[0] for k, v in market_open_info.items()},
        'summary': {
            'totalRows': len(master['tickers']),
            'fetchedRows': fetched_count,
            'missingRows': len(missing_tickers),
        },
        'missingTickers': missing_tickers,
        'splitChecks': split_checks,
        'marketIndices': indices_data,
        'inpexWatch': inpex_data,
        'sectorRotation': sector_rotation,
        'prices': prices,
        'extraPrices': extra_prices,
    }

    SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    dated_path = SNAPSHOT_DIR / f"{snapshot['snapshotDate']}.json"
    if fetched_count > 0 or not LATEST_PATH.exists():
        dated_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
        LATEST_PATH.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
    else:
        print('Warning: 0 rows fetched; preserving previous latest_snapshot.json', flush=True)
    print(
        f"Done in {time.time()-t0:.1f}s -> {dated_path.name}: {fetched_count}/{len(master['tickers'])} fetched, "
        f"{len(missing_tickers)} missing (US: {primary_us_date}, JP: {primary_jp_date})",
        flush=True,
    )
    return snapshot


if __name__ == '__main__':
    run_fetch()
