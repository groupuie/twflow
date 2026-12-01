#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""排程接力與喚醒 —— 不靠 GitHub 定時器也能準時運作的派工邏輯(只在 GitHub Actions 裡執行)。

背景
  GitHub Actions 的定時排程(schedule)自 2026-08-27 起全平台性地嚴重延遲:
  每條 cron 每天大約只觸發一次,而且比設定時間晚 8~12 小時。
  但「手動派工」(workflow_dispatch)是即時的,而且 workflow 可以用內建的 GITHUB_TOKEN 派工給別的 workflow。
  所以現在的設計是「接力」:

    喚醒(wake.yml)──► 盤中採集(intraday.yml:先等到 08:45,採集到收盤)
                              │ 13:36 準時派工
                              ▼
                        盤後更新(daily.yml:接力迴圈,每 30 分一輪,資料到齊即收工)

  一天只需要「一次」喚醒就能把整天帶起來;喚醒的來源越多越保險:
    1. wake.yml 的 24 條 cron(每小時一條。雖然都會延遲,但 24 條錯開,幾乎每個時段都會有一條響)
    2. 推一個 commit 到 kick 分支(任何有推送權限的工具都能當鬧鐘,例如 Claude 的排程任務)
    3. Actions 頁面手動按 Run workflow
  每次喚醒做的事都一樣且可重複執行(該啟動的沒啟動才啟動,已在跑的不會重複派)。

用法
  python3 sched.py wake                  # 依現在的台北時間,把今天該跑的東西叫起來
  python3 sched.py kick-daily [--after 13:30]   # 盤後迴圈沒在跑才派工
  python3 sched.py dispatch daily.yml mode=loop # 直接派工(接力下一棒用)
  python3 sched.py wait-until 08:45      # 等到指定時間(盤中採集的前置等待)
  python3 sched.py status                # 只印出目前判斷,不派工
"""
import datetime as dt, json, os, subprocess, sys, time
from zoneinfo import ZoneInfo

TPE = ZoneInfo("Asia/Taipei")
REPO = os.environ.get("GITHUB_REPOSITORY") or "groupuie/twflow"
REF = os.environ.get("TWFLOW_WORKFLOW_REF") or "gh-pages"      # workflow 檔所在分支(repo 預設分支)
DRY = False


def now():
    return dt.datetime.now(TPE)


def hm(s):
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def say(msg):
    print(f"[sched {now():%m-%d %H:%M:%S}] {msg}", flush=True)


def gh(*args):
    try:
        return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=90)
    except Exception as e:                  # gh 不存在或逾時 → 當成一次失敗的呼叫
        return subprocess.CompletedProcess(args, 1, "", repr(e))


def runs(workflow, limit=15):
    """最近的執行紀錄;查不到回 None(與「沒有紀錄」的空清單不同)"""
    r = gh("run", "list", "-R", REPO, "--workflow", workflow, "--limit", str(limit),
           "--json", "databaseId,status,conclusion,createdAt,event")
    if r.returncode != 0:
        say(f"查詢 {workflow} 執行紀錄失敗:{(r.stderr or '')[-160:].strip()}")
        return None
    try:
        return json.loads(r.stdout or "[]")
    except Exception:
        return None


def tpe(iso):
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TPE)


def active(rs):
    return [x for x in rs if x.get("status") != "completed"]


def dispatch(workflow, **inputs):
    args = ["workflow", "run", workflow, "-R", REPO, "--ref", REF]
    for k, v in inputs.items():
        args += ["-f", f"{k}={v}"]
    if DRY:
        say(f"(status 模式)會派工:{workflow} {inputs or ''}")
        return True
    for i in range(3):                      # 派工 API 偶爾會暫時失敗,重試三次
        r = gh(*args)
        if r.returncode == 0:
            say(f"已派工:{workflow} {inputs or ''}")
            return True
        say(f"派工 {workflow} 失敗({i + 1}/3):{(r.stderr or '')[-200:].strip()}")
        time.sleep(8 * (i + 1))
    return False


def kick_intraday(t):
    """今天(台北日期)還沒有任何一次盤中採集在跑/跑完 → 派工"""
    rs = runs("intraday.yml")
    if rs is not None:
        today = [x for x in rs if tpe(x["createdAt"]).date() == t.date()]
        if any(x.get("status") != "completed" or x.get("conclusion") == "success" for x in today):
            say("盤中採集:今天已啟動或已完成,不重複派工")
            return False
    return dispatch("intraday.yml")


def kick_daily(t, mode="loop", min_gap_min=50):
    """盤後更新沒有在跑/排隊,而且上一次不是剛跑完 → 派工"""
    rs = runs("daily.yml")
    if rs is None:
        say("盤後更新:查不到執行紀錄,保守起見這次不派工")
        return False
    if active(rs):
        say("盤後更新:正在執行或排隊中,不重複派工")
        return False
    if rs:
        last = max(tpe(x["createdAt"]) for x in rs)
        gap = (t - last).total_seconds() / 60
        if gap < min_gap_min:
            say(f"盤後更新:{gap:.0f} 分鐘前才啟動過,這次不派工")
            return False
    return dispatch("daily.yml", mode=mode)


def wake():
    t = now()
    m = t.hour * 60 + t.minute
    wd = t.weekday() < 5
    say(f"喚醒:台北時間 {t:%a %H:%M}" + ("(平日)" if wd else "(週末)"))
    if wd and hm("03:15") <= m < hm("13:30"):
        # 盤前/盤中:把盤中採集叫起來。08:45 前啟動的,intraday workflow 自己會先等到 08:45 才開始採集。
        kick_intraday(t)
    elif wd and hm("13:30") <= m < hm("22:30"):
        # 收盤後:盤後接力迴圈沒在跑就叫起來;今天完全沒採集過也補一次(收盤快照+官方回補,產出完整當日曲線)
        kick_intraday(t)
        kick_daily(t, "loop")
    else:
        # 深夜與週末:隔一段時間補跑一輪(補晚公布的資料、週末才出的集保週資料;沒新資料就幾乎零成本)
        kick_daily(t, "once", min_gap_min=(180 if wd else 360))


def wait_until(target, max_min=345):
    """等到台北時間 target(HH:MM)。已經過了就立刻返回;要等超過 max_min(單一工作 6 小時上限)就放棄。"""
    t = now()
    wait = hm(target) * 60 - (t.hour * 3600 + t.minute * 60 + t.second)
    if wait <= 0:
        say(f"已過 {target},不必等")
        return 0
    if wait > max_min * 60:
        say(f"離 {target} 還有 {wait / 3600:.1f} 小時,超過單一工作可等待的上限 → 不等、直接結束")
        return 2
    say(f"等到 {target}(約 {wait / 60:.0f} 分鐘)…")
    while True:
        t = now()
        left = hm(target) * 60 - (t.hour * 3600 + t.minute * 60 + t.second)
        if left <= 0:
            break
        if left > 330:
            say(f"…還有 {left / 60:.0f} 分鐘")
        time.sleep(min(300, left))
    say(f"{target} 到了")
    return 0


def main():
    global DRY
    a = sys.argv[1:]
    cmd = a[0] if a else ""
    if cmd == "status":
        DRY = True
        for wf in ("intraday.yml", "daily.yml", "wake.yml"):
            rs = runs(wf, 5) or []
            say(wf + ": " + ", ".join(f"{tpe(x['createdAt']):%m-%d %H:%M} {x.get('status')}/{x.get('conclusion') or '-'}"
                                      for x in rs[:5]))
        wake()
    elif cmd == "wake":
        wake()
    elif cmd == "kick-daily":
        t = now()
        if "--after" in a and t.hour * 60 + t.minute < hm(a[a.index("--after") + 1]):
            say("還沒到盤後時段,不派工")
            return
        if t.weekday() >= 5:
            say("週末,不派盤後迴圈")
            return
        kick_daily(t, "loop", min_gap_min=5)
    elif cmd == "dispatch" and len(a) >= 2:
        sys.exit(0 if dispatch(a[1], **dict(x.split("=", 1) for x in a[2:])) else 1)
    elif cmd == "wait-until" and len(a) >= 2:
        rc = wait_until(a[1])
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as f:
                f.write(f"skip={'true' if rc == 2 else 'false'}\n")
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
