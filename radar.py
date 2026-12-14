#!/usr/bin/env python3
"""
W2A Radar: Meta Ad Library ES (DSA) duomenų kasimas, ieškant web2app ir quiz
funelių, kurių auditorijoje dominuoja 45+.

  python radar.py check     patikrina tokeną (vienas bandomasis kvietimas)
  python radar.py fetch     traukia šios dienos duomenis į data/
  python radar.py build     iš data/ sukuria docs/data.json dashboard'ui

Tokenas imamas iš aplinkos kintamojo META_ACCESS_TOKEN.
Neprivaloma: META_APP_ID ir META_APP_SECRET leidžia dashboard'e rodyti tokeno galiojimo pabaigą.
"""
import argparse
import datetime as dt
import gzip
import io
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
META_DIR = DATA / "meta"
SNAP_DIR = DATA / "snaps"
STATE = DATA / "state.json"
DOCS = ROOT / "docs"
GRAPH = "https://graph.facebook.com"

FIELDS = ",".join([
    "id", "ad_creation_time", "ad_delivery_start_time", "ad_delivery_stop_time",
    "page_id", "page_name", "ad_creative_bodies", "ad_creative_link_titles",
    "ad_creative_link_captions", "ad_creative_link_descriptions",
    "publisher_platforms", "languages", "eu_total_reach",
    "age_country_gender_reach_breakdown",
])

# Masyvo struktūra kiekvienai šaliai: [visa aprėptis, žinomo amžiaus, 45-54, 55-64, 65+, moterys, vyrai]
TOT, KNOWN, A45, A55, A65, FEM, MALE = range(7)
RETRY_CODES = {1, 2, 341}
RATE_CODES = {4, 17, 32, 613, 80000, 80004}
PACE = {"min_interval": 12.0, "last": 0.0}


def log(msg):
    print(f"{dt.datetime.now():%H:%M:%S}  {msg}", flush=True)


def load_config():
    with open(ROOT / "config.json", encoding="utf-8") as f:
        return json.load(f)


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    DATA.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ------------------------------------------------------------------ files

def write_jsonl_gz(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    # mtime=0, kad tas pats turinys duotų tą patį failą (mažiau git triukšmo)
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
        for r in records:
            g.write((json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    path.write_bytes(buf.getvalue())


def read_jsonl_gz(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_blocklist():
    p = DOCS / "blocklist.json"
    if not p.exists():
        return set()
    return set(json.loads(p.read_text(encoding="utf-8")).get("pids", {}))


BLOCK = load_blocklist()


def load_meta():
    meta = {}
    for p in sorted(META_DIR.glob("*.jsonl.gz")):
        for r in read_jsonl_gz(p):
            old = meta.get(r["id"])
            if old:
                old["kw"] = sorted(set(old.get("kw", [])) | set(r.get("kw", [])))
                old["mk"] = sorted(set(old.get("mk", [])) | set(r.get("mk", [])))
                for k in ("pn", "dom", "stop", "title", "body"):
                    if r.get(k):
                        old[k] = r[k]
            else:
                meta[r["id"]] = r
    return meta


def load_snaps():
    snaps = {}
    for p in sorted(SNAP_DIR.glob("*.jsonl.gz")):
        day = p.name[:10]
        recs = read_jsonl_gz(p)
        if recs:  # tuščios dienos (pvz., sustota dėl limito) neskaičiuojamos
            snaps[day] = {r["id"]: r for r in recs}
    return snaps


# ------------------------------------------------------------------ parsing

DOMAIN_RE = re.compile(r"^(?:https?://)?(?:www\.)?([a-z0-9][a-z0-9.-]*\.[a-z]{2,})(?:[/?#].*)?$", re.I)


def extract_domain(captions):
    for c in captions or []:
        m = DOMAIN_RE.match((c or "").strip())
        if m:
            return m.group(1).lower()
    return ""


def first_text(lst, limit):
    if not lst:
        return ""
    s = re.sub(r"\s+", " ", lst[0] or "").strip()
    return s[:limit]


def country_arrays(breakdown):
    out = {}
    for c in breakdown or []:
        cc = c.get("country") or "??"
        arr = out.setdefault(cc, [0] * 7)
        for a in c.get("age_gender_breakdowns") or []:
            age = (a.get("age_range") or "").strip()
            m, f, u = (int(a.get(k) or 0) for k in ("male", "female", "unknown"))
            s = m + f + u
            arr[TOT] += s
            arr[FEM] += f
            arr[MALE] += m
            if age and age.lower() != "unknown":
                arr[KNOWN] += s
                if age == "45-54":
                    arr[A45] += s
                elif age == "55-64":
                    arr[A55] += s
                elif age == "65+":
                    arr[A65] += s
    return out


# ------------------------------------------------------------------ API

class ApiError(Exception):
    pass


class TokenError(Exception):
    pass


class ReduceData(Exception):
    pass


class RateLimited(Exception):
    pass


def usage_pct(headers):
    """Didžiausias procentas iš Meta X-App-Usage / X-Business-Use-Case-Usage antraščių."""
    top = 0
    for h in ("x-app-usage", "x-business-use-case-usage", "x-ad-account-usage"):
        raw = headers.get(h)
        if not raw:
            continue
        try:
            stack = [json.loads(raw)]
        except ValueError:
            continue
        while stack:
            o = stack.pop()
            if isinstance(o, dict):
                for k, v in o.items():
                    if k in ("call_count", "total_time", "total_cputime", "acc_id_util_pct") and isinstance(v, (int, float)):
                        top = max(top, v)
                    else:
                        stack.append(v)
            elif isinstance(o, list):
                stack.extend(o)
    return top


def api_get(session, url, params=None, max_retries=4):
    delay = 60
    last = ""
    rate_hits = 0
    for _ in range(max_retries):
        wait = PACE["min_interval"] - (time.time() - PACE["last"])
        if wait > 0:
            time.sleep(wait)
        PACE["last"] = time.time()
        try:
            r = session.get(url, params=params, timeout=180)
        except requests.RequestException as e:
            last = str(e)
            log(f"Tinklo klaida ({e.__class__.__name__}), laukiu {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, 600)
            continue
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code == 200 and "error" not in data:
            pct = usage_pct(r.headers)
            if pct >= 75:
                log(f"Meta limito išnaudojimas {pct}%, pauzė 5 min.")
                time.sleep(300)
            return data
        err = data.get("error") or {}
        code = err.get("code")
        msg = err.get("message") or r.text[:300]
        last = f"[{code}] {msg}"
        if "reduce the amount of data" in msg.lower():
            raise ReduceData()
        if code == 190:
            raise TokenError(f"Tokenas negalioja arba baigėsi: {msg}")
        if code == 10 or (isinstance(code, int) and 200 <= code < 300):
            raise TokenError(f"Nėra leidimo naudoti Ad Library API: {msg}")
        if code in RATE_CODES or r.status_code == 429:
            rate_hits += 1
            log(f"Meta užklausų limitas ({last[:160]})")
            if rate_hits >= 2:
                raise RateLimited(last)
            time.sleep(180)
            continue
        if code in RETRY_CODES or r.status_code in (500, 502, 503, 504):
            log(f"Laikina klaida ({code}). Laukiu {delay}s")
            time.sleep(delay)
            delay = min(delay * 2, 600)
            continue
        raise ApiError(last)
    raise ApiError(f"Nepavyko po {max_retries} bandymų: {last}")


def with_limit(url, n):
    u = urlparse(url)
    q = dict(parse_qsl(u.query, keep_blank_values=True))
    q["limit"] = str(n)
    return urlunparse(u._replace(query=urlencode(q)))


def get_token():
    tok = os.environ.get("META_ACCESS_TOKEN", "").strip()
    if not tok:
        raise TokenError("Nenustatytas META_ACCESS_TOKEN (GitHub: Settings → Secrets → Actions).")
    return tok


def build_queries(cfg):
    q = []
    extra = cfg["keywords"].get("extra_all", [])
    for cc, lang in cfg["markets"].items():
        for term in list(dict.fromkeys(cfg["keywords"].get(lang, []) + extra)):
            q.append((cc, term))
    return q


def cmd_check(_args):
    cfg = load_config()
    tok = get_token()
    url = f"{GRAPH}/{cfg['api_version']}/ads_archive"
    params = {"access_token": tok, "ad_type": "ALL", "ad_active_status": "ACTIVE",
              "search_terms": "Quiz", "ad_reached_countries": json.dumps(["DE"]),
              "fields": FIELDS, "limit": 3}
    with requests.Session() as s:
        data = api_get(s, url, params, max_retries=2)
    ads = data.get("data") or []
    print(f"Tokenas veikia. Gauta reklamų: {len(ads)}")
    for ad in ads:
        arr = country_arrays(ad.get("age_country_gender_reach_breakdown"))
        tot = [sum(v[i] for v in arr.values()) for i in range(7)]
        s45 = (tot[A45] + tot[A55] + tot[A65]) / tot[KNOWN] if tot[KNOWN] else 0
        print(f"  {ad.get('page_name')} | EU reach {ad.get('eu_total_reach')} | 45+ {s45:.0%}")


def token_expiry(token):
    app_id = os.environ.get("META_APP_ID", "").strip()
    secret = os.environ.get("META_APP_SECRET", "").strip()
    if not (app_id and secret):
        return None
    cfg = load_config()
    try:
        r = requests.get(f"{GRAPH}/{cfg['api_version']}/debug_token",
                         params={"input_token": token, "access_token": f"{app_id}|{secret}"}, timeout=60)
        d = (r.json() or {}).get("data") or {}
        exp = d.get("expires_at") or d.get("data_access_expires_at")
        if exp:
            return dt.datetime.fromtimestamp(int(exp), dt.timezone.utc).date().isoformat()
    except Exception as e:  # neprivaloma funkcija, klaida neturi stabdyti traukimo
        log(f"Nepavyko patikrinti tokeno galiojimo: {e}")
    return None


def cmd_fetch(args):
    cfg = load_config()
    fc = cfg["fetch"]
    state = load_state()
    today = args.date or dt.datetime.now(dt.timezone.utc).date().isoformat()
    try:
        token = get_token()
    except TokenError as e:
        state.update(last_error=str(e), last_error_date=today)
        save_state(state)
        log(str(e))
        sys.exit(2)

    exp = token_expiry(token)
    if exp:
        state["token_expires"] = exp

    url = f"{GRAPH}/{cfg['api_version']}/ads_archive"
    dmin = (dt.date.fromisoformat(today) - dt.timedelta(days=int(fc["delivery_lookback_days"]))).isoformat()
    queries = build_queries(cfg)
    start_idx = int(state.get("next_query_index", 0)) % max(1, len(queries))
    order = queries[start_idx:] + queries[:start_idx]
    deadline = time.time() + 60 * float(fc["max_runtime_minutes"])
    max_pages = args.max_pages or int(fc["max_pages_per_query"])
    PACE["min_interval"] = float(fc.get("min_seconds_between_calls", 12))

    known = load_meta()
    snap_path = SNAP_DIR / f"{today}.jsonl.gz"
    meta_path = META_DIR / f"{today}.jsonl.gz"
    day_snaps = {r["id"]: r for r in read_jsonl_gz(snap_path)} if snap_path.exists() else {}
    day_meta = {r["id"]: r for r in read_jsonl_gz(meta_path)} if meta_path.exists() else {}

    def remember(ad, term, cc):
        aid = ad.get("id")
        if not aid or str(ad.get("page_id", "")) in BLOCK:
            return
        day_snaps[aid] = {"id": aid, "r": int(ad.get("eu_total_reach") or 0),
                          "c": country_arrays(ad.get("age_country_gender_reach_breakdown"))}
        old = known.get(aid)
        rec = day_meta.get(aid)
        if rec is None:
            if old and term in old.get("kw", []) and cc in old.get("mk", []):
                return
            rec = {
                "id": aid,
                "pid": ad.get("page_id", ""),
                "pn": ad.get("page_name", ""),
                "dom": extract_domain(ad.get("ad_creative_link_captions")),
                "start": (ad.get("ad_delivery_start_time") or "")[:10],
                "stop": (ad.get("ad_delivery_stop_time") or "")[:10],
                "title": first_text(ad.get("ad_creative_link_titles"), 160),
                "body": first_text(ad.get("ad_creative_bodies"), 400),
                "pl": ad.get("publisher_platforms") or [],
                "lang": ad.get("languages") or [],
                "kw": [], "mk": [],
            }
            day_meta[aid] = rec
        if term not in rec["kw"]:
            rec["kw"].append(term)
        if cc not in rec["mk"]:
            rec["mk"].append(cc)

    def flush():
        if not day_snaps:
            return
        write_jsonl_gz(snap_path, sorted(day_snaps.values(), key=lambda r: r["id"]))
        write_jsonl_gz(meta_path, sorted(day_meta.values(), key=lambda r: r["id"]))

    done = 0
    error = None
    note = None
    with requests.Session() as s:
        for cc, term in order:
            if time.time() > deadline:
                log("Pasiektas laiko limitas, likusios užklausos bus vykdomos kitą kartą.")
                break
            params = {"access_token": token, "ad_type": "ALL",
                      "ad_active_status": fc["ad_active_status"], "ad_delivery_date_min": dmin,
                      "search_type": fc["search_type"], "search_terms": term,
                      "ad_reached_countries": json.dumps([cc]), "fields": FIELDS,
                      "limit": int(fc["page_limit"])}
            nurl, nparams, limit, pages, n = url, params, int(fc["page_limit"]), 0, 0
            try:
                while nurl and pages < max_pages:
                    try:
                        data = api_get(s, nurl, nparams)
                    except ReduceData:
                        if limit <= 10:
                            break
                        limit = max(10, limit // 2)
                        if nparams is not None:
                            nparams["limit"] = limit
                        else:
                            nurl = with_limit(nurl, limit)
                        continue
                    ads = data.get("data") or []
                    for ad in ads:
                        remember(ad, term, cc)
                    n += len(ads)
                    pages += 1
                    nxt = (data.get("paging") or {}).get("next")
                    if not nxt or not ads:
                        break
                    nurl, nparams = nxt, None
                    time.sleep(float(fc["pause_seconds"]))
            except TokenError as e:
                error = str(e)
                log(error)
                break
            except RateLimited as e:
                note = f"Sustota dėl Meta užklausų limito po {done} užklausų; tęsiama kitą naktį. {e}"[:300]
                log(note)
                break
            except ApiError as e:
                log(f"  {cc} | {term}: klaida {e}")
            done += 1
            log(f"  {cc} | {term}: {n} reklamų ({pages} psl.)")
            if done % 10 == 0:
                flush()
            time.sleep(float(fc["pause_seconds"]))

    flush()
    state["next_query_index"] = (start_idx + done) % max(1, len(queries))
    state["last_fetch"] = today
    state["last_fetch_queries"] = f"{done}/{len(queries)}"
    state["last_note"] = note or ""
    if error:
        state.update(last_error=error, last_error_date=today)
    elif done:
        state.pop("last_error", None)
        state.pop("last_error_date", None)
    save_state(state)
    log(f"Baigta: {done}/{len(queries)} užklausų, šiandien {len(day_snaps)} reklamų.")
    if error:
        sys.exit(2)


# ------------------------------------------------------------------ build

def add(a, b):
    return [x + y for x, y in zip(a, b)]


def all_countries(c):
    tot = [0] * 7
    for arr in c.values():
        tot = add(tot, arr)
    return tot


def keyed(c, markets):
    """Grąžina {ALL, DE, AT, ...: masyvas} vienai reklamai."""
    out = {"ALL": all_countries(c)}
    for cc in markets:
        out[cc] = c.get(cc, [0] * 7)
    return out


def share45(arr):
    return (arr[A45] + arr[A55] + arr[A65]) / arr[KNOWN] if arr[KNOWN] else 0.0


def cmd_build(_args):
    cfg = load_config()
    bc = cfg["build"]
    markets = list(cfg["markets"])
    keys = ["ALL"] + markets
    state = load_state()
    meta = load_meta()
    snaps = load_snaps()
    DOCS.mkdir(parents=True, exist_ok=True)
    if not snaps:
        out = {"generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
               "dates": [], "advertisers": [], "markets": markets, "state": state,
               "defaults": cfg["dashboard_defaults"], "build": bc}
        (DOCS / "data.json").write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
        log("Duomenų dar nėra, sukurtas tuščias data.json")
        return

    dates = sorted(snaps)
    last = dates[-1]
    last_d = dt.date.fromisoformat(last)
    active_from = (last_d - dt.timedelta(days=int(bc["active_window_days"]) - 1)).isoformat()
    gw = int(bc["growth_window_days"])
    new_from = (last_d - dt.timedelta(days=int(bc["new_ads_window_days"]))).isoformat()

    # kiekvienos reklamos istorija: [(data, keyed masyvai)]
    hist = defaultdict(list)
    for d in dates:
        for aid, r in snaps[d].items():
            hist[aid].append((d, keyed(r["c"], markets), r["r"]))

    series_dates = dates[-(int(bc["series_days"]) + 1):]
    adv = {}
    for aid, h in hist.items():
        m = meta.get(aid, {})
        pid = m.get("pid") or f"?{aid}"
        if pid in BLOCK:
            continue
        a = adv.get(pid)
        if a is None:
            a = adv[pid] = {
                "pid": pid, "name": m.get("pn", ""), "domains": Counter(), "kw": Counter(),
                "agg": {k: [0] * 7 for k in keys}, "growth": {k: 0 for k in keys},
                "growth_ok": True, "ads": {k: 0 for k in keys}, "new": {k: 0 for k in keys},
                "first_start": "", "series": {k: [0] * len(series_dates) for k in keys},
                "top": [],
            }
        if m.get("dom"):
            a["domains"][m["dom"]] += 1
        for k in m.get("kw", []):
            a["kw"][k] += 1
        if m.get("pn"):
            a["name"] = m["pn"]

        # serija: kaupiamoji aprėptis su „carry forward“ tarp momentinių vaizdų
        idx = 0
        cur = None
        for i, d in enumerate(series_dates):
            while idx < len(h) and h[idx][0] <= d:
                cur = h[idx][1]
                idx += 1
            if cur is not None:
                for k in keys:
                    a["series"][k][i] += cur[k][TOT]

        ld, latest, eu_reach = h[-1]
        if ld < active_from:
            continue
        cutoff = (dt.date.fromisoformat(ld) - dt.timedelta(days=gw)).isoformat()
        base = None
        for d, arrs, _ in h:
            if d <= cutoff:
                base = arrs
        start = m.get("start", "")
        if base is None and start and start > cutoff:
            base = {k: [0] * 7 for k in keys}
        for k in keys:
            arr = latest[k]
            if arr[TOT] <= 0:
                continue
            a["agg"][k] = add(a["agg"][k], arr)
            a["ads"][k] += 1
            if start and start >= new_from:
                a["new"][k] += 1
            if base is not None:
                a["growth"][k] += max(0, arr[TOT] - base[k][TOT])
            elif k == "ALL":
                a["growth_ok"] = False
        if start and (not a["first_start"] or start < a["first_start"]):
            a["first_start"] = start
        g_all = max(0, latest["ALL"][TOT] - base["ALL"][TOT]) if base is not None else None
        a["top"].append({
            "id": aid, "t": m.get("title", ""), "b": m.get("body", ""), "s": start,
            "r": latest["ALL"][TOT], "eu": eu_reach, "s45": round(share45(latest["ALL"]), 3),
            "g": g_all, "kw": m.get("kw", [])[:6], "dom": m.get("dom", ""),
            "cc": {cc: latest[cc][TOT] for cc in markets if latest[cc][TOT]},
        })

    out_adv = []
    for a in adv.values():
        if a["ads"]["ALL"] == 0:
            continue
        passes = any(a["agg"][k][TOT] >= bc["base_min_reach"] and share45(a["agg"][k]) >= bc["base_min_share_45plus"]
                     for k in keys)
        if not passes:
            continue
        a["top"].sort(key=lambda t: -t["r"])
        # serija: tik nuo pirmos datos, kai advertiseris turėjo duomenų
        out_adv.append({
            "pid": a["pid"], "name": a["name"],
            "domains": [d for d, _ in a["domains"].most_common(4)],
            "kw": [k for k, _ in a["kw"].most_common(8)],
            "first_start": a["first_start"],
            "m": {k: {"arr": a["agg"][k], "ads": a["ads"][k], "new": a["new"][k], "g": a["growth"][k]}
                  for k in keys if a["ads"][k] > 0},
            "g_ok": a["growth_ok"],
            "series": {k: v for k, v in a["series"].items() if any(v)},
            "top": a["top"][: int(bc["top_ads_per_advertiser"])],
        })

    out_adv.sort(key=lambda x: -x["m"]["ALL"]["arr"][TOT])
    out = {
        "generated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"),
        "first_date": dates[0], "last_date": last, "n_days": len(dates),
        "series_dates": series_dates, "markets": markets,
        "n_ads_total": len(hist), "n_advertisers_total": len(adv),
        "state": state, "defaults": cfg["dashboard_defaults"], "build": bc,
        "advertisers": out_adv,
    }
    (DOCS / "data.json").write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    log(f"data.json: {len(out_adv)} reklamuotojų (iš {len(adv)}), {len(hist)} reklamų, {len(dates)} d.")


def main():
    ap = argparse.ArgumentParser(description="W2A Radar")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")
    f = sub.add_parser("fetch")
    f.add_argument("--date", help="YYYY-MM-DD (testavimui)")
    f.add_argument("--max-pages", type=int)
    sub.add_parser("build")
    args = ap.parse_args()
    {"check": cmd_check, "fetch": cmd_fetch, "build": cmd_build}[args.cmd](args)


if __name__ == "__main__":
    main()
