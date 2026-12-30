#!/usr/bin/env python3
"""Extract the integrated 337-ticker master table (with resilience & tier) and rules from the PDF."""
import json, logging, re, unicodedata
from collections import Counter
from pathlib import Path
import pdfplumber

logging.getLogger('pdfminer').setLevel(logging.ERROR)

PDF_PATH = '/home/antigravity/upload/a6b9f2de-d183-4b74-9da1-300b37502823/買いライン報告と回復力-他AI統合プロンプト-2026-12-30.pdf'
OUT_PATH = Path('/home/antigravity/buy-line-monitor/data/master.json')


def norm(s):
    if not s:
        return ''
    return unicodedata.normalize('NFKC', s).replace('‧', '・')


def extract_cell_spatial(page, bbox):
    x0, top, x1, bottom = bbox
    cropped = page.crop((max(0, x0), max(0, top), min(page.width, x1), min(page.height, bottom)))
    chars = cropped.chars
    if not chars:
        return ''
    lines = []
    for ch in sorted(chars, key=lambda c: (c['top'], c['x0'])):
        cy = (ch['top'] + ch['bottom']) / 2
        placed = False
        for ln in lines:
            if abs(ln['cy'] - cy) <= 5.0:
                ln['chars'].append(ch)
                placed = True
                break
        if not placed:
            lines.append({'cy': cy, 'chars': [ch]})
    lines.sort(key=lambda l: l['cy'])
    out_lines = []
    for ln in lines:
        chs = sorted(ln['chars'], key=lambda c: c['x0'])
        s = ''
        prev_x1 = None
        for ch in chs:
            t = norm(ch['text'])
            if prev_x1 is not None and ch['x0'] - prev_x1 > 2.2:
                s += ' '
            s += t
            prev_x1 = ch['x1']
        s = re.sub(r'\s+', ' ', s).strip()
        if s:
            out_lines.append(s)
    if not out_lines:
        return ''
    out = out_lines[0]
    for ln in out_lines[1:]:
        if re.search(r'[A-Za-z0-9&.\-]$', out) and re.match(r'^[A-Za-z0-9&]', ln):
            out = out + ' ' + ln
        else:
            out = out + ln
    return out.strip()


def fix_bucket(b):
    b = re.sub(r'\s+', '', b)
    if '買い候補' in b: return '買い候補'
    if '監視' in b: return '監視'
    if 'テーマ' in b: return 'テーマ・投機枠'
    if 'ARK' in b: return 'ARK枠'
    if 'セクター' in b: return 'セクターETF枠'
    raise ValueError(f'Unknown bucket: {b}')


def expected_tier(res):
    if res >= 9: return 1
    if res == 8: return 2
    if res == 7: return 3
    if res == 6: return 4
    if res == 5: return 5
    if res == 4: return 6
    return 7


def infer_market_and_yf(ticker, currency):
    special = {
        '2618': ('HK', 'HK$', '2618.HK'),
        'ADYEN': ('EU', '€', 'ADYEN.AS'),
        'AIR': ('EU', '€', 'AIR.PA'),
        'HO': ('EU', '€', 'HO.PA'),
        '6301': ('JP', '¥', '6301.T'),
    }
    if ticker in special:
        return special[ticker]
    if re.match(r'^\d{4}$', ticker) or re.match(r'^\d{3}[A-Z]$', ticker):
        return ('JP', currency or '¥', f'{ticker}.T')
    return ('US', currency or '$', ticker)


records = []
with pdfplumber.open(PDF_PATH) as pdf:
    for pno in range(3, len(pdf.pages)):
        page = pdf.pages[pno]
        tables = page.find_tables()
        if not tables:
            continue
        t0 = tables[0]
        for row in t0.rows:
            cells = [extract_cell_spatial(page, c) if c else '' for c in row.cells]
            c0 = re.sub(r'\s+', '', cells[0])
            c1 = cells[1]
            if c0 == '枠' and '銘柄' in c1:
                continue
            if 'ここまでコピー' in c0:
                continue
            if not cells[1].strip() and not cells[2].strip():
                if records:
                    for j in range(len(cells)):
                        if cells[j]:
                            records[-1][j] = (records[-1][j] + cells[j]).strip()
                continue
            records.append(cells)
        bottom = t0.bbox[3]
        words = [w for w in page.extract_words() if w['top'] >= bottom - 2]
        if words:
            col_boxes = [(c[0], c[2]) for c in t0.rows[0].cells]
            max_y = max(w['bottom'] for w in words) + 2
            row_cells = [extract_cell_spatial(page, (x0, bottom - 1, x1, max_y)) for (x0, x1) in col_boxes]
            records.append(row_cells)

tickers = []
for i, r in enumerate(records, 1):
    bucket = fix_bucket(r[0])
    name = r[1]
    ticker = re.sub(r'\s+', '', r[2])
    line_raw = re.sub(r'\s+', '', r[3])
    score_raw = re.sub(r'\s+', '', r[4])
    category = re.sub(r'\s+', '', r[5])
    policy = re.sub(r'\s+', '', r[6])
    res_raw = re.sub(r'\s+', '', r[7])
    tier_raw = re.sub(r'\s+', '', r[8])

    currency = None
    line_val = None
    if '未設定' not in line_raw:
        m = re.match(r'^(HK\$|\$|¥|€)([\d,]+(?:\.\d+)?)$', line_raw)
        assert m, f'Bad line at row {i}: {r}'
        currency = m.group(1)
        line_val = float(m.group(2).replace(',', ''))
    market, inferred_ccy, yf_symbol = infer_market_and_yf(ticker, currency)
    score = int(score_raw) if score_raw.isdigit() else None
    resilience = int(res_raw)
    tier = int(tier_raw)
    assert expected_tier(resilience) == tier, f'Tier mismatch for {ticker}: res={resilience}, tier={tier}'

    tickers.append({
        'id': i,
        'bucket': bucket,
        'name': name,
        'ticker': ticker,
        'yfSymbol': yf_symbol,
        'market': market,
        'currency': currency or inferred_ccy,
        'line': line_val,
        'lineRaw': line_raw,
        'score': score,
        'category': category or None,
        'policy': policy or None,
        'resilience': resilience,
        'tier': tier,
        'outsideYardstick': bucket in ('テーマ・投機枠', 'ARK枠', 'セクターETF枠'),
        'watchOnlyNoLine': line_val is None,
    })

assert len(tickers) == 337, f'Expected 337 tickers, got {len(tickers)}'
counts = Counter(t['bucket'] for t in tickers)
assert counts == {
    '買い候補': 3,
    '監視': 206,
    'テーマ・投機枠': 10,
    'ARK枠': 98,
    'セクターETF枠': 20,
}, f'Unexpected bucket counts: {counts}'

unset_expected = {'CABA', 'CMPS', 'KMTUY', 'GTLB', 'SNOW', 'SE', 'KLAR', 'BYDDY', '6301', 'AIR', 'HO', 'ANT'}
unset_actual = {t['ticker'] for t in tickers if t['line'] is None}
assert unset_actual == unset_expected, f'Unset mismatch: {unset_actual} vs {unset_expected}'

master = {
    'versionDate': '2026-12-30',
    'edition': '買いライン報告＋回復力ランキング統合版',
    'totalRows': len(tickers),
    'bucketCounts': dict(counts),
    'resilienceMeta': {
        'maxScore': 10,
        'definition': '暴落しても事業が壊れず、利益が元の軌道に戻り、その間株主持分が希薄化で削られないかを測る10点満点の定性スコア',
        'axes': [
            {'code': 'A', 'name': '需要の必需性・反復性', 'range': '0〜2点'},
            {'code': 'B', 'name': '堀と価格決定力', 'range': '0〜2点'},
            {'code': 'C', 'name': 'バランスシート要塞度', 'range': '0〜2点'},
            {'code': 'D', 'name': '利益源の分散', 'range': '0〜2点'},
            {'code': 'E', 'name': '通過実績', 'range': '0〜2点'},
        ],
        'tiers': [
            {'tier': 1, 'label': 'ティア1', 'range': '9〜10点'},
            {'tier': 2, 'label': 'ティア2', 'range': '8点'},
            {'tier': 3, 'label': 'ティア3', 'range': '7点'},
            {'tier': 4, 'label': 'ティア4', 'range': '6点'},
            {'tier': 5, 'label': 'ティア5', 'range': '5点'},
            {'tier': 6, 'label': 'ティア6', 'range': '4点'},
            {'tier': 7, 'label': 'ティア7', 'range': '0〜3点'},
        ],
        'etfNote': 'セクターETFの回復力は新設ファンドで通過実績が未検証のため上限を低めに置いた値であり、個別株のティアと同列に比べない。',
        'dilutionWarning': '希薄化構造に注意（「下がったら買い増す」対象ではなく、下がるほど1株の価値が薄まる構造）',
    },
    'rules': {
        'nearThresholdPct': 5.0,
        'decimalPlaces': 2,
        'splits': [
            {
                'ticker': '3371',
                'yfSymbol': '3371.T',
                'name': 'ソフトクリエイトホールディングス',
                'ratio': '1→2',
                'ratioMultiplier': 2,
                'exDate': '2026-12-29',
                'effectiveDate': '2027-01-01',
                'postSplitLine': 1000,
                'currency': '¥',
                'note': '2026-12-29権利落ち・2027-01-01効力発生。ラインは分割後基準(¥1,000)に切替済み。調整前価格と混ぜて到達誤判定しないこと。'
            },
            {
                'ticker': '6490',
                'yfSymbol': '6490.T',
                'name': 'PILLAR',
                'ratio': '1→3',
                'ratioMultiplier': 3,
                'exDate': '2026-12-29',
                'effectiveDate': '2027-01-01',
                'postSplitLine': 2467,
                'currency': '¥',
                'note': '2026-12-29権利落ち・2027-01-01効力発生。ラインは分割後基準(¥2,467)に切替済み。調整前価格と混ぜて到達誤判定しないこと。'
            },
            {
                'ticker': '6856',
                'yfSymbol': '6856.T',
                'name': '堀場製作所',
                'ratio': '1→5',
                'ratioMultiplier': 5,
                'exDate': '2026-12-29',
                'effectiveDate': '2027-01-01',
                'postSplitLine': 2800,
                'currency': '¥',
                'note': '2026-12-29権利落ち・2027-01-01効力発生。ラインは分割後基準(¥2,800)に切替済み。調整前価格と混ぜて到達誤判定しないこと。'
            }
        ],
    },
    'dividendTriggers': [
        {'ticker': '5803', 'yfSymbol': '5803.T', 'name': 'フジクラ', 'dividend': 80, 'trigger': 2000, 'currency': '¥'},
        {'ticker': '1928', 'yfSymbol': '1928.T', 'name': '積水ハウス', 'dividend': 145, 'trigger': 2900, 'currency': '¥'},
        {'ticker': '5805', 'yfSymbol': '5805.T', 'name': 'SWCC', 'dividend': 62.2, 'trigger': 1555, 'currency': '¥'},
        {'ticker': '8591', 'yfSymbol': '8591.T', 'name': 'オリックス', 'dividend': 187.36, 'trigger': 4684, 'currency': '¥'},
        {'ticker': '8316', 'yfSymbol': '8316.T', 'name': '三井住友FG', 'dividend': 100, 'trigger': 2500, 'currency': '¥'},
        {'ticker': '8306', 'yfSymbol': '8306.T', 'name': '三菱UFJ FG', 'dividend': 100, 'trigger': 2500, 'currency': '¥'},
        {'ticker': '9433', 'yfSymbol': '9433.T', 'name': 'KDDI', 'dividend': 84, 'trigger': 2100, 'currency': '¥'},
        {'ticker': '8725', 'yfSymbol': '8725.T', 'name': 'MS&AD', 'dividend': 170, 'trigger': 4250, 'currency': '¥'},
        {'ticker': '7525', 'yfSymbol': '7525.T', 'name': 'リックス', 'dividend': 165, 'trigger': 3300, 'currency': '¥'},
    ],
    'growthMarketLens': [
        {'ticker': 'TSM', 'profitRank': 1, 'marketName': 'AI計算インフラ', 'marketRank': '1位', 'isStudyLine': False},
        {'ticker': 'AVGO', 'profitRank': 2, 'marketName': 'AI計算インフラ', 'marketRank': '1位', 'isStudyLine': False},
        {'ticker': 'META', 'profitRank': 3, 'marketName': 'AIプラットフォーム・応用', 'marketRank': '2位', 'isStudyLine': False},
        {'ticker': 'GOOGL', 'profitRank': 4, 'marketName': 'AIプラットフォーム・応用', 'marketRank': '2位', 'isStudyLine': False},
        {'ticker': 'LLY', 'profitRank': 5, 'marketName': '肥満・代謝疾患薬', 'marketRank': '5位', 'isStudyLine': False},
        {'ticker': 'NVDA', 'profitRank': 6, 'marketName': 'AI計算インフラ', 'marketRank': '1位', 'isStudyLine': False},
        {'ticker': 'TSLA', 'profitRank': 7, 'marketName': 'ロボタクシー・人型ロボット', 'marketRank': '番外', 'isStudyLine': True},
        {'ticker': 'SPCX', 'profitRank': 8, 'marketName': '宇宙', 'marketRank': '3位', 'isStudyLine': True},
        {'ticker': 'LMT', 'profitRank': 9, 'marketName': '防衛', 'marketRank': '3位', 'isStudyLine': False},
        {'ticker': 'GD', 'profitRank': 10, 'marketName': '防衛', 'marketRank': '3位', 'isStudyLine': False},
        {'ticker': 'CRCL', 'profitRank': 11, 'marketName': 'ステーブルコイン・デジタル金融', 'marketRank': '7位', 'isStudyLine': True},
        {'ticker': 'CCJ', 'profitRank': 12, 'marketName': '原子力・ウラン', 'marketRank': '4位', 'isStudyLine': True},
        {'ticker': 'PLTR', 'profitRank': 13, 'marketName': 'AIプラットフォーム・応用', 'marketRank': '2位', 'isStudyLine': True},
        {'ticker': 'CRSP', 'profitRank': 14, 'marketName': '遺伝子編集・遺伝子医療', 'marketRank': '6位', 'isStudyLine': True},
        {'ticker': 'RKLB', 'profitRank': 15, 'marketName': '宇宙', 'marketRank': '3位', 'isStudyLine': True},
        {'ticker': 'MELI', 'profitRank': 16, 'marketName': '中南米EC・フィンテック', 'marketRank': '番外', 'isStudyLine': True},
    ],
    'inpexWatch': {
        'ticker': '1605',
        'yfSymbol': '1605.T',
        'name': 'INPEX',
        'sellZoneTarget': 4000,
        'brentSymbol': 'BZ=F',
        'brentWarningThreshold': 85,
        'usdjpySymbol': 'JPY=X',
        'companion': {'ticker': 'VIST', 'yfSymbol': 'VIST', 'name': 'Vista Energy', 'line': 40, 'currency': '$'},
    },
    'marketIndices': [
        {'id': 'SP500', 'name': 'S&P500', 'yfSymbol': '^GSPC', 'market': 'US'},
        {'id': 'NASDAQ', 'name': 'NASDAQ総合', 'yfSymbol': '^IXIC', 'market': 'US'},
        {'id': 'DOW', 'name': 'ダウ平均', 'yfSymbol': '^DJI', 'market': 'US'},
        {'id': 'NIKKEI', 'name': '日経平均', 'yfSymbol': '^N225', 'market': 'JP'},
        {'id': 'TOPIX', 'name': 'TOPIX', 'yfSymbol': '1306.T', 'altYfSymbol': '^TOPX', 'market': 'JP'},
    ],
    'sectorRotation': {
        'benchmark': 'SPY',
        'sectors': [
            {'ticker': 'XLK', 'name': 'テクノロジー'},
            {'ticker': 'XLC', 'name': '通信サービス'},
            {'ticker': 'XLY', 'name': '一般消費財'},
            {'ticker': 'XLP', 'name': '生活必需品'},
            {'ticker': 'XLE', 'name': 'エネルギー'},
            {'ticker': 'XLF', 'name': '金融'},
            {'ticker': 'XLV', 'name': 'ヘルスケア'},
            {'ticker': 'XLI', 'name': '資本財'},
            {'ticker': 'XLB', 'name': '素材'},
            {'ticker': 'XLRE', 'name': '不動産'},
            {'ticker': 'XLU', 'name': '公益事業'},
        ],
        'subsectors': [
            {'ticker': 'SMH', 'name': '半導体'},
            {'ticker': 'IGV', 'name': 'ソフトウェア'},
            {'ticker': 'XBI', 'name': 'バイオテク'},
            {'ticker': 'IHI', 'name': '医療機器'},
            {'ticker': 'IHE', 'name': '製薬'},
            {'ticker': 'KBE', 'name': '銀行'},
            {'ticker': 'ITA', 'name': '航空宇宙・防衛'},
            {'ticker': 'XOP', 'name': '石油・ガス探査'},
            {'ticker': 'TAN', 'name': '太陽光'},
            {'ticker': 'GDX', 'name': '金鉱株'},
            {'ticker': 'XRT', 'name': '小売'},
            {'ticker': 'XHB', 'name': '住宅建設'},
        ],
        'proxies': [
            {'id': 'QQQ', 'name': 'Nasdaq100 (QQQ)', 'yfSymbol': 'QQQ'},
            {'id': 'FANG+', 'name': 'FANG+ (316A.T・円建て)', 'yfSymbol': '316A.T', 'calendarAlign': True},
            {'id': 'MEGA10', 'name': 'メガ10 (均等保有近似)', 'components': ['LLY', 'MA', 'V', 'META', 'MSFT', 'AMZN', 'AVGO', 'MU', 'GOOGL', 'NVDA']},
            {'id': 'ACWI', 'name': 'オルカン代理 (ACWI)', 'yfSymbol': 'ACWI'},
        ],
    },
    'tickers': tickers,
}

OUT_PATH.write_text(json.dumps(master, ensure_ascii=False, indent=2), encoding='utf-8')
print(f'Successfully wrote integrated {OUT_PATH} ({len(tickers)} tickers with resilience & tier)')
