"""
目的：Project 2「純總經戰情情報雷達」每日自動化收集與 AI 守門員程式 (v2)
用途：
1. 讀取 macro_status.json 掌握 1+7 圖表狀態。
2. 精準將經濟行事曆時間轉為台灣時間 (UTC+8)，避免 AI 換算時差。
3. 為路透社與 MoneyDJ 新聞建立編號索引，供「彈窗內閱讀」展開真實原文連結與數據依據。
4. 寫入 macro_intel.json（含近 90 天不重複歷史實證日誌）。
"""

import json
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus
import requests
from bs4 import BeautifulSoup

TW_TZ = timezone(timedelta(hours=8))
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
INTEL_FILE = "macro_intel.json"
STATUS_FILE = "macro_status.json"
HISTORY_DAYS = 90

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}
TIMEOUT = 15


def first_text(parent, tags):
    for tag in tags:
        el = parent.find(tag)
        if el is not None and el.text:
            return el.text.strip()
    return ""


def load_macro_status():
    if not os.path.exists(STATUS_FILE):
        return {}
    try:
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            st = json.load(f)
        return {
            "us_close_date": st.get("us_close_date"),
            "label_tw": st.get("label_tw"),
            "crisis_note": st.get("crisis_note"),
            "active_pipes": st.get("active_pipes", []),
            "metrics": st.get("metrics", {}),
        }
    except Exception as e:
        print(f"[警告] 讀取 {STATUS_FILE} 失敗: {e}")
        return {}


def fetch_rss_items(url, prefix, source_index, limit=15):
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        if resp.status_code != 200:
            return []
        root = ET.fromstring(resp.content)
        items = root.findall(".//item") or root.findall(".//{http://purl.org/rss/1.0/}item")
        date_tags = ["pubDate", "published", "updated", "{http://purl.org/dc/elements/1.1/}date"]
        results = []
        for idx, item in enumerate(items[:limit], 1):
            title = first_text(item, ["title", "{http://purl.org/rss/1.0/}title"])
            dt = first_text(item, date_tags)
            link = first_text(item, ["link", "{http://purl.org/rss/1.0/}link"])
            if not link:
                link_el = item.find("{http://www.w3.org/2005/Atom}link")
                if link_el is not None:
                    link = link_el.attrib.get("href", "")
            if title:
                sid = f"{prefix}{idx}"
                source_index[sid] = {"title": title, "url": link, "date": dt}
                results.append(f"[{sid}] ({dt}) {title}")
        return results
    except Exception as e:
        print(f"[警告] RSS 抓取異常 ({url}): {e}")
        return []


def fetch_moneydj(source_index, limit=25):
    url = "https://www.moneydj.com/KMDJ/News/NewsRealList.aspx?a=MB020000"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=TIMEOUT)
        resp.encoding = resp.apparent_encoding or "utf-8"
        soup = BeautifulSoup(resp.text, "html.parser")
        results = []
        idx = 1
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "newsviewer.aspx" in href.lower():
                txt = a.get_text(strip=True)
                if len(txt) >= 10:
                    full_url = href if href.startswith("http") else f"https://www.moneydj.com{href}"
                    sid = f"M{idx}"
                    source_index[sid] = {"title": txt, "url": full_url, "date": "MoneyDJ 國際財經"}
                    results.append(f"[{sid}] {txt}")
                    idx += 1
                    if idx > limit:
                        break
        return results
    except Exception as e:
        print(f"[警告] MoneyDJ 抓取異常: {e}")
        return []


def fetch_tga_extreme():
    """僅當單日 TGA 變動達 ±30B 美元以上才回報極端事件"""
    url = (
        "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
        "v1/accounting/dts/operating_cash_balance?sort=-record_date&page[size]=12"
    )
    try:
        data = requests.get(url, headers=HEADERS, timeout=TIMEOUT).json().get("data", [])
        closing = [r for r in data if "Closing Balance" in (r.get("account_type") or "")]
        if len(closing) >= 2:
            latest, prev = closing[0], closing[1]
            v1 = float(latest["open_today_bal"])
            v0 = float(prev["open_today_bal"])
            diff_b = (v1 - v0) / 1000.0
            if abs(diff_b) >= 30.0:
                return (
                    f"⚠️ TGA 極端抽放水 ({latest['record_date']}): 餘額 {v1/1000:.1f}B 美元 | "
                    f"單日大幅變動 {diff_b:+.2f}B 美元"
                )
            return None
    except Exception as e:
        print(f"[警告] TGA API 異常: {e}")
    return None


def fetch_markets_and_anomalies(source_index):
    """抓取六大股市(日/韓/港/陸/美/費半)與商品溫度計，跌破 -2.5% 自動觸發路透社追因"""
    equity_targets = [
        ("日股 日經225", "^N225", "Nikkei OR Japan stocks", "C_JP"),
        ("韓股 KOSPI", "^KS11", "KOSPI OR South Korea stocks", "C_KR"),
        ("香港恆生", "^HSI", "Hang Seng OR Hong Kong stocks", "C_HK"),
        ("陸股 上證", "000001.SS", "China stocks OR Shanghai Composite", "C_CN"),
        ("美股 標普500", "^GSPC", "S&P 500 OR Wall Street", "C_US"),
        ("費城半導體", "^SOX", "Philadelphia Semiconductor OR chip stocks", "C_SOX"),
    ]
    commodity_daily = [("WTI 原油", "CL=F"), ("紐約期銅", "HG=F"), ("黃金期貨", "GC=F")]
    trend_targets = [("CRB 代理(DBC商品ETF)", "^TRCCRB"), ("BDI 代理(BDRY航運ETF)", "BDRY")]

    market_lines = []
    crash_investigations = {}

    for name, sym, search_kw, prefix in equity_targets:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=7d&interval=1d"
            res = requests.get(url, headers=HEADERS, timeout=TIMEOUT).json()["chart"]["result"][0]
            valid = [(t, c) for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]) if c is not None]
            if len(valid) >= 2:
                t_last, c_last = valid[-1]
                _, c_prev = valid[-2]
                dt_str = datetime.fromtimestamp(t_last, tz=timezone.utc).strftime("%Y-%m-%d")
                pct = (c_last - c_prev) / c_prev * 100
                if pct <= -2.5:
                    market_lines.append(f"🚨 {name} ({dt_str}): {c_last:.2f} | 單日重挫 {pct:+.2f}% [觸發極端追因]")
                    rss_q = quote_plus(f"site:reuters.com ({search_kw}) when:2d")
                    crash_news = fetch_rss_items(
                        f"https://news.google.com/rss/search?q={rss_q}&hl=en-US&gl=US&ceid=US:en",
                        prefix,
                        source_index,
                        limit=5,
                    )
                    crash_investigations[name] = crash_news
                elif abs(pct) >= 2.5:
                    market_lines.append(f"⚠️ {name} ({dt_str}): {c_last:.2f} | 單日大漲 {pct:+.2f}%")
                else:
                    market_lines.append(f"{name} ({dt_str}): {c_last:.2f} | 單日 {pct:+.2f}% (常態波動)")
        except Exception as e:
            print(f"[警告] {name} 抓取失敗: {e}")

    for name, sym in commodity_daily:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=7d&interval=1d"
            res = requests.get(url, headers=HEADERS, timeout=TIMEOUT).json()["chart"]["result"][0]
            valid = [(t, c) for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]) if c is not None]
            if len(valid) >= 2:
                t_last, c_last = valid[-1]
                _, c_prev = valid[-2]
                dt_str = datetime.fromtimestamp(t_last, tz=timezone.utc).strftime("%Y-%m-%d")
                pct = (c_last - c_prev) / c_prev * 100
                flag = " ⚠️[極端異動]" if abs(pct) >= 2.5 else ""
                market_lines.append(f"{name} ({dt_str}): {c_last:.2f} | 單日 {pct:+.2f}%{flag}")
        except Exception as e:
            print(f"[警告] {name} 抓取失敗: {e}")

    for name, sym in trend_targets:
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range=1y&interval=1d"
            res = requests.get(url, headers=HEADERS, timeout=TIMEOUT).json()["chart"]["result"][0]
            closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
            if len(closes) >= 20:
                c_now, c_1y, c_6m = closes[-1], closes[0], closes[len(closes) // 2]
                pct_6m = (c_now - c_6m) / c_6m * 100
                pct_1y = (c_now - c_1y) / c_1y * 100
                flag = " 🔥[長週期通膨波段警戒]" if (pct_6m >= 45 or pct_1y >= 80) else ""
                market_lines.append(f"{name}: 半年 {pct_6m:+.1f}% | 一年 {pct_1y:+.1f}%{flag}")
        except Exception as e:
            print(f"[警告] {name} 抓取失敗: {e}")

    return market_lines, crash_investigations


def fetch_calendar_events():
    """抓取美日 High 等級行事曆並精準轉換為台灣時間 (UTC+8)"""
    url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    try:
        events = requests.get(url, headers=HEADERS, timeout=TIMEOUT).json()
        out = []
        for e in events:
            if e.get("country") in ("USD", "JPY") and e.get("impact") == "High":
                raw_dt = e.get("date", "")
                tw_dt_str = raw_dt
                try:
                    dt_obj = datetime.fromisoformat(raw_dt)
                    tw_dt_str = dt_obj.astimezone(TW_TZ).strftime("%m/%d %H:%M TW")
                except Exception:
                    pass
                out.append(
                    f"[{tw_dt_str}] {e.get('country')} | {e.get('title')} "
                    f"(預期: {e.get('forecast') or '-'} / 前值: {e.get('previous') or '-'})"
                )
        return out
    except Exception as e:
        print(f"[警告] 經濟行事曆異常: {e}")
        return []


def call_gemini_filter(raw_payload):
    if not GEMINI_API_KEY:
        raise RuntimeError("環境變數 GEMINI_API_KEY 未設定")

    candidates = [
        "gemini-flash-lite-latest",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.7-flash",
        "gemini-flash-latest",
        "gemini-3.5-flash",
    ]

    prompt = f"""
你是「Project 2 純總經戰情室」的嚴格守門員。使用者監控「1 主圖(費半+台股) + 7 副圖」：
副圖編號對照（jump_to_chart）：
1 = 日圓5日急升(-1.8%警報，BOJ升息/財務省干預/套息平倉)
2 = 美債10Y 10日跳升(+25bp警報，殖利率/長債拍賣/通膨預期)
3 = 企業信用 HYG/IEF(0%警報，垃圾債違約/利差擴大)
4 = 銀行隔夜拆款 SOFR-DFF(+6bp警報，銀行流動性荒/季底效應)
5 = 美元淨流動性 4週變化(0B警報，TGA吸水/QT縮表)
6 = 10Y-3M 公債利差(0%解倒掛衰退警報)
7 = WTI 原油價格(通膨傳導/OPEC+/中東實質供給衝擊)

【嚴格過濾鐵律】
1. 絕對排除：個股花邊、分析師猜漲跌、日常小幅波動、無實質傳導機制的口水新聞。若某天完全沒大事，modal_items 可以回傳空陣列 []，狀態設為 GREEN！
2. 只保留 4 類高純度情報：
   (A) 未來 48~72 小時美日 High 等級經濟行事曆倒數預告（行事曆時間已轉換為台灣時間 TW，請直接沿用該時間放進 countdown_events，不要自行加減小時）。
   (B) 極端異常波動 / 跨市場黑天鵝（例如日/韓/港/陸/美/費半單日大跌 <= -2.5%，請結合 crash_investigations 說明原因）。
   (C) 實質政策或流動性機制轉折（Fed/BOJ 利率與立場轉變、TGA 單日變動 >= ±30B 才報、美債拍賣冷熱、美國實質關稅法案、或是 macro_status 顯示今日已有副圖水管觸發紅線且有對應新聞）。
   (D) CRB/BDI 只看半年(+45%以上)至一年(+80%以上)大波段通膨訊號，單日小波動一律忽略。
3. 請翻譯並濃縮為簡潔繁體中文，指定 jump_to_chart (1~7 整數；若屬於跨市場黑天鵝、銅金CRB/BDI或美國政經則填 null)。
4. 針對每一則 modal_items，請務必：
   - 附上 1~2 條更具體的補充依據或數據觀察 `detail_points`（供使用者點擊「彈窗內閱讀」展開細讀）。
   - 附上參考的原始新聞編號 `source_ids`（例如 ["R1", "M3", "C_KR1"]，只填寫確實有關聯的編號，不可捏造）。

請輸出純 JSON：
{{
  "alert_card": {{
    "status": "GREEN 或 YELLOW 或 RED",
    "headline": "頂部警示卡一句話總結（平靜時寫：總經與市場情緒平穩，暫無極端異象）",
    "countdown_events": ["12/15 21:30 TW 美國 Core PPI", "12/17 11:00 TW 日銀利率決策"]
  }},
  "modal_items": [
    {{
      "tag": "極端異動 / 政策轉折 / 流動性 / 黑天鵝 / 通膨溫度計",
      "title_zh": "精簡標題",
      "summary_zh": "一句話事實摘要＋對曲線的實質傳導影響",
      "detail_points": ["補充具體數據點或市場背景說明 1", "補充觀察重點 2"],
      "source_ids": ["R1", "M2"],
      "jump_to_chart": 1
    }}
  ]
}}

今日原始戰情資料：
{json.dumps(raw_payload, ensure_ascii=False, indent=2)}
"""

    for model in candidates:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={GEMINI_API_KEY}"
        body = {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1, "responseMimeType": "application/json"},
        }
        try:
            resp = requests.post(url, json=body, timeout=90)
            if resp.status_code == 200:
                print(f"[成功] Gemini 模型: {model}")
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                return json.loads(text)
            print(f"[警告] {model} HTTP {resp.status_code}，切換備援...")
        except requests.exceptions.RequestException as e:
            print(f"[警告] {model} 連線異常 ({type(e).__name__})，切換備援...")

    raise RuntimeError("所有候選 Gemini 模型皆呼叫失敗")


def enrich_and_save_intel(ai_result, source_index, now_tw):
    today_str = now_tw.strftime("%Y-%m-%d")
    updated_str = now_tw.strftime("%Y-%m-%d %H:%M")

    existing_history = []
    if os.path.exists(INTEL_FILE):
        try:
            with open(INTEL_FILE, "r", encoding="utf-8") as f:
                old_data = json.load(f)
            existing_history = old_data.get("history", [])
        except Exception:
            existing_history = []

    card = ai_result.get("alert_card", {})
    raw_items = ai_result.get("modal_items", [])

    # 將 Gemini 回傳的 source_ids 還原為真實的原文標題與網址
    enriched_items = []
    for it in raw_items:
        sources = []
        for sid in it.get("source_ids", []) or []:
            if sid in source_index:
                sources.append(source_index[sid])
        enriched_items.append({
            "tag": it.get("tag", "總經情報"),
            "title_zh": it.get("title_zh", ""),
            "summary_zh": it.get("summary_zh", ""),
            "detail_points": it.get("detail_points", []),
            "sources": sources,
            "jump_to_chart": it.get("jump_to_chart"),
        })

    today_record = {
        "date": today_str,
        "updated_tw": updated_str,
        "status": card.get("status", "GREEN"),
        "headline": card.get("headline", "今日無異常情報"),
        "countdown_events": card.get("countdown_events", []),
        "items": enriched_items,
    }

    cutoff_str = (now_tw - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    filtered_history = [
        h for h in existing_history
        if h.get("date") != today_str and h.get("date", "") >= cutoff_str
    ]
    new_history = [today_record] + filtered_history
    new_history.sort(key=lambda x: x.get("date", ""), reverse=True)

    output = {
        "updated_tw": updated_str,
        "today_date": today_str,
        "alert_card": card,
        "modal_items": enriched_items,
        "history": new_history,
    }

    with open(INTEL_FILE, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"[完成] 已更新 {INTEL_FILE} (今日 {len(enriched_items)} 則情報，歷史累積 {len(new_history)} 天)")


def main():
    now_tw = datetime.now(TW_TZ)
    print(f"開始執行情報雷達 ({now_tw.strftime('%Y-%m-%d %H:%M')} TW)...")

    source_index = {}
    market_lines, crash_investigations = fetch_markets_and_anomalies(source_index)
    payload = {
        "today_tw": now_tw.strftime("%Y-%m-%d %H:%M TW"),
        "macro_radar_status": load_macro_status(),
        "tga_extreme_alert": fetch_tga_extreme(),
        "markets_and_thermometers": market_lines,
        "crash_investigations": crash_investigations,
        "upcoming_high_calendar": fetch_calendar_events(),
        "fed_official_rss": fetch_rss_items("https://www.federalreserve.gov/feeds/press_monetary.xml", "F", source_index, 5),
        "boj_official_rss": fetch_rss_items("https://www.boj.or.jp/en/rss/whatsnew.xml", "B", source_index, 8),
        "reuters_macro_rss": fetch_rss_items(
            "https://news.google.com/rss/search?q=site:reuters.com+(Fed+OR+BOJ+OR+Treasury+OR+crude+oil+OR+BDI+OR+CRB)+when:2d&hl=en-US&gl=US&ceid=US:en",
            "R",
            source_index,
            25,
        ),
        "moneydj_intl": fetch_moneydj(source_index, 25),
    }

    ai_result = call_gemini_filter(payload)
    enrich_and_save_intel(ai_result, source_index, now_tw)


if __name__ == "__main__":
    main()
