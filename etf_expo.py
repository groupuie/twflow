#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ETF 的「台股部位倍數」—— 儀表板「力道線」用。

力道線要回答的是「部位往哪押、押多大」,所以 ETF 的買賣金額要先換算成它代表的台股部位:

    一般台股 ETF(0050、高股息、主動式台股…)   1 元 = 1 元部位    → 倍數  1
    台股正2(00631L…)                           1 元 = 2 元部位    → 倍數  2
    台股反1(00632R…)                           1 元 = −1 元部位   → 倍數 −1(買進=看空)
    債券、海外、原物料、匯率、貨幣型 ETF         不是台股部位       → 倍數  0

判斷順序(前面有答案就不往下):
  1. config.json 的 flow_exposure.override(人工覆寫;判錯時改這裡)
  2. 證交所官方「基金基本資料彙總表」(資料庫 etf_info 表):基金類型 + 是否含國外成分股
  3. config.json 的 flow_categories 類別表(槓桿ETF / 反向ETF / 債券ETF …)
  4. 代號尾碼與名稱規則(上櫃 ETF 不在官方表裡,靠這一層;屬於「猜」,儀表板上會標示檔數)
"""
import re

CAT_WEIGHT = {"大盤ETF": 1, "產業ETF": 1, "高股息ETF": 1, "槓桿ETF": 2, "反向ETF": -1,
              "債券ETF": 0, "現金(超短債)": 0, "黃金": 0}
TW_PAT = r"台灣|臺灣|台股|臺股|加權|摩台|富櫃|上櫃|櫃買|台50|臺50"
FOREIGN_PAT = (r"美|全球|國際|海外|亞太|亞洲|新興|日本|日經|東證|東証|韓|中國|上証|上證|滬|深証|恒生|香港|港股|國企|"
               r"越南|印度|歐|德國|英國|NASDAQ|那斯達克|納斯達克|S&P|標普|道瓊|費城|FANG|尖牙|羅素|"
               r"不動產|REIT|黃金|白銀|銅|石油|原油|布蘭特|天然氣|黃豆|VIX|比特幣|債")


def _lev_sign(sid, name):
    """槓桿/反向型的倍數:正2 → 2、反1 → −1;看不出來回 None。"""
    n = name or ""
    if re.search(r"正\s*(2|二|兩)", n):
        return 2
    if re.search(r"反\s*(1|一)", n):
        return -1
    if sid.endswith("L"):
        return 2
    if sid.endswith("R"):
        return -1
    return None


def weight(sid, name=None, cat=None, info=None, cfg=None, market=None):
    """回傳 (倍數, 依據)。

    info = (官方簡稱, 基金類型, 是否含國外成分股, 標的指數) 或 None(官方表沒有這一檔)。
    market = 掛牌市場('twse' / 'tpex' / None)。官方表只涵蓋上市(twse);上櫃(tpex)一律走規則。
    依據 ∈ {"覆寫", "官方", "類別表", "規則"};"規則" 表示只靠代號與名稱推測。
    """
    cfg = cfg or {}
    ovr = cfg.get("override") or {}
    if sid in ovr:
        return ovr[sid], "覆寫"
    if info:
        nm, ftype, foreign = (info[0] or name or ""), (info[1] or ""), (info[2] or "")
        if foreign == "是":
            return 0, "官方"
        if foreign == "否":
            if ftype.startswith("槓桿"):
                w = _lev_sign(sid, nm)
                return (w if w is not None else 0), "官方"
            if ftype.startswith("國內成分"):
                return 1, "官方"
            return 0, "官方"
        # 欄位空白或格式變了 → 往下用類別表與規則
    cw = dict(CAT_WEIGHT)
    cw.update(cfg.get("category_weight") or {})
    if cat in cw:
        return cw[cat], "類別表"
    n = name or ""
    tw = bool(re.search(cfg.get("tw_pattern") or TW_PAT, n))
    suf = sid[-1] if sid[-1:].isalpha() else ""
    if suf in ("B", "D", "U", "K", "T"):          # 債券 / 主動債 / 期貨商品 / 外幣加掛 / 平衡型
        return 0, "規則"
    if suf in ("L", "R"):
        return ((2 if suf == "L" else -1) if tw else 0), "規則"
    if tw:
        return 1, "規則"
    if market == "tpex":
        # 上櫃 ETF 以債券與海外為主,而且海外主動式的簡稱常常看不出來(例:主動復華金融股息、主動統一前沿科技
        # 都是全球股票)。所以上櫃的「名稱裡要明講台灣/富櫃/上櫃」才算台股部位;看不出來就不算。
        return 0, "規則"
    if re.search(cfg.get("foreign_pattern") or FOREIGN_PAT, n):
        return 0, "規則"
    return 1, "規則"      # 上市但官方表暫時沒有(新掛牌、或官方表抓不到):名稱看不出是海外 → 當一般台股 ETF
