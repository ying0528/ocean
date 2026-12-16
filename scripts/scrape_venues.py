#!/usr/bin/env python3
"""抓取雙北各場館官網的展覽／快閃店／活動，輸出 scraped.json。

固定抓取：華山1914、松山文創園區、南港展覽館、台北世貿、中正紀念堂、國立臺灣科學教育館
圓山花博、微風、LaLaport、板橋435、百貨快閃等：由每週搜尋補充（manual.json）

每筆活動會自動判斷：
  主分類 type：展覽／快閃店／市集&活動／聯名
  細類 tags：動漫／熱門IP／藝文／音樂／遊戲／市集／其他
"""
import hashlib
import json
import re
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

TW = timezone(timedelta(hours=8))
TODAY = datetime.now(TW).date()
HORIZON = TODAY + timedelta(days=150)
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "scraped.json"
CACHE_VERSION = 5  # 改了內頁解析規則就 +1，讓快取重抓

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "zh-TW,zh;q=0.9"})


def get(url, tries=2):
    last = None
    for i in range(tries):
        try:
            r = S.get(url, timeout=40)
            r.raise_for_status()
            if not r.encoding or r.encoding.lower() == "iso-8859-1":
                r.encoding = r.apparent_encoding
            return r.text
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def soup(url):
    return BeautifulSoup(get(url), "html.parser")


def txt(el):
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


# ---------------- 日期解析 ----------------
def _y(y):
    y = int(y)
    return y + 1911 if y < 1000 else y  # 民國年


def _infer_year(m, d):
    """沒寫年份的日期：離今天最近的那一年。"""
    best = None
    for y in (TODAY.year - 1, TODAY.year, TODAY.year + 1):
        try:
            cand = date(y, m, d)
        except ValueError:
            continue
        if best is None or abs((cand - TODAY).days) < abs((best - TODAY).days):
            best = cand
    return best


DATE_FULL = r"(\d{2,4})\s*[./\-年]\s*(\d{1,2})\s*[./\-月]\s*(\d{1,2})\s*日?"
DATE_MD = r"(\d{1,2})\s*[./月]\s*(\d{1,2})\s*日?"
SEP = r"\s*(?:\([^)]{1,3}\)|（[^）]{1,3}）)?\s*(?:-|–|—|~|～|〜|至|到|to)\s*"


def parse_range(text):
    """回傳 (start, end, matched_text)。支援多種寫法。"""
    t = text
    # 1) 完整 ~ 完整
    m = re.search(DATE_FULL + SEP + DATE_FULL, t)
    if m:
        try:
            s = date(_y(m[1]), int(m[2]), int(m[3]))
            e = date(_y(m[4]), int(m[5]), int(m[6]))
            return s, e, m[0]
        except ValueError:
            pass
    # 2) 完整 ~ 月/日（沿用年份）
    m = re.search(DATE_FULL + SEP + DATE_MD + r"(?!\d)", t)
    if m:
        try:
            s = date(_y(m[1]), int(m[2]), int(m[3]))
            e = date(s.year, int(m[4]), int(m[5]))
            if e < s:
                e = date(s.year + 1, e.month, e.day)
            return s, e, m[0]
        except ValueError:
            pass
    # 3) 年份 + 月/日 ~ 月/日 （南港展覽館：2026 12/10(四)-12/13(日)）
    m = re.search(r"(20\d{2})\s+" + DATE_MD + SEP + DATE_MD, t)
    if m:
        try:
            s = date(int(m[1]), int(m[2]), int(m[3]))
            e = date(s.year, int(m[4]), int(m[5]))
            if e < s:
                e = date(s.year + 1, e.month, e.day)
            return s, e, m[0]
        except ValueError:
            pass
    # 4) 即日起至 完整
    m = re.search(r"即日起\s*(?:至|~|－|-)?\s*" + DATE_FULL, t)
    if m:
        try:
            return TODAY, date(_y(m[1]), int(m[2]), int(m[3])), m[0]
        except ValueError:
            pass
    # 5) 月/日 ~ 月/日（無年份，世貿）
    m = re.search(r"(?<!\d)" + DATE_MD + SEP + DATE_MD + r"(?!\d)", t)
    if m:
        try:
            s = _infer_year(int(m[1]), int(m[2]))
            e = date(s.year, int(m[3]), int(m[4]))
            if e < s:
                e = date(s.year + 1, e.month, e.day)
            return s, e, m[0]
        except (ValueError, TypeError):
            pass
    # 6) 單一完整日期
    m = re.search(DATE_FULL, t)
    if m:
        try:
            d = date(_y(m[1]), int(m[2]), int(m[3]))
            if 2020 <= d.year <= 2035:
                return d, d, m[0]
        except ValueError:
            pass
    return None, None, ""


# ---------------- 分類 ----------------
TYPE_RULES = [
    ("聯名", r"聯名|[×xX]\s*\S+.*(?:聯名|合作)|COLLAB|collab"),
    ("快閃店", r"快閃|POP.?UP|[Pp]op.?[Uu]p|期間限定|限定店|SHOP\b|Shop\b|STORE\b|專賣店|商品展|周邊|週邊"),
    ("市集&活動", r"市集|祭|節\b|節$|節[^目]|嘉年華|博覽會|展售|商展|派對|遊行|紙博|音樂會|演唱會|見面會|簽名會|運動會|大會|盛典|旅展|書展|EXPO|Expo|FEST|Fest|fest|活動|論壇|講座|工作坊|體驗營"),
    ("展覽", r"展|EXHIBITION|Exhibition|exhibition|特展|藝廊|美術"),
]
TAG_RULES = [
    ("動漫", r"伊藤潤二|手塚治虫|藤子|動畫|動漫|漫畫|ACG|acg|アニメ|聲優|cosplay|COSPLAY|角川|ufotable|吉伊卡哇|ちいかわ|CHIIKAWA|chiikawa|咒術|排球少年|鬼滅|航海王|海賊王|進擊的巨人|間諜家家酒|蠟筆小新|哆啦|多啦|柯南|鏈鋸人|膽大黨|藥師少女|死亡筆記本|防風少年|東京復仇者|新世紀福音戰士|EVA|鋼彈|鋼之鍊金術師|獵人|HUNTER|家庭教師|櫻桃小丸子|美少女戰士|火影|七龍珠|JOJO|迪士尼|Disney|皮克斯|吉卜力|宮崎駿|真珠美人魚|寶可夢|Pokémon|Pokemon|POKEMON"),
    ("熱門IP", r"Hello Kitty|HELLO KITTY|Kitty|三麗鷗|Sanrio|SANRIO|San-X|拉拉熊|角落生物|史努比|Snoopy|SNOOPY|米飛兔|Miffy|幾米|LINE FRIENDS|BT21|Mr\.? ?Donothing|麵包超人|蛋黃哥|卡娜赫拉|小熊維尼|維尼|姆明|嚕嚕米|Moomin|茶小熊|反應過激的貓|史努比|波隆那|好想兔|貓貓蟲|咖波|大耳狗|酷洛米|美樂蒂|布丁狗|MAINICHIHAMUCHIMA|早午餐兄弟|路遙圓創|ANKYUNGMANDOO|IP"),
    ("遊戲", r"卡牌|TCG|萬代|BANDAI|遊戲|電競|GAME|Game|game|SEGA|任天堂|Nintendo|PlayStation|電玩|桌遊|GAMFORCE|Steam"),
    ("音樂", r"音樂|演唱|樂團|LIVE|Live|耳機|爵士|DJ|偶像|演奏"),
    ("市集", r"市集|[Mm]arket|MARKET"),
    ("藝文", r"藝術|藝文|設計|插畫|文創|書|攝影|美術|工藝|畢業展|文學|博物|劇|舞|沉浸|光影|手作|紙博|文具"),
]


# 不收的活動類型（海風月刊指定排除）：母嬰婦幼兒、華山烏梅劇院、公益、社會關懷、
# 建築建造、金融、職涯發展、永續、宗教。只比對標題和地點，避免誤殺。
EXCLUDE_RE = re.compile(
    r"母嬰|婦幼|孕|嬰|幼兒|兒童|親子|寶寶|育兒"
    r"|公益|基金會|寄養|慈善|義賣|關懷|弱勢|身障|長照|社福"
    r"|建築|建材|營建|營造"
    r"|金融|理財|投資|保險|銀行|證券|[Ff]in[Tt]ech"
    r"|職涯|求職|就業|徵才|職場|履歷"
    r"|永續|淨零|ESG|減碳|碳中和|環保|循環經濟|減塑|SDGs"
    r"|宗教|佛教|佛事|媽祖|宮廟|教會|基督|禪修|法會|道教|天主")
EXCLUDE_VENUE_RE = re.compile(r"烏梅劇院")


def excluded(title, venue=""):
    return bool(EXCLUDE_RE.search(title or "") or EXCLUDE_VENUE_RE.search(venue or ""))


def title_type(title):
    """只看標題判斷主分類；判斷不出來回傳 None。"""
    return next((t for t, p in TYPE_RULES if re.search(p, title or "")), None)


def classify(*texts, default_type="展覽"):
    blob = " ".join(t for t in texts if t)
    typ = title_type(texts[0] if texts else "") or next(
        (t for t, p in TYPE_RULES if re.search(p, blob)), default_type)
    tags = [t for t, p in TAG_RULES if re.search(p, texts[0] if texts else "")] or \
           [t for t, p in TAG_RULES if re.search(p, blob)]
    return typ, (tags or ["其他"])


def uid(*parts):
    return hashlib.md5("|".join(str(p) for p in parts).encode()).hexdigest()[:12]


def make(source, title, start, end, link, venue, image="", city="臺北市", default_type="展覽", extra=""):
    title = re.sub(r"\s+", " ", title or "").strip(" ｜|-")
    if not title or not (start or end):
        return None
    end = end or start
    if excluded(title, venue):
        return None
    if end < TODAY or (start and start > HORIZON):
        return None
    typ, tags = classify(title, extra, default_type=default_type)
    if default_type == "市集&活動" and typ == "展覽":
        typ = "市集&活動"  # 展覽館的商展算活動
    return {
        "id": f"{source}-{uid(title, start)}",
        "title": title[:120],
        "type": typ,
        "tags": tags,
        "image": image or "",
        "startDate": start.isoformat() if start else "",
        "endDate": end.isoformat(),
        "hours": "",
        "venue": venue,
        "city": city,
        "price": "",
        "link": link or "",
        "description": "",
        "source": source,
    }


def card_of(a, max_up=4):
    """從連結往上找，找到含日期的卡片區塊（但不能包含其他活動連結）。"""
    el = a
    for _ in range(max_up):
        if parse_range(txt(el))[0]:
            return el
        if not el.parent:
            break
        el = el.parent
    return el


def img_of(el, base):
    if not el:
        return ""
    im = el.find("img")
    if im:
        src = im.get("data-src") or im.get("data-original") or im.get("src") or ""
        if src and not src.startswith("data:"):
            return urllib.parse.urljoin(base, src)
    for e in [el] + el.find_all(style=True):
        m = re.search(r"url\(['\"]?([^)'\"]+)", e.get("style", "") if hasattr(e, "get") else "")
        if m:
            return urllib.parse.urljoin(base, m[1])
    return ""


# ---------------- 各場館 ----------------
def huashan():
    out, seen = [], set()
    first = "https://www.huashan1914.com/w/huashan1914/exhibition"
    queue, visited = [first], set()
    while queue and len(visited) < 8:
        url = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        sp = soup(url)
        for pa in sp.find_all("a", href=re.compile(r"[?&]page=\d+")):
            pu = urllib.parse.urljoin(url, pa["href"])
            if "exhibition" in pu and pu not in visited and pu not in queue:
                queue.append(pu)
        new = 0
        for a in sp.find_all("a", href=True):
            href = urllib.parse.urljoin(url, a["href"])
            if not re.search(r"huashan1914\.com/(?:w/huashan1914/)?(exhibition|umaytheater/performance)/[^?]", href):
                continue
            if href in seen:
                continue
            card = card_of(a, 4)
            if len(card.find_all("a", href=re.compile(r"/(exhibition|umaytheater)/."))) > 2:
                card = a
            t = txt(card)
            s, e, m = parse_range(t)
            if not s:
                continue
            seen.add(href)
            new += 1
            h = card.find(re.compile(r"^h[1-6]$")) or card.find(class_=re.compile("title|name", re.I))
            title = txt(h) if h and not parse_range(txt(h))[0] else t.split(m)[0].strip()
            if not title:
                title = urllib.parse.unquote(href.rstrip("/").rsplit("/", 1)[-1])
            rest = t.split(m, 1)[1].replace(title, "", 1)
            rest = rest.replace("（另開新視窗）", "").strip()
            rest = re.sub(r"\s+", " ", rest).strip()[:30]
            ev = make("huashan", title, s, e, href, "華山文創園區 " + rest if rest else "華山文創園區",
                      image=img_of(card, url))
            if ev:
                out.append(ev)
    return out


def songshan():
    out, seen = [], set()
    for page in range(1, 5):
        url = "https://www.songshanculturalpark.org/exhibition" + (f"?page={page}" if page > 1 else "")
        sp = soup(url)
        new = 0
        for a in sp.find_all("a", href=re.compile(r"/exhibition/activity/")):
            href = urllib.parse.urljoin(url, a["href"])
            if href in seen:
                continue
            card = card_of(a)
            t = txt(card)
            s, e, m = parse_range(t)
            if not s:
                continue
            seen.add(href)
            new += 1
            h = card.find(re.compile(r"^h[1-6]$")) or card.find(class_=re.compile("title", re.I))
            title = txt(h) if h else ""
            if not title:
                im = card.find("img")
                title = (im.get("alt") or "").strip() if im else ""
            if not title:
                title = t.replace(m, "").replace("看更多", "").strip()[:60]
            if "展演攻略" in title:
                continue
            ev = make("songshan", title, s, e, href, "松山文創園區", image=img_of(card, url), extra=t)
            if ev:
                out.append(ev)
        if not new:
            break
    return out


def tainex():
    url = "https://www.tainex.com.tw/event"
    sp = soup(url)
    out, seen = [], set()
    for a in sp.find_all("a", href=re.compile(r"/event/\d+")):
        href = urllib.parse.urljoin(url, a["href"])
        if href in seen:
            continue
        card = card_of(a)
        t = txt(card)
        s, e, m = parse_range(t)
        if not s:
            continue
        seen.add(href)
        hall = re.search(r"([12]館(?:\s*[、&]\s*[12]館)?)", t)
        h = card.find(re.compile(r"^h[1-6]$")) or card.find(class_=re.compile("title|name", re.I))
        title = txt(h) if h else t.replace(m, "")
        title = re.sub(r"^\s*[12]館(?:\s*[、&]\s*[12]館)?\s*", "", title)
        title = re.sub(r"\s*[12]館\s*$", "", title)
        ev = make("tainex", title, s, e, href, "南港展覽館" + (hall[1] if hall else ""),
                  image=img_of(card, url), default_type="市集&活動")
        if ev:
            out.append(ev)
    return out


def twtc():
    url = "https://www.twtc.com.tw/exhibition.aspx?p=menu1"
    sp = soup(url)
    out = []
    for tr in sp.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 3:
            continue
        cells = [txt(td) for td in tds]
        s, e, m = parse_range(cells[0])
        if not s:
            continue
        title_a = tds[1].find("a")
        title = txt(title_a) if title_a else cells[1]
        title = title.replace("more", "").strip()
        more = tr.find("a", href=re.compile(r"exhibition_more"))
        link = urllib.parse.urljoin(url, more["href"]) if more else (title_a.get("href") if title_a else "")
        hall = next((c for c in cells if re.search(r"世貿|南港|館", c) and len(c) < 20), "")
        if hall.startswith("南港"):
            venue = "南港展覽館" + hall.replace("南港展覽館", "")
        else:
            venue = "台北世貿" + hall.replace("世貿", "") if hall else "台北世貿"
        ev = make("twtc", title, s, e, link, venue, default_type="市集&活動")
        if ev:
            out.append(ev)
    return out


def cksmh():
    url = "https://www.cksmh.gov.tw/News_Actives_photo.aspx?n=6067"
    sp = soup(url)
    out, seen = [], set()
    for a in sp.find_all("a", href=True):
        href = urllib.parse.urljoin(url, a["href"])
        if href in seen or not re.search(r"actId=|News_Actives_photo_Content|Content\.aspx", href):
            continue
        card = card_of(a)
        t = txt(card)
        if "日期" not in t:
            continue
        s, e, m = parse_range(t)
        if not s:
            continue
        seen.add(href)
        title = (a.get("title") or txt(a) or t.split("日期")[0]).strip()
        title = re.sub(r"\((免費參觀|收費)\)|（(免費參觀|收費)）", "", title).split("日期")[0].strip()
        loc = re.search(r"地點[:：]\s*(\S+)", t)
        ev = make("cksmh", title, s, e, href, "中正紀念堂" + (" " + loc[1] if loc else ""),
                  image=img_of(card, url))
        if ev:
            if "免費" in t:
                ev["price"] = "免費"
            out.append(ev)
    return out


def ntsec():
    url = "https://www.ntsec.gov.tw/article/list.aspx?a=25"
    sp = soup(url)
    out, seen = [], set()
    for a in sp.find_all("a", href=True):
        href = urllib.parse.urljoin(url, a["href"])
        if href in seen or href.rstrip("/") == url:
            continue
        if not (re.search(r"detail\.aspx", href) or "ntsec.gov.tw" not in href):
            continue
        card = card_of(a, 4)
        if len(card.find_all("a", href=True)) > 3:
            continue
        t = txt(card)
        # 跳過「發布日期」，找展期
        m2 = re.search(r"(展期|展覽期間|展覽日期|即日起)", t)
        if not m2:
            continue
        s, e, m = parse_range(t[m2.start():])
        if not s:
            continue
        seen.add(href)
        h = card.find(re.compile(r"^h[1-6]$"))
        title = txt(h) if h else (a.get("title") or txt(a))
        title = re.sub(r"^\d{4}\.\d{2}\.\d{2}\s*", "", title)
        title = re.split(r"\s*(?:展覽日期|展覽期間|展期|即日起)", title)[0]
        half = len(title) // 2  # 標題重複兩次的情況
        if half > 3 and title[:half].strip() == title[half:].strip():
            title = title[:half]
        title = title.strip()[:80]
        ev = make("ntsec", title, s, e, href, "國立臺灣科學教育館", image=img_of(card, url))
        if ev:
            out.append(ev)
    return out


def generic(source, url, venue, link_re, city="臺北市", default_type="市集&活動"):
    """結構不明的網站：找所有「連結附近有日期」的區塊。"""
    sp = soup(url)
    out, seen = [], set()
    host = urllib.parse.urlparse(url).netloc
    for a in sp.find_all("a", href=True):
        href = urllib.parse.urljoin(url, a["href"])
        if href in seen or host not in href or not re.search(link_re, href):
            continue
        card = card_of(a, 3)
        if len(card.find_all("a", href=True)) > 4:
            continue
        t = txt(card)
        s, e, m = parse_range(t)
        if not s:
            continue
        seen.add(href)
        h = card.find(re.compile(r"^h[1-6]$"))
        title = txt(h) if h else (a.get("title") or txt(a) or t.replace(m, ""))
        title = title.replace(m, "").strip()[:80]
        if len(title) < 3:
            continue
        ev = make(source, title, s, e, href, venue, image=img_of(card, url), city=city,
                  default_type=default_type, extra=t)
        if ev:
            out.append(ev)
    return out


SOURCES = [
    ("華山文創園區", huashan),
    ("松山文創園區", songshan),
    ("南港展覽館", tainex),
    ("台北世貿", twtc),
    ("中正紀念堂", cksmh),
    ("科教館", ntsec),
    # 圓山花博、微風廣場、南港LaLaport、板橋435：官網連不到或沒有固定列表，交給每週搜尋
]


# ---------------- 內頁補資料（圖片、介紹、營業時間、票價） ----------------
# ---- 營業時間 ----
# 各站寫法差很多：華山「活動時間：(日期換行) 11:00 ~ 9:00」（9:00 指晚上）、
# 松菸「展演時段 Time｜每日 18:00-22:00」、新聞稿「營業時間：11:00–21:00（最後入場20:30）」、「11:00 AM -7:00 PM」
HOUR_LABEL = re.compile(r"營業時間|開放時間|活動時間|展覽時間|展出時間|參觀時間|展演時段|營業時段|入場時間|時段|時間|Time|每日|每天|週一至週日")
_T = r"(\d{1,2})\s*[:：]\s*(\d{2})\s*(AM|PM|am|pm|上午|下午)?"
HOUR_RANGE = re.compile(_T + r"\s*[-–—~～至到]\s*" + r"(AM|PM|am|pm|上午|下午)?\s*" + _T)
HOUR_SKIP = re.compile(r"戶外空間|室內空間|園區資訊|辦公|服務中心|客服")


def _h24(h, ap):
    h = int(h)
    if ap and ap.lower() in ("pm", "下午") and h < 12:
        h += 12
    if ap and ap.lower() in ("am", "上午") and h == 12:
        h = 0
    return h


def find_hours(text):
    """在標籤後 90 字內找第一個「時:分-時:分」，統一成 24 小時制。"""
    text = re.sub(r"\s+", " ", text or "")
    for m in HOUR_LABEL.finditer(text):
        win = text[m.end(): m.end() + 90]
        r = HOUR_RANGE.search(win)
        if not r:
            continue
        if HOUR_SKIP.search(text[max(0, m.start() - 12): m.end() + r.start()]):
            continue
        h1, m1, ap1, ap2a, h2, m2, ap2 = r.groups()
        h1, h2 = _h24(h1, ap1), _h24(h2, ap2 or ap2a)
        if not (ap2 or ap2a) and h2 <= h1 and h2 < 12:
            h2 += 12  # 「11:00 ~ 9:00」→ 21:00
        if not (0 <= h1 <= 24 and 0 <= h2 <= 24 and h2 > h1):
            continue
        if h1 < 6:
            continue  # 「00:00」多半是日期時間戳，不是營業時間
        out = f"{h1:02d}:{m1}-{h2:02d}:{m2}"
        pre = re.search(r"(平日|週[一二三四五六日](?:至|~|～|-)週[一二三四五六日]|週[一二三四五六日]|例假日|假日)\s*$", win[:r.start()])
        if pre:
            out = pre[1] + " " + out
        nxt = HOUR_RANGE.search(win, r.end())
        if nxt and nxt.start() - r.end() < 15:  # 平日／假日不同時間
            g = nxt.groups()
            a, b = _h24(g[0], g[2]), _h24(g[4], g[6] or g[3])
            if not (g[6] or g[3]) and b <= a and b < 12:
                b += 12
            mid = re.sub(r"[（(][^）)]*[）)]", "", win[r.end():nxt.start()])
            lab = "".join(re.findall(r"[\u4e00-\u9fff]", mid)).replace("時間", "")[-6:]
            if b > a >= 6 and re.search(r"假|週|平日|星期", lab):
                out += f"（{lab} {a:02d}:{g[1]}-{b:02d}:{g[5]}）"
            r = nxt
        last = re.search(r"最後入場(?:時間)?\s*[:：]?\s*(\d{1,2}\s*[:：]\s*\d{2})", text[m.end() + r.end(): m.end() + r.end() + 40])
        if last:
            out += f"（最後入場 {last[1].replace('：', ':').replace(' ', '')}）"
        return out
    # 中文寫法：「每日上午10時至晚間8時」
    m = re.search(r"(?:每日|每天|營業時間|開放時間|活動時間)[^。]{0,8}?(上午|早上)?(\d{1,2})時(\d{1,2}分)?\s*(?:至|到|-|～|~)\s*(晚間|晚上|下午)?(\d{1,2})時(\d{1,2}分)?", text)
    if m:
        h1, h2 = int(m[2]), int(m[5])
        if (m[4] or h2 < h1) and h2 < 12:
            h2 += 12
        if h2 > h1:
            mm = lambda x: (x or "0分")[:-1].zfill(2)
            return f"{h1:02d}:{mm(m[3])}-{h2:02d}:{mm(m[6])}"
    return ""


def meta(sp, *names):
    for n in names:
        m = sp.find("meta", attrs={"property": n}) or sp.find("meta", attrs={"name": n})
        if m and m.get("content"):
            return m["content"].strip()
    return ""


def detail(link):
    try:
        sp = BeautifulSoup(get(link, tries=1), "html.parser")
    except Exception:  # noqa: BLE001
        return {}
    img = meta(sp, "og:image", "twitter:image")
    if img and ("socialshare" in img or "logo" in img.lower()):
        img = ""
    body = txt(sp.find("main") or sp.body)
    hours = find_hours(body)
    price = re.search(r"(?:票價|門票|售價|入場費|費用)\s*[:：｜|]?\s*([^。；\n]{0,24}?(?:免費|NT\$?\s*\d[\d,]*|\$\s*\d[\d,]*|\d[\d,]*\s*元)(?:\s*起)?)", body)
    desc = meta(sp, "og:description", "description")
    return {
        "image": urllib.parse.urljoin(link, img) if img else "",
        "hours": hours,
        "price": price[1].strip(" ：:|｜") if price else ("免費入場" if re.search(r"免費(參觀|入場)", body) else ""),
        "description": re.sub(r"\s+", " ", desc)[:200],
    }


def enrich(events):
    cache = {}
    try:
        old = json.loads(OUT.read_text(encoding="utf-8"))
        if old.get("cacheVersion") == CACHE_VERSION:
            cache = old.get("detailCache") or {}
    except Exception:  # noqa: BLE001
        pass
    try:
        status = json.loads((ROOT / "curation.json").read_text(encoding="utf-8")).get("status") or {}
    except Exception:  # noqa: BLE001
        status = {}
    # 待確認的活動每次都重抓內頁，場館有更新就跟著更新；已上架／已隱藏的用快取
    todo = [e for e in events if e["link"].startswith("http")
            and (e["link"] not in cache or status.get(e["id"], "pending") == "pending")]
    print(f"補抓內頁：{len(todo)} 筆（其餘用快取）")
    with ThreadPoolExecutor(max_workers=8) as ex:
        for e, d in zip(todo, ex.map(lambda x: detail(x["link"]), todo)):
            cache[e["link"]] = d
    for e in events:
        d = cache.get(e["link"]) or {}
        for k in ("image", "hours", "price", "description"):
            if not e.get(k) and d.get(k):
                e[k] = d[k]
        # 內頁介紹也拿來判斷分類
        if d.get("description"):
            typ, tags = classify(e["title"], d["description"], default_type=e["type"])
            if not title_type(e["title"]) and e["source"] not in ("tainex", "twtc"):
                e["type"] = typ  # 標題看不出來，才用介紹判斷
            if e["tags"] == ["其他"]:
                e["tags"] = tags
    links = {e["link"] for e in events}
    return {k: v for k, v in cache.items() if k in links}


def norm_title(t):
    return re.sub(r"[\s《》「」【】()（）!！:：\-–|｜,，.。'\"]", "", t).lower()


def carry_approved(events):
    """已上架、還沒結束的活動，這次沒抓到（場館網站暫時掛掉或撤下）也保留，不會從網站消失。"""
    try:
        old = json.loads(OUT.read_text(encoding="utf-8")).get("events", [])
        status = (json.loads((ROOT / "curation.json").read_text(encoding="utf-8")).get("status") or {})
    except Exception:  # noqa: BLE001
        return
    today = datetime.now(TW).date().isoformat()
    ids = {e["id"] for e in events}
    kept = [e for e in old if e.get("id") not in ids and status.get(e.get("id")) == "approved"
            and (not e.get("endDate") or e["endDate"] >= today)]
    events.extend(kept)
    if kept:
        print(f"保留已上架但這次沒抓到的活動：{len(kept)} 筆")


def main():
    events, report = [], {}
    for name, fn in SOURCES:
        try:
            got = fn()
            report[name] = len(got)
            print(f"  ✓ {name}：{len(got)} 筆")
            events.extend(got)
        except Exception as e:  # noqa: BLE001
            report[name] = f"失敗：{str(e)[:120]}"
            print(f"  ✗ {name}：{e}", file=sys.stderr)

    if not events:
        print("一筆都沒抓到，保留舊資料。", file=sys.stderr)
        sys.exit(1)

    # 去重複：同名（正規化後）同開始日只留一筆，優先保留有圖片的
    events.sort(key=lambda e: (not e["image"],))
    seen, uniq = set(), []
    for e in events:
        k = (norm_title(e["title"])[:30], e["startDate"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(e)
    uniq.sort(key=lambda e: (e["startDate"] or "9999", e["title"]))
    carry_approved(uniq)
    cache = enrich(uniq)

    OUT.write_text(json.dumps({
        "updatedAt": datetime.now(TW).isoformat(timespec="minutes"),
        "count": len(uniq),
        "sources": report,
        "events": uniq,
        "cacheVersion": CACHE_VERSION,
        "detailCache": cache,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"完成：共 {len(uniq)} 筆 → {OUT.name}")
    enrich_manual()
    fill_fallback_hours()


# 商場快閃常寫「營業時間以百貨公告為準」→ 用商場營業時間（來源：官方／新聞，2026/12 查）
def _load_venue_hours():
    try:
        d = json.loads((ROOT / "venue_hours.json").read_text(encoding="utf-8"))
        return [(v["match"], v.get("display") or v["hours"]) for v in d.get("venues", [])]
    except Exception:  # noqa: BLE001
        return []


MALL_HOURS = _load_venue_hours()  # 場館營業時間表只維護 venue_hours.json 一份


def fallback_hours(e):
    if e.get("type") == "聯名":
        return "依各門市營業時間"
    for pat, h in MALL_HOURS:
        if re.search(pat, (e.get("venue") or "") + " " + (e.get("title") or ""), re.I):
            return h
    return ""


# 整理文／列表頁：封面不是單一活動的圖，不抓
ROUNDUP_RE = re.compile(r"jstmarket\.tw/news/monthly|taipei-craft-markets|goevent\.tw/city|doujin\.com\.tw/events|artists\.tw/gigs|"
                        r"wekengo\.tw|/new-year-eve|/guide/events/|懶人包|monthly-markets|/posts/335194")


def enrich_manual():
    """每週搜尋找到的活動（manual.json）：沒有圖片的去活動網頁補抓。"""
    path = ROOT / "manual.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    evs = data.get("events") or []
    todo = [e for e in evs if e.get("link", "").startswith("http") and "asiapopups.com" not in e["link"]
            and not ROUNDUP_RE.search(e["link"])
            and ((not e.get("image") and not e.get("imageTried")) or (not e.get("hours") and not e.get("hoursTried")))]
    if not todo:
        return
    print(f"每週搜尋活動補圖／補營業時間：{len(todo)} 筆")
    with ThreadPoolExecutor(max_workers=8) as ex:
        for e, d in zip(todo, ex.map(lambda x: detail(x["link"]), todo)):
            e["imageTried"] = True
            e["hoursTried"] = True
            if not e.get("image") and d.get("image"):
                e["image"] = d["image"]
            if not e.get("hours") and d.get("hours"):
                e["hours"] = d["hours"]
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def fill_fallback_hours():
    path = ROOT / "manual.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    n = 0
    for e in data.get("events") or []:
        if not e.get("hours"):
            h = fallback_hours(e)
            if h:
                e["hours"] = h
                n += 1
    if n:
        print(f"用商場／門市營業時間補上：{n} 筆")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
