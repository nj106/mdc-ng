#!/usr/bin/env python3
"""mdcng JavDB actor fixer.

mdcng v1.36.0's JavDB parser drops the actor field when the detail page's
info panel is missing an expected row (e.g. no genres or no seller row on
FC2 pages). This sidecar periodically scans library NFOs that lack <actor>,
re-reads the JavDB detail page (label-based extraction), maps names through
mdcng's mapping_actor.xml (zh_cn), and fills the actor in.

Env:
  MDCNG_API        default http://10.10.10.50:9207
  LIBRARY_DIRS     comma list, default /AV,/FC2,/porn_girl,/porn_tran
  MAPPING_FILE     default /config/data/mapping_actor.xml
  STATE_FILE       default /state/state.json
  INTERVAL         seconds between rounds, default 3600
  PUSHOVER_TOKEN / PUSHOVER_USER  optional; notify on each fix
  HTTP_PROXY/HTTPS_PROXY honored by urllib via ProxyHandler env (set explicitly)
"""
import json, os, re, sys, time, urllib.request, urllib.error
import xml.etree.ElementTree as ET

API = os.environ.get("MDCNG_API", "http://10.10.10.50:9207")
DIRS = [d for d in os.environ.get("LIBRARY_DIRS", "/AV,/FC2,/porn_girl,/porn_tran").split(",") if d]
MAPPING = os.environ.get("MAPPING_FILE", "/config/data/mapping_actor.xml")
STATE = os.environ.get("STATE_FILE", "/state/state.json")
INTERVAL = int(os.environ.get("INTERVAL", "3600"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
NA_RECHECK_DAYS = 7


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def opener():
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or ""
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return urllib.request.build_opener(*handlers)


OP = opener()


def fetch(url, cookie=None, timeout=30):
    headers = {"User-Agent": UA}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, headers=headers)
    with OP.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def get_cookie():
    with urllib.request.urlopen(API + "/api/config/provider", timeout=20) as r:
        prov = json.load(r)
    j = prov["configs"]["Javdb"]
    return j.get("cookies") or "", (j.get("base_url") or "https://javdb.com").rstrip("/")


def load_mapping():
    """keyword (comma-wrapped names) -> zh_cn name."""
    out = {}
    try:
        tree = ET.parse(MAPPING)
    except Exception as e:
        log("mapping load failed:", e)
        return out
    for a in tree.getroot().iter("a"):
        zh = a.get("zh_cn") or a.get("jp") or ""
        kw = a.get("keyword") or ""
        for name in kw.split(","):
            name = name.strip()
            if name and zh:
                out.setdefault(name, zh)
        jp = a.get("jp")
        if jp and zh:
            out.setdefault(jp, zh)
    return out


def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {}


def save_state(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), ensure_ascii=False)
    os.replace(tmp, STATE)


def pushover(msg):
    tok, user = os.environ.get("PUSHOVER_TOKEN"), os.environ.get("PUSHOVER_USER")
    if not tok or not user:
        return
    try:
        data = urllib.parse.urlencode({"token": tok, "user": user, "message": msg}).encode()
        urllib.request.urlopen("https://api.pushover.net/1/messages.json", data=data, timeout=15)
    except Exception as e:
        log("pushover failed:", e)


def nfo_website(text):
    m = re.search(r"<website>([^<]+)</website>", text)
    return m.group(1).strip() if m else ""


def extract_actors(html):
    names = re.findall(r'class="actor-(?:female|male)"[^>]*>([^<]+)</a>', html)
    i = html.find("演員:")
    na = i >= 0 and "N/A" in html[i:i + 200]
    return [n.strip() for n in names if n.strip()], na


def fill_nfo(path, text, names):
    blocks = "".join(
        f"  <actor>\n    <name>{n}</name>\n    <type>Actor</type>\n  </actor>\n" for n in names)
    tags = "".join(f"  <tag>{n}</tag>\n" for n in names)
    genres = "".join(f"  <genre>{n}</genre>\n" for n in names)
    new = text.replace("  <tag>", blocks + tags + "  <tag>", 1)
    new = new.replace("  <genre>", genres + "  <genre>", 1)
    if new == text:
        return False
    bak = f"{path}.bak-{time.strftime('%Y%m%d')}"
    if not os.path.exists(bak):
        with open(bak, "w", encoding="utf-8") as f:
            f.write(text)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(tmp, path)
    return True


def round_once():
    cookie, base = get_cookie()
    mapping = load_mapping()
    st = load_state()
    now = time.time()
    fixed = skipped_na = errors = 0
    for d in DIRS:
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            for fn in files:
                if not fn.endswith(".nfo"):
                    continue
                path = os.path.join(root, fn)
                try:
                    text = open(path, encoding="utf-8", errors="replace").read()
                except Exception as e:
                    log("read fail", path, e); errors += 1; continue
                if "<actor>" in text:
                    continue
                site = nfo_website(text)
                m = re.search(r"javdb[^/]*/v/([A-Za-z0-9]+)", site)
                if not m:
                    continue
                vid = m.group(1)
                ent = st.get(vid) or {}
                if ent.get("na") and now - ent.get("ts", 0) < NA_RECHECK_DAYS * 86400:
                    skipped_na += 1
                    continue
                try:
                    html = fetch(f"{base}/v/{vid}", cookie)
                except Exception as e:
                    log("fetch fail", vid, e); errors += 1; continue
                names, na = extract_actors(html)
                if not names:
                    st[vid] = {"na": True, "ts": now}
                    skipped_na += 1
                    continue
                mapped = [mapping.get(n, n) for n in names]
                # dedupe preserving order
                seen, uniq = set(), []
                for n in mapped:
                    if n not in seen:
                        seen.add(n); uniq.append(n)
                code = re.search(r"<num>([^<]+)</num>", text)
                code = code.group(1) if code else fn
                if fill_nfo(path, text, uniq):
                    fixed += 1
                    log("fixed", code, "actors:", ",".join(uniq))
                    pushover(f"{code}：补演员 {'、'.join(uniq)}")
                    st[vid] = {"na": False, "ts": now, "actors": uniq}
                time.sleep(1.5)
    save_state(st)
    log(f"round done: fixed={fixed} na_skip={skipped_na} errors={errors}")


def main():
    log("actor-fixer starting; dirs:", DIRS, "interval:", INTERVAL)
    while True:
        try:
            round_once()
        except Exception as e:
            log("round error:", e)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
