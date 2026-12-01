#!/usr/bin/env python3
"""
kiddo-health-check.py — Kiddo POST 親子網站健檢腳本

每週三 12:10 KiddoPost-Weekly 跑完後接著呼叫,聚焦兩個關鍵指標:

  1. 過期活動清單 — articles.json 裡看似已結束的活動
  2. 未來 2 週活動數量 — 少於 4 個 = 空窗警報

額外資訊(免費附加):
  - 各週別/區域分布
  - 各 topics 文章年齡組覆蓋
  - 檔案大小

用法:
  python parent-intel-site/kiddo-health-check.py
  python parent-intel-site/kiddo-health-check.py --json     # 輸出 JSON 到 stdout
  python parent-intel-site/kiddo-health-check.py --report   # 產出 health-YYYY-WXX.md
  python parent-intel-site/kiddo-health-check.py --links    # 加驗 topics/*.html 外部引用(會連外網)

退出碼:
  0 - 健康(無異常)
  2 - 有警報(過期 ≥3 OR 未來 2 週 < 4 OR --links 抓到死連結)
  1 - 腳本本身錯誤
"""
import html as htmllib
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

try:
    sys.stdout.reconfigure(encoding="utf-8")  # 排程 OEM 終端中文 print 防亂碼
except Exception:
    pass

SITE_DIR = Path(__file__).resolve().parent
ARTICLES_JSON = SITE_DIR / "articles.json"
TOPICS_DIR = SITE_DIR / "topics"
INDEX_HTML = SITE_DIR / "index.html"

# 看到這些字眼就視為「不會過期」
YEAR_LONG_KEYWORDS = ["全年", "長期", "常設", "永久", "持續", "終年"]

# 開始日 / 進行中語意:字串只給「開始日」沒給結束日,抓到的日期是起點不是終點,
# 不可拿來判過期(否則「6/19 起」「首演起」會被誤判成當天就結束)。
ONGOING_KEYWORDS = ["起", "首演", "首場", "開園", "開展", "開幕", "登場",
                    "開唱", "開跑", "陸續", "預售", "巡演", "巡迴", "起跑"]

# 範圍符號(連接起訖日期)
RANGE_SEP = r"[~～\-－—到至]"

# 多場次活動:只抓得到首場日期,結束日不可靠 → 視為進行中
MULTI_SESSION_RE = re.compile(r"共\s*\d+\s*[場天梯次]")

# 範圍符號後接模糊詞(如「~ 暑假」「~ 另行通知」):沒有明確結束日 → 視為進行中
VAGUE_END_RE = re.compile(RANGE_SEP + r"\s*(暑假|寒假|待定|另行|連假|月底|底|陸續|預計|不定)")

# 可解析年齡組(對齊 kiddo-monthly-topic.md 的 6 大類)
AGE_GROUPS = ["0-2", "3-4", "5-6", "6-12", "0-12", "all"]


def extract_dates(s: str, default_year: int) -> list[date]:
    """從中文日期字串抓出所有 M/D 或 YYYY/M/D 日期。"""
    out = []
    # YYYY/M/D
    for m in re.finditer(r"(\d{4})/(\d{1,2})/(\d{1,2})", s):
        try:
            out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            continue
    # M/D (排除已被 YYYY/M/D 抓走的)
    cleaned = re.sub(r"\d{4}/\d{1,2}/\d{1,2}", "", s)
    for m in re.finditer(r"(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)", cleaned):
        try:
            out.append(date(default_year, int(m.group(1)), int(m.group(2))))
        except ValueError:
            continue
    return out


def has_year_long(s: str) -> bool:
    return any(kw in s for kw in YEAR_LONG_KEYWORDS)


def has_explicit_range(s: str) -> bool:
    """字串是否含「日期 範圍符號 日期」的封閉區間(如 6/21~6/28、4/3 - 9/28)。"""
    pat = r"\d{1,2}/\d{1,2}\s*" + RANGE_SEP + r"\s*\d{1,2}/\d{1,2}"
    return re.search(pat, s) is not None


def get_event_end_date(info_date_str: str, today: date) -> date | None:
    """
    從活動的 info.date 字串推測「結束日期」。
    回傳 None 代表全年型 / 進行中 / 無明確結束日(一律視為不過期)。

    重點:只有「明確封閉日期區間」或「單一明確日期」才當結束日判過期。
    碰到開始日語意(起/首演/共N場/~暑假…)就回 None,避免把進行中活動誤判成過期。
    """
    if not info_date_str:
        return None
    if has_year_long(info_date_str):
        return None
    # 多場次(共N場)/ 模糊結尾(~暑假)→ 結束日不可靠
    if MULTI_SESSION_RE.search(info_date_str) or VAGUE_END_RE.search(info_date_str):
        return None
    # 有開始日語意但「沒有」封閉日期區間 → 只有起點,視為進行中
    has_ongoing = any(kw in info_date_str for kw in ONGOING_KEYWORDS)
    if has_ongoing and not has_explicit_range(info_date_str):
        return None
    dates = extract_dates(info_date_str, today.year)
    if not dates:
        return None
    return max(dates)


def is_expired(info_date_str: str, today: date) -> bool:
    end = get_event_end_date(info_date_str, today)
    if end is None:
        return False
    return end < today


def classify_expiry(article: dict, today: date) -> dict | None:
    """判斷一篇活動的過期狀態,回傳 None 表示不算過期。

    優先序:
      1. status == "archived" → 已收起,不報(回 None)。
      2. 有明確 end_date 欄位 → 用它判過期(可自動收)。
      3. 無 end_date → 退回字串推測(已修起/首演/共N場誤判);
         字串能推出結束日且已過 → 標「需人工確認」(語意較弱)。

    回傳 dict 含 mode: "auto"(有 end_date,可自動 archive)
                 / "review"(僅字串推測,建議人工確認)。
    """
    if article.get("status") == "archived":
        return None  # 已收起,不再報

    end_date_str = article.get("end_date")
    info_date = article.get("info", {}).get("date", "")

    # 2. 明確 end_date 欄位
    if end_date_str:
        try:
            end_d = date.fromisoformat(end_date_str)
        except ValueError:
            end_d = None
        if end_d and end_d < today:
            return {
                "id": article.get("id"), "title": article.get("title"),
                "info_date": info_date, "end_date": end_date_str,
                "days_past": (today - end_d).days, "week": article.get("week"),
                "mode": "auto",
            }
        return None  # 有 end_date 但還沒過,或無法解析

    # 3. 無 end_date → 字串推測(較弱,標 review)
    if is_expired(info_date, today):
        end_d = get_event_end_date(info_date, today)
        return {
            "id": article.get("id"), "title": article.get("title"),
            "info_date": info_date,
            "end_date": end_d.isoformat() if end_d else None,
            "days_past": (today - end_d).days if end_d else None,
            "week": article.get("week"), "mode": "review",
        }
    return None


def is_in_future_window(info_date_str: str, today: date, days: int = 14) -> bool:
    """活動在未來 N 天內仍可參加(含當天)。"""
    if not info_date_str:
        return False
    if has_year_long(info_date_str):
        return True
    dates = extract_dates(info_date_str, today.year)
    if not dates:
        return False
    end = today + timedelta(days=days)
    # 任一日期在 [today, today+days] 區間,或活動橫跨此區間
    earliest = min(dates)
    latest = max(dates)
    if latest < today:
        return False
    if earliest > end:
        return False
    return True


def get_iso_week_tag(d: date) -> str:
    iso_year, iso_week, _ = d.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def check_topics() -> dict:
    """檢查 topics 資料夾文章覆蓋。"""
    if not TOPICS_DIR.exists():
        return {"exists": False, "count": 0, "files": []}
    files = sorted(TOPICS_DIR.glob("*.html"))
    return {
        "exists": True,
        "count": len(files),
        "files": [f.name for f in files],
        "newest": max((f.stat().st_mtime for f in files), default=0),
    }


# ════════════════════ 深度文章外部連結驗證 (--links) ════════════════════
# 2026-09 健檢實測出來的四條判準,純看狀態碼會全踩:
#   1. 真 404 / 410 / 451           → 死連結
#   2. 3xx 跟到底,最終 200          → 存活(要記 url_effective)
#   3. 最終網址 path 塌成 / 或 /En   → **死連結**,即使回 200
#      (政府網站檔案下架的典型行為:cdc.gov.tw/File/Get/<token> 失效不回 404,
#       靜默重導首頁。2026-09-15 的真死連結就藏在 105 個 200 裡面)
#   4. 403 → 反爬蟲,不算死。再抓一次該網域首頁,首頁也 403 = 網域級封鎖
#   另:PubMed 一律回 203,203 是存活,不要當失敗;一定要帶真實 UA,
#      沒 UA 會製造大量假 403。
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/140.0.0.0 Safari/537.36"),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
# 靜態資源不算引用來源
LINK_SKIP_HOSTS = {"fonts.googleapis.com", "fonts.gstatic.com"}
# 只開放台灣 IP 的網域:健檢機器的對外 IP 在海外(東京),連線一律 timeout。
# 2026-11-16 用台灣行動網路手機實測可開才加入;連不到時視為存活,不列需複驗。
# 有回應的狀態碼(404 等)照常判讀。新增網域前要先用台灣網路確認。
GEO_RESTRICTED_HOSTS = {"1957.mohw.gov.tw", "cfedaweb.mohw.gov.tw"}
ROOT_PATHS = {"", "/", "/En", "/en", "/En/", "/en/"}
HREF_RE = re.compile(r'href=[\'"](https?://[^\'"]+)[\'"]', re.I)


# 2026-11-15 健檢:46 個 .gov.tw 連結因憑證鏈缺 Subject Key Identifier,
# 被新版 Python SSL 驗證擋下(CERTIFICATE_VERIFY_FAILED),curl 複驗全 200。
# → 只有遇到憑證驗證錯誤時才改用不驗憑證重試一次(只讀狀態碼,不送任何資料)。
_INSECURE_CTX = ssl.create_default_context()
_INSECURE_CTX.check_hostname = False
_INSECURE_CTX.verify_mode = ssl.CERT_NONE


def _is_cert_error(e: Exception) -> bool:
    reason = getattr(e, "reason", e)
    return (isinstance(reason, ssl.SSLCertVerificationError)
            or "CERTIFICATE_VERIFY_FAILED" in str(e))


def fetch_status(url: str, timeout: int = 25,
                 _insecure: bool = False) -> tuple[int | None, str, str]:
    """回傳 (status_code, url_effective, error)。3xx 由 urllib 自動跟完。"""
    req = urllib.request.Request(url, headers=BROWSER_HEADERS, method="GET")
    ctx = _INSECURE_CTX if _insecure else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            resp.read(2048)  # 只讀開頭,避免整份 PDF 拉下來
            return resp.status, resp.geturl(), ""
    except urllib.error.HTTPError as e:
        return e.code, e.geturl() if hasattr(e, "geturl") else url, ""
    except Exception as e:
        if not _insecure and _is_cert_error(e):
            return fetch_status(url, timeout, _insecure=True)
        return None, url, f"{type(e).__name__}: {e}"


def classify_link(url: str) -> dict:
    """單一連結分類:alive / dead / blocked / error。"""
    code, final, err = fetch_status(url)
    if code is None:
        # connection reset / timeout 常是暫時性(2026-10 疾管署首掃 reset、複驗才看出是死連結)
        # → 隔幾秒重試一次再判
        time.sleep(3)
        code, final, err = fetch_status(url, timeout=40)
    out = {"url": url, "status": code, "url_effective": final, "error": err}
    if code is None:
        if urlsplit(url).hostname in GEO_RESTRICTED_HOSTS:
            out["verdict"] = "alive"
            out["reason"] = "限台灣 IP 的網域,海外連線一律 timeout(已人工確認可開)"
            return out
        out["verdict"] = "error"
        return out
    # 2026-12-01 健檢:fda.gov 對爬蟲一律導到 abuse-detection-apology 頁(首頁也一樣),
    # 是網域級封鎖,不是連結失效 → 判 blocked,不判 dead。
    orig_path = urlsplit(url).path
    final_path = urlsplit(final).path
    if "abuse-detection-apology" in final_path:
        out["verdict"] = "blocked"
        out["reason"] = "被導到反爬蟲頁(abuse-detection-apology),網域級封鎖"
        return out
    # 判準 3:最終網址塌回網域根目錄 → 檔案已下架(即使回 200)
    if (200 <= code < 300 and orig_path not in ROOT_PATHS
            and final_path in ROOT_PATHS):
        out["verdict"] = "dead"
        out["reason"] = "重導到網域根目錄(檔案已下架),狀態碼仍是 200"
        return out
    if 200 <= code < 300:
        out["verdict"] = "alive"      # 含 PubMed 的 203
        return out
    if code == 403:
        # 判準 4:首頁也 403 = 網域級 bot 封鎖,不是這條 path 失效
        host_root = f"{urlsplit(url).scheme}://{urlsplit(url).netloc}/"
        root_code, _, _ = fetch_status(host_root, timeout=15)
        out["verdict"] = "blocked"
        out["reason"] = ("網域級封鎖(首頁也 403)" if root_code == 403
                         else f"path 403 但首頁 {root_code},需人工複驗")
        return out
    if code in (404, 410, 451):
        out["verdict"] = "dead"
        out["reason"] = f"HTTP {code}"
        return out
    out["verdict"] = "error"
    out["reason"] = f"HTTP {code}"
    return out


def check_links(max_workers: int = 8) -> dict:
    """掃 topics/*.html 的外部 href,全量逐一驗(不抽樣)。"""
    if not TOPICS_DIR.exists():
        return {"checked": 0, "note": "topics/ 不存在"}
    url_sources: dict[str, list[str]] = {}
    for f in sorted(TOPICS_DIR.glob("*.html")):
        html = f.read_text(encoding="utf-8", errors="replace")
        for u in map(htmllib.unescape, HREF_RE.findall(html)):
            if urlsplit(u).netloc in LINK_SKIP_HOSTS:
                continue
            url_sources.setdefault(u, []).append(f.name)
    urls = sorted(url_sources)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        results = list(pool.map(classify_link, urls))
    for r in results:
        r["articles"] = sorted(set(url_sources[r["url"]]))
    buckets = Counter(r["verdict"] for r in results)
    return {
        "checked": len(urls),
        "alive": buckets.get("alive", 0),
        "dead": buckets.get("dead", 0),
        "blocked": buckets.get("blocked", 0),
        "error": buckets.get("error", 0),
        "dead_links": [r for r in results if r["verdict"] == "dead"],
        "blocked_links": [r for r in results if r["verdict"] == "blocked"],
        "error_links": [r for r in results if r["verdict"] == "error"],
    }


def check_files() -> dict:
    """檔案大小檢查。"""
    out = {}
    for fname in ["index.html", "articles.json"]:
        p = SITE_DIR / fname
        out[fname] = p.stat().st_size if p.exists() else 0
    return out


def main():
    today = date.today()
    week_tag = get_iso_week_tag(today)

    if not ARTICLES_JSON.exists():
        print(f"[ERROR] {ARTICLES_JSON} 不存在", file=sys.stderr)
        return 1

    with ARTICLES_JSON.open(encoding="utf-8") as f:
        articles = json.load(f)

    # === 核心檢查 1:過期活動 ===
    # status==archived 不報;有 end_date 已過 → auto;僅字串推測 → review
    expired = []
    for a in articles:
        e = classify_expiry(a, today)
        if e:
            expired.append(e)
    expired_auto = [e for e in expired if e["mode"] == "auto"]
    expired_review = [e for e in expired if e["mode"] == "review"]

    # === 核心檢查 2:未來 2 週活動 ===
    future_2w = []
    for a in articles:
        info_date = a.get("info", {}).get("date", "")
        if is_in_future_window(info_date, today, days=14):
            future_2w.append({
                "id": a.get("id"),
                "title": a.get("title"),
                "info_date": info_date,
                "region": a.get("region", a.get("category", "?")),
            })

    # === 附加資訊 ===
    week_dist = Counter(a.get("week", "?") for a in articles)
    region_dist = Counter(a.get("region", a.get("category", "?")) for a in articles)
    age_dist = Counter()
    for a in articles:
        for ag in a.get("age_range", []):
            age_dist[ag] += 1

    topics = check_topics()
    files = check_files()
    links = check_links() if "--links" in sys.argv else None

    # === 健康判斷 ===
    n_expired = len(expired)
    n_auto = len(expired_auto)
    n_review = len(expired_review)
    n_future = len(future_2w)
    alerts = []
    # auto(有 end_date 且已過)可信度高,任何 1 個都該收
    if n_auto >= 1:
        alerts.append(f"過期活動 {n_auto} 個有明確結束日已過 (可下架/標 archived)")
    # review(僅字串推測)較弱,沿用 ≥3 門檻避免噪音
    if n_review >= 3:
        alerts.append(f"另有 {n_review} 個疑似過期需人工確認 (無 end_date,字串推測)")
    if n_future < 4:
        alerts.append(f"未來 2 週可去活動只有 {n_future} 個 < 4 (空窗警報)")
    if links and links.get("dead"):
        alerts.append(f"深度文章有 {links['dead']} 個死連結 (含回 200 但重導首頁的)")

    has_alert = bool(alerts)

    result = {
        "date": today.isoformat(),
        "week_tag": week_tag,
        "total_articles": len(articles),
        "expired_count": n_expired,
        "expired_auto_count": n_auto,
        "expired_review_count": n_review,
        "expired": expired,
        "future_2w_count": n_future,
        "future_2w": future_2w,
        "week_distribution": dict(week_dist.most_common()),
        "region_distribution": dict(region_dist.most_common()),
        "age_range_distribution": dict(age_dist.most_common()),
        "topics": topics,
        "links": links,
        "file_sizes": files,
        "alerts": alerts,
        "has_alert": has_alert,
    }

    # === 輸出 ===
    if "--json" in sys.argv:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        # 純文字摘要(給 scheduler 抓)
        print(f"=== Kiddo POST 網站健檢 | {today} ({week_tag}) ===")
        print(f"總活動數:     {len(articles)}")
        print(f"過期-可下架:  {n_auto} (有明確 end_date 已過)")
        print(f"過期-待確認:  {n_review} (僅字串推測)")
        print(f"未來 2 週可去: {n_future}")
        print(f"Topics 文章:  {topics['count']}")
        print()
        if expired_auto:
            print("[過期-可下架 (end_date 已過,建議標 archived)]")
            for e in expired_auto:
                d_str = f"({e['days_past']} 天前)" if e['days_past'] is not None else ""
                print(f"  - {e['id']}: {e['title'][:40]} | 結束 {e['end_date']} {d_str}")
            print()
        if expired_review:
            print("[過期-待人工確認 (無 end_date,字串推測,可能進行中)]")
            for e in expired_review:
                d_str = f"({e['days_past']} 天前)" if e['days_past'] is not None else ""
                print(f"  - {e['id']}: {e['title'][:40]} | {e['info_date']} {d_str}")
            print()
        if future_2w:
            print(f"[未來 2 週活動 ({n_future} 個)]")
            for ev in future_2w[:10]:
                print(f"  - [{ev['region']}] {ev['title'][:50]}")
            if n_future > 10:
                print(f"  ... 還有 {n_future - 10} 個")
            print()
        if links:
            print(f"[外部引用連結 {links['checked']} 個]")
            print(f"  存活 {links.get('alive', 0)} · 死連結 {links.get('dead', 0)}"
                  f" · 403 反爬蟲 {links.get('blocked', 0)}"
                  f" · 需複驗 {links.get('error', 0)}")
            for r in links.get("dead_links", []):
                print(f"  ❌ [{','.join(r['articles'])}] {r['url']}")
                print(f"     → {r.get('reason', '')} | 最終 {r['url_effective']}")
            for r in links.get("error_links", []):
                print(f"  ⚠️ {r['url']} | {r.get('reason') or r['error']}")
            print()
        if alerts:
            print("[警報]")
            for a in alerts:
                print(f"  ⚠️ {a}")
        else:
            print("[健康]")

    if "--report" in sys.argv:
        report_path = SITE_DIR / "review-reports" / f"health-{week_tag}.json"
        report_path.parent.mkdir(exist_ok=True)
        # LF 換行、UTF-8 無 BOM(對齊 CLAUDE.md 寫檔規則)
        text = json.dumps(result, ensure_ascii=False, indent=2) + "\n"
        report_path.write_bytes(text.encode("utf-8"))
        print(f"\n[OK] 健檢報告: {report_path}", file=sys.stderr)

    return 2 if has_alert else 0


if __name__ == "__main__":
    sys.exit(main())
