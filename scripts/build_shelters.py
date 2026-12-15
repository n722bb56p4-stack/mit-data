#!/usr/bin/env python3
"""
Будує базу укриттів і Пунктів незламності для застосунку «Мить».

Джерела:
  1. OpenStreetMap — повна копія України з Geofabrik (ODbL):
     shelter_type=bomb_shelter, bunker_type=bomb_shelter,
     а також об'єкти, у назві/описі яких є «незламн» (Пункти незламності).
  2. data.gov.ua — набори громад «Захисні споруди…» і «Пункти незламності…» (CSV / JSON / GeoJSON).

Результат: data/shelters/<lat>_<lon>.json — квадрати 0.25° × 0.25°,
           data/shelters/index.json — перелік квадратів і дата оновлення.
"""
import csv
import io
import json
import math
import os
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone

import osmium
import requests

PBF_URL = "https://download.geofabrik.de/europe/ukraine-latest.osm.pbf"
PBF_PATH = "ukraine-latest.osm.pbf"
CKAN = "https://data.gov.ua/api/3/action/package_search"
OUT_DIR = os.path.join("data", "shelters")
TILE = 0.25
UA = {"User-Agent": "Mit-shelters-builder/1.0 (+https://github.com)"}

session = requests.Session()
session.headers.update(UA)


def log(*args):
    print(*args, flush=True)


def in_ukraine(lat, lon):
    return 44.0 <= lat <= 52.5 and 22.0 <= lon <= 40.3


# ---------------------------------------------------------------- OpenStreetMap

class ShelterHandler(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.items = []

    def _kind(self, tags):
        text = (tags.get("name", "") + " " + tags.get("description", "")).lower()
        if "незламн" in text:
            return "p"
        if tags.get("shelter_type") == "bomb_shelter" or tags.get("bunker_type") == "bomb_shelter":
            return "s"
        if tags.get("amenity") == "shelter" and any(w in text for w in ("укрит", "сховищ", "бомбосх")):
            return "s"
        return None

    def _add(self, kind, tags, lat, lon, osm_id):
        if not in_ukraine(lat, lon):
            return
        address = ", ".join(x for x in (tags.get("addr:street"), tags.get("addr:housenumber")) if x)
        chips = []
        hours = tags.get("opening_hours")
        if hours:
            chips.append("Цілодобово" if hours == "24/7" else hours)
        if tags.get("wheelchair") in ("yes", "limited"):
            chips.append("Інклюзивне")
        cap = tags.get("capacity") or tags.get("capacity:persons")
        if cap:
            chips.append(f"до {cap} осіб")
        details = []
        if address:
            details.append(["Адреса", address])
        if tags.get("level") or tags.get("location") == "underground":
            details.append(["Розташування", "Підземне" if tags.get("location") == "underground" else f"Рівень {tags.get('level')}"])
        details.append(["Джерело", "OpenStreetMap"])
        self.items.append({
            "i": f"osm|{osm_id}",
            "k": kind,
            "n": tags.get("name") or ("Укриття" if kind == "s" else "Пункт незламності"),
            "t": "Укриття" if kind == "s" else "Пункт незламності",
            "a": address or None,
            "y": round(lat, 6),
            "x": round(lon, 6),
            "g": chips,
            "d": details,
            "src": "OpenStreetMap",
        })

    def node(self, n):
        tags = {t.k: t.v for t in n.tags}
        kind = self._kind(tags)
        if kind and n.location.valid():
            self._add(kind, tags, n.location.lat, n.location.lon, f"n{n.id}")

    def way(self, w):
        tags = {t.k: t.v for t in w.tags}
        kind = self._kind(tags)
        if not kind:
            return
        pts = [(nd.lat, nd.lon) for nd in w.nodes if nd.location.valid()]
        if pts:
            lat = sum(p[0] for p in pts) / len(pts)
            lon = sum(p[1] for p in pts) / len(pts)
            self._add(kind, tags, lat, lon, f"w{w.id}")


def load_osm():
    if not os.path.exists(PBF_PATH):
        log("Downloading", PBF_URL)
        with session.get(PBF_URL, stream=True, timeout=600) as r:
            r.raise_for_status()
            with open(PBF_PATH, "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    f.write(chunk)
    log("Parsing OSM…")
    h = ShelterHandler()
    h.apply_file(PBF_PATH, locations=True, idx="flex_mem")
    log("OSM items:", len(h.items))
    return h.items


# ---------------------------------------------------------------- data.gov.ua

def ckan_search(q, rows=1000):
    out, start = [], 0
    while True:
        try:
            r = session.get(CKAN, params={"q": q, "rows": rows, "start": start}, timeout=60)
            r.raise_for_status()
            res = r.json()["result"]
        except Exception as e:
            log("CKAN error", e)
            break
        out += res["results"]
        start += rows
        if start >= res["count"] or not res["results"]:
            break
        time.sleep(1)
    return out


def parse_records(content):
    try:
        data = json.loads(content)
        return records_from_json(data)
    except Exception:
        pass
    for enc in ("utf-8-sig", "cp1251"):
        try:
            text = content.decode(enc)
            break
        except Exception:
            text = None
    if not text:
        return []
    first = text.splitlines()[0] if text.splitlines() else ""
    delim = ";" if first.count(";") > first.count(",") else ","
    try:
        return list(csv.DictReader(io.StringIO(text), delimiter=delim))
    except Exception:
        return []


def flatten(d, prefix=""):
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        if isinstance(v, dict):
            out.update(flatten(v, key + "."))
        elif v is not None and not isinstance(v, list):
            out[key] = str(v)
    return out


def records_from_json(data):
    if isinstance(data, dict) and isinstance(data.get("features"), list):
        recs = []
        for f in data["features"]:
            rec = flatten(f.get("properties") or {})
            g = f.get("geometry") or {}
            c = g.get("coordinates")
            if isinstance(c, list) and len(c) >= 2 and all(isinstance(x, (int, float)) for x in c[:2]):
                rec["__lon"], rec["__lat"] = str(c[0]), str(c[1])
            elif "x" in g and "y" in g:
                rec["__lon"], rec["__lat"] = str(g["x"]), str(g["y"])
            recs.append(rec)
        return recs
    if isinstance(data, list):
        return [flatten(x) for x in data if isinstance(x, dict)]
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list) and v and isinstance(v[0], dict):
                return [flatten(x) for x in v]
    return []


def value(rec, patterns):
    for p in patterns:
        for k, v in rec.items():
            if k and p in k.lower() and v and str(v).strip():
                return str(v).strip()
    return None


def num(s):
    if s is None:
        return None
    try:
        return float(str(s).replace(",", ".").strip())
    except Exception:
        return None


def record_to_item(rec, kind, source):
    lat = num(rec.get("__lat")) or num(value(rec, ["shelterlat", "latitude", "широт", "lat"]))
    lon = num(rec.get("__lon")) or num(value(rec, ["shelterlon", "longitude", "довгот", "lon", "lng"]))
    if lat is None or lon is None:
        combined = value(rec, ["координат", "coordinates", "coord"])
        if combined:
            parts = [num(p) for p in re.split(r"[,; ]+", combined) if num(p) is not None]
            if len(parts) >= 2:
                lat, lon = parts[0], parts[1]
    if lat is None or lon is None:
        return None
    if lat < 40 < lon:
        lat, lon = lon, lat
    if not in_ukraine(lat, lon):
        return None
    street = value(rec, ["thoroughfare", "вулиц", "street"])
    house = value(rec, ["locatordesignator", "будин", "house"])
    full = value(rec, ["address", "адрес"])
    address = ", ".join(x for x in (street, house) if x) or full
    stype = value(rec, ["sheltertype", "typebuilding", "тип", "type", "purpose"])
    name = value(rec, ["name", "назв", "title", "найменування", "buildingname"]) or \
        (stype or "Укриття" if kind == "s" else "Пункт незламності")
    chips = []
    a = value(rec, ["disabilit", "інклюз", "безбар", "wheelchair"])
    if a and any(w in a.lower() for w in ("так", "yes", "true", "1", "доступ")):
        chips.append("Інклюзивне")
    hours = value(rec, ["schedule", "графік", "hours", "режим"])
    if hours:
        chips.append("Цілодобово" if ("цілодоб" in hours.lower() or "24" in hours) else hours[:40])
    cap = value(rec, ["capacity", "місткіст"])
    if cap:
        chips.append(f"до {cap} осіб")
    details = []
    if address:
        details.append(["Адреса", address])
    if stype:
        details.append(["Тип", stype])
    holder = value(rec, ["balanceholdername", "балансоутрим", "власник"])
    if holder:
        details.append(["Балансоутримувач", holder])
    phone = value(rec, ["phone", "телефон"])
    if phone:
        details.append(["Телефон", phone])
    use = value(rec, ["rentername", "використання"])
    if use:
        details.append(["У мирний час", use])
    details.append(["Джерело", source])
    return {
        "i": f"{kind}|{lat:.5f},{lon:.5f}",
        "k": kind, "n": name, "t": stype or ("Укриття" if kind == "s" else "Пункт незламності"),
        "a": address, "y": round(lat, 6), "x": round(lon, 6),
        "g": chips, "d": details, "src": source,
    }


def load_opendata():
    items = []
    jobs = [("s", "захисних споруд"), ("s", "захисні споруди"), ("s", "укриття"), ("p", "пункти незламності")]
    seen_packages = set()
    for kind, q in jobs:
        packages = ckan_search(q)
        log(f"CKAN '{q}': {len(packages)} packages")
        for p in packages:
            if p["id"] in seen_packages:
                continue
            org = (p.get("organization") or {}).get("title") or "data.gov.ua"
            text = ((p.get("title") or "") + " " + org + " " + (p.get("notes") or "")).lower()
            topical = ("незламн" in text) if kind == "p" else any(w in text for w in ("захисн", "укрит", "shelter"))
            if not topical:
                continue
            seen_packages.add(p["id"])
            for res in p.get("resources") or []:
                url = res.get("url") or ""
                fmt = (res.get("format") or "").lower()
                if not (fmt in ("csv", "json", "geojson") or url.lower().endswith((".csv", "json"))):
                    continue
                if kind == "p" and "standby" in (res.get("name") or "").lower():
                    continue
                try:
                    r = session.get(url, timeout=40)
                    if r.status_code != 200 or len(r.content) > 30_000_000:
                        continue
                    for rec in parse_records(r.content):
                        item = record_to_item(rec, kind, org)
                        if item:
                            items.append(item)
                except Exception as e:
                    log("resource error", url[:80], e)
    log("Open data items:", len(items))
    return items


# ---------------------------------------------------------------- Зведення й квадрати

def dedupe(items):
    """Той самий об'єкт із двох джерел (ближче 25 м і того ж типу) — лишаємо перший (офіційний)."""
    grid = {}
    result = []
    for it in items:
        key = (it["k"], round(it["y"] * 2000), round(it["x"] * 1300))   # ~55 м клітинки
        near = False
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                for other in grid.get((key[0], key[1] + dy, key[2] + dx), []):
                    d = math.hypot((other["y"] - it["y"]) * 111_000,
                                   (other["x"] - it["x"]) * 111_000 * math.cos(math.radians(it["y"])))
                    if d < 25:
                        near = True
                        break
        if near:
            continue
        grid.setdefault(key, []).append(it)
        result.append(it)
    return result


def tile_key(lat, lon):
    return f"{math.floor(lat / TILE) * TILE:.2f}_{math.floor(lon / TILE) * TILE:.2f}"


def main():
    official = load_opendata()
    osm = []
    try:
        osm = load_osm()
    except Exception as e:
        log("OSM failed:", e)
    items = dedupe(official + osm)
    log("Total after dedupe:", len(items))
    if len(items) < 100:
        log("Too few items, keeping previous data")
        sys.exit(1)

    tiles = {}
    for it in items:
        tiles.setdefault(tile_key(it["y"], it["x"]), []).append(it)

    os.makedirs(OUT_DIR, exist_ok=True)
    for name in os.listdir(OUT_DIR):
        if name.endswith(".json"):
            os.remove(os.path.join(OUT_DIR, name))
    for key, list_ in tiles.items():
        with open(os.path.join(OUT_DIR, f"{key}.json"), "w", encoding="utf-8") as f:
            json.dump(list_, f, ensure_ascii=False, separators=(",", ":"))
    with open(os.path.join(OUT_DIR, "index.json"), "w", encoding="utf-8") as f:
        json.dump({
            "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tile": TILE,
            "count": len(items),
            "shelters": sum(1 for i in items if i["k"] == "s"),
            "points": sum(1 for i in items if i["k"] == "p"),
            "tiles": sorted(tiles.keys()),
        }, f, ensure_ascii=False)
    log("Tiles written:", len(tiles))


if __name__ == "__main__":
    main()
