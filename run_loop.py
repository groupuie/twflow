#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""盤後更新「接力迴圈」—— 啟動一次,在同一個工作裡每 30 分鐘跑一輪 run_daily.py,直到今天的盤後資料到齊。

為什麼需要它
  GitHub Actions 的定時排程(schedule)自 2026-08-27 起嚴重延遲:每條 cron 每天只觸發一次、而且晚 8~12 小時。
  原本「13:30–22:00 每 30 分跑一次」的設計,實際變成每天只在半夜跑到 1 次。
  現在改由盤中採集器在 13:36 把這支迴圈叫起來(手動派工 workflow_dispatch 不受排程延遲影響),
  迴圈自己看時鐘,不再依賴 GitHub 的定時器。

什麼時候收工(擇一)
  - 今天的盤後資料全部到齊(run_daily 的 FINAL.complete)
  - 到了 --end(預設 22:15)還沒齊 → 繼續等,最晚到 --hard-end(預設 27:00 = 隔天凌晨 3 點;
    證交所官網白天常擋雲端機房的連線,法人/融資券有時要到深夜才抓得到,所以跨過午夜繼續試)
  - 確認今天休市(15:30 之後最新交易日仍不是今天)
  - 這個工作快到 GitHub 單一工作 6 小時上限 → 印出 NEXT continue,由 workflow 重新派工接續
  - 這一輪證交所官網擋了這台機器的連線 → 下一個時段印出 NEXT continue,換一台機器(新 IP)接手

用法
  python3 run_loop.py                 # 接力迴圈(GitHub Actions 用)
  python3 run_loop.py --once          # 只跑一輪(等同 run_daily.py,但會輸出 NEXT)
"""
import argparse, datetime as dt, json, os, subprocess, sys, time
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
TPE = ZoneInfo("Asia/Taipei")


def now():
    return dt.datetime.now(TPE)


def hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def say(msg):
    print(f"[loop {now():%H:%M:%S}] {msg}", flush=True)


def one_round():
    """跑一輪 run_daily.py;回傳 (returncode, FINAL dict)"""
    p = subprocess.Popen([sys.executable, os.path.join(BASE, "run_daily.py")],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    final = {}
    for line in p.stdout:                      # 逐行轉印,Actions 記錄才看得到即時進度
        sys.stdout.write(line)
        if line.startswith("FINAL "):
            try:
                final = json.loads(line[6:])
            except Exception:
                pass
    sys.stdout.flush()
    return p.wait(), final


def emit_next(v, why):
    say(f"收工:{why} → NEXT {v}")
    print(f"NEXT {v}", flush=True)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"next={v}\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--every", type=int, default=30, help="每幾分鐘一輪")
    ap.add_argument("--offset", type=int, default=10, help="對齊到每小時的第幾分(10 → :10/:40)")
    ap.add_argument("--end", default="22:15")
    ap.add_argument("--hard-end", default="27:00", help="最晚收工時間;可超過 24:00(27:00 = 隔天 03:00)")
    ap.add_argument("--max-hours", type=float, default=5.2, help="單一工作最長執行時數(GitHub 上限 6 小時)")
    a = ap.parse_args()

    t0 = time.time()
    # 這個迴圈負責哪一個交易日:凌晨 03:15 以前啟動的,一定是前一天的迴圈交棒過來的(還在等晚到的資料)
    day0 = (now() - dt.timedelta(hours=3, minutes=15)).date()
    fails = rounds = 0
    while True:
        rounds += 1
        say(f"第 {rounds} 輪開始")
        rc, fin = one_round()
        if rc != 0 or not fin.get("ok"):
            fails += 1
            say(f"本輪失敗(rc={rc},stage={fin.get('stage')});連續 {fails} 次")
            if fails >= 3:
                emit_next("done", "連續 3 輪失敗")
                sys.exit(1)
        else:
            fails = 0
        if a.once:
            emit_next("done", "單輪模式")
            return
        t = now()
        m = t.hour * 60 + t.minute + (t.date() - day0).days * 1440     # 從啟動那天 00:00 起算的分鐘數(跨過午夜會超過 1440)
        today = day0.isoformat()                                         # 這個迴圈負責的那個交易日
        chips = fin.get("chips") or {}
        traded = (bool(fin.get("trading_day")) and t.date() == day0) or chips.get("ref") == today \
            or fin.get("last_date") == today
        if fin.get("complete") and fin.get("last_date") == today:
            emit_next("done", f"{today} 盤後資料已全部到齊")
            return
        if not traded and m >= hm("15:30"):
            emit_next("done", "今天沒有交易資料(休市)")
            return
        if m >= hm(a.hard_end):
            emit_next("done", f"已到最晚收工時間 {a.hard_end},仍有資料未到(之後的喚醒補抓輪會接手)")
            return
        if m >= hm(a.end) and not traded:
            emit_next("done", "非交易日")
            return
        # 下一輪:對齊到 :offset / :offset+every …,且至少隔 3 分鐘
        nxt = ((m + 3 - a.offset) // a.every + 1) * a.every + a.offset
        wait = (nxt - m) * 60 - t.second
        if (time.time() - t0 + wait) / 3600 + 0.15 > a.max_hours:
            emit_next("continue", "接近單一工作時數上限,交給下一棒")
            return
        if fin.get("twse_blocked"):
            # 證交所官網偶爾會直接切斷雲端機房的連線(以 IP 為單位)。同一個工作從頭到尾是同一個 IP,
            # 留在這裡重試多半還是被擋 → 等到下一個時段,交給新的工作(新機器、新 IP)去跑。
            say(f"證交所擋了這台機器的連線 → {nxt // 60 % 24:02d}:{nxt % 60:02d} 換一台機器再試")
            time.sleep(max(5, wait))
            emit_next("continue", "證交所連線被擋,換一台機器(新 IP)接手")
            return
        lab = {"price": "價格", "inst": "法人", "margin": "融資券", "foreign": "外資持股", "sbl": "借券", "daytrade": "當沖"}
        none = chips.get("none") or {}
        pend = [lab.get(k, k) for k, v in (chips.get("fresh") or {}).items()
                if v + none.get(k, 0) < (chips.get("pool") or 0) * 0.95]
        say(f"等到 {nxt // 60 % 24:02d}:{nxt % 60:02d} 再跑下一輪"
            + (f"(個股尚缺:{'、'.join(pend)})" if pend else "")
            + (f";FinMind 近 60 分 {fin.get('fm_used_60m')} 次" if fin.get("fm_used_60m") is not None else ""))
        time.sleep(max(5, wait))


if __name__ == "__main__":
    main()
