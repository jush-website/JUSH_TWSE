"""個股籌碼（三大法人買賣超、融資融券）的官方資料退路。

FinMind 沒有 token 時用的是共用 IP 的匿名額度，一個小時幾百次很快就用完；
用完之後 SDK 回空表或丟例外，個股頁的「籌碼分析」就整頁顯示「此標的目前無
相關籌碼資料」。這裡改從證交所 / 櫃買中心的「全市場日報表」補資料：

- 一天一份檔案就涵蓋所有股票，所以每個交易日每種報表只要抓一次，
  抓到的結果存到磁碟（config.CACHE_DIR/official_chips），之後任何股票都直接讀。
- 證交所約每 5 秒 3 次以上會暫時封鎖 IP，所以對同一個主機的請求之間刻意間隔，
  並限制單次查詢最多打幾次網路；不足的天數之後的查詢或每日同步會補上。

輸出欄位刻意對齊 FinMind，前端 analyzer.js 不必知道資料來自哪裡：
- 三大法人：{date, stock_id, name, buy, sell}，name 用 FinMind 的英文代號，單位「股」
- 融資融券：{date, stock_id, MarginPurchaseTodayBalance, ShortSaleTodayBalance}，單位「張」
"""
import json
import os
import threading
import time
from datetime import datetime, timedelta

import pytz
import requests

from src.backend import config

TZ = pytz.timezone("Asia/Taipei")
_UA = {"User-Agent": "Mozilla/5.0"}


def _num(v):
    try:
        s = str(v).replace(",", "").strip()
        if s in ("", "-", "--"):
            return 0
        return int(float(s))
    except (TypeError, ValueError):
        return 0


def _tables(payload):
    """證交所 / 櫃買的新版 JSON 有兩種形狀：頂層 fields/data，或 tables[]。統一成 [(fields, data)]。"""
    if not isinstance(payload, dict):
        return []
    out = []
    if payload.get("fields") and payload.get("data") is not None:
        out.append((payload["fields"], payload["data"]))
    for t in payload.get("tables") or []:
        if isinstance(t, dict) and t.get("fields") and t.get("data"):
            out.append((t["fields"], t["data"]))
    return out


def _code_idx(fields):
    for i, f in enumerate(fields):
        if "代號" in str(f) or "代碼" in str(f):
            return i
    return None


# ---------- 三大法人 ----------

def _insti_group(field):
    """把欄位名歸類成 (法人, 動作)。動作只認買進 / 賣出，買賣超由兩者相減。"""
    f = str(field)
    if "合計" in f or "三大法人" in f:
        return None
    if "買進" in f:
        act = "buy"
    elif "賣出" in f:
        act = "sell"
    else:
        return None
    if "外資自營商" in f and "不含" not in f:
        who = "Foreign_Dealer_Self"
    elif "外資" in f or "外陸資" in f:
        # 櫃買另有「外資及陸資-買進股數」這種含外資自營商的合計欄，標成 total，後面避免重複加總
        who = "Foreign_Investor" if "不含" in f else "Foreign:total"
    elif "投信" in f:
        who = "Investment_Trust"
    elif "自營商" in f:
        # 自營商有「總計」與「自行買賣 / 避險」兩種拆法，各家欄位不同，後面再挑一種避免重複加總
        sub = "hedge" if "避險" in f else ("self" if "自行" in f else "total")
        who = f"Dealer:{sub}"
    else:
        return None
    return who, act


def parse_insti(payload):
    """全市場三大法人日報 → {stock_id: {name: [buy, sell]}}。沒資料回 {}。"""
    result = {}
    for fields, data in _tables(payload):
        ci = _code_idx(fields)
        if ci is None:
            continue
        groups = [(i, _insti_group(f)) for i, f in enumerate(fields)]
        groups = [(i, g) for i, g in groups if g]
        if not groups:
            continue
        has_dealer_total = any(g[0] == "Dealer:total" for _, g in groups)
        has_foreign_split = any(g[0] == "Foreign_Investor" for _, g in groups)
        for row in data:
            if not row or len(row) <= ci:
                continue
            sid = str(row[ci]).strip()
            if not sid:
                continue
            acc = {}
            for i, (who, act) in groups:
                if i >= len(row):
                    continue
                if who == "Foreign:total":
                    if has_foreign_split:
                        continue
                    who = "Foreign_Investor"
                elif who.startswith("Dealer:"):
                    sub = who.split(":")[1]
                    if has_dealer_total and sub != "total":
                        continue
                    who = "Dealer_self"
                pair = acc.setdefault(who, [0, 0])
                pair[0 if act == "buy" else 1] += _num(row[i])
            if acc:
                result[sid] = acc
    return result


# ---------- 融資融券 ----------

def parse_margin(payload):
    """全市場融資融券餘額 → {stock_id: [融資今日餘額, 融券今日餘額]}（張）。

    證交所 MI_MARGN 的欄位名重複（融資、融券各有一組「今日餘額」），按出現順序取：
    第一個是融資、第二個是融券。櫃買的欄位叫「資餘額」「券餘額」。"""
    result = {}
    for fields, data in _tables(payload):
        ci = _code_idx(fields)
        if ci is None:
            continue
        names = [str(f) for f in fields]
        today_idx = [i for i, f in enumerate(names) if "今日餘額" in f]
        if len(today_idx) >= 2:
            mi, si = today_idx[0], today_idx[1]
        else:
            mi = next((i for i, f in enumerate(names) if "資餘額" in f and "前" not in f and "券" not in f), None)
            si = next((i for i, f in enumerate(names) if "券餘額" in f and "前" not in f), None)
            if mi is None or si is None:
                continue
        for row in data:
            if not row or len(row) <= max(ci, mi, si):
                continue
            sid = str(row[ci]).strip()
            if sid:
                result[sid] = [_num(row[mi]), _num(row[si])]
    return result


# ---------- 抓檔 + 磁碟快取 ----------

class OfficialChipSource:
    def __init__(self, cache_dir=None):
        self.cache_dir = cache_dir or os.path.join(config.CACHE_DIR, "official_chips")
        os.makedirs(self.cache_dir, exist_ok=True)
        self._mem = {}
        self._lock = threading.Lock()
        self._host_locks = {"twse": threading.Lock(), "tpex": threading.Lock()}
        self._host_last = {"twse": 0.0, "tpex": 0.0}

    @staticmethod
    def _request(kind, market, day):
        ymd = day.strftime("%Y%m%d")
        roc = day.strftime("%Y/%m/%d")
        if market == "twse":
            if kind == "insti":
                return "https://www.twse.com.tw/rwd/zh/fund/T86", {"date": ymd, "selectType": "ALLBUT0999", "response": "json"}
            return "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN", {"date": ymd, "selectType": "ALL", "response": "json"}
        if kind == "insti":
            return "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade", {"type": "Daily", "sect": "EW", "date": roc, "response": "json"}
        return "https://www.tpex.org.tw/www/zh-tw/margin/balance", {"date": roc, "response": "json"}

    def _path(self, kind, market, day):
        return os.path.join(self.cache_dir, f"{kind}_{market}_{day.strftime('%Y%m%d')}.json")

    def _load_cached(self, kind, market, day):
        key = (kind, market, day)
        with self._lock:
            if key in self._mem:
                return self._mem[key]
        p = self._path(kind, market, day)
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    data = json.load(f)
                with self._lock:
                    self._mem[key] = data
                return data
            except Exception:
                pass
        return None

    def _fetch(self, kind, market, day):
        """打一次網路。回傳解析後的 dict（可能是 {} 代表當天沒資料）；網路失敗回 None。"""
        url, params = self._request(kind, market, day)
        with self._host_locks[market]:
            wait = 1.7 - (time.time() - self._host_last[market])
            if wait > 0:
                time.sleep(wait)
            try:
                res = requests.get(url, params=params, headers=_UA, timeout=10)
                payload = res.json() if res.ok else None
            except Exception as e:
                print(f"[籌碼退路] {market} {kind} {day} 抓取失敗: {e}")
                payload = None
            finally:
                self._host_last[market] = time.time()
        if payload is None:
            return None
        parsed = parse_insti(payload) if kind == "insti" else parse_margin(payload)
        # 當天的報表要到盤後才發佈（法人約 16:30、融資券約 21:00），
        # 今天抓到空的不寫快取，晚點再試；過去的日子空的代表休市，記下來不再重抓。
        today = datetime.now(TZ).date()
        if parsed or day < today:
            try:
                with open(self._path(kind, market, day), "w", encoding="utf-8") as f:
                    json.dump(parsed, f, ensure_ascii=False)
            except Exception as e:
                print(f"[籌碼退路] 寫入快取失敗: {e}")
            with self._lock:
                self._mem[(kind, market, day)] = parsed
        return parsed

    def _day_table(self, kind, market, day, budget):
        data = self._load_cached(kind, market, day)
        if data is not None:
            return data
        if budget[0] <= 0:
            return None
        budget[0] -= 1
        return self._fetch(kind, market, day)

    @staticmethod
    def _recent_trading_days(lookback_days):
        day = datetime.now(TZ).date()
        end = day - timedelta(days=lookback_days)
        while day > end:
            if day.weekday() < 5 and day.strftime("%Y-%m-%d") not in config.TW_HOLIDAYS_2026:
                yield day
            day -= timedelta(days=1)

    def _collect(self, kind, stock_id, max_days, max_network, lookback_days=120):
        """由近到遠收集某檔股票的每日資料，回傳 [(day, value)]。"""
        sid = str(stock_id)
        budget = [max_network]
        out = []
        market = None  # 第一次找到這檔在哪個市場之後就固定，不必兩邊都抓
        for day in self._recent_trading_days(lookback_days):
            if len(out) >= max_days:
                break
            # 有快取的日子只是讀檔；沒快取又沒網路額度的日子直接跳過
            for m in ([market] if market else ["twse", "tpex"]):
                table = self._day_table(kind, m, day, budget)
                if table and sid in table:
                    market = m
                    out.append((day, table[sid]))
                    break
        return out

    def get_chip_rows(self, stock_id, max_days=60, max_network=6):
        rows = []
        for day, acc in self._collect("insti", stock_id, max_days, max_network):
            d = day.strftime("%Y-%m-%d")
            for name, (buy, sell) in acc.items():
                rows.append({"date": d, "stock_id": str(stock_id), "name": name, "buy": buy, "sell": sell})
        rows.sort(key=lambda r: r["date"])
        return rows

    def get_margin_rows(self, stock_id, max_days=60, max_network=6):
        rows = []
        for day, (mb, sb) in self._collect("margin", stock_id, max_days, max_network):
            rows.append({
                "date": day.strftime("%Y-%m-%d"), "stock_id": str(stock_id),
                "MarginPurchaseTodayBalance": mb, "ShortSaleTodayBalance": sb,
            })
        rows.sort(key=lambda r: r["date"])
        return rows

    def warm(self, days=5):
        """每日同步用：把最近幾個交易日的四份全市場報表抓進磁碟快取。
        已經有快取的日子不會再打網路，所以每天實際只會抓新的那一天。"""
        fetched = 0
        for day in self._recent_trading_days(days * 2):
            for kind in ("insti", "margin"):
                for market in ("twse", "tpex"):
                    if self._load_cached(kind, market, day) is None:
                        if self._fetch(kind, market, day) is not None:
                            fetched += 1
            days -= 1
            if days <= 0:
                break
        return fetched
