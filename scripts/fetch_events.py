#!/usr/bin/env python3
"""抓取北部活動資料，輸出 events.json。

資料來源（政府開放資料）：
  1. 文化部「藝文活動」開放資料 (cloud.culture.tw)
  2. 交通部觀光署「觀光活動」開放資料 (media.taiwan.net.tw)

只用 Python 標準函式庫，GitHub Actions 可直接執行。
"""
import json
import re
import sys
import time
import hashlib
import io
import zipfile
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

TW = timezone(timedelta(hours=8))
TODAY = datetime.now(TW).date()
HORIZON = TODAY + timedelta(days=120)  # 只收 120 天內會開始的活動

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "events.json"

NORTH_CITIES = ["臺北市", "新北市", "基隆市", "桃園市", "新竹市", "新竹縣", "宜蘭縣"]

CULTURE_URL = "https://cloud.culture.tw/frontsite/trans/SearchShowAction.do?method=doFindTypeJ&category={}"
# 文化部分類：1音樂 2戲劇 3舞蹈 4親子 6展覽 7講座 15其他 17演唱會
CULTURE_CATEGORIES = {
    "1": "藝文展演", "2": "藝文展演", "3": "藝文展演", "17": "藝文展演",
    "6": "展覽", "4": "親子", "7": "講座", "15": "其他",
}
TOURISM_URL = "https://media.taiwan.net.tw/XMLReleaseALL_public/activity_C_f.json"

# 依關鍵字加上標籤
TAG_RULES = [
    ("動漫", r"動漫|動畫|漫畫|cosplay|COSPLAY|角色|ACG|同人|公仔|模型|電玩|遊戲展|聲優"),
    ("文創", r"文創|設計|手作|插畫|選物|品牌|創意"),
    ("可愛小物", r"可愛|小物|周邊|週邊|玩具|扭蛋|吉祥物|卡通|貼紙|文具|療癒"),
    ("快閃店", r"快閃|POP.?UP|Pop.?up|pop.?up|期間限定"),
    ("展會", r"博覽會|展售會|商展|展會|EXPO|Expo|expo|國際.*展"),
    ("市集", r"市集|市場|夜市|擺攤|跳蚤"),
    ("節慶", r"節慶|祭|燈會|嘉年華|慶典|節$|音樂節|文化節|藝術節|跨年|聖誕|耶誕"),
    ("展覽", r"展覽|特展|展出|個展|聯展|美術館|博物館"),
    ("音樂", r"音樂會|演唱會|樂團|演奏|獨奏|合唱|爵士|LIVE|Live"),
    ("表演", r"戲劇|劇場|舞蹈|舞團|表演|演出|音樂劇|偶戲|馬戲"),
    ("親子", r"親子|兒童|小朋友|家庭"),
]


def fetch_json(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (ocean-events-bot)"})
            with urllib.request.urlopen(req, timeout=120) as r:
                raw = r.read()
            if raw[:2] == b"PK":  # zip 壓縮檔：取裡面最大的 .json
                with zipfile.ZipFile(io.BytesIO(raw)) as z:
                    names = [n for n in z.namelist() if n.lower().endswith(".json")]
                    names.sort(key=lambda n: z.getinfo(n).file_size, reverse=True)
                    raw = z.read(names[0])
            text = raw.decode("utf-8-sig", errors="replace").strip()
            return json.loads(text)
        except Exception as e:  # noqa: BLE001
            last = e
            print(f"  ! 第 {i + 1} 次抓取失敗：{url} ({e})", file=sys.stderr)
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"抓取失敗：{url} ({last})")


def norm(s):
    return (s or "").replace("台", "臺").strip() if isinstance(s, str) else ""


def find_city(*texts):
    blob = " ".join(norm(t) for t in texts if t)
    for c in NORTH_CITIES:
        if c in blob:
            return c
    # 沒寫「市/縣」的情況
    for c in NORTH_CITIES:
        if c[:2] in blob and not (c[:2] == "新竹"):
            return c
    if "新竹" in blob:
        return "新竹縣" if "縣" in blob else "新竹市"
    return None


def parse_date(s):
    if not s:
        return None
    m = re.search(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", str(s))
    if not m:
        return None
    try:
        return datetime(int(m[1]), int(m[2]), int(m[3])).date()
    except ValueError:
        return None


def parse_time(s):
    m = re.search(r"[ T](\d{1,2}):(\d{2})", str(s or ""))
    if not m:
        return ""
    hh, mm = int(m[1]), m[2]
    if hh == 0 and mm == "00":
        return ""
    return f"{hh:02d}:{mm}"


def clean_text(s, limit=160):
    s = re.sub(r"<[^>]+>", "", str(s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit] + ("…" if len(s) > limit else "")


def make_tags(base, *texts):
    blob = " ".join(str(t or "") for t in texts)
    tags = [base] if base else []
    for tag, pat in TAG_RULES:
        if re.search(pat, blob) and tag not in tags:
            tags.append(tag)
    return tags


def keep(start, end):
    if end and end < TODAY:
        return False
    if start and start > HORIZON:
        return False
    if not start and not end:
        return False
    return True


def uid(*parts):
    return hashlib.md5("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


# ---------------- 文化部 ----------------
def from_culture():
    out = []
    for cat, label in CULTURE_CATEGORIES.items():
        print(f"文化部 分類 {cat}（{label}）…")
        data = fetch_json(CULTURE_URL.format(cat))
        if isinstance(data, dict):
            data = data.get("data") or data.get("list") or []
        for ev in data or []:
            title = clean_text(ev.get("title"), 120)
            if not title:
                continue
            start = parse_date(ev.get("startDate"))
            end = parse_date(ev.get("endDate")) or start
            if not keep(start, end):
                continue
            desc = clean_text(ev.get("descriptionFilterHtml"))
            shows = ev.get("showInfo") or []
            # 找第一個在北部的場次
            show = None
            for s in shows:
                if find_city(s.get("location"), s.get("locationName")):
                    show = s
                    break
            if not show:
                continue
            city = find_city(show.get("location"), show.get("locationName"))
            times = sorted({parse_time(s.get("time")) for s in shows if parse_time(s.get("time"))})
            base = label if label not in ("其他",) else ""
            out.append({
                "id": "c-" + str(ev.get("UID") or uid(title, start)),
                "title": title,
                "tags": make_tags(base, title, desc, show.get("locationName")),
                "image": ev.get("imageUrl") or "",
                "startDate": start.isoformat() if start else "",
                "endDate": end.isoformat() if end else "",
                "time": "、".join(times[:3]),
                "venue": clean_text(show.get("locationName"), 60),
                "address": clean_text(show.get("location"), 80),
                "city": city,
                "price": clean_text(show.get("price"), 60),
                "link": ev.get("sourceWebPromote") or ev.get("webSales") or "",
                "description": desc,
                "source": "文化部",
            })
    return out


# ---------------- 觀光署 ----------------
TOURISM_DATASET_API = "https://data.gov.tw/api/v2/rest/dataset/7778"
TOURISM_CANDIDATES = [
    "https://media.taiwan.net.tw/XMLReleaseAll_public/v2.0/Zh_tw/Event-json.zip",
    "https://media.taiwan.net.tw/XMLReleaseALL_public/Activity_C_f.json",
    "https://media.taiwan.net.tw/XMLReleaseALL_public/activity_C_f.json",
]


def tourism_urls():
    """從政府資料開放平台查出目前的 JSON 下載網址。"""
    urls = []
    try:
        meta = fetch_json(TOURISM_DATASET_API, tries=2)
        res = (meta.get("result") or meta) if isinstance(meta, dict) else {}
        for d in res.get("distribution") or []:
            u = d.get("resourceDownloadUrl") or d.get("downloadURL") or ""
            fmt = (d.get("resourceFormat") or d.get("format") or "").upper()
            if u and ("JSON" in fmt or "json" in u.lower()):
                urls.append(u)
    except Exception as e:  # noqa: BLE001
        print(f"  ! 查詢資料集網址失敗：{e}", file=sys.stderr)
    return urls + [u for u in TOURISM_CANDIDATES if u not in urls]


def find_records(data):
    """在任意巢狀 JSON 裡找出活動清單。"""
    if isinstance(data, list):
        if data and isinstance(data[0], dict) and any(k in data[0] for k in ("EventName", "Name")):
            return data
        for x in data:
            r = find_records(x)
            if r:
                return r
    elif isinstance(data, dict):
        for v in data.values():
            r = find_records(v)
            if r:
                return r
    return []


def first(v, *keys):
    """取第一個非空值；支援 list / dict 巢狀。"""
    if isinstance(v, list):
        for x in v:
            r = first(x, *keys)
            if r:
                return r
        return ""
    if isinstance(v, dict):
        for k in keys:
            r = v.get(k)
            if isinstance(r, (dict, list)):
                r = first(r, *keys)
            if r:
                return r
        return ""
    return v or ""


def from_tourism():
    print("觀光署 觀光活動…")
    data, last = None, None
    for url in tourism_urls():
        try:
            data = fetch_json(url, tries=2)
            print(f"  使用 {url}")
            break
        except Exception as e:  # noqa: BLE001
            last = e
    if data is None:
        raise RuntimeError(f"所有網址都失敗：{last}")
    out = []
    recs = find_records(data)
    print(f"  原始筆數 {len(recs)}；欄位：{list(recs[0].keys())[:25] if recs else '無'}")
    for ev in recs:
        title = clean_text(ev.get("EventName") or ev.get("Name"), 120)
        if not title:
            continue
        s_raw = ev.get("StartDateTime") or ev.get("Start")
        e_raw = ev.get("EndDateTime") or ev.get("End")
        start = parse_date(s_raw)
        end = parse_date(e_raw) or start
        if not keep(start, end):
            continue
        addr_obj = ev.get("PostalAddress") or {}
        if isinstance(addr_obj, dict):
            addr = "".join(str(addr_obj.get(k) or "") for k in ("City", "Town", "StreetAddress"))
            addr_city = addr_obj.get("City") or ""
        else:
            addr, addr_city = str(addr_obj), ""
        addr = addr or ev.get("Add") or ""
        located = ev.get("LocatedCities")
        located = " ".join(located) if isinstance(located, list) else str(located or "")
        city = find_city(addr_city, located, ev.get("Region"), addr, ev.get("Location"))
        if not city:
            continue
        desc = clean_text(ev.get("Description"))
        classes = ev.get("EventClasses") or [ev.get("Class1"), ev.get("Class2")]
        image = first(ev.get("Images"), "URL", "Url", "url") or ev.get("Picture1") or ev.get("Picture2") or ""
        fee = ev.get("FeeInfo") or ev.get("Charge") or ""
        if ev.get("IsAccessibleForFree") in (True, "true", "True", 1, "1") and not fee:
            fee = "免費"
        venue = ev.get("Location") or ""
        t, t2 = parse_time(s_raw), parse_time(e_raw)
        out.append({
            "id": "t-" + str(ev.get("EventID") or ev.get("Id") or uid(title, start)),
            "title": title,
            "tags": make_tags("", title, desc, json.dumps(classes, ensure_ascii=False)) or ["節慶"],
            "image": image if isinstance(image, str) else "",
            "startDate": start.isoformat() if start else "",
            "endDate": end.isoformat() if end else "",
            "time": f"{t}–{t2}" if t and t2 and t2 > t and t2 != "23:59" else t,
            "venue": clean_text(venue if isinstance(venue, str) else "", 60),
            "address": clean_text(addr, 80),
            "city": city,
            "price": clean_text(fee if isinstance(fee, str) else "", 60),
            "link": first(ev.get("WebsiteURL"), "URL") or ev.get("Website") or "",
            "description": desc,
            "source": "觀光署",
        })
    return out


OG_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:image|twitter:image)["\'][^>]*content=["\']([^"\']+)'
    r'|<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name)=["\'](?:og:image|twitter:image)["\']',
    re.I,
)


def og_image(url):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (ocean-events-bot)"})
        with urllib.request.urlopen(req, timeout=12) as r:
            if "html" not in (r.headers.get("Content-Type") or "html"):
                return ""
            html = r.read(300_000).decode("utf-8", errors="replace")
        m = OG_RE.search(html)
        img = (m.group(1) or m.group(2)).strip() if m else ""
        if img.startswith("//"):
            img = "https:" + img
        elif img.startswith("/"):
            img = urllib.parse.urljoin(url, img)
        return img if img.startswith("http") else ""
    except Exception:  # noqa: BLE001
        return ""


def add_missing_images(events, limit=400):
    """沒有圖片的活動，去活動網頁抓分享縮圖（og:image）。抓過的會記住。"""
    from concurrent.futures import ThreadPoolExecutor
    cache = {}
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
        cache = old.get("imageCache") or {}
    except Exception:  # noqa: BLE001
        pass
    todo = []
    for e in events:
        if e["image"]:
            continue
        link = e.get("link") or ""
        if link in cache:
            e["image"] = cache[link]
        elif link.startswith("http"):
            todo.append(e)
    todo = todo[:limit]
    print(f"補抓圖片：{len(todo)} 筆…")
    with ThreadPoolExecutor(max_workers=12) as ex:
        for e, img in zip(todo, ex.map(lambda x: og_image(x["link"]), todo)):
            e["image"] = img
            cache[e["link"]] = img
    links = {e.get("link") for e in events}
    main.image_cache = {k: v for k, v in cache.items() if k in links}
    print(f"  → 有圖片的活動：{sum(1 for e in events if e['image'])}/{len(events)}")


def main():
    events, errors = [], []
    for name, fn in (("文化部", from_culture), ("觀光署", from_tourism)):
        try:
            got = fn()
            print(f"  → {name} 取得 {len(got)} 筆北部活動")
            events.extend(got)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
            print(f"  ✗ {name} 失敗：{e}", file=sys.stderr)

    if not events:
        print("沒有抓到任何活動，保留舊資料。", file=sys.stderr)
        sys.exit(1)

    # 去除重複（同名同開始日）
    seen, uniq = set(), []
    for e in events:
        k = (re.sub(r"\s", "", e["title"]), e["startDate"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(e)
    uniq.sort(key=lambda e: (e["startDate"] or "9999", e["title"]))
    add_missing_images(uniq)

    OUT.write_text(json.dumps({
        "updatedAt": datetime.now(TW).isoformat(timespec="minutes"),
        "count": len(uniq),
        "errors": errors,
        "events": uniq,
        "imageCache": getattr(main, "image_cache", {}),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"完成：共 {len(uniq)} 筆，寫入 {OUT}")


if __name__ == "__main__":
    main()
