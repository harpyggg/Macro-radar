"""
目的：Project 2 第三層「全球市場趨勢、商品溫度計與恐慌指標」資料更新程式
用途：
1. 抓取 14 檔固定標的 (6 股市 + 4 商品含 ^TRCCRB/BDRY + 4 宏觀風險含 ^MOVE) 之近 2 年日線。
2. 順便抓取 4 檔預設領頭羊個股 (NVDA/ASML/TSM/8035.T) 作為未綁定 Worker 時的備援顯示。
3. 計算 60 日均線 (60MA)、單日漲跌幅與距季線偏離率，輸出至 macro_markets.json。
"""

import json
from datetime import datetime, timedelta, timezone
import requests

TW_TZ = timezone(timedelta(hours=8))
OUTPUT_FILE = "macro_markets.json"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}
TIMEOUT = 15

FIXED_SPECS = [
    # D 類：全球股市指標 (6)
    {"id": "sp500", "group": "D", "label": "S&P 500 指數", "symbol": "^GSPC", "color": "#38bdf8", "decimals": 1},
    {"id": "nasdaq", "group": "D", "label": "納斯達克指數", "symbol": "^IXIC", "color": "#60a5fa", "decimals": 1},
    {"id": "russell2000", "group": "D", "label": "羅素 2000（景氣先行指標）", "symbol": "^RUT", "color": "#a78bfa", "decimals": 1},
    {"id": "nikkei225", "group": "D", "label": "日經 225 指數", "symbol": "^N225", "color": "#f472b6", "decimals": 0},
    {"id": "kospi", "group": "D", "label": "韓國 KOSPI 指數", "symbol": "^KS11", "color": "#fb7185", "decimals": 1},
    {"id": "dax", "group": "D", "label": "德國 DAX 指數（歐股代表）", "symbol": "^GDAXI", "color": "#818cf8", "decimals": 0},
    # E 類：商品與通膨溫度計 (4)
    {"id": "gold", "group": "E", "label": "黃金期貨 (Gold)", "symbol": "GC=F", "color": "#facc15", "decimals": 1},
    {"id": "copper", "group": "E", "label": "紐約期銅 (Copper)", "symbol": "HG=F", "color": "#fb923c", "decimals": 2},
    {"id": "crb", "group": "E", "label": "CRB 原物料原指數", "symbol": "^TRCCRB", "color": "#34d399", "decimals": 2},
    {"id": "bdi", "group": "E", "label": "BDI 乾散貨代理 (BDRY)", "symbol": "BDRY", "color": "#2dd4bf", "decimals": 2},
    # F 類：美元流動性與市場恐慌 (4)
    {"id": "dxy", "group": "F", "label": "美元指數 (DXY)", "symbol": "DX-Y.NYB", "color": "#4ade80", "decimals": 2},
    {"id": "btc", "group": "F", "label": "比特幣 (BTC 風險情緒)", "symbol": "BTC-USD", "color": "#f59e0b", "decimals": 0},
    {"id": "us10y_trend", "group": "F", "label": "美國 10 年期公債殖利率", "symbol": "^TNX", "color": "#ef4444", "decimals": 2, "invert_alert": True},
    {"id": "move", "group": "F", "label": "美債恐慌指數 (MOVE)", "symbol": "^MOVE", "color": "#e879f9", "decimals": 2, "invert_alert": True},
]

DEFAULT_STOCKS = ["NVDA", "ASML", "TSM", "8035.T"]


def fetch_yahoo_series(symbol):
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{symbol}?range=2y&interval=1d"
        try:
            resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
            if resp.status_code != 200:
                continue
            result = resp.json().get("chart", {}).get("result")
            if not result:
                continue
            meta = result[0].get("meta", {})
            ts_list = result[0].get("timestamp", [])
            raw_closes = result[0]["indicators"]["quote"][0].get("close", [])
            dates, closes = [], []
            for t, c in zip(ts_list, raw_closes):
                if c is not None:
                    dates.append(datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d"))
                    closes.append(round(float(c), 4))
            if len(closes) < 2:
                continue

            ma60 = [
                round(sum(closes[i - 59 : i + 1]) / 60.0, 4) if i >= 59 else None
                for i in range(len(closes))
            ]
            last_c = closes[-1]
            prev_c = closes[-2]
            chg_1d = round((last_c - prev_c) / prev_c * 100.0, 2) if prev_c else 0.0
            last_ma60 = ma60[-1]
            vs_ma60 = round((last_c - last_ma60) / last_ma60 * 100.0, 2) if last_ma60 else None

            return {
                "symbol": meta.get("symbol", symbol),
                "name": meta.get("shortName") or meta.get("longName") or symbol,
                "currency": meta.get("currency", ""),
                "last_date": dates[-1],
                "last_close": last_c,
                "chg_1d_pct": chg_1d,
                "last_ma60": last_ma60,
                "vs_ma60_pct": vs_ma60,
                "dates": dates,
                "closes": closes,
                "ma60": ma60,
            }
        except Exception as e:
            print(f"[警告] {symbol} ({host}) 失敗: {e}")
    return None


def main():
    now_tw = datetime.now(TW_TZ)
    print(f"開始更新全球趨勢與指標 ({now_tw.strftime('%Y-%m-%d %H:%M')} TW)...")

    fixed_items = []
    for spec in FIXED_SPECS:
        series = fetch_yahoo_series(spec["symbol"])
        if series:
            fixed_items.append({**spec, **series})
            print(f"  [成功] {spec['label']} ({spec['symbol']}): {series['last_close']} ({series['chg_1d_pct']:+.2f}%)")
        else:
            print(f"  [略過] {spec['label']} ({spec['symbol']}) 無資料")

    fallback_stocks = {}
    for sym in DEFAULT_STOCKS:
        series = fetch_yahoo_series(sym)
        if series:
            fallback_stocks[sym] = series
            print(f"  [備援個股] {sym}: {series['last_close']} ({series['chg_1d_pct']:+.2f}%)")

    payload = {
        "updated_tw": now_tw.strftime("%Y-%m-%d %H:%M"),
        "fixed_items": fixed_items,
        "default_stocks": DEFAULT_STOCKS,
        "fallback_stocks": fallback_stocks,
    }
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    print(f"[完成] 已寫入 {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
