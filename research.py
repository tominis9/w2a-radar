#!/usr/bin/env python3
"""
Subkategorijos tyrimas: papildomi raktažodžiai + visos rastų puslapių reklamos.

  python research.py            apdoroja visus research/*.json, kuriems dar nėra rezultato
  python research.py <vardas>   apdoroja research/<vardas>.json iš naujo

Rezultatas: research/out/<vardas>.jsonl.gz (viena eilutė = viena reklama)
            research/out/<vardas>.meta.json (eiga, klaidos, apribojimai)
"""
import datetime as dt
import json
import sys
import time
from collections import Counter

import requests

import radar
from radar import (A45, A55, A65, FIELDS, GRAPH, KNOWN, ROOT, TOT, ApiError, RateLimited,
                   ReduceData, api_get, country_arrays, extract_domain, first_text, get_token,
                   load_config, log, with_limit, write_jsonl_gz)

RDIR = ROOT / "research"
OUT = RDIR / "out"


def pull(session, url, params, max_pages, on_ad):
    """Traukia puslapiais. Grąžina (reklamų sk., ar pasiektos lubos)."""
    n = 0
    limit = int(params.get("limit", 250))
    data = None
    for page in range(max_pages):
        while True:
            try:
                data = api_get(session, url, params)
                break
            except ReduceData:
                if limit <= 25:
                    raise ApiError("per daug duomenų net su limit=25")
                limit //= 2
                if params is not None:
                    params["limit"] = limit
                else:
                    url = with_limit(url, limit)
        for ad in data.get("data") or []:
            on_ad(ad)
            n += 1
        nxt = (data.get("paging") or {}).get("next")
        if not nxt:
            return n, False
        url, params = with_limit(nxt, limit), None
    return n, True


def run(name):
    spec = json.loads((RDIR / f"{name}.json").read_text(encoding="utf-8"))
    cfg = load_config()
    token = get_token()
    markets = list(cfg["markets"])
    radar.PACE["min_interval"] = float(spec.get("min_seconds_between_calls", 20))
    deadline = time.time() + 60 * float(spec.get("max_runtime_minutes", 300))
    base = f"{GRAPH}/{cfg['api_version']}/ads_archive"
    ads = {}
    meta = {"name": name, "started": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "markets": markets, "queries": [], "pages": [], "errors": [], "stopped": ""}

    def remember(tag):
        def f(ad):
            aid = ad.get("id")
            if not aid:
                return
            r = ads.get(aid)
            if r is None:
                r = ads[aid] = {
                    "id": aid, "pid": str(ad.get("page_id", "")), "pn": ad.get("page_name", ""),
                    "dom": extract_domain(ad.get("ad_creative_link_captions")),
                    "start": (ad.get("ad_delivery_start_time") or "")[:10],
                    "title": first_text(ad.get("ad_creative_link_titles"), 120),
                    "body": first_text(ad.get("ad_creative_bodies"), 300),
                    "lang": ad.get("languages") or [],
                    "r": int(ad.get("eu_total_reach") or 0),
                    "c": country_arrays(ad.get("age_country_gender_reach_breakdown")),
                    "kw": [], "via": [],
                }
            if tag[0] == "kw":
                if tag[1] not in r["kw"]:
                    r["kw"].append(tag[1])
            if tag[0] not in r["via"]:
                r["via"].append(tag[0])
        return f

    def params_for(extra, countries):
        p = {"access_token": token, "ad_type": "ALL", "ad_active_status": "ACTIVE",
             "ad_reached_countries": json.dumps(countries), "fields": FIELDS, "limit": 250}
        p.update(extra)
        return p

    def save():
        meta["n_ads"] = len(ads)
        meta["n_pages"] = len({r["pid"] for r in ads.values()})
        meta["finished"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        write_jsonl_gz(OUT / f"{name}.jsonl.gz", list(ads.values()))
        (OUT / f"{name}.meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")

    terms = list(dict.fromkeys(t for lst in spec.get("terms", {}).values() for t in lst))
    kw_pages = int(spec.get("max_pages_per_term", 6))
    multi_ok = True
    with requests.Session() as s:
        try:
            # 1 etapas: raktažodžiai
            for i, term in enumerate(terms, 1):
                if time.time() > deadline:
                    meta["stopped"] = "laikas (raktažodžiai)"
                    break
                extra = {"search_terms": term, "search_type": "KEYWORD_UNORDERED"}
                groups = [markets] if multi_ok else [[m] for m in markets]
                got, capped = 0, False
                for g in groups:
                    try:
                        n, cap = pull(s, base, params_for(extra, g), kw_pages, remember(("kw", term)))
                        got += n
                        capped = capped or cap
                    except ApiError as e:
                        if multi_ok and len(g) > 1:
                            log(f"Kelių šalių užklausa nepavyko ({e}); pereinu prie atskirų šalių")
                            multi_ok = False
                            meta["errors"].append(f"multi: {e}"[:300])
                            for m in markets:
                                try:
                                    n, cap = pull(s, base, params_for(extra, [m]), kw_pages, remember(("kw", term)))
                                    got += n
                                    capped = capped or cap
                                except ApiError as e2:
                                    meta["errors"].append(f"{term}/{m}: {e2}"[:300])
                        else:
                            meta["errors"].append(f"{term}/{','.join(g)}: {e}"[:300])
                meta["queries"].append({"term": term, "ads": got, "capped": capped})
                log(f"[{i}/{len(terms)}] {term}: {got} reklamų{' (lubos)' if capped else ''}, iš viso {len(ads)}")
                if i % 10 == 0:
                    save()
            save()

            # 2 etapas: visos aktyvios dažniausių puslapių reklamos
            cnt = Counter(r["pid"] for r in ads.values() if r["pid"])
            if spec.get("page_ids"):
                top = [str(p) for p in spec["page_ids"]]
            else:
                top = [p for p, n in cnt.most_common(int(spec.get("max_pages_full", 60)))
                       if n >= int(spec.get("min_ads_for_full", 3))]
            pg_pages = int(spec.get("max_pages_per_page", 12))
            for i, pid in enumerate(top, 1):
                if time.time() > deadline:
                    meta["stopped"] = "laikas (puslapiai)"
                    break
                try:
                    n, cap = pull(s, base, params_for({"search_page_ids": json.dumps([pid])}, markets),
                                  pg_pages, remember(("page",)))
                    meta["pages"].append({"pid": pid, "ads": n, "capped": cap})
                    log(f"[puslapis {i}/{len(top)}] {pid}: {n} reklamų{' (lubos)' if cap else ''}")
                except ApiError as e:
                    meta["errors"].append(f"page {pid}: {e}"[:300])
                if i % 10 == 0:
                    save()
        except RateLimited as e:
            meta["stopped"] = f"Meta limitas: {e}"[:300]
            log(meta["stopped"])
    save()
    log(f"{name}: {len(ads)} reklamų, {meta['n_pages']} puslapių")


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    if len(sys.argv) > 1:
        names = [sys.argv[1]]
    else:
        names = [p.stem for p in sorted(RDIR.glob("*.json")) if not (OUT / f"{p.stem}.meta.json").exists()]
    if not names:
        log("Nėra naujų tyrimų")
    for n in names:
        run(n)


if __name__ == "__main__":
    main()
