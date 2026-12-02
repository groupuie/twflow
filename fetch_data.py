#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""台股資金流量追蹤系統 — 資料抓取管線
資料來源:
  - FinMind API(自選股深度資料、市場總計、指數、股票清單)
  - 證交所 TWSE 開放資料(全市場單日快照:T86 法人、MI_MARGN 融資券、MI_INDEX 行情、BFI82U 法人金額)
  - 櫃買 TPEX 開放資料(全市場單日快照:法人、融資券、行情)
  - 集保 TDCC 股權分散表(週資料)
用法:
  python3 fetch_data.py --backfill   # 首次回補
  python3 fetch_data.py --update     # 每日增量更新(輸出 SUMMARY JSON)
"""
import argparse, csv, datetime as dt, io, json, os, re, sqlite3, sys, threading, time
import urllib.request, urllib.parse, urllib.error
from zoneinfo import ZoneInfo

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "data", "funds.db")
CONFIG = json.load(open(os.path.join(BASE_DIR, "config.json"), encoding="utf-8"))
TPE = ZoneInfo("Asia/Taipei")

def _load_token():
    # 1) 本機 .env(開發用,不進 repo)
    p = os.path.join(BASE_DIR, ".env")
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            for line in f:
                if line.startswith("FINMIND_TOKEN="):
                    return line.strip().split("=", 1)[1].strip()
    # 2) repo 內 token 檔(CI 用):優先於環境變數,避免設錯的 secret 蓋掉正確值
    tf = os.path.join(BASE_DIR, "finmind_token.txt")
    if os.path.exists(tf):
        t = open(tf, encoding="utf-8").read().strip()
        if t:
            return t
    # 3) 環境變數 / GitHub secret
    env = os.environ.get("FINMIND_TOKEN")
    if env:
        return env.strip()
    raise RuntimeError("FINMIND_TOKEN 未設定(.env / finmind_token.txt / 環境變數皆無)")

TOKEN = _load_token()
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
      "Accept": "application/json, text/plain, */*"}
SID_RE = re.compile(r"\d{4,6}[A-Z]?$")   # 含 00631L/00632R/00679B 等字尾代號 ETF

# ---------------------------------------------------------------- HTTP helpers
_domain_lock = {}
_domain_last = {}

def _throttle(domain, gap):
    lock = _domain_lock.setdefault(domain, threading.Lock())
    with lock:
        last = _domain_last.get(domain, 0.0)
        wait = last + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        _domain_last[domain] = time.time()

_NET = {"twse_fail": 0}      # 本次執行中 www.twse.com.tw 連線失敗的次數(雲端機房的 IP 偶爾會被證交所直接斷線)

class RateLimited(RuntimeError):
    """FinMind 額度用盡(402/429)或本地記帳已達保留上限 → 本次執行不再呼叫 FinMind。"""

def http_json(url, headers=None, tries=3, timeout=75, gap=1.0, limit_raise=False):
    domain = urllib.parse.urlparse(url).netloc
    h = dict(UA)
    if headers:
        h.update(headers)
    err = None
    for i in range(tries):
        _throttle(domain, gap)
        try:
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            body = b""
            try:
                body = e.read()
            except Exception:
                pass
            if e.code in (402, 429):   # rate limit
                if limit_raise:        # FinMind:交給 fm() 的斷路器決定,不在這裡傻等
                    raise RateLimited(f"HTTP {e.code} {body[:80]!r}")
                log(f"  rate-limited ({e.code}), sleep 70s ...")
                time.sleep(70)
                err = e
                continue
            err = RuntimeError(f"HTTP {e.code} {body[:150]!r}")
            time.sleep(4 * (i + 1))
        except Exception as e:
            err = e
            time.sleep(4 * (i + 1))
    raise RuntimeError(f"GET failed {url} -> {err}")

# ---------------------------------------------------------------- FinMind 額度管理
# register 等級 600 次/小時(以 token 計、滾動 60 分鐘)。
# 舊版遇 402 是「每次呼叫睡 70 秒 × 重試 3 次」:額度一用罄,整輪卡 40~55 分鐘、後面的個股全記成失敗
# (2026-08~11 的 CI 紀錄幾乎每個交易日都發生)。現在改成三道保險:
#   1. 記帳  :近 60 分鐘的呼叫數存進 DB meta(跨次執行延續),到保留上限就不再呼叫。
#   2. 對帳  :每次執行第一次呼叫前,先向 FinMind 查「本小時已用次數」(這個查詢不計額度),
#             別處用同一把 token 耗掉的額度(本機、其他工具)也會算進來。
#   3. 斷路器:向 FinMind 確認額度真的用完 → 本次執行不再打 FinMind;證交所/櫃買/期交所等其他來源照常,
#             沒抓到的下一輪(30 分後)自然續抓。帳上還有額度卻收到 402(共用出口 IP 被限流)只短暫重試,
#             單次執行累計被擋 60 次才停手。
FM_CAP_DEFAULT = int(CONFIG.get("finmind_hourly_cap", 560))
_FM = {"blocked": None, "n": 0, "win": None, "cap": FM_CAP_DEFAULT, "strikes": 0, "soft": 0, "synced": False}

def _fm_load():
    if _FM["win"] is not None:
        return
    _FM["win"] = {}
    try:
        c = sqlite3.connect(DB_PATH, timeout=60)
        r = c.execute("SELECT value FROM meta WHERE key='fm_window'").fetchone()
        c.close()
        if r and r[0]:
            _FM["win"] = {int(k): int(v) for k, v in json.loads(r[0]).items()}
    except Exception:
        pass

def fm_used():
    """近 60 分鐘已呼叫 FinMind 的次數(本地記帳)"""
    _fm_load()
    cut = int(time.time() // 60) - 60
    for k in [k for k in _FM["win"] if k <= cut]:
        del _FM["win"][k]
    return sum(_FM["win"].values())

def fm_save():
    if _FM["win"] is None:
        return
    try:
        c = sqlite3.connect(DB_PATH, timeout=60)
        c.execute("INSERT OR REPLACE INTO meta VALUES('fm_window', ?)", (json.dumps(_FM["win"]),))
        c.commit()
        c.close()
    except Exception:
        pass

def _fm_count():
    _fm_load()
    m = int(time.time() // 60)
    _FM["win"][m] = _FM["win"].get(m, 0) + 1
    _FM["n"] += 1
    if _FM["n"] % 25 == 0:
        fm_save()

def fm_quota():
    """向 FinMind 查本小時已用次數與上限(不計入額度);查不到回 (None, None)"""
    try:
        req = urllib.request.Request("https://api.web.finmindtrade.com/v2/user_info",
                                     headers=dict(UA, Authorization="Bearer " + TOKEN))
        with urllib.request.urlopen(req, timeout=20) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
        return j.get("user_count"), j.get("api_request_limit")
    except Exception:
        return None, None

def _fm_sync():
    """以 FinMind 回報的數字校正本地記帳,並依實際會員等級設定保留上限"""
    used, limit = fm_quota()
    if isinstance(limit, (int, float)) and limit > 0:
        _FM["cap"] = int(min(FM_CAP_DEFAULT, limit - 40)) if limit <= 600 else int(limit * 0.93)
    if isinstance(used, (int, float)):
        local = fm_used()
        if used > local:                       # 別處也在用同一把 token → 補記到現在這一分鐘(保守)
            m = int(time.time() // 60)
            _FM["win"][m] = _FM["win"].get(m, 0) + int(used - local)
    return used, limit

def _fm_trip(why):
    _FM["blocked"] = why
    log(f"FinMind 額度保護:{why} → 本次執行不再呼叫 FinMind(其他資料源照常),下一輪續抓")
    fm_save()
    raise RateLimited(why)

def fm(dataset, **params):
    """FinMind v4 data API(含額度記帳與斷路器,說明見上)"""
    if _FM["blocked"]:
        raise RateLimited(_FM["blocked"])
    if not _FM["synced"]:
        _FM["synced"] = True
        _fm_sync()
    if fm_used() >= _FM["cap"]:
        _fm_trip(f"近 60 分鐘已用 {fm_used()} 次,達保留上限 {_FM['cap']}")
    q = {"dataset": dataset}
    q.update({k: v for k, v in params.items() if v is not None})
    url = "https://api.finmindtrade.com/api/v4/data?" + urllib.parse.urlencode(q)
    for attempt in range(3):
        _fm_count()
        try:
            body = http_json(url, headers={"Authorization": "Bearer " + TOKEN}, gap=0.35, limit_raise=True)
            _FM["strikes"] = 0
            return body.get("data") or []
        except RateLimited as e:
            _FM["strikes"] += 1
            _FM["soft"] += 1
            used, limit = _fm_sync()
            known = isinstance(used, (int, float)) and isinstance(limit, (int, float))
            if known and used >= limit - 5:
                _fm_trip(f"伺服器回報本小時已用 {int(used)}/{int(limit)}")
            # 走到這裡 = 帳上額度還有、卻被擋:是出口 IP 被限流(雲端主機共用 IP 會遇到),不是額度用完。
            # 查得到額度就只重試、不輕易跳閘;查不到額度(無從分辨)或被擋太多次,才停手等下一輪。
            if (not known and _FM["strikes"] >= 5) or _FM["soft"] >= 60:
                _fm_trip(f"連續被擋({e});帳上額度 {used}/{limit},研判為出口 IP 限流")
            time.sleep(2 + 3 * attempt)
    raise RuntimeError(f"FinMind {dataset} 連續 402,暫時略過這一筆")

def log(msg):
    print(f"[{dt.datetime.now(TPE).strftime('%H:%M:%S')}] {msg}", flush=True)

def num(s):
    """字串轉數值;'--'、'---'、''、'除息' 等 → None"""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    s = re.sub(r"<[^>]*>", "", str(s)).replace(",", "").replace("+", "").strip()
    if s in ("", "--", "---", "----", "N/A", "NA") or re.search(r"[一-鿿]", s):
        return None
    try:
        return float(s)
    except ValueError:
        return None

# ---------------------------------------------------------------- DB
SCHEMA = """
CREATE TABLE IF NOT EXISTS stock_info(stock_id TEXT PRIMARY KEY, name TEXT, industry TEXT, market TEXT);
CREATE TABLE IF NOT EXISTS index_daily(date TEXT, index_id TEXT, close REAL, spread REAL, volume REAL, amount REAL, PRIMARY KEY(date,index_id));
CREATE TABLE IF NOT EXISTS inst_total(date TEXT, name TEXT, buy REAL, sell REAL, PRIMARY KEY(date,name));
CREATE TABLE IF NOT EXISTS margin_total(date TEXT, item TEXT, today_bal REAL, yes_bal REAL, PRIMARY KEY(date,item));
CREATE TABLE IF NOT EXISTS watch_price(date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, spread REAL, volume REAL, amount REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS watch_inst(date TEXT, stock_id TEXT, foreign_net REAL, trust_net REAL, dealer_net REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS watch_margin(date TEXT, stock_id TEXT, margin_bal REAL, short_bal REAL, offset_ls REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS watch_foreign(date TEXT, stock_id TEXT, ratio REAL, shares REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS watch_sbl(date TEXT, stock_id TEXT, sbl_bal REAL, margin_short_bal REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS watch_daytrade(date TEXT, stock_id TEXT, dt_volume REAL, dt_buy REAL, dt_sell REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS mkt_daily(date TEXT, stock_id TEXT, market TEXT, name TEXT, close REAL, chg REAL, volume REAL, amount REAL,
  foreign_net REAL, trust_net REAL, dealer_net REAL, total_net REAL,
  margin_bal REAL, margin_prev REAL, short_bal REAL, short_prev REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS tdcc(date TEXT, stock_id TEXT, pct400 REAL, pct1000 REAL, holders REAL, total_shares REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS fx_daily(date TEXT PRIMARY KEY, cash_buy REAL, cash_sell REAL, spot_buy REAL, spot_sell REAL);
CREATE TABLE IF NOT EXISTS fut_daily(date TEXT, fid TEXT, contract TEXT, session TEXT, close REAL, spread_per REAL, volume REAL, oi REAL, PRIMARY KEY(date,fid,contract,session));
CREATE TABLE IF NOT EXISTS fut_inst(date TEXT, fid TEXT, inst TEXT, long_deal REAL, short_deal REAL, long_oi REAL, short_oi REAL, long_oi_amt REAL, short_oi_amt REAL, PRIMARY KEY(date,fid,inst));
CREATE TABLE IF NOT EXISTS fut_map(code TEXT PRIMARY KEY, stock_id TEXT, name TEXT, unit REAL);
CREATE TABLE IF NOT EXISTS stockfut_daily(date TEXT, code TEXT, stock_id TEXT, volume REAL, value REAL, close_near REAL, PRIMARY KEY(date,code));
CREATE TABLE IF NOT EXISTS market_stat(date TEXT, kind TEXT, amount REAL, PRIMARY KEY(date,kind));
CREATE TABLE IF NOT EXISTS etf_info(stock_id TEXT PRIMARY KEY, name TEXT, ftype TEXT, foreign_flag TEXT, index_name TEXT, upd TEXT);
-- ===== 籌碼駕駛艙長史表(chip_history_start 起,與 watch_* 分離,避免拖累既有頁面) =====
CREATE TABLE IF NOT EXISTS chip_price(date TEXT, stock_id TEXT, open REAL, high REAL, low REAL, close REAL, spread REAL, volume REAL, amount REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS chip_inst(date TEXT, stock_id TEXT, foreign_net REAL, fdealer_net REAL, trust_net REAL, dealer_self REAL, dealer_hedge REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS chip_margin(date TEXT, stock_id TEXT, margin_bal REAL, margin_buy REAL, margin_sell REAL, short_bal REAL, short_sell REAL, short_cover REAL, offset_ls REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS chip_foreign(date TEXT, stock_id TEXT, ratio REAL, shares REAL, issued REAL, remain_ratio REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS chip_sbl(date TEXT, stock_id TEXT, sbl_bal REAL, sbl_short REAL, sbl_return REAL, margin_short_bal REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS chip_daytrade(date TEXT, stock_id TEXT, dt_volume REAL, dt_buy REAL, dt_sell REAL, PRIMARY KEY(date,stock_id));
CREATE TABLE IF NOT EXISTS chip_event(date TEXT, stock_id TEXT, kind TEXT, before_price REAL, after_price REAL, cash REAL, note TEXT, PRIMARY KEY(date,stock_id,kind));
CREATE TABLE IF NOT EXISTS chip_adj(date TEXT, stock_id TEXT, adj_f REAL, vol_f REAL, PRIMARY KEY(date,stock_id));
"""

def db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)   # CI 全新 checkout 無 data/ 目錄時自動建立
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.executescript(SCHEMA)
    for mig in ("ALTER TABLE tdcc ADD COLUMN total_shares REAL",
                "ALTER TABLE fut_map ADD COLUMN unit REAL",
                "ALTER TABLE fut_inst ADD COLUMN long_deal_amt REAL",
                "ALTER TABLE fut_inst ADD COLUMN short_deal_amt REAL",
                "ALTER TABLE mkt_daily ADD COLUMN open REAL",
                "ALTER TABLE mkt_daily ADD COLUMN high REAL",
                "ALTER TABLE mkt_daily ADD COLUMN low REAL"):
        try:
            conn.execute(mig)
        except sqlite3.OperationalError:
            pass
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def upsert(conn, table, rows, cols):
    if not rows:
        return 0
    ph = ",".join("?" * len(cols))
    conn.executemany(f"INSERT OR REPLACE INTO {table}({','.join(cols)}) VALUES({ph})", rows)
    conn.commit()
    return len(rows)

# ---------------------------------------------------------------- FinMind fetchers
def fetch_stock_info(conn):
    rows = fm("TaiwanStockInfo")
    seen = {}
    for r in rows:
        sid = str(r.get("stock_id", "")).strip()
        if not SID_RE.fullmatch(sid):
            continue
        if sid not in seen:
            seen[sid] = (sid, r.get("stock_name"), r.get("industry_category"), r.get("type"))
    n = upsert(conn, "stock_info", list(seen.values()), ["stock_id", "name", "industry", "market"])
    log(f"stock_info: {n} 檔")

def fetch_etf_info(conn):
    """上市 ETF 的官方分類(證交所開放資料「基金基本資料彙總表」):基金類型、是否含國外成分股、標的指數。
    儀表板的「力道線」靠它判斷 1 元 ETF 買賣超代表幾元的台股部位
    (一般台股 ETF=1、台股正2=2、台股反1=−1、債券/海外/原物料=0)。
    新掛牌才會變,所以一天只抓一次;抓不到就沿用舊表(儀表板另有名稱規則備援)。回傳本次寫入檔數。"""
    import html as _html
    today = dt.datetime.now(TPE).date().isoformat()
    row = conn.execute("SELECT value FROM meta WHERE key='etf_info_date'").fetchone()
    if row and row[0] == today and conn.execute("SELECT 1 FROM etf_info LIMIT 1").fetchone():
        return 0
    j = http_json("https://openapi.twse.com.tw/v1/opendata/t187ap47_L", tries=2, timeout=60, gap=1.0)
    rows = []
    for x in j or []:
        sid = str(x.get("基金代號") or "").strip().upper()
        if not sid:
            continue
        rows.append((sid, _html.unescape(str(x.get("基金簡稱") or "").strip()),
                     str(x.get("基金類型") or "").strip(),
                     str(x.get("是否包含國外成分股") or "").strip(),
                     _html.unescape(str(x.get("標的指數/追蹤指數名稱") or "").strip()), today))
    if len(rows) < 50:                      # 正常約 280 檔;筆數太少=來源異常,不覆蓋舊表
        raise RuntimeError(f"基金基本資料筆數異常({len(rows)} 筆)")
    upsert(conn, "etf_info", rows, ["stock_id", "name", "ftype", "foreign_flag", "index_name", "upd"])
    conn.execute("INSERT OR REPLACE INTO meta VALUES('etf_info_date', ?)", (today,))
    conn.commit()
    log(f"ETF 官方分類更新:{len(rows)} 檔")
    return len(rows)

def fetch_indexes(conn, start):
    for idx in ("TAIEX", "TPEx"):
        rows = fm("TaiwanStockPrice", data_id=idx, start_date=start)
        data = [(r["date"], idx, r.get("close"), r.get("spread"), r.get("Trading_Volume"), r.get("Trading_money")) for r in rows]
        upsert(conn, "index_daily", data, ["date", "index_id", "close", "spread", "volume", "amount"])
        if idx == "TAIEX":      # 同一批資料順手鏡射進 chip_price(駕駛艙的指數疊加/超額動能用),省一次呼叫
            upsert(conn, "chip_price",
                   [(r["date"], idx, r.get("open"), r.get("max"), r.get("min"), r.get("close"),
                     r.get("spread"), r.get("Trading_Volume"), r.get("Trading_money")) for r in rows],
                   ["date", "stock_id", "open", "high", "low", "close", "spread", "volume", "amount"])
    log(f"index_daily 更新自 {start}")

def fetch_totals(conn, start):
    rows = fm("TaiwanStockTotalInstitutionalInvestors", start_date=start)
    data = [(r["date"], r["name"], r.get("buy"), r.get("sell")) for r in rows if r.get("name") != "total"]
    upsert(conn, "inst_total", data, ["date", "name", "buy", "sell"])
    rows = fm("TaiwanStockTotalMarginPurchaseShortSale", start_date=start)
    data = []
    for r in rows:
        tb, yb = r.get("TodayBalance"), r.get("YesBalance")
        if r["name"] == "MarginPurchaseMoney":   # FinMind 為「元」,統一存「仟元」(與證交所 MI_MARGN 一致)
            tb = tb / 1000 if tb is not None else None
            yb = yb / 1000 if yb is not None else None
        data.append((r["date"], r["name"], tb, yb))
    upsert(conn, "margin_total", data, ["date", "item", "today_bal", "yes_bal"])
    log(f"市場總計(法人金額/融資券)更新自 {start}")

# ================================================================ 個股六資料集(chip_* 長史)
# chip_* 是唯一向 FinMind 抓個股資料的地方(駕駛艙長史,chip_history_start 起)。
# 自選股總表用的 watch_*(D120 視窗)改由 chip_* 鏡射(mirror_watch_from_chip),不再各抓一次。
CHIP_START = CONFIG.get("chip_history_start", "2019-01-01")
CHIP_INDEX = "TAIEX"          # 加權指數也存進 chip_price,供超額動能/疊加線使用
_SPLIT_CACHE = {}             # TaiwanStockSplitPrice 全市場一次抓,per-run 快取

# 三大法人分類的官方口徑沿革(實測 2330):
#   ~2014-12  Foreign_Investor / Investment_Trust / Dealer          ← 自營商未拆自行·避險
#   2015-01~  Foreign_Investor / Investment_Trust / Dealer_self / Dealer_Hedging
#   2018-01~  再加 Foreign_Dealer_Self(此前外資自營商已含在 Foreign_Investor 內)
# 對策:legacy「Dealer」歸入 dealer_self,dealer_hedge 留 None(不是 0),
#       前端才分得出「當天沒有這個分類」與「當天淨額為零」。
#       外資合計一律用 f + (fd or 0);自營合計一律用 ds + (dh or 0),跨口徑都成立。
_INST_KEY = {"Foreign_Investor": "f", "Foreign_Dealer_Self": "fd", "Investment_Trust": "t",
             "Dealer_self": "ds", "Dealer_Hedging": "dh", "Dealer": "ds"}

def _chip_resume(conn, table, sid, back_days=7, full=False):
    """增量起點:該表該檔最後一筆日期往回 back_days 天(upsert 冪等,容忍盤後回補)。
    無資料、或 chip_history_start 被往前調(full=True)→ 從 CHIP_START 整段抓。"""
    if full:
        return CHIP_START
    r = conn.execute(f"SELECT MAX(date) FROM {table} WHERE stock_id=?", (sid,)).fetchone()
    if not r or not r[0]:
        return CHIP_START
    d = dt.date.fromisoformat(r[0]) - dt.timedelta(days=back_days)
    return max(CHIP_START, d.isoformat())

def data_ref_date(conn):
    """新鮮度參考日 = index_daily 裡 TAIEX 的最新日期(do_update 開頭一定先更新指數)。
    以它當「最新交易日」的判準:任何 per-stock 資料表的 MAX(date) 已達參考日,
    代表這輪不可能再抓到更新的東西,直接跳過該 dataset 的 API 呼叫。"""
    r = conn.execute("SELECT MAX(date) FROM index_daily WHERE index_id='TAIEX'").fetchone()
    return r[0] if r else None

def _fresh(conn, table, sid, ref):
    """該表該檔最後日期 ≥ 參考日 → 已到位,這輪免抓。
    盤後分批公布(13:30 價 → ~16:00 法人 → ~21:00 融資券 → ~22:00 外資持股)天然相容:
    尚未公布的 dataset,其 MAX(date) 仍是前一交易日 < ref → 照抓;已到位的才跳過。
    週末/收假後 ref 停在上一交易日、各表也在同一天 → 全部跳過,額度近乎零消耗。"""
    if not ref:
        return False
    r = conn.execute(f"SELECT MAX(date) FROM {table} WHERE stock_id=?", (sid,)).fetchone()
    return bool(r and r[0] and r[0] >= ref)

def _split_rows():
    if "rows" not in _SPLIT_CACHE:
        try:
            _SPLIT_CACHE["rows"] = fm("TaiwanStockSplitPrice", start_date=CHIP_START)
        except Exception as e:
            log(f"  TaiwanStockSplitPrice 取得失敗(分割事件略過): {repr(e)[:80]}")
            _SPLIT_CACHE["rows"] = []
    return _SPLIT_CACHE["rows"]

# --- 六個資料集的單檔抓取器(回傳入庫筆數;RateLimited 往上拋)---------------------------
def _f_price(conn, sid, st):
    rows = fm("TaiwanStockPrice", data_id=sid, start_date=st)
    return upsert(conn, "chip_price",
                  [(r["date"], sid, r.get("open"), r.get("max"), r.get("min"), r.get("close"),
                    r.get("spread"), r.get("Trading_Volume"), r.get("Trading_money")) for r in rows],
                  ["date", "stock_id", "open", "high", "low", "close", "spread", "volume", "amount"])

def _f_inst(conn, sid, st):
    rows = fm("TaiwanStockInstitutionalInvestorsBuySell", data_id=sid, start_date=st)
    per = {}
    for r in rows:
        d = per.setdefault(r["date"], {})
        k = _INST_KEY.get(r.get("name"))
        if k:
            d[k] = d.get(k, 0.0) + ((r.get("buy") or 0) - (r.get("sell") or 0))
    # 缺的類別留 None(不是 0)—— 見 _INST_KEY 的口徑沿革註解
    return upsert(conn, "chip_inst",
                  [(k, sid, v.get("f"), v.get("fd"), v.get("t"), v.get("ds"), v.get("dh"))
                   for k, v in per.items()],
                  ["date", "stock_id", "foreign_net", "fdealer_net", "trust_net", "dealer_self", "dealer_hedge"])

def _f_margin(conn, sid, st):
    rows = fm("TaiwanStockMarginPurchaseShortSale", data_id=sid, start_date=st)
    return upsert(conn, "chip_margin",
                  [(r["date"], sid, r.get("MarginPurchaseTodayBalance"), r.get("MarginPurchaseBuy"),
                    r.get("MarginPurchaseSell"), r.get("ShortSaleTodayBalance"), r.get("ShortSaleSell"),
                    r.get("ShortSaleBuy"), r.get("OffsetLoanAndShort")) for r in rows],
                  ["date", "stock_id", "margin_bal", "margin_buy", "margin_sell",
                   "short_bal", "short_sell", "short_cover", "offset_ls"])

def _f_foreign(conn, sid, st):
    rows = fm("TaiwanStockShareholding", data_id=sid, start_date=st)
    return upsert(conn, "chip_foreign",
                  [(r["date"], sid, r.get("ForeignInvestmentSharesRatio"), r.get("ForeignInvestmentShares"),
                    r.get("NumberOfSharesIssued"), r.get("ForeignInvestmentRemainRatio")) for r in rows],
                  ["date", "stock_id", "ratio", "shares", "issued", "remain_ratio"])

def _f_sbl(conn, sid, st):
    rows = fm("TaiwanDailyShortSaleBalances", data_id=sid, start_date=st)
    return upsert(conn, "chip_sbl",
                  [(r["date"], sid, r.get("SBLShortSalesCurrentDayBalance"), r.get("SBLShortSalesShortSales"),
                    r.get("SBLShortSalesReturns"), r.get("MarginShortSalesCurrentDayBalance")) for r in rows],
                  ["date", "stock_id", "sbl_bal", "sbl_short", "sbl_return", "margin_short_bal"])

def _f_daytrade(conn, sid, st):
    rows = fm("TaiwanStockDayTrading", data_id=sid, start_date=st)
    # FinMind 會在「開盤前」就先放一列當日的空殼(Volume/金額全 0,只是當沖資格名單),
    # 真正的當沖量收盤後才補上(2026-12-01 13:11 實測:當日列已存在、三欄皆 0)。
    # 空殼一旦入庫,「最後日期已達參考日」的新鮮度判斷會把它當成已到位、整晚不再抓
    # → 當日當沖量停在 0、「扣當沖真實換手」等於沒扣。所以全 0 列一律不入庫
    # (真的零當沖與「沒有這一列」在畫面上等價),等真資料出現才算到位。
    rows = [r for r in rows if (r.get("Volume") or 0) or (r.get("BuyAmount") or 0) or (r.get("SellAmount") or 0)]
    return upsert(conn, "chip_daytrade",
                  [(r["date"], sid, r.get("Volume"), r.get("BuyAmount"), r.get("SellAmount")) for r in rows],
                  ["date", "stock_id", "dt_volume", "dt_buy", "dt_sell"])

CHIP_DS = [("price", "chip_price", _f_price), ("inst", "chip_inst", _f_inst),
           ("margin", "chip_margin", _f_margin), ("foreign", "chip_foreign", _f_foreign),
           ("sbl", "chip_sbl", _f_sbl), ("daytrade", "chip_daytrade", _f_daytrade)]
CHIP_DS_LABEL = {"price": "價格", "inst": "法人", "margin": "融資券",
                 "foreign": "外資持股", "sbl": "借券", "daytrade": "當沖"}

def fetch_chip_history(conn, sid, full=False, ref=None):
    """單檔六資料集(以「檔」為主軸)。用在:整段回補(新標的/起點變更)與 --chips --sid 手動補抓。
    每個 dataset 獨立 try,單一失敗不影響其他;逐表 upsert + 逐表 resume,中斷後重跑會續抓。
    額度用盡(RateLimited)直接往上拋,由呼叫端停止整輪。"""
    done, fail, got_price = [], [], False
    for key, table, fn in CHIP_DS:
        if sid == CHIP_INDEX and key != "price":
            break
        if not full and _fresh(conn, table, sid, ref):
            done.append(f"{key}:✓")
            continue
        try:
            done.append(f"{key}:{fn(conn, sid, _chip_resume(conn, table, sid, full=full))}")
            got_price = got_price or key == "price"
        except RateLimited:
            raise
        except Exception as e:
            fail.append(f"{key}({repr(e)[:60]})")
    if sid != CHIP_INDEX and got_price:
        try:
            done.append(f"event:{fetch_chip_events(conn, sid)}")
            _try_mark(conn, sid, "event", "")
        except RateLimited:
            raise
        except Exception as e:
            fail.append(f"event({repr(e)[:60]})")
    log(f"  chip {sid}: {' '.join(done)}" + (f"  ⚠失敗 {' '.join(fail)}" if fail else ""))
    return not fail

def fetch_chip_events(conn, sid):
    """價格不連續事件:除權息 / 股票分割·面額變更 / 減資。
    一律存 before_price(事件前最後收盤)與 after_price(參考價),還原因子 f = after/before。"""
    rows = []
    for r in fm("TaiwanStockDividendResult", data_id=sid, start_date=CHIP_START):
        rows.append((r["date"], sid, "div", r.get("before_price"), r.get("after_price"),
                     r.get("stock_and_cache_dividend"), r.get("stock_or_cache_dividend")))
    for r in _split_rows():
        if str(r.get("stock_id")) == sid:
            rows.append((r["date"], sid, "split", r.get("before_price"), r.get("after_price"), None, r.get("type")))
    try:
        for r in fm("TaiwanStockCapitalReductionReferencePrice", data_id=sid, start_date=CHIP_START):
            rows.append((r["date"], sid, "reduce", r.get("ClosingPriceonTheLastTradingDay"),
                         r.get("PostReductionReferencePrice"), None, r.get("ReasonforCapitalReduction")))
    except Exception as e:
        log(f"    {sid} 減資查詢失敗(忽略): {repr(e)[:60]}")
    return upsert(conn, "chip_event", rows,
                  ["date", "stock_id", "kind", "before_price", "after_price", "cash", "note"])

# --- 還原因子 -----------------------------------------------------------------
# 價格因子 adj_f(d) = Π 所有事件 e>d 的 (after/before);錨定在「今天」,最新一根 = 1.0
#   → 顯示用未還原收盤(對得上看盤軟體),計算用還原價(均線/TD9/RVPOS/成本分佈)
# 量因子 vol_f(d) = Π 所有事件 e>d 的股數乘數 sm(配股/分割/減資才 ≠1,純配息 =1)
#   sm 優先用官方發行股數(NumberOfSharesIssued)實測跳變;無法實測才退回解析式,並標 est
_SM_EPS = 0.005          # 發行股數變動 <0.5% 視為員工配股等雜訊,不算股數事件

def _share_mult(conn, sid, ex_date):
    """用官方發行股數實測事件前後的股數乘數;抓不到回 None"""
    lo = (dt.date.fromisoformat(ex_date) - dt.timedelta(days=10)).isoformat()
    hi = (dt.date.fromisoformat(ex_date) + dt.timedelta(days=60)).isoformat()
    a = conn.execute("SELECT issued FROM chip_foreign WHERE stock_id=? AND date<=? AND issued>0 "
                     "ORDER BY date DESC LIMIT 1", (sid, lo)).fetchone()
    b = conn.execute("SELECT issued FROM chip_foreign WHERE stock_id=? AND date<=? AND date>? AND issued>0 "
                     "ORDER BY date DESC LIMIT 1", (sid, hi, lo)).fetchone()
    if not a or not b or not a[0] or not b[0]:
        return None
    m = b[0] / a[0]
    return m if abs(m - 1.0) >= _SM_EPS else 1.0

def rebuild_chip_adj(conn, sid):
    """重算整條還原因子序列(新事件會改變所有歷史因子,故每次全量重算;1850 列 × 15 檔極快)"""
    dates = [r[0] for r in conn.execute("SELECT date FROM chip_price WHERE stock_id=? ORDER BY date", (sid,))]
    if not dates:
        return 0
    ev = {}
    for d, kind, bp, ap, note in conn.execute(
            "SELECT date,kind,before_price,after_price,note FROM chip_event WHERE stock_id=? ORDER BY date", (sid,)):
        if not bp or not ap or bp <= 0 or ap <= 0:
            continue
        pf = ap / bp
        sm = _share_mult(conn, sid, d)
        est = sm is None
        if est:                                   # 退回解析式
            sm = (bp / ap) if kind in ("split", "reduce") else 1.0
        # 交叉驗證:配股/分割/減資的價格與股數是同一件事的兩面 → pf × sm ≈ 1(純現金股利 sm=1、pf≈1 也成立)。
        # 兩者對不上代表這個股數跳變另有原因(現金增資、庫藏股註銷、私募…),不是這個價格事件的對價,
        # 硬套會把成交量還原錯。此時放棄量還原(sm=1)並記錄,寧可不還原也不要還原錯。
        if abs(sm - 1.0) >= _SM_EPS and abs(pf * sm - 1.0) > 0.15:
            log(f"    {sid} {d} 股數乘數 {sm:.4f} 與價格因子 {pf:.4f} 不相符"
                f"(乘積 {pf*sm:.3f} 應≈1)→ 不套用量還原")
            sm = 1.0
        e = ev.setdefault(d, {"pf": 1.0, "sm": 1.0, "est": False, "kinds": []})
        e["pf"] *= pf; e["sm"] *= sm; e["est"] = e["est"] or est; e["kinds"].append(kind)
    f = vf = 1.0
    out = []
    for d in reversed(dates):
        out.append((d, sid, round(f, 10), round(vf, 10)))
        if d in ev:
            f *= ev[d]["pf"]; vf *= ev[d]["sm"]
    upsert(conn, "chip_adj", out, ["date", "stock_id", "adj_f", "vol_f"])
    big = [(d, round(v["sm"], 4)) for d, v in sorted(ev.items()) if abs(v["sm"] - 1) >= _SM_EPS]
    if big:
        log(f"    {sid} 股數事件(量需還原): {big}")
    return len(out)

def chip_pool():
    """駕駛艙標的池:自選股 + bt_pool.json 的流動性前 N 大 + 使用者自訂"""
    pool = list(CONFIG["watchlist"])
    for f in ("bt_pool.json", "repo_site/custom_symbols.json"):
        p = os.path.join(BASE_DIR, f)
        if not os.path.exists(p):
            continue
        try:
            j = json.load(open(p, encoding="utf-8"))
        except Exception:
            continue
        pool += (j.get("universe", []) if isinstance(j, dict) else
                 [str(x.get("sid") if isinstance(x, dict) else x) for x in j])
    return [s for s in dict.fromkeys(pool) if SID_RE.fullmatch(str(s))]

def _chip_upd_table(conn):
    """rotation/起點追蹤表。無條件建立 —— 之前只在 sids=None 時建,
    害 `--chips --sid 2330` 在全新 DB 上寫入追蹤列時炸掉、整檔被記成失敗。"""
    conn.execute("CREATE TABLE IF NOT EXISTS chip_upd(stock_id TEXT PRIMARY KEY, ts TEXT, start TEXT)")
    try:
        conn.execute("ALTER TABLE chip_upd ADD COLUMN start TEXT")
    except sqlite3.OperationalError:
        pass

def _chip_try_table(conn):
    """(檔, 表) 最近一次嘗試的紀錄:資料集已公布、但這檔抓不到新資料時,避免每輪都重打同一支 API。"""
    conn.execute("CREATE TABLE IF NOT EXISTS chip_try(stock_id TEXT, tbl TEXT, ref TEXT, ts REAL, "
                 "PRIMARY KEY(stock_id, tbl))")

def _try_mark(conn, sid, tbl, ref):
    _chip_try_table(conn)
    conn.execute("INSERT OR REPLACE INTO chip_try VALUES(?,?,?,?)", (sid, tbl, ref or "", time.time()))

_MKT_LABEL = {"twse": "上市", "tpex": "上櫃"}
RETRY_GAP = 90 * 60        # 資料集已公布、這檔卻沒有新資料(停牌/無此業務)→ 90 分鐘內不重試
EVENT_SWEEP_DAYS = 14      # 除權息/減資/分割事件的例行巡檢週期(天)
EVENT_PER_ROUND = 25       # 每輪最多巡檢幾檔事件(每檔 2 次呼叫)

def _needs_event_check(conn, sid):
    """要不要查這檔的除權息/減資/分割事件。舊版是「每次抓價格就查」= 每檔每天 2 次呼叫;
    其實只有兩種時候需要:
      (a) 最近幾根出現「漲跌 ≠ 收盤差」—— 交易所調過參考價(除權息/減資/分割日的特徵),
          而該日還沒有事件紀錄 → 立刻查(回傳 2);
      (b) 距上次查詢超過 EVENT_SWEEP_DAYS 天 → 例行巡檢防漏(回傳 1)。"""
    t = conn.execute("SELECT ref, ts FROM chip_try WHERE stock_id=? AND tbl='event'", (sid,)).fetchone()
    rows = conn.execute("SELECT date, close, spread FROM chip_price WHERE stock_id=? AND close>0 "
                        "ORDER BY date DESC LIMIT 4", (sid,)).fetchall()
    for i in range(len(rows) - 1):
        d, c, sp = rows[i]
        pc = rows[i + 1][1]
        if c is None or sp is None or not pc:
            continue
        if abs((c - sp) - pc) > max(0.011, pc * 0.0005):
            if conn.execute("SELECT 1 FROM chip_event WHERE stock_id=? AND date=?", (sid, d)).fetchone():
                continue
            if t and t[0] == d and time.time() - (t[1] or 0) < 86400:
                continue                       # 這個日期一天內已查過、FinMind 沒有對應事件 → 不重複查
            return 2, d
    if (not t) or (time.time() - (t[1] or 0) > EVENT_SWEEP_DAYS * 86400):
        return 1, ""
    return 0, ""

def chip_update_round(conn, sids=None, max_full=12):
    """個股六資料集的一輪增量更新。回傳狀態 dict(寫進 SUMMARY 與網頁的「資料到齊度」)。

    舊版是「以檔為主軸 + 每輪輪替 N 檔」:每檔把六個資料集各打一次,不管那個資料集今天公布了沒。
    盤後資料是分批公布的,下午大半時間多數呼叫都打在「還沒公布」的資料集上白白耗掉額度,
    晚上融資券/外資持股出來時又只剩兩三輪、輪不完 → 駕駛艙多數個股永遠落後一兩天。

    現在改成「以資料集為主軸 + 哨兵探測」:
      1. 參考日 ref = 最新交易日(指數最新日;指數列晚到時,以哨兵個股的價格日為準)。
      2. 對每個資料集:先看同市場(上市/上櫃分開,兩邊公布時間不同)有沒有任何一檔已到 ref;
         沒有就只拿最前面兩檔當哨兵去問(2 次呼叫)。哨兵沒有 → 判定「尚未公布」,其餘整批不打。
      3. 哨兵有了 → 才掃全池補齊。已到位的檔不花任何呼叫。
    一個資料集每天對每檔只會成功抓一次:全池 103 檔 × 6 = 約 620 次/天,
    分散在整個晚上,遠低於每小時 600 次的額度,而且每一檔當晚都會到齊。"""
    _chip_upd_table(conn)
    _chip_try_table(conn)
    pool = list(sids) if sids else chip_pool()
    mk = {r[0]: (r[1] or "?") for r in conn.execute("SELECT stock_id, market FROM stock_info")}
    st = {"pool": len(pool), "limited": None, "full": 0, "calls0": _FM["n"], "waiting": [], "errors": 0}
    touched = set()
    now_tp = dt.datetime.now(TPE)
    today = now_tp.date().isoformat()
    ref = data_ref_date(conn)
    try:
        # 加權指數長史(超額動能/疊加線用):平常由 fetch_indexes 順手鏡射進 chip_price,
        # 這裡只補缺口 —— 包含「長史還沒抓過」(全新資料庫只有鏡射進來的近幾天)的情況
        r = conn.execute("SELECT MIN(date) FROM chip_price WHERE stock_id=?", (CHIP_INDEX,)).fetchone()
        shallow = (not r or not r[0] or
                   r[0] > (dt.date.fromisoformat(CHIP_START) + dt.timedelta(days=20)).isoformat())
        if shallow:
            _f_price(conn, CHIP_INDEX, CHIP_START)
        elif not _fresh(conn, "chip_price", CHIP_INDEX, ref):
            _f_price(conn, CHIP_INDEX, _chip_resume(conn, "chip_price", CHIP_INDEX))

        # 參考日探測:收盤後指數列若還沒進來,用哨兵個股的價格判斷「今天是不是已經有資料了」
        if pool and now_tp.weekday() < 5 and (now_tp.hour, now_tp.minute) >= (13, 35) and (ref or "") < today:
            s0 = pool[0]
            if not _fresh(conn, "chip_price", s0, today):
                _f_price(conn, s0, _chip_resume(conn, "chip_price", s0))
                touched.add(s0)
            r = conn.execute("SELECT MAX(date) FROM chip_price WHERE stock_id=?", (s0,)).fetchone()
            if r and r[0] and r[0] > (ref or ""):
                ref = r[0]

        # 1) 整段回補:新加入的標的、或 chip_history_start 被往前調(每輪最多 max_full 檔,其餘下輪)
        starts = {r[0]: r[1] for r in conn.execute("SELECT stock_id,start FROM chip_upd")}
        need_full = [s for s in pool if starts.get(s) != CHIP_START]
        cut = len(need_full) if max_full is None else max_full
        for sid in need_full[:cut]:
            if fetch_chip_history(conn, sid, full=True):
                conn.execute("INSERT OR REPLACE INTO chip_upd VALUES(?,?,?)",
                             (sid, dt.datetime.now(TPE).isoformat(), CHIP_START))
                st["full"] += 1
            touched.add(sid)
            conn.commit()
        waiting_full = set(need_full[cut:])
        if waiting_full:
            log(f"  整段回補尚有 {len(waiting_full)} 檔排隊(下一輪續)")

        # 2) 增量:資料集為主軸 + 哨兵探測
        #    每個(資料集 × 市場)先看「池內最新到哪一天」(best):
        #      - 落後 best 的檔:資料一定存在(別檔已經有了)→ 直接補,不受哨兵限制。
        #        系統停擺幾天後重新啟動、或上一輪額度用完只抓了一部分,靠這條一輪追上。
        #      - 已追到 best、但 best 還沒到參考日的檔:拿最前面兩檔當哨兵去問;哨兵沒有 → 尚未公布,其餘不打。
        tries = {(r[0], r[1]): (r[2], r[3]) for r in conn.execute("SELECT stock_id,tbl,ref,ts FROM chip_try")}
        for key, table, fn in CHIP_DS:
            lasts = {r[0]: (r[1] or "") for r in conn.execute(f"SELECT stock_id, MAX(date) FROM {table} GROUP BY stock_id")}
            stale = [s for s in pool if s not in waiting_full and lasts.get(s, "") < (ref or "")]
            if not stale or not ref:
                continue
            groups = {}
            for s in stale:
                groups.setdefault(mk.get(s, "?"), []).append(s)
            for g, gs in groups.items():
                best = max(lasts.get(s, "") for s in pool if mk.get(s, "?") == g)
                arrived = best >= ref                                     # 同市場已有檔到位 = 這個資料集今天已公布
                order = sorted(gs, key=lambda s: lasts.get(s, "") >= best)  # 落後的排前面(sorted 穩定,原順序不變)
                probes = got = skipped = caught = 0
                best0, deferred, queue = best, [], list(order)
                while queue:
                    sid = queue.pop(0)
                    retry = sid in deferred                   # 第二次機會:本輪中途出現了更新的一天
                    is_behind = lasts.get(sid, "") < best
                    t = tries.get((sid, table))
                    if not retry and t and time.time() - (t[1] or 0) < RETRY_GAP and (
                            (arrived and t[0] == ref) or (is_behind and t[0] == "<" + best)):
                        skipped += 1
                        if is_behind and t[0] == "<" + best:
                            deferred.append(sid)
                        continue
                    if not arrived and not is_behind and probes >= 2:
                        break
                    was_arrived = arrived
                    try:
                        fn(conn, sid, _chip_resume(conn, table, sid))
                    except RateLimited:
                        raise
                    except Exception as e:
                        st["errors"] += 1
                        log(f"  {sid} {key} 失敗(續下一檔): {repr(e)[:80]}")
                        continue
                    if key == "price":
                        touched.add(sid)
                    r = conn.execute(f"SELECT MAX(date) FROM {table} WHERE stock_id=?", (sid,)).fetchone()
                    new_last = (r[0] if r else None) or ""
                    lasts[sid] = new_last
                    if retry:
                        skipped -= 1
                    if new_last >= ref:
                        arrived = True
                        got += 1
                    else:
                        if is_behind:
                            if new_last >= best:
                                caught += 1
                            else:              # 別檔有、這檔抓不到(停牌、處置中不能當沖…)→ 90 分內不重試
                                _try_mark(conn, sid, table, "<" + best)
                        else:
                            probes += 1
                        if was_arrived:        # 資料集「今天已公布」卻沒有這檔 → 記下來(哨兵在公布前的落空不記)
                            _try_mark(conn, sid, table, ref)
                    if new_last > best:
                        best = new_last        # 帶回比池內更新的一天 → 後面的檔都算落後,同一輪補上
                    if not queue and best > best0 and deferred:
                        queue, best0 = [x for x in deferred if lasts.get(x, "") < best], best   # 先前因「90 分內試過」跳過的再給一次機會
                conn.commit()
                lab = f"{CHIP_DS_LABEL[key]}/{_MKT_LABEL.get(g, g)}"
                tail = (f",追上舊資料 {caught} 檔(至 {best})" if caught else "") + \
                       (f",{skipped} 檔 90 分內已試過" if skipped else "")
                if not arrived:
                    st["waiting"].append(lab)
                    log(f"  {lab}:{ref} 尚未公布(哨兵無資料)" + tail)
                else:
                    log(f"  {lab}:補齊 {got} 檔" + (f",{probes} 檔仍無新資料" if probes else "") + tail)

        # 3) 事件(除權息/減資/分割):有參考價調整痕跡的立刻查,其餘例行巡檢
        cand = []
        for sid in pool:
            if sid in waiting_full:
                continue
            pr, d = _needs_event_check(conn, sid)
            if pr:
                cand.append((-pr, sid, d))
        cand.sort()
        for _, sid, d in cand[:EVENT_PER_ROUND]:
            try:
                fetch_chip_events(conn, sid)
                touched.add(sid)
            except RateLimited:
                raise
            except Exception as e:
                log(f"  {sid} 事件查詢失敗(略過): {repr(e)[:70]}")
            _try_mark(conn, sid, "event", d)
        conn.commit()
    except RateLimited as e:
        st["limited"] = str(e)
    # 4) 還原因子:價格有新列或事件有更新的檔才重算(純本機運算)
    for sid in touched:
        try:
            if sid != CHIP_INDEX:
                rebuild_chip_adj(conn, sid)
        except Exception as e:
            log(f"  {sid} 還原因子重算失敗: {repr(e)[:70]}")
    conn.commit()
    st["ref"] = ref
    st["fresh"] = {key: sum(1 for s in pool if _fresh(conn, table, s, ref)) for key, table, _ in CHIP_DS}
    # 「這項資料已公布,但這檔當天就是沒有」(例:處置股當天不能當沖、暫停融資券)。
    # 不把它們當成「還沒到」—— 否則每天都有兩三檔卡著,迴圈永遠等不到「到齊」,畫面也永遠顯示缺幾檔。
    tr = {(r[0], r[1]) for r in conn.execute("SELECT stock_id,tbl FROM chip_try WHERE ref=?", (ref or "",))}
    st["none"] = {key: sum(1 for s in pool if (s, table) in tr and not _fresh(conn, table, s, ref))
                  for key, table, _ in CHIP_DS}
    st["calls"] = _FM["n"] - st.pop("calls0")
    log("個股資料到齊度(" + str(ref) + "):" + " ".join(
        f"{CHIP_DS_LABEL[k]} {v}/{len(pool)}" + (f"(另 {st['none'][k]} 檔當日無)" if st["none"].get(k) else "")
        for k, v in st["fresh"].items())
        + f" · 本輪 FinMind {st['calls']} 次" + (f" · ⚠{st['limited']}" if st["limited"] else ""))
    return st

def mirror_watch_from_chip(conn):
    """自選股總表用的 watch_* 六張表,直接由 chip_* 鏡射 —— 同一份 FinMind 資料不再抓第二遍
    (舊版 15 檔 × 6 個資料集每輪各打一次,而且常出現 chip 到了、watch 沒到的不一致)。"""
    wl = list(CONFIG["watchlist"])
    if not wl:
        return
    start = CONFIG["watch_history_start"]
    q = ",".join("?" * len(wl))
    for wt, cols, sel, ct in (
        ("watch_price", "date,stock_id,open,high,low,close,spread,volume,amount",
         "date,stock_id,open,high,low,close,spread,volume,amount", "chip_price"),
        ("watch_inst", "date,stock_id,foreign_net,trust_net,dealer_net",
         "date,stock_id,COALESCE(foreign_net,0)+COALESCE(fdealer_net,0),COALESCE(trust_net,0),"
         "COALESCE(dealer_self,0)+COALESCE(dealer_hedge,0)", "chip_inst"),
        ("watch_margin", "date,stock_id,margin_bal,short_bal,offset_ls",
         "date,stock_id,margin_bal,short_bal,offset_ls", "chip_margin"),
        ("watch_foreign", "date,stock_id,ratio,shares", "date,stock_id,ratio,shares", "chip_foreign"),
        ("watch_sbl", "date,stock_id,sbl_bal,margin_short_bal",
         "date,stock_id,sbl_bal,margin_short_bal", "chip_sbl"),
        ("watch_daytrade", "date,stock_id,dt_volume,dt_buy,dt_sell",
         "date,stock_id,dt_volume,dt_buy,dt_sell", "chip_daytrade"),
    ):
        conn.execute(f"INSERT OR REPLACE INTO {wt}({cols}) SELECT {sel} FROM {ct} "
                     f"WHERE date>=? AND stock_id IN ({q})", (start, *wl))
    conn.commit()

def chip_history_all(conn, sids=None, budget=None):
    """(相容舊呼叫)等同 chip_update_round;budget 已不需要 —— 額度由 fm() 統一管理。"""
    return chip_update_round(conn, sids=sids, max_full=None)

# ---------------------------------------------------------------- TWSE 全市場快照
def twse_url(path, **q):
    q.setdefault("response", "json")
    return f"https://www.twse.com.tw/rwd/zh/{path}?" + urllib.parse.urlencode(q)

def fetch_twse_day(date):
    """date: 'YYYY-MM-DD' → dict sid -> row-dict;非交易日回 None"""
    d8 = date.replace("-", "")
    out = {}
    j = http_json(twse_url("afterTrading/MI_INDEX", date=d8, type="ALLBUT0999"), gap=1.0)
    if j.get("stat") != "OK":
        return None, None, None
    quotes_tbl = next((t for t in j.get("tables", []) if "每日收盤行情" in (t.get("title") or "")), None)
    if not quotes_tbl:
        return None, None, None
    for row in quotes_tbl.get("data", []):
        sid = row[0].strip()
        sign_html = str(row[9])
        sign = -1.0 if "-" in re.sub(r"<[^>]*>", "", sign_html) and "+" not in sign_html else (1.0 if "+" in sign_html else 0.0)
        diff = num(row[10])
        out[sid] = {"name": row[1].strip(), "close": num(row[8]),
                    "chg": (sign * diff) if diff is not None else None,
                    "volume": num(row[2]), "amount": num(row[4]),
                    "open": num(row[5]), "high": num(row[6]), "low": num(row[7])}   # 全市場型態掃描用(Phase 4)

    j = http_json(twse_url("fund/T86", date=d8, selectType="ALLBUT0999"), gap=1.0)
    if j.get("stat") == "OK":
        f = j["fields"]
        i_for = f.index("外陸資買賣超股數(不含外資自營商)")
        i_fds = f.index("外資自營商買賣超股數")
        i_tru = f.index("投信買賣超股數")
        i_dlr = f.index("自營商買賣超股數")
        i_tot = f.index("三大法人買賣超股數")
        for row in j.get("data", []):
            sid = row[0].strip()
            r = out.setdefault(sid, {"name": row[1].strip()})
            r["foreign_net"] = (num(row[i_for]) or 0) + (num(row[i_fds]) or 0)
            r["trust_net"] = num(row[i_tru]) or 0
            r["dealer_net"] = num(row[i_dlr]) or 0
            r["total_net"] = num(row[i_tot]) or 0

    margin_total_rows = []
    j = http_json(twse_url("marginTrading/MI_MARGN", date=d8, selectType="ALL"), gap=1.0)
    if j.get("stat") == "OK":
        tables = j.get("tables", [])
        if tables and tables[0].get("data"):
            name_map = {"融資(交易單位)": "MarginPurchase", "融券(交易單位)": "ShortSale", "融資金額(仟元)": "MarginPurchaseMoney"}
            for row in tables[0]["data"]:
                item = name_map.get(str(row[0]).strip())
                if item:
                    margin_total_rows.append((date, item, num(row[5]), num(row[4])))
        if len(tables) > 1:
            for row in tables[1].get("data", []):
                sid = row[0].strip()
                r = out.setdefault(sid, {"name": row[1].strip()})
                r["margin_prev"] = num(row[5]); r["margin_bal"] = num(row[6])
                r["short_prev"] = num(row[11]); r["short_bal"] = num(row[12])

    inst_total_rows = []
    j = http_json(twse_url("fund/BFI82U", dayDate=d8, type="day"), gap=1.0)
    if j.get("stat") == "OK":
        name_map = {"自營商(自行買賣)": "Dealer_self", "自營商(避險)": "Dealer_Hedging", "投信": "Investment_Trust",
                    "外資及陸資(不含外資自營商)": "Foreign_Investor", "外資自營商": "Foreign_Dealer_Self"}
        for row in j.get("data", []):
            n = name_map.get(str(row[0]).strip())
            if n:
                inst_total_rows.append((date, n, num(row[1]), num(row[2])))
    return out, margin_total_rows, inst_total_rows

# ---------------------------------------------------------------- TPEX 全市場快照
def roc(date):
    y, m, d = date.split("-")
    return f"{int(y)-1911}/{m}/{d}"

def tpex_url(path, **q):
    return f"https://www.tpex.org.tw/web/stock/{path}?" + urllib.parse.urlencode(q)

def fetch_tpex_day(date):
    out = {}
    j = http_json(tpex_url("aftertrading/otc_quotes_no1430/stk_wn1430_result.php", l="zh-tw", d=roc(date), se="EW", o="json"), gap=1.0)
    tbl = (j.get("tables") or [{}])[0]
    if not tbl.get("data"):
        return None, None
    for row in tbl["data"]:
        sid = str(row[0]).strip()
        if not SID_RE.fullmatch(sid):
            continue
        out[sid] = {"name": str(row[1]).strip(), "close": num(row[2]), "chg": num2_signed(row[3]),
                    "volume": num(row[7]), "amount": num(row[8]),
                    "open": num(row[4]), "high": num(row[5]), "low": num(row[6])}   # 欄序:收/漲跌/開/高/低/量/額

    j = http_json(tpex_url("3insti/daily_trade/3itrade_hedge_result.php", l="zh-tw", se="EW", t="D", d=roc(date), o="json"), gap=1.0)
    tbl = (j.get("tables") or [{}])[0]
    for row in tbl.get("data", []):
        sid = str(row[0]).strip()
        if not SID_RE.fullmatch(sid):
            continue
        r = out.setdefault(sid, {"name": str(row[1]).strip()})
        r["foreign_net"] = num(row[10]) or 0    # 外資及陸資合計買賣超
        r["trust_net"] = num(row[13]) or 0      # 投信買賣超
        r["dealer_net"] = num(row[22]) or 0     # 自營商合計買賣超
        r["total_net"] = num(row[23]) or 0      # 三大法人合計

    j = http_json(tpex_url("margin_trading/margin_balance/margin_bal_result.php", l="zh-tw", d=roc(date), o="json"), gap=1.0)
    tbl = (j.get("tables") or [{}])[0]
    for row in tbl.get("data", []):
        sid = str(row[0]).strip()
        if not SID_RE.fullmatch(sid):
            continue
        r = out.setdefault(sid, {"name": str(row[1]).strip()})
        r["margin_prev"] = num(row[2]); r["margin_bal"] = num(row[6])
        r["short_prev"] = num(row[10]); r["short_bal"] = num(row[14])
    return out, None

def num2_signed(s):
    """TPEX 漲跌欄:'+0.13' / '-1.2' / '0.00' / '除息' """
    s = str(s).strip()
    neg = s.startswith("-")
    v = num(s)
    if v is None:
        return None
    return -abs(v) if neg else v

# ---------------------------------------------------------------- snapshot 組裝
MKT_COLS = ["date", "stock_id", "market", "name", "close", "chg", "volume", "amount",
            "foreign_net", "trust_net", "dealer_net", "total_net",
            "margin_bal", "margin_prev", "short_bal", "short_prev",
            "open", "high", "low"]

def store_snapshot(conn, date, twse_out, tpex_out, margin_total_rows, inst_total_rows):
    rows = []
    for market, data in (("twse", twse_out), ("tpex", tpex_out)):
        if not data:
            continue
        for sid, r in data.items():
            if not SID_RE.fullmatch(sid):
                continue
            rows.append((date, sid, market, r.get("name"), r.get("close"), r.get("chg"),
                         r.get("volume"), r.get("amount"),
                         r.get("foreign_net"), r.get("trust_net"), r.get("dealer_net"), r.get("total_net"),
                         r.get("margin_bal"), r.get("margin_prev"), r.get("short_bal"), r.get("short_prev"),
                         r.get("open"), r.get("high"), r.get("low")))
    n = upsert(conn, "mkt_daily", rows, MKT_COLS)
    # TWSE 官方即時 fallback(補足 FinMind 可能的延遲)
    if margin_total_rows:
        upsert(conn, "margin_total", margin_total_rows, ["date", "item", "today_bal", "yes_bal"])
    if inst_total_rows:
        upsert(conn, "inst_total", inst_total_rows, ["date", "name", "buy", "sell"])
    return n

def _twse_quotes_openapi(date):
    """上市個股日行情的備援來源:證交所開放資料(openapi.twse.com.tw,另一組主機)。
    官網(www.twse.com.tw)白天常直接切斷雲端機房的連線 —— 2026-12-01 下午連續 4 台 GitHub 機器都被擋,
    同一時間開放資料主機、櫃買、期交所、央行都連得上。這裡只有行情(收盤/漲跌/量值/開高低),
    沒有法人與融資券;那兩層等官網連得上時再補。資料日期不是指定日 → 回 None。"""
    j = http_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL", tries=2, timeout=60, gap=1.0)
    roc7 = f"{int(date[:4]) - 1911}{date[5:7]}{date[8:10]}"
    out = {}
    for x in j if isinstance(j, list) else []:
        if str(x.get("Date") or "").strip() != roc7:
            continue
        sid = str(x.get("Code") or "").strip()
        if not sid:
            continue
        out[sid] = {"name": str(x.get("Name") or "").strip(), "close": num(x.get("ClosingPrice")),
                    "chg": num(x.get("Change")), "volume": num(x.get("TradeVolume")), "amount": num(x.get("TradeValue")),
                    "open": num(x.get("OpeningPrice")), "high": num(x.get("HighestPrice")), "low": num(x.get("LowestPrice"))}
    return out if len(out) > 500 else None

# 盤後資料分三層:行情 → 法人 → 融資券。每一層都要「上市、上櫃兩邊都到了」才一起入庫。
_LAYERS = (("法人", "total_net", ("foreign_net", "trust_net", "dealer_net", "total_net")),
           ("融資券", "margin_bal", ("margin_bal", "margin_prev", "short_bal", "short_prev")))

def _layer_gate(conn, d, twse_out, tpex_out):
    """只到一邊的那一層先不入庫(櫃買通常比證交所早一小時公布法人;證交所被擋時差更久)。
    否則網頁上的資金流向會有一段時間只算了上櫃、看起來卻像全市場。兩邊都到之後下一輪一起補上。"""
    for lab, key, fields in _LAYERS:
        have = []
        for mkt, out in (("twse", twse_out), ("tpex", tpex_out)):
            got = bool(out) and sum(1 for r in out.values() if r.get(key) is not None) > 50
            if not got:
                got = conn.execute(f"SELECT COUNT(*) FROM mkt_daily WHERE date=? AND market=? AND {key} IS NOT NULL",
                                   (d, mkt)).fetchone()[0] > 50
            have.append(got)
        if all(have) or not any(have):
            continue
        n = 0
        for out in (twse_out, tpex_out):
            for r in (out or {}).values():
                for f in fields:
                    if r.pop(f, None) is not None:
                        n += 1
        if n:
            log(f"  快照 {d}: {lab}只到{'上市' if have[0] else '上櫃'}一邊 → 這一層先不入庫,等兩邊到齊")

def snapshot_days(conn, dates):
    """對缺少的交易日抓全市場快照(TWSE 與 TPEX 兩執行緒並行)"""
    results = {}
    # 這一天資料庫裡還沒有上市的列 → 官網被擋時可以用開放資料先補行情(已有的不行:會把法人/融資券蓋成空白)
    no_twse = {d: not conn.execute("SELECT 1 FROM mkt_daily WHERE date=? AND market='twse' LIMIT 1", (d,)).fetchone()
               for d in dates}
    def work_twse():
        for d in dates:
            try:
                if _NET["twse_fail"] >= 2:      # 這台機器已確定被擋 → 不再一天一天去撞(每次要白等 20 多秒)
                    raise RuntimeError("本次執行證交所官網已連續被擋,略過直接連線")
                results.setdefault(d, {})["twse"] = fetch_twse_day(d)
            except Exception as e:
                _NET["twse_fail"] += 1
                log(f"  TWSE {d} 失敗: …{str(e)[-150:]}")
                alt = None
                if no_twse.get(d):
                    try:
                        alt = _twse_quotes_openapi(d)
                    except Exception as e2:
                        log(f"  TWSE {d} 開放資料備援也失敗: …{str(e2)[-100:]}")
                if alt:
                    log(f"  TWSE {d}: 行情改用證交所開放資料({len(alt)} 檔);法人與融資券等官網連得上再補")
                results.setdefault(d, {})["twse"] = (alt, None, None)
    def work_tpex():
        for d in dates:
            try:
                results.setdefault(d, {})["tpex"] = fetch_tpex_day(d)
            except Exception as e:
                log(f"  TPEX {d} 失敗: {e}")
                results.setdefault(d, {})["tpex"] = (None, None)
    t1 = threading.Thread(target=work_twse); t2 = threading.Thread(target=work_tpex)
    t1.start(); t2.start(); t1.join(); t2.join()
    total = 0
    for d in dates:
        r = results.get(d, {})
        twse_out, mt_rows, it_rows = r.get("twse", (None, None, None))
        tpex_out, _ = r.get("tpex", (None, None))
        if bool(twse_out) != bool(tpex_out) and \
                not conn.execute("SELECT 1 FROM mkt_daily WHERE date=? LIMIT 1", (d,)).fetchone():
            # 新的一天只拿到一半(另一邊還沒公布,或證交所擋了這台機器)→ 整天先不建,下一輪再試。
            # 舊版會先存半套(只有上櫃),網頁就切到「今天」卻少了所有上市股票。
            log(f"  快照 {d}: 只取得{'上市' if twse_out else '上櫃'}那一半 → 這一天先不建(不讓半套資料上頁面),下一輪再試")
            continue
        _layer_gate(conn, d, twse_out, tpex_out)
        n = store_snapshot(conn, d, twse_out, tpex_out, mt_rows, it_rows)
        total += n
        log(f"  快照 {d}: {n} 檔")
    return total

# ---------------------------------------------------------------- TDCC 股權分散
def fetch_tdcc(conn):
    url = "https://opendata.tdcc.com.tw/getOD.ashx?id=1-5"
    _throttle("opendata.tdcc.com.tw", 1.0)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=300) as r:
        raw = r.read().decode("utf-8-sig", "replace")
    agg = {}
    for row in csv.reader(io.StringIO(raw)):
        if len(row) < 6 or row[0] == "資料日期":
            continue
        d8, sid, level = row[0].strip(), row[1].strip(), row[2].strip()
        if not SID_RE.fullmatch(sid):
            continue
        date = f"{d8[:4]}-{d8[4:6]}-{d8[6:]}"
        a = agg.setdefault((date, sid), {"pct400": 0.0, "pct1000": 0.0, "holders": None, "shares": None})
        try:
            lv = int(level)
        except ValueError:
            continue
        pct = num(row[5]) or 0.0
        if 12 <= lv <= 15:
            a["pct400"] += pct
        if lv == 15:
            a["pct1000"] = pct
        if lv == 17:
            a["holders"] = num(row[3])
            a["shares"] = num(row[4])
    rows = [(d, s, v["pct400"], v["pct1000"], v["holders"], v["shares"]) for (d, s), v in agg.items()]
    n = upsert(conn, "tdcc", rows, ["date", "stock_id", "pct400", "pct1000", "holders", "total_shares"])
    dates = sorted({d for (d, s) in agg})
    log(f"TDCC 股權分散: {n} 檔,資料日 {dates}")
    return dates

# ---------------------------------------------------------------- 匯率與期貨
def fetch_fx(conn, start):
    rows = fm("TaiwanExchangeRate", data_id="USD", start_date=start)
    upsert(conn, "fx_daily",
           [(r["date"], r.get("cash_buy"), r.get("cash_sell"), r.get("spot_buy"), r.get("spot_sell")) for r in rows
            if (r.get("spot_buy") or 0) > 0],
           ["date", "cash_buy", "cash_sell", "spot_buy", "spot_sell"])
    log(f"匯率 USD/TWD 更新自 {start}")

def fetch_futures(conn, start):
    for fid in CONFIG["futures"]["index"]:
        rows = fm("TaiwanFuturesDaily", data_id=fid, start_date=start)
        upsert(conn, "fut_daily",
               [(r["date"], fid, r.get("contract_date", "").strip(), r.get("trading_session", ""),
                 r.get("close"), r.get("spread_per"), r.get("volume"), r.get("open_interest")) for r in rows],
               ["date", "fid", "contract", "session", "close", "spread_per", "volume", "oi"])
    for fid in CONFIG["futures"]["inst"]:
        rows = fm("TaiwanFuturesInstitutionalInvestors", data_id=fid, start_date=start)
        upsert(conn, "fut_inst",
               [(r["date"], fid, r.get("institutional_investors"),
                 r.get("long_deal_volume"), r.get("short_deal_volume"),
                 r.get("long_open_interest_balance_volume"), r.get("short_open_interest_balance_volume"),
                 r.get("long_open_interest_balance_amount"), r.get("short_open_interest_balance_amount"),
                 r.get("long_deal_amount"), r.get("short_deal_amount")) for r in rows],
               ["date", "fid", "inst", "long_deal", "short_deal", "long_oi", "short_oi",
                "long_oi_amt", "short_oi_amt", "long_deal_amt", "short_deal_amt"])
    log(f"期貨({'/'.join(CONFIG['futures']['index'])})與三大法人部位(含契約金額)更新自 {start}")

def fetch_market_stat(conn, dates):
    """TWSE MI_INDEX:(1) type=MS 各證券種類成交金額;(2) type=0999* 權證分類(認購/認售/牛/熊)成交金額合計(元)"""
    kinds = {"7.認購(售)權證": "權證", "4.ETF": "ETF成交", "1.一般股票": "股票成交", "13.ETN": "ETN"}
    wclasses = [("0999", "認購"), ("0999P", "認售"), ("0999C", "牛證"), ("0999B", "熊證")]
    got = 0
    for d in dates:
        ds = d.replace("-", "")
        try:
            _throttle("www.twse.com.tw", 3.0)
            req = urllib.request.Request(
                f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ds}&type=MS&response=json", headers=UA)
            j = json.load(urllib.request.urlopen(req, timeout=40))
            rows = []
            for tb in j.get("tables", []):
                if "統計" in tb.get("title", "") and tb.get("fields", [""])[0] == "成交統計":
                    for row in tb.get("data", []):
                        k = kinds.get(str(row[0]).strip())
                        if k:
                            rows.append((d, k, float(str(row[1]).replace(",", ""))))
            got += upsert(conn, "market_stat", rows, ["date", "kind", "amount"])
        except Exception as e:
            log(f"market_stat {d} 失敗:{repr(e)[:60]}")
        for t, k in wclasses:
            try:
                _throttle("www.twse.com.tw", 3.0)
                req = urllib.request.Request(
                    f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={ds}&type={t}&response=json", headers=UA)
                j = json.load(urllib.request.urlopen(req, timeout=90))
                s = None
                for tb in j.get("tables", []):
                    f = tb.get("fields") or []
                    amt_i = next((i for i, x in enumerate(f) if str(x).startswith("成交金額")), None)
                    if amt_i is None or "每日收盤行情" not in (tb.get("title") or ""):
                        continue
                    s = 0.0
                    for row in tb.get("data", []):
                        v = num(row[amt_i])
                        if v:
                            s += v
                if s is not None:
                    got += upsert(conn, "market_stat", [(d, k, s)], ["date", "kind", "amount"])
            except Exception as e:
                log(f"market_stat {d} {k} 失敗:{repr(e)[:60]}")
    if got:
        log(f"市場成交統計(權證分類等)更新 {got} 筆")

def fetch_fut_map(conn):
    """期交所個股期貨代碼(2碼)↔ 現貨對照"""
    _throttle("www.taifex.com.tw", 1.0)
    req = urllib.request.Request("https://www.taifex.com.tw/cht/2/stockLists", headers=UA)
    with urllib.request.urlopen(req, timeout=90) as r:
        html = r.read().decode("utf-8", "replace")
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        cells = [re.sub(r"<[^>]*>", "", c).replace("\r", "").replace("\n", "").replace("\t", "").strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(cells) >= 5 and re.fullmatch(r"[A-Z]{2}", cells[0]) and SID_RE.fullmatch(cells[2]):
            unit = None
            for c in reversed(cells):          # 「標準型證券股數/受益權單位」欄:2,000 / 100 / 10,000
                if re.fullmatch(r"[\d,]+", c):
                    unit = float(c.replace(",", ""))
                    break
            rows.append((cells[0], cells[2], cells[3], unit or 2000.0))
    n = upsert(conn, "fut_map", rows, ["code", "stock_id", "name", "unit"])
    log(f"個股期貨對照表: {n} 檔(含契約單位)")

def fetch_stockfut_day(conn, date):
    """期交所每日成交檔(tick zip)→ 聚合個股期貨成交量值(乘數 2000 股/口)"""
    fmap = {r[0]: (r[1], r[2], r[3] or 2000.0) for r in conn.execute("SELECT code,stock_id,name,unit FROM fut_map")}
    if not fmap:
        return 0
    codes3 = {c + "F": c for c in fmap}   # tick 檔商品代號 = 2碼+F
    y, m, d = date.split("-")
    url = f"https://www.taifex.com.tw/file/taifex/Dailydownload/DailydownloadCSV/Daily_{y}_{m}_{d}.zip"
    _throttle("www.taifex.com.tw", 2.0)
    import io as _io, zipfile as _zip
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            raw = r.read()
        zf = _zip.ZipFile(_io.BytesIO(raw))
    except Exception as e:
        log(f"  個股期貨 {date} 無成交檔: {repr(e)[:80]}")
        return 0
    d8 = f"{y}{m}{d}"
    agg = {}
    with zf.open(zf.namelist()[0]) as f:
        f.readline()
        for bline in f:
            parts = bline.decode("big5", "replace").split(",")
            if len(parts) < 6 or parts[0].strip() != d8:
                continue
            code = parts[1].strip()
            if code not in codes3:
                continue
            try:
                price, qty = float(parts[4]), float(parts[5])
            except ValueError:
                continue
            contract = parts[2].strip()
            a = agg.setdefault(code, {"vol2": 0.0, "val2": 0.0, "near": {}})
            a["vol2"] += qty
            a["val2"] += price * qty
            if re.fullmatch(r"\d{6}", contract):
                a["near"][contract] = price   # 依檔案順序,最後一筆為近收
    rows = []
    for code, a in agg.items():
        sid, _, unit = fmap[codes3[code]]
        near_c = min(a["near"]) if a["near"] else None
        rows.append((date, code, sid, a["vol2"] / 2, a["val2"] / 2 * unit, a["near"].get(near_c)))
    n = upsert(conn, "stockfut_daily", rows, ["date", "code", "stock_id", "volume", "value", "close_near"])
    log(f"  個股期貨 {date}: {n} 檔(成交檔 {len(raw)//1024//1024}MB)")
    return n

# ---------------------------------------------------------------- 大小單分解(需 FinMind sponsor;register 自動略過)
def _fm_probe(dataset, **params):
    """單次不重試的權限探測;回 (True, data) 或 (False, 錯誤字串)"""
    if _FM["blocked"]:
        return False, "額度保護中,略過探測"
    q = urllib.parse.urlencode(dict(dataset=dataset, **params))
    req = urllib.request.Request(f"https://api.finmindtrade.com/api/v4/data?{q}",
                                 headers={"Authorization": "Bearer " + TOKEN})
    _fm_count()
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return True, (json.load(r).get("data") or [])
    except urllib.error.HTTPError as e:
        return False, e.read()[:150].decode("utf-8", "replace")
    except Exception as e:
        return False, repr(e)[:120]

def _classify_ticks(ticks, day_volume_shares):
    """四層大小單分類:
    ① meta-order 重組:同秒+同方向連續成交合併(逐筆撮合下一張市價單掃簿會印成多筆)
    ② 單位自動偵測:Σvolume 對照官方日成交量(股),判斷 tick volume 是張或股
    ③ 金額自適應分級:特大=max(500萬,P99)、大=max(100萬,P95)、小<max(30萬,P50),餘為中單
    ④ 方向:TickType 1=外盤(主動買)/2=內盤(主動賣)/0→tick rule 補
    回傳各級 buy/sell 金額(元)與 meta-order 數"""
    if not ticks:
        return None
    sum_v = sum(t.get("volume") or 0 for t in ticks)
    if sum_v <= 0:
        return None
    unit = 1000.0 if (day_volume_shares and 0.5 < (day_volume_shares / (sum_v * 1000)) < 2) else 1.0
    metas = []
    prev_price, prev_dir = None, 1
    cur = None
    for t in sorted(ticks, key=lambda x: str(x.get("Time") or x.get("time") or "")):
        px = t.get("deal_price") or 0
        vol = (t.get("volume") or 0) * unit          # → 股
        tt = t.get("TickType")
        if tt == 1:
            d = 1
        elif tt == 2:
            d = -1
        else:                                        # tick rule
            d = prev_dir if (prev_price is None or px == prev_price) else (1 if px > prev_price else -1)
        sec = str(t.get("Time") or t.get("time") or "")[:8]
        if cur and cur["sec"] == sec and cur["d"] == d:
            cur["amt"] += px * vol
        else:
            if cur:
                metas.append(cur)
            cur = {"sec": sec, "d": d, "amt": px * vol}
        prev_price, prev_dir = px, d
    if cur:
        metas.append(cur)
    amts = sorted(m["amt"] for m in metas)
    if not amts:
        return None
    def pct(p):
        return amts[min(len(amts) - 1, int(len(amts) * p))]
    XL, BIG, SM = max(5e6, pct(0.99)), max(1e6, pct(0.95)), max(3e5, pct(0.50))
    out = {k: 0.0 for k in ("xl_buy", "xl_sell", "big_buy", "big_sell", "mid_buy", "mid_sell", "sm_buy", "sm_sell")}
    for m in metas:
        lv = "xl" if m["amt"] >= XL else ("big" if m["amt"] >= BIG else ("sm" if m["amt"] < SM else "mid"))
        out[f"{lv}_{'buy' if m['d'] > 0 else 'sell'}"] += m["amt"]
    out["n_meta"] = len(metas)
    return out

def fetch_ticks_bigsmall(conn):
    """自選股逐檔抓最新交易日逐筆 → 大小單分解入庫;register 等級自動略過(升級 sponsor 後自動啟用)"""
    conn.execute("""CREATE TABLE IF NOT EXISTS bigsmall_daily(
        date TEXT, stock_id TEXT, xl_buy REAL, xl_sell REAL, big_buy REAL, big_sell REAL,
        mid_buy REAL, mid_sell REAL, sm_buy REAL, sm_sell REAL, n_meta REAL,
        PRIMARY KEY(date, stock_id))""")
    conn.commit()
    days = trading_days(conn)
    if not days:
        return
    d0 = days[-1]
    # 權限探測一天一次就夠(register 等級每次探測都白耗 1 次額度;升級 sponsor 後隔天自動啟用)
    today = dt.datetime.now(TPE).date().isoformat()
    r = conn.execute("SELECT value FROM meta WHERE key='bigsmall_noaccess'").fetchone()
    if r and r[0] == today:
        return
    ok, res = _fm_probe("TaiwanStockPriceTick", data_id=CONFIG["watchlist"][0], date=d0)
    if not ok:
        if "level is register" in str(res) or "level is free" in str(res).lower():
            conn.execute("INSERT OR REPLACE INTO meta VALUES('bigsmall_noaccess', ?)", (today,))
            conn.commit()
            log("大小單分解:逐筆資料需 FinMind sponsor,今日不再探測(升級後自動啟用)")
        else:
            log(f"大小單分解探測失敗,略過: {str(res)[:80]}")
        return
    log("大小單分解:sponsor 權限已解鎖,開始分析")
    for sid in CONFIG["watchlist"]:
        try:
            ticks = res if sid == CONFIG["watchlist"][0] else fm("TaiwanStockPriceTick", data_id=sid, date=d0)
            dayv = conn.execute("SELECT volume FROM watch_price WHERE stock_id=? AND date=?", (sid, d0)).fetchone()
            c = _classify_ticks(ticks, dayv[0] if dayv else None)
            if c:
                upsert(conn, "bigsmall_daily",
                       [(d0, sid, c["xl_buy"], c["xl_sell"], c["big_buy"], c["big_sell"],
                         c["mid_buy"], c["mid_sell"], c["sm_buy"], c["sm_sell"], c["n_meta"])],
                       ["date", "stock_id", "xl_buy", "xl_sell", "big_buy", "big_sell",
                        "mid_buy", "mid_sell", "sm_buy", "sm_sell", "n_meta"])
        except Exception as e:
            log(f"  {sid} 大小單失敗: {repr(e)[:80]}")
    log(f"大小單分解完成({d0})")

# ---------------------------------------------------------------- 央行統計(月頻:外資台幣存款池、外匯即期量)
def fetch_cbc_pools(conn):
    """cpx.cbc.gov.tw DataAPI:
       EF03M01 → 外國人新台幣存款(億) = 外資停泊池
       EG47M01 → 日平均外匯交易量-即期(百萬美元) = 熱錢量能(月均)"""
    def cbc(fid):
        _throttle("cpx.cbc.gov.tw", 1.0)
        req = urllib.request.Request(f"https://cpx.cbc.gov.tw/API/DataAPI/Get?FileName={fid}", headers=UA)
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.load(r)
    conn.execute("CREATE TABLE IF NOT EXISTS cbc_monthly(month TEXT, item TEXT, value REAL, PRIMARY KEY(month,item))")
    try:
        j = cbc("EF03M01")   # row = [period, (金額,年增率)×8科目];外國人新台幣存款=第6科目 → idx 11
        rows = [(r[0].replace("M", "-"), "foreign_twd_yi", num(r[11])) for r in j["data"]["dataSets"] if len(r) > 11]
        upsert(conn, "cbc_monthly", rows, ["month", "item", "value"])
        log(f"央行 外國人新台幣存款: {len(rows)} 期,最新 {rows[-1][0]} = {rows[-1][2]} 億")
    except Exception as e:
        log(f"央行 EF03M01 失敗(沿用舊值): {repr(e)[:90]}")
    try:
        j = cbc("EG47M01")   # 顧客即期 idx5 + 銀行間即期 idx19(百萬美元/日均)
        rows = []
        for r in j["data"]["dataSets"]:
            if len(r) > 19 and num(r[5]) is not None and num(r[19]) is not None:
                rows.append((r[0].replace("M", "-"), "fx_spot_musd", num(r[5]) + num(r[19])))
        upsert(conn, "cbc_monthly", rows, ["month", "item", "value"])
        log(f"央行 外匯即期日均量: {len(rows)} 期,最新 {rows[-1][0]} = {rows[-1][2]:.0f} 百萬美元")
    except Exception as e:
        log(f"央行 EG47M01 失敗(沿用舊值): {repr(e)[:90]}")

# ---------------------------------------------------------------- 官方指數備援
def _taiex_from_mi_index():
    """證交所「每日收盤行情-價格指數」(MI_INDEX type=IND):收盤後最早出現當日加權指數的官方來源。
    實測 2026-12-01 14:15 已有當日收盤,同一時間 FMTQIK(官網與開放資料)和 FinMind 都還停在前一天。
    指定「今天」去問:休市日或資料還沒產生時證交所回 stat≠OK → None,不會把前一天當成今天。
    回傳 (date, close, chg) 或 None。"""
    today8 = dt.datetime.now(TPE).strftime("%Y%m%d")
    j = http_json(twse_url("afterTrading/MI_INDEX", date=today8, type="IND"), tries=2, timeout=40, gap=1.0)
    d8 = str(j.get("date") or "")
    if j.get("stat") != "OK" or d8 != today8:
        return None
    for t in j.get("tables", []):
        f = t.get("fields") or []
        if "收盤指數" not in f:
            continue
        ic = f.index("收盤指數")
        isg = f.index("漲跌(+/-)") if "漲跌(+/-)" in f else None
        idf = f.index("漲跌點數") if "漲跌點數" in f else None
        for row in t.get("data", []):
            if str(row[0]).strip() != "發行量加權股價指數":
                continue
            close = num(row[ic])
            diff = num(row[idf]) if idf is not None else None
            sg = re.sub(r"<[^>]*>", "", str(row[isg])) if isg is not None else ""
            chg = None if diff is None else (-diff if "-" in sg else diff)
            if close:
                return f"{d8[:4]}-{d8[4:6]}-{d8[6:]}", close, chg
    return None

def fetch_index_official(conn):
    """加權指數日資料的官方備援。整條管線的「交易日曆」與網頁的資料日期都以 index_daily 的加權指數為準;
    那一列原本只來自 FinMind —— FinMind 晚到(或額度用完)時,當天的全市場快照就跟著晚。
    兩段都只「補缺」,FinMind 已有的完整列不覆寫:
      1. 證交所收盤行情(MI_INDEX):最早,但只有收盤與漲跌 → 先讓今天成為交易日,快照得以開始;
      2. 證交所開放資料(FMTQIK):較晚,帶成交量值 → 把第 1 步缺的量值補上。
    回傳第 1 步「只有收盤價」補上的日期清單(呼叫端在快照沒抓成時要把它撤回,免得網頁切到今天卻是空的)。"""
    cols = ["date", "index_id", "close", "spread", "volume", "amount"]
    have = {r[0]: r[1] for r in conn.execute(
        "SELECT date, amount FROM index_daily WHERE index_id='TAIEX' AND close IS NOT NULL")}
    early = []
    try:
        r = _taiex_from_mi_index()
        if r and r[0] not in have:
            upsert(conn, "index_daily", [(r[0], "TAIEX", r[1], r[2], None, None)], cols)
            have[r[0]] = None
            early.append(r[0])
            log(f"加權指數 {r[0]} 由證交所收盤行情先行補上(收 {r[1]});成交量值稍後補齊")
    except Exception as e:
        _NET["twse_fail"] += 1
        log(f"證交所收盤指數(MI_INDEX)取得失敗(改試開放資料): …{str(e)[-140:]}")
        try:     # 官網被擋 → 開放資料主機的同一張表(較晚更新,但連得上)
            today = dt.datetime.now(TPE).date().isoformat()
            roc7 = f"{int(today[:4]) - 1911}{today[5:7]}{today[8:10]}"
            for x in http_json("https://openapi.twse.com.tw/v1/exchangeReport/MI_INDEX", tries=2, timeout=40, gap=1.0):
                if str(x.get("日期") or "").strip() == roc7 and str(x.get("指數") or "").strip() == "發行量加權股價指數":
                    close, diff = num(x.get("收盤指數")), num(x.get("漲跌點數"))
                    if close and today not in have:
                        chg = None if diff is None else (-diff if "-" in str(x.get("漲跌") or "") else diff)
                        upsert(conn, "index_daily", [(today, "TAIEX", close, chg, None, None)], cols)
                        have[today] = None
                        early.append(today)
                        log(f"加權指數 {today} 由證交所開放資料(MI_INDEX)先行補上(收 {close})")
                    break
        except Exception as e2:
            log(f"證交所開放資料 MI_INDEX 取得失敗(略過): …{str(e2)[-100:]}")
    try:
        j = http_json("https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK", tries=2, timeout=40, gap=1.0)
    except Exception as e:
        log(f"證交所開放資料 FMTQIK 取得失敗(略過): {repr(e)[:80]}")
        j = []
    rows = []
    for x in j if isinstance(j, list) else []:
        d = str(x.get("Date") or "").strip()
        if not re.fullmatch(r"\d{7}", d):
            continue
        date = f"{int(d[:3]) + 1911}-{d[3:5]}-{d[5:7]}"
        close, chg = num(x.get("TAIEX")), num(x.get("Change"))
        if close is None or (date in have and have[date] is not None):
            continue                      # 已有完整列(含成交金額)→ 不動;沒有、或只有收盤價 → 補
        rows.append((date, "TAIEX", close, chg, num(x.get("TradeVolume")), num(x.get("TradeValue"))))
    if rows:
        upsert(conn, "index_daily", rows, cols)
        early = [d for d in early if d not in {r[0] for r in rows}]
        log(f"加權指數由證交所開放資料補上 {len(rows)} 日:{rows[0][0]} ~ {rows[-1][0]}(FinMind 尚未提供)")
    return early

# ---------------------------------------------------------------- 邏輯
def trading_days(conn, last_n=None):
    rows = conn.execute("SELECT DISTINCT date FROM index_daily WHERE index_id='TAIEX' ORDER BY date").fetchall()
    days = [r[0] for r in rows]
    return days[-last_n:] if last_n else days

def missing_snapshot_days(conn, candidate_days):
    have = {r[0] for r in conn.execute("SELECT DISTINCT date FROM mkt_daily").fetchall()}
    return [d for d in candidate_days if d not in have]

def do_backfill():
    conn = db()
    t0 = time.time()
    log("=== 回補開始 ===")
    start = CONFIG["watch_history_start"]
    # FinMind 的部分全部包 try:額度保護跳閘(RateLimited)時不讓整個回補中斷,
    # 沒抓完的由之後每一輪 --update 接手(個股長史每輪續補 max_full 檔)。
    for label, fn in (("股票清單", lambda: fetch_stock_info(conn)),
                      ("指數", lambda: fetch_indexes(conn, start)),
                      ("市場總計", lambda: fetch_totals(conn, start)),
                      ("匯率", lambda: fetch_fx(conn, start)),
                      ("期貨", lambda: fetch_futures(conn, start))):
        try:
            fn()
        except Exception as e:
            log(f"{label} 回補失敗(之後的增量更新會補): {repr(e)[:90]}")
    try:
        fetch_index_official(conn)
    except Exception as e:
        log(f"官方指數備援失敗(略過): {repr(e)[:80]}")
    # 全市場快照回補到 flow_history_start(完整資金流歷史窗,非只 60 天)
    flow_start = CONFIG.get("flow_history_start") or start
    snap_days = [d for d in trading_days(conn) if d >= flow_start]
    miss = missing_snapshot_days(conn, snap_days)
    log(f"全市場快照需回補 {len(miss)} 個交易日: {miss[0] if miss else '-'} ~ {miss[-1] if miss else '-'}")
    snapshot_days(conn, miss)
    try:
        chip_update_round(conn, max_full=None)   # 個股長史(chip_history_start 起;額度不夠就分幾輪補完)
        mirror_watch_from_chip(conn)
    except Exception as e:
        log(f"個股長史回補異常(之後的增量更新會續補): {repr(e)[:90]}")
    for label, fn in (("TDCC", lambda: fetch_tdcc(conn)),
                      # 權證分類成交(近 12 個交易日足夠供徽章/5日均)
                      ("市場成交統計", lambda: fetch_market_stat(conn, [d for d in trading_days(conn)[-12:]])),
                      ("央行月資料", lambda: fetch_cbc_pools(conn)),
                      ("個股期貨對照表", lambda: fetch_fut_map(conn))):
        try:
            fn()
        except Exception as e:
            log(f"{label} 回補失敗(不影響其他): {repr(e)[:90]}")
    for d in trading_days(conn)[-CONFIG.get("stockfut_backfill_days", 5):]:
        try:
            fetch_stockfut_day(conn, d)
        except Exception as e:
            log(f"個股期貨 {d} 回補失敗: {repr(e)[:80]}")
    conn.execute("INSERT OR REPLACE INTO meta VALUES('last_backfill', ?)", (dt.datetime.now(TPE).isoformat(),))
    conn.commit()
    fm_save()
    log(f"=== 回補完成,共 {time.time()-t0:.0f}s ===")

def build_summary(conn):
    last = conn.execute("SELECT MAX(date) FROM index_daily WHERE index_id='TAIEX'").fetchone()[0]
    s = {"last_date": last}
    r = conn.execute("SELECT close, spread FROM index_daily WHERE index_id='TAIEX' AND date=?", (last,)).fetchone()
    if r:
        close, spread = r
        prev = close - spread if (close is not None and spread is not None) else None
        s["taiex"] = {"close": close, "chg": spread, "chg_pct": round(spread / prev * 100, 2) if prev else None}
    rows = conn.execute("SELECT name, buy, sell FROM inst_total WHERE date=?", (last,)).fetchall()
    if rows:
        f = t = d0 = 0.0
        for n, b, sl in rows:
            netv = (b or 0) - (sl or 0)
            if n in ("Foreign_Investor", "Foreign_Dealer_Self"): f += netv
            elif n == "Investment_Trust": t += netv
            else: d0 += netv
        s["inst_net_yi"] = {"foreign": round(f / 1e8, 1), "trust": round(t / 1e8, 1), "dealer": round(d0 / 1e8, 1),
                            "total": round((f + t + d0) / 1e8, 1)}
    r = conn.execute("SELECT today_bal, yes_bal FROM margin_total WHERE date=? AND item='MarginPurchaseMoney'", (last,)).fetchone()
    if r and r[0] is not None and r[1] is not None:
        s["margin_chg_yi"] = round((r[0] - r[1]) / 1e5, 1)   # 仟元 → 億
    n = conn.execute("SELECT COUNT(*) FROM mkt_daily WHERE date=?", (last,)).fetchone()[0]
    s["snapshot_stocks"] = n
    fx = conn.execute("SELECT date,(spot_buy+spot_sell)/2 FROM fx_daily ORDER BY date DESC LIMIT 2").fetchall()
    if fx:
        s["usd_twd"] = round(fx[0][1], 3)
        if len(fx) > 1:
            s["usd_twd_chg"] = round(fx[0][1] - fx[1][1], 3)
    tx = conn.execute("SELECT date, long_oi-short_oi FROM fut_inst WHERE fid='TX' AND inst='外資' ORDER BY date DESC LIMIT 2").fetchall()
    if tx:
        s["tx_foreign_net_oi"] = int(tx[0][1])
        if len(tx) > 1:
            s["tx_foreign_net_oi_chg"] = int(tx[0][1] - tx[1][1])
    r = conn.execute("SELECT stock_id, value FROM stockfut_daily WHERE date=(SELECT MAX(date) FROM stockfut_daily) ORDER BY value DESC LIMIT 1").fetchone()
    if r:
        s["top_stockfut"] = {"stock_id": r[0], "value_yi": round(r[1] / 1e8, 1)}
    return s

def do_update():
    conn = db()
    today = dt.datetime.now(TPE).date().isoformat()
    log("=== 增量更新開始 ===")
    # 自癒式回看:一般抓近 10 天,但若資料庫有缺口(例如 CI 快取遺失、停機數日),
    # 就把 lookback 延伸到最後一筆快照之後,確保缺口被補起來(下限=flow_history_start)
    flow_start = CONFIG.get("flow_history_start") or CONFIG["watch_history_start"]
    snap_last = conn.execute("SELECT MAX(date) FROM mkt_daily").fetchone()[0]
    lookback = (dt.datetime.now(TPE).date() - dt.timedelta(days=10)).isoformat()
    if snap_last and snap_last < lookback:
        lookback = max(snap_last, flow_start)      # 有缺口 → 延伸回看以填補
    elif not snap_last:
        lookback = flow_start                       # 空庫 → 等同回補
    # 指數/總計失敗(通常是 402 額度用罄)不再讓整輪標紅:參考日停在上一筆 →
    # 新鮮度跳過會凍結所有已到位 dataset → 本輪近乎零呼叫、無資料變更即無部署,下輪額度恢復自然補上。
    # (run #92 就是 22:00 輪開頭這兩行未包 try、402 重試 3 次仍失敗 → exit 1 標紅)
    try:
        fetch_indexes(conn, lookback)
        fetch_totals(conn, lookback)
    except Exception as e:
        log(f"指數/市場總計更新失敗(額度或網路,本輪以既有資料續跑): {repr(e)[:90]}")
    early_idx = []
    try:
        early_idx = fetch_index_official(conn) or []   # 官方備援:FinMind 的指數列晚到時,今天也能先算交易日
    except Exception as e:
        log(f"官方指數備援失敗(略過): {repr(e)[:80]}")
    days = trading_days(conn)
    # 每週一或 stock_info 空 → 更新股票清單
    if dt.datetime.now(TPE).weekday() == 0 or not conn.execute("SELECT 1 FROM stock_info LIMIT 1").fetchone():
        try:
            fetch_stock_info(conn)
        except Exception as e:
            log(f"股票清單更新失敗(沿用舊表): {repr(e)[:80]}")
    try:
        fetch_etf_info(conn)                # ETF 官方分類(力道線的倍數依據),一天一次
    except Exception as e:
        log(f"ETF 官方分類更新失敗(沿用舊表/名稱規則): {repr(e)[:80]}")
    # 個股六資料集。舊版用「今天是不是交易日」(today in days)把關:排程一旦拖過午夜才跑
    # (GitHub 定時器自 2026-08-27 起每天晚 8~12 小時),today 變成隔天 → 判定非交易日 → 整段跳過,
    # 自選股與駕駛艙就停在更舊的日期(2026-11-30 的資料即如此)。現在一律以「資料新不新」決定:
    # 各表已到參考日就零呼叫,沒到才抓 —— 什麼時候跑、隔幾天才跑,都會自己追上。
    chips = {}
    try:
        chips = chip_update_round(conn)
        mirror_watch_from_chip(conn)
    except Exception as e:
        log(f"個股資料更新異常(不影響其他): {repr(e)[:120]}")
    try:
        fetch_ticks_bigsmall(conn)
    except Exception as e:
        log(f"大小單分解異常(不影響其他): {e}")
    # 補全市場快照:填補「flow 視窗內」所有缺的交易日(自癒),正常情況只差 0~1 天
    flow_days = [d for d in days if d >= flow_start]
    miss = missing_snapshot_days(conn, flow_days)
    if miss:
        log(f"快照缺 {len(miss)} 日待補:{miss[0]} ~ {miss[-1]}")
        snapshot_days(conn, miss)
    # 防呆:今天的指數列若是剛由官方備援「只憑收盤價」補上的,而全市場快照卻沒抓成(證交所/櫃買暫時失敗)
    # → 把這一列撤回,下一輪再試。否則網頁會切到「今天」卻是一片空白。
    for d in early_idx:
        n = conn.execute("SELECT COUNT(*) FROM mkt_daily WHERE date=?", (d,)).fetchone()[0]
        if n <= 500:
            conn.execute("DELETE FROM index_daily WHERE date=? AND index_id='TAIEX' AND amount IS NULL", (d,))
            conn.commit()
            log(f"{d} 全市場快照尚未取得({n} 檔)→ 先撤回當日指數列,下一輪再試")
    # 盤後資料「分批公布」自癒:收盤價 ~13:35、三大法人(T86)~15:00-16:00、融資券 ~21:00。
    # 每 30 分排程若在早段先建了當日快照,晚公布的欄位會整片 NULL 且之後不再回補
    # (2026-07-24~29 散戶/法人數字因此缺漏)。修復:
    #   - 當日:只要融資券還沒齊(margin 覆蓋率<50%)就每輪重抓整日快照 → 法人 16:00 後、
    #     融資 21:00 後自動補齊;齊了就不再抓。upsert 冪等,單日僅 ~7 個請求。
    #   - 過去日:偵測法人(total_net)或融資(margin_bal)覆蓋率過低者重抓。
    heal = []
    for d in flow_days[-10:]:
        r = conn.execute("SELECT COUNT(*), "
                         "SUM(CASE WHEN margin_bal IS NOT NULL THEN 1 ELSE 0 END), "
                         "SUM(CASE WHEN total_net IS NOT NULL THEN 1 ELSE 0 END) "
                         "FROM mkt_daily WHERE date=?", (d,)).fetchone()
        n, mb, ti = (r[0] or 0), (r[1] or 0), (r[2] or 0)
        if n <= 500:
            continue                      # 空/殘缺日由上面的 missing 流程處理
        if mb < n * 0.7 or ti < n * 0.7:     # 全到約 9 成;只到上櫃一邊約 4 成 → 7 成以下一律視為未齊
            heal.append(d)
    if heal:
        log(f"盤後欄位未齊(法人/融資券),重抓 {len(heal)} 日快照:{heal}")
        snapshot_days(conn, heal)
    for label, fn in (("匯率", fetch_fx), ("期貨", fetch_futures)):
        try:
            fn(conn, lookback)
        except Exception as e:
            log(f"{label}更新失敗(額度或網路,下輪續抓): {repr(e)[:90]}")
    # 市場成交統計(權證金額等):補最近缺的交易日
    have_ms = {r[0] for r in conn.execute("SELECT DISTINCT date FROM market_stat WHERE kind='認購'").fetchall()}
    need_ms = [x for x in days[-5:] if x not in have_ms]
    if need_ms:
        try:
            fetch_market_stat(conn, need_ms)
        except Exception as e:
            log(f"市場成交統計更新失敗(不影響其他): {e}")
    try:
        fetch_cbc_pools(conn)
    except Exception as e:
        log(f"央行月資料更新失敗(不影響其他): {e}")
    if dt.datetime.now(TPE).weekday() == 0 or not conn.execute("SELECT 1 FROM fut_map LIMIT 1").fetchone():
        try:
            fetch_fut_map(conn)
        except Exception as e:
            log(f"個股期貨對照表更新失敗(沿用舊表): {e}")
    have_sf = {r[0] for r in conn.execute("SELECT DISTINCT date FROM stockfut_daily").fetchall()}
    for d in [x for x in days[-3:] if x not in have_sf]:
        try:
            fetch_stockfut_day(conn, d)
        except Exception as e:
            log(f"個股期貨 {d} 更新失敗: {e}")
    # TDCC:每日抓一次無妨,只有出新週資料才會新增
    try:
        fetch_tdcc(conn)
    except Exception as e:
        log(f"TDCC 更新失敗(不影響其他資料): {e}")
    conn.execute("INSERT OR REPLACE INTO meta VALUES('last_update', ?)", (dt.datetime.now(TPE).isoformat(),))
    conn.commit()
    fm_save()
    s = build_summary(conn)
    s["trading_day"] = today in trading_days(conn)
    s["today"] = today
    # ---- 資料到齊度(供 run_loop.py 判斷「今天的盤後資料齊了沒、要不要繼續等」)----
    last = s.get("last_date")
    pool_n = chips.get("pool") or 0
    fresh = chips.get("fresh") or {}
    r = conn.execute("SELECT COUNT(*), SUM(CASE WHEN margin_bal IS NOT NULL THEN 1 ELSE 0 END), "
                     "SUM(CASE WHEN total_net IS NOT NULL THEN 1 ELSE 0 END) FROM mkt_daily WHERE date=?",
                     (last,)).fetchone()
    n, mb, ti = (r[0] or 0), (r[1] or 0), (r[2] or 0)
    snap_ok = n > 500 and mb >= n * 0.7 and ti >= n * 0.7
    tot_ok = bool(conn.execute("SELECT 1 FROM inst_total WHERE date=? LIMIT 1", (last,)).fetchone()) and \
        bool(conn.execute("SELECT 1 FROM margin_total WHERE date=? LIMIT 1", (last,)).fetchone())
    none = chips.get("none") or {}
    # 到齊 = 每個資料集「已到 + 確認當日無」≥ 95%,而且真的抓到的 ≥ 80%(防止大面積失敗被當成到齊)
    chips_ok = bool(pool_n) and chips.get("ref") == last and all(
        v + none.get(k, 0) >= pool_n * 0.95 and v >= pool_n * 0.8 for k, v in fresh.items())
    s["chips"] = {"ref": chips.get("ref"), "pool": pool_n, "fresh": fresh, "none": none,
                  "waiting": chips.get("waiting") or [], "limited": chips.get("limited"),
                  "calls": chips.get("calls")}
    s["snapshot"] = {"n": n, "margin": mb, "inst": ti}
    s["fm_used_60m"] = fm_used()
    s["twse_blocked"] = _NET["twse_fail"] > 0     # run_loop 據此換一台機器(新 IP)再試
    s["complete"] = bool(snap_ok and tot_ok and chips_ok)
    print("SUMMARY " + json.dumps(s, ensure_ascii=False), flush=True)
    log("=== 增量更新完成 ===" + ("(最新交易日資料已全部到齊)" if s["complete"] else ""))
    return s

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true")
    ap.add_argument("--update", action="store_true")
    ap.add_argument("--chips", action="store_true", help="只跑籌碼駕駛艙長史(chip_*)")
    ap.add_argument("--sid", help="--chips 限定單檔,例:--chips --sid 2330")
    a = ap.parse_args()
    if a.chips:
        c = db()
        try:   # 先更新指數 → 新鮮度參考日誠實;失敗就用既有參考日(保守,只會少跳過)
            fetch_indexes(c, (dt.datetime.now(TPE).date() - dt.timedelta(days=10)).isoformat())
        except Exception as e:
            log(f"指數更新失敗,以既有參考日續跑: {repr(e)[:80]}")
        if a.sid:      # 指定單檔 = 強制把六個資料集都重抓一次(不看新鮮度)
            fetch_chip_history(c, a.sid, full=False, ref=None)
            if a.sid != CHIP_INDEX:
                rebuild_chip_adj(c, a.sid)
            c.commit()
        else:
            chip_update_round(c)
        mirror_watch_from_chip(c)
        fm_save()
    elif a.backfill:
        do_backfill()
    elif a.update:
        do_update()
    else:
        ap.print_help()
