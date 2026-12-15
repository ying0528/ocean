"""刪掉已結束活動上傳到 repo 的圖片（images/YYYYMM/*.jpg），不佔網站空間。
只刪「有活動在用、而且那些活動全都已經結束」的圖；沒有結束日期（售完為止）的不刪。"""
import json, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TODAY = (datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))).date().isoformat()


def load(name):
    try:
        return json.loads((ROOT / name).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def events():
    evs = {}
    for f in ("scraped.json", "manual.json"):
        for e in load(f).get("events", []):
            evs[e["id"]] = dict(e)
    cur = load("curation.json")
    for e in cur.get("added", []) or []:
        evs[e["id"]] = dict(e)
    for k, v in (cur.get("edits") or {}).items():
        evs.setdefault(k, {"id": k}).update(v)
    return evs.values()


def main():
    evs = list(events())
    removed = []
    for p in sorted((ROOT / "images").glob("*/*")):
        users = [e for e in evs if p.name in (e.get("image") or "")]
        if users and all(e.get("endDate") and e["endDate"] < TODAY for e in users):
            p.unlink()
            removed.append(f"{p.relative_to(ROOT)}（{users[0].get('title', '')}）")
    for d in (ROOT / "images").glob("*"):
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    print("刪除過期活動圖片：", removed or "無")


if __name__ == "__main__":
    main()
