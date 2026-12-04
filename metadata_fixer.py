#!/usr/bin/env python3
"""mdcng metadata fixer sidecar.

Works around two silent-failure modes of mdcng v1.36.0:

1. JavDB actor drop: when a JavDB detail page's info panel is missing an
   expected row (e.g. no genres or no seller row on FC2 pages), mdcng's
   parser returns no actors. This fixer re-reads the detail page with
   label-based extraction and fills <actor> (+ tag/genre) into the NFO,
   mapping names through mdcng's mapping_actor.xml (zh_cn). Actor lookup
   is multi-source, in order: the NFO's own website link (avbase work
   page talents, ThePornDB scene API performers, or JavDB detail), then
   an avbase code search, then a JavDB code search (exact canonical
   match only, 7-day NA caches, per-round budgets/circuit breaker).
   JavDB access is gated by a cooldown (account ban) until
   2026-12-05 23:00 CST, with gentler pacing afterwards.

2. Silent translation failure: mdcng leaves title/plot in Japanese when its
   translation call fails (upstream no-response, or Gemini
   content_filter: PROHIBITED_CONTENT on explicit plots). This fixer detects
   still-Japanese (kana-bearing) title/plot text and re-translates via Gemini
   (native generateContent with safetySettings BLOCK_NONE), writing
   title/sorttitle/plot/outline back while preserving
   originaltitle/originalplot.

Runs hourly. State (N/A actors, failed translations) is cached in /state
so confirmed-N/A pages and hard failures are not retried every round.

Env: MDCNG_API, LIBRARY_DIRS, MAPPING_FILE, STATE_FILE, INTERVAL,
     PUSHOVER_TOKEN/PUSHOVER_USER (optional), HTTP(S)_PROXY.
"""
import datetime, hashlib, json, os, re, sys, time, urllib.request, urllib.error, urllib.parse
import xml.etree.ElementTree as ET

API = os.environ.get("MDCNG_API", "http://10.10.10.50:9207")
DIRS = [d for d in os.environ.get("LIBRARY_DIRS", "/AV,/FC2,/porn_girl,/porn_tran").split(",") if d]
MAPPING = os.environ.get("MAPPING_FILE", "/config/data/mapping_actor.xml")
STATE = os.environ.get("STATE_FILE", "/state/state.json")
INTERVAL = int(os.environ.get("INTERVAL", "3600"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
NA_RECHECK_DAYS = 7
FAIL_RETRY_HOURS = 24
LOGINWALL_RETRY_HOURS = 36

# The JavDB account was banned until the evening of 2026-12-05 (request
# volume from the first actor-search rounds). Until the gate opens the
# fixer makes no JavDB requests at all; afterwards pacing is gentler:
# 5s after searches, 3s after detail pages, max 25 searches per round.
JAVDB_COOLDOWN_UNTIL = datetime.datetime(
    2026, 12, 5, 23, 0,
    tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp()
JAVDB_COOLDOWN_LABEL = "2026-12-05 23:00 CST"
JAVDB_SEARCH_SLEEP = 5.0
JAVDB_DETAIL_SLEEP = 3.0
JAVDB_SEARCH_CAP = 25

# Alternative actor sources (avbase / ThePornDB): 2s between requests,
# max 30 requests per source per round.
SOURCE_SLEEP = 2.0
SOURCE_CAP = 30


def javdb_cooldown_active(now=None):
    return (time.time() if now is None else now) < JAVDB_COOLDOWN_UNTIL

KANA = re.compile(r"[぀-ヿ]")
HAN = re.compile(r"[一-鿿]")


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


def api_get(path):
    with urllib.request.urlopen(API + path, timeout=20) as r:
        return json.load(r)


def load_mapping():
    out = {}
    try:
        tree = ET.parse(MAPPING)
    except Exception as e:
        log("mapping load failed:", e)
        return out
    for a in tree.getroot().iter("a"):
        zh = a.get("zh_cn") or a.get("jp") or ""
        if not zh:
            continue
        for name in (a.get("keyword") or "").split(","):
            name = name.strip()
            if name:
                out.setdefault(name, zh)
        if a.get("jp"):
            out.setdefault(a.get("jp"), zh)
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


def pushover_creds():
    """Reuse mdcng's own Pushover channel (NAS_MDC-NG) from its webhook config."""
    try:
        d = api_get("/api/config/webhook")
        data = d.get("data") or d
        for ep in data.get("endpoints") or []:
            if "pushover" in (ep.get("url") or ""):
                tpl = ep.get("body_template") or ""
                t = re.search(r'"token"\s*:\s*"([^"]+)"', tpl) or re.search(r'token=([A-Za-z0-9]+)', tpl)
                u = re.search(r'"user"\s*:\s*"([^"]+)"', tpl) or re.search(r'user=([A-Za-z0-9]+)', tpl)
                if t and u:
                    return t.group(1), u.group(1)
    except Exception as e:
        log("pushover creds from mdcng failed:", e)
    return os.environ.get("PUSHOVER_TOKEN"), os.environ.get("PUSHOVER_USER")


def pushover(msg):
    tok, user = pushover_creds()
    if not tok or not user:
        return
    try:
        data = urllib.parse.urlencode({"token": tok, "user": user, "message": msg}).encode()
        urllib.request.urlopen("https://api.pushover.net/1/messages.json", data=data, timeout=15)
    except Exception as e:
        log("pushover failed:", e)


# ---------- NFO helpers ----------

def field(text, tag):
    m = re.search(rf"<{tag}><!\[CDATA\[(.*?)\]\]></{tag}>", text, re.S)
    if m:
        return m.group(1)
    m = re.search(rf"<{tag}>([^<]*)</{tag}>", text)
    return m.group(1) if m else ""


def set_cdata(text, tag, value):
    pat = re.compile(rf"(<{tag}><!\[CDATA\[).*?(\]\]></{tag}>)", re.S)
    if pat.search(text):
        return pat.sub(lambda m: m.group(1) + value + m.group(2), text, count=1)
    pat2 = re.compile(rf"<{tag}/>|<{tag}>[^<]*</{tag}>")
    return pat2.sub(f"<{tag}><![CDATA[{value}]]></{tag}>", text, count=1)


def backup_once(path, text):
    bak = f"{path}.bak-{time.strftime('%Y%m%d')}"
    if not os.path.exists(bak):
        with open(bak, "w", encoding="utf-8") as f:
            f.write(text)


def write_nfo(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def jp_ratio(s):
    k = len(KANA.findall(s or ""))
    h = len(HAN.findall(s or ""))
    return k, (k / (k + h)) if (k + h) else 0.0


def title_body(title, num):
    t = (title or "").strip()
    if num and t.startswith(num):
        t = t[len(num):].strip()
    return t


def _kana_trigger(s):
    k, ratio = jp_ratio(s)
    return k >= 4 and ratio > 0.3


def title_needs_translation(tb, ob):
    """Only genuinely-Japanese titles: kana-bearing title body, or an empty
    title whose originaltitle body is kana-bearing. A Chinese title that
    merely equals originaltitle is already translated — do not re-translate
    (that only rewords it and burns quota)."""
    if _kana_trigger(tb):
        return True
    if not (tb or "").strip() and _kana_trigger(ob):
        return True
    return False


def trunc(s, n=36):
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s if len(s) <= n else s[:n - 1] + "…"


def build_pushover_message(stats, details):
    head = (f"mdc 元数据补漏本轮修复 {len(details)} 项"
            f"（演员 {stats['actor_fixed']}、标题 {stats['title_fixed']}、简介 {stats['plot_fixed']}）")
    shown = details[:3]
    while True:
        lines = [head] + shown
        if len(details) > len(shown):
            lines.append(f"…等共 {len(details)} 项（其余见日志）")
        msg = "\n".join(lines)
        if len(msg) <= 900 or not shown:
            return msg
        shown = shown[:-1]


# ---------- Translation ----------

class Translator:
    def __init__(self):
        sys_cfg = api_get("/api/config/system")
        self.key = sys_cfg.get("openai_key") or ""
        self.model = sys_cfg.get("openai_model") or "gemini-3.5-flash-lite"

    def translate(self, text):
        """Return translated text or None (blocked/failed)."""
        if not self.key or not text.strip():
            return None
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{self.model}:generateContent")
        body = {
            "contents": [{"parts": [{"text":
                "将以下日文翻译成简体中文，只输出译文，不要任何解释或引号：\n" + text}]}],
            "safetySettings": [
                {"category": c, "threshold": "BLOCK_NONE"} for c in (
                    "HARM_CATEGORY_HARASSMENT", "HARM_CATEGORY_HATE_SPEECH",
                    "HARM_CATEGORY_SEXUALLY_EXPLICIT", "HARM_CATEGORY_DANGEROUS_CONTENT")],
            "generationConfig": {"temperature": 0.2},
        }
        req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              "x-goog-api-key": self.key}, method="POST")
        try:
            with OP.open(req, timeout=60) as r:
                d = json.load(r)
        except Exception as e:
            log("translate request failed:", str(e)[:160])
            return None
        cands = d.get("candidates") or []
        if not cands:
            log("translate blocked (no candidates):", str(d.get("promptFeedback"))[:160])
            return None
        c0 = cands[0]
        if c0.get("finishReason") not in (None, "STOP"):
            log("translate finishReason:", c0.get("finishReason"))
            return None
        parts = ((c0.get("content") or {}).get("parts")) or []
        out = "".join(p.get("text", "") for p in parts).strip()
        return out or None


# ---------- Actor fix ----------

def extract_actors(html):
    names = re.findall(r'class="actor-(?:female|male)"[^>]*>([^<]+)</a>', html)
    i = html.find("演員:")
    na = i >= 0 and "N/A" in html[i:i + 200]
    return [n.strip() for n in names if n.strip()], na


def fill_actors(text, names):
    blocks = "".join(
        f"  <actor>\n    <name>{n}</name>\n    <type>Actor</type>\n  </actor>\n" for n in names)
    tags = "".join(f"  <tag>{n}</tag>\n" for n in names)
    genres = "".join(f"  <genre>{n}</genre>\n" for n in names)
    new = text
    if "  <tag>" in new:
        new = new.replace("  <tag>", blocks + tags + "  <tag>", 1)
    else:
        # No tag anchor (some scrapers omit it): insert before </movie>
        # instead of silently writing nothing.
        new = new.replace("</movie>", blocks + tags + "</movie>", 1)
    if "  <genre>" in new:
        new = new.replace("  <genre>", genres + "  <genre>", 1)
    else:
        new = new.replace("</movie>", genres + "</movie>", 1)
    return new


# ---------- JavDB search by code (for NFOs without a JavDB detail link) ----------

def canonical_code(code):
    """Canonical form for exact code comparison: uppercase, [_ ] -> '-',
    leading zeros stripped from purely numeric segments, FC2-PPV-n -> FC2-n.
    Near misses (STAR-981 vs STARS-981) stay distinct."""
    c = re.sub(r"[._\s]+", "-", (code or "").strip().upper())
    c = re.sub(r"^FC2-PPV-(\d+)$", r"FC2-\1", c)
    parts = []
    for seg in c.split("-"):
        if seg.isdigit():
            seg = seg.lstrip("0") or "0"
        parts.append(seg)
    return "-".join(parts)


def query_variants(num):
    """Search queries to try in order: as-is, FC2 de-PPV, underscore->hyphen."""
    out = []
    for q in (num,
              re.sub(r"^FC2-PPV-(\d+)$", r"FC2-\1", num or "", flags=re.I),
              re.sub(r"[._]", "-", num or "")):
        q = (q or "").strip()
        if q and q not in out:
            out.append(q)
    return out[:3]


def parse_search_results(html):
    """Extract (vid, code) pairs from a JavDB search results page."""
    pairs = re.findall(r'href="/v/([A-Za-z0-9]+)"[^>]*>.*?<strong>([^<]+)</strong>',
                       html or "", re.S)
    out, seen = [], set()
    for vid, code in pairs:
        if vid not in seen:
            seen.add(vid)
            out.append((vid, code.strip()))
    return out


class SearchFailed(Exception):
    pass


class ActorSearcher:
    """JavDB code search with a per-round circuit breaker: 3 consecutive
    failed search requests (HTTP error / login wall) stop actor search for
    the rest of the round; translation work is unaffected."""

    def __init__(self, base, cookie):
        self.base = base
        self.cookie = cookie
        self.consecutive_failures = 0
        self.tripped = False
        self.searches = 0

    def _search_once(self, query):
        self.searches += 1
        url = f"{self.base}/search?q={urllib.parse.quote(query)}&f=all"
        try:
            html = fetch(url, self.cookie)
        except urllib.error.HTTPError as e:
            # JavDB answers some dotted codes (FellatioJapan.19.05.25) with a
            # 302 redirect loop: that query has no usable result page, which
            # is a per-code NA, not a service failure — do not trip the
            # circuit breaker on it.
            if e.code == 302:
                return []
            raise
        if "Just a moment" in html or 'type="password"' in html:
            raise SearchFailed("login wall / bot check page")
        return parse_search_results(html)

    def search(self, num):
        """Return (vid, status): status is hit / na / failed / tripped /
        capped. Only an exact canonical code match counts as a hit."""
        if self.tripped:
            return None, "tripped"
        target = canonical_code(num)
        for q in query_variants(num):
            if self.searches >= JAVDB_SEARCH_CAP:
                return None, "capped"  # deferred to next round, no NA cache
            try:
                results = self._search_once(q)
            except Exception as e:
                self.consecutive_failures += 1
                log("actor search failed:", num, str(e)[:120])
                if self.consecutive_failures >= 3:
                    self.tripped = True
                    log("actor search circuit open: 3 consecutive failures,"
                        " skip actor search this round")
                return None, "failed"
            self.consecutive_failures = 0
            time.sleep(JAVDB_SEARCH_SLEEP)
            for vid, code in results:
                if canonical_code(code) == target:
                    return vid, "hit"
        return None, "na"


def search_javdb(base, cookie, num):
    """One-off exact-match JavDB search; returns vid or None."""
    vid, _status = ActorSearcher(base, cookie).search(num)
    return vid


def javdb_detail_names(base, cookie, vid, st, now, stats, num):
    """Fetch a JavDB detail page and return actor names (possibly empty).
    Detail pages sit behind login; a banned/expired session makes them 302
    to /login (redirect loop for urllib). That failure is cached 36h keyed
    by cookie fingerprint, so a fresh cookie retries immediately; a page
    that genuinely lists actors as N/A is cached 7 days."""
    ent = st.get("actor:" + vid) or {}
    ck = hashlib.md5(cookie.encode()).hexdigest()[:8]
    blocked = (
        (ent.get("na") and now - ent.get("ts", 0) < NA_RECHECK_DAYS * 86400)
        or (ent.get("ck") == ck
            and now - ent.get("fail_ts", 0) < LOGINWALL_RETRY_HOURS * 3600))
    if blocked:
        return []
    try:
        html = fetch(f"{base}/v/{vid}", cookie)
        names, na = extract_actors(html)
    except urllib.error.HTTPError as e:
        if e.code == 302:
            log("actor detail login wall", num, "(JavDB session banned/expired?)")
            st["actor:" + vid] = {"fail_ts": now, "ck": ck}
        else:
            log("actor fetch fail", num, e)
        stats["fail"] += 1
        names, na = [], False
    except Exception as e:
        log("actor fetch fail", num, e); stats["fail"] += 1
        names, na = [], False
    time.sleep(JAVDB_DETAIL_SLEEP)
    if names:
        st["actor:" + vid] = {"na": False, "ts": now}
    elif na:
        st["actor:" + vid] = {"na": True, "ts": now}
        stats["na"] += 1
    return names


# ---------- Alternative actor sources: avbase / ThePornDB ----------

def extract_avbase_talents(html):
    """Actor names from an avbase work page (/talents/ links)."""
    names = re.findall(r'href="[^"]*/talents/[^"]*"[^>]*>([^<]+)</a>', html or "")
    out, seen = [], set()
    for n in names:
        n = re.sub(r"<[^>]+>", "", n).strip()
        if n and n not in seen:
            seen.add(n); out.append(n)
    return out


def parse_avbase_search(html):
    """Extract (slug, code) pairs from avbase search results: work links
    look like /works/{maker}:{CODE}; the code suffix is matched exactly."""
    slugs = re.findall(r'href="[^"]*/works/([^"/#?]+)"', html or "")
    out, seen = [], set()
    for slug in slugs:
        slug = urllib.parse.unquote(slug)
        if ":" not in slug or slug in seen:
            continue
        seen.add(slug)
        out.append((slug, slug.split(":", 1)[1].strip()))
    return out


def avbase_work_slug(site):
    m = re.search(r"avbase\.net/works/([^/?#\s]+)", site or "")
    return urllib.parse.unquote(m.group(1)) if m else None


def theporndb_slug(site):
    m = re.search(r"theporndb\.net/scenes/([^/?#\s]+)", site or "")
    return urllib.parse.unquote(m.group(1)) if m else None


class SourceCapped(Exception):
    pass


class AvbaseClient:
    """avbase detail/search with per-round request budget (2s spacing,
    max SOURCE_CAP requests per round)."""

    def __init__(self):
        self.count = 0

    def _get(self, url):
        if self.count >= SOURCE_CAP:
            raise SourceCapped()
        self.count += 1
        html = fetch(url)
        time.sleep(SOURCE_SLEEP)
        return html

    def detail_names(self, slug):
        url = "https://www.avbase.net/works/" + urllib.parse.quote(slug, safe=":")
        return extract_avbase_talents(self._get(url))

    def search_names(self, num):
        """Return (names, status): hit / na / failed / capped. Only an
        exact canonical match on the /works/ code suffix counts."""
        target = canonical_code(num)
        for q in query_variants(num):
            try:
                html = self._get("https://www.avbase.net/works?q="
                                 + urllib.parse.quote(q))
            except SourceCapped:
                return [], "capped"
            except Exception as e:
                log("avbase search failed:", num, str(e)[:120])
                return [], "failed"
            for slug, code in parse_avbase_search(html):
                if canonical_code(code) == target:
                    try:
                        names = self.detail_names(slug)
                    except SourceCapped:
                        return [], "capped"
                    except Exception as e:
                        log("avbase detail failed:", num, str(e)[:120])
                        return [], "failed"
                    return names, ("hit" if names else "na")
        return [], "na"


def theporndb_names(slug, api_key):
    """Performer names from ThePornDB API for a scene slug."""
    req = urllib.request.Request(
        "https://api.theporndb.net/scenes/" + urllib.parse.quote(slug),
        headers={"User-Agent": UA, "Authorization": "Bearer " + api_key})
    with OP.open(req, timeout=30) as r:
        d = json.load(r)
    data = d.get("data") or {}
    names = []
    for p in data.get("performers") or []:
        n = (p.get("name") or "").strip()
        if n and n not in names:
            names.append(n)
    return names


def theporndb_api_key(prov):
    """Read ThePornDB api_key from mdcng provider config (never logged)."""
    for name, cfg in ((prov.get("configs") or {}).items()):
        if "porndb" in name.lower() and isinstance(cfg, dict):
            return cfg.get("api_key") or ""
    return ""


# ---------- Round ----------

def round_once():
    prov = api_get("/api/config/provider")
    jcfg = prov["configs"]["Javdb"]
    cookie = jcfg.get("cookies") or ""
    base = (jcfg.get("base_url") or "https://javdb.com").rstrip("/")
    mapping = load_mapping()
    tr = Translator()
    st = load_state()
    now = time.time()
    stats = {"actor_fixed": 0, "title_fixed": 0, "plot_fixed": 0, "na": 0, "fail": 0}
    fixed_list = []
    searcher = ActorSearcher(base, cookie)
    avbase = AvbaseClient()
    tpdb_key = theporndb_api_key(prov)
    tpdb_count = 0
    cooldown = javdb_cooldown_active(now)
    if cooldown:
        log(f"javdb cooldown until {JAVDB_COOLDOWN_LABEL}")

    for d in DIRS:
        if not os.path.isdir(d):
            continue
        for root, _dirs, files in os.walk(d):
            for fn in sorted(files):
                if not fn.endswith(".nfo"):
                    continue
                path = os.path.join(root, fn)
                try:
                    text = open(path, encoding="utf-8", errors="replace").read()
                except Exception as e:
                    log("read fail", path, e); stats["fail"] += 1; continue
                if "<movie>" not in text:
                    continue
                num = field(text, "num")
                changed = []
                new_text = text

                # --- actors (multi-source: website direct -> avbase
                # search -> JavDB search; JavDB gated by cooldown) ---
                if "<actor>" not in new_text:
                    site = field(new_text, "website")
                    names, source = [], None

                    # 1) direct parse of the NFO's own website link
                    wkey = ("actorw:" + hashlib.sha1(site.encode()).hexdigest()
                            if site else None)
                    went = (st.get(wkey) or {}) if wkey else {}
                    if went.get("names"):
                        names, source = went["names"], went.get("source")
                    elif not (went.get("na")
                              and now - went.get("ts", 0) < NA_RECHECK_DAYS * 86400):
                        aslug = avbase_work_slug(site)
                        tslug = theporndb_slug(site)
                        jm = re.search(r"javdb[^/]*/v/([A-Za-z0-9]+)", site)
                        fetched = False
                        if aslug:
                            try:
                                names = avbase.detail_names(aslug)
                                source, fetched = "avbase", True
                            except SourceCapped:
                                pass
                            except Exception as e:
                                log("avbase detail failed:", num, str(e)[:120])
                                stats["fail"] += 1
                        elif tslug and tpdb_key and tpdb_count < SOURCE_CAP:
                            tpdb_count += 1
                            try:
                                names = theporndb_names(tslug, tpdb_key)
                                source, fetched = "theporndb", True
                            except Exception as e:
                                log("theporndb fetch failed:", num, str(e)[:120])
                                stats["fail"] += 1
                            time.sleep(SOURCE_SLEEP)
                        elif jm and not cooldown:
                            names = javdb_detail_names(base, cookie, jm.group(1),
                                                       st, now, stats, num)
                            source, fetched = "javdb", True
                        if wkey and fetched:
                            if names:
                                st[wkey] = {"names": names, "source": source, "ts": now}
                            else:
                                st[wkey] = {"na": True, "ts": now}
                                stats["na"] += 1

                    # 2) avbase search by code
                    if not names and num:
                        akey = "avq:" + canonical_code(num)
                        aent = st.get(akey) or {}
                        if aent.get("names"):
                            names, source = aent["names"], "avbase"
                        elif not (aent.get("na")
                                  and now - aent.get("ts", 0) < NA_RECHECK_DAYS * 86400):
                            anames, astatus = avbase.search_names(num)
                            if astatus == "hit":
                                st[akey] = {"names": anames, "ts": now}
                                names, source = anames, "avbase"
                                log("avbase search hit", num)
                            elif astatus == "na":
                                st[akey] = {"na": True, "ts": now}
                                stats["na"] += 1
                                log("avbase search na", num)
                            elif astatus == "failed":
                                stats["fail"] += 1

                    # 3) JavDB search by code (skipped during cooldown)
                    if not names and num and not cooldown:
                        qkey = "actorq:" + canonical_code(num)
                        qent = st.get(qkey) or {}
                        vid = None
                        if qent.get("vid"):
                            vid = qent["vid"]
                        elif qent.get("na") and now - qent.get("ts", 0) < NA_RECHECK_DAYS * 86400:
                            vid = None  # searched recently, still no match
                        else:
                            vid2, status = searcher.search(num)
                            if status == "hit":
                                st[qkey] = {"vid": vid2, "ts": now}
                                vid = vid2
                                log("actor search hit", num)
                            elif status == "na":
                                st[qkey] = {"na": True, "ts": now}
                                stats["na"] += 1
                                log("actor search na", num)
                            elif status == "failed":
                                stats["fail"] += 1  # no NA cache on failure
                        if vid:
                            names = javdb_detail_names(base, cookie, vid,
                                                       st, now, stats, num)
                            if names:
                                source = "javdb"

                    if names:
                        mapped, seen = [], set()
                        for n in names:
                            mn = mapping.get(n, n)
                            if mn not in seen:
                                seen.add(mn); mapped.append(mn)
                        filled = fill_actors(new_text, mapped)
                        if filled != new_text:
                            new_text = filled
                            changed.append("演员：" + trunc("、".join(mapped), 60))
                            stats["actor_fixed"] += 1
                            log(f"actor fixed {num or fn} via {source}:",
                                "、".join(mapped))
                        else:
                            log("actor fill no-op", num); stats["fail"] += 1

                # --- translation ---
                fkey = "tr:" + path
                ent = st.get(fkey) or {}
                retry_ok = now - ent.get("fail_ts", 0) >= FAIL_RETRY_HOURS * 3600
                title = field(new_text, "title")
                otitle = field(new_text, "originaltitle")
                tb, ob = title_body(title, num), title_body(otitle, num)
                need_title = title_needs_translation(tb, ob)
                title_src = tb if tb.strip() else ob
                plot = field(new_text, "plot")
                pk, pratio = jp_ratio(plot)
                need_plot = bool(plot) and pk >= 20 and pratio > 0.3
                if not need_title and not need_plot:
                    # No longer needs translation (e.g. stale failure cache
                    # from the old title==originaltitle trigger): drop it.
                    st.pop(fkey, None)
                elif retry_ok:
                    failed = False
                    if need_title:
                        zh = tr.translate(title_src)
                        time.sleep(4)
                        if zh:
                            full = f"{num} {zh}" if num else zh
                            new_text = set_cdata(new_text, "title", full)
                            new_text = set_cdata(new_text, "sorttitle", full)
                            changed.append(f"标题：{trunc(title_src)} → {trunc(zh)}")
                            stats["title_fixed"] += 1
                        else:
                            failed = True
                    if need_plot:
                        zh = tr.translate(plot)
                        time.sleep(4)
                        if zh:
                            if not field(new_text, "originalplot"):
                                new_text = set_cdata(new_text, "originalplot", plot)
                            new_text = set_cdata(new_text, "plot", zh)
                            new_text = set_cdata(new_text, "outline", zh)
                            changed.append("简介：已译（原文保留）")
                            stats["plot_fixed"] += 1
                        else:
                            failed = True
                    if failed:
                        st[fkey] = {"fail_ts": now}
                        stats["fail"] += 1
                        log("translate failed (retry in 24h):", num or fn)
                    else:
                        st.pop(fkey, None)

                if new_text != text:
                    backup_once(path, text)
                    write_nfo(path, new_text)
                    log("fixed", num or fn, ":", "；".join(changed))
                    for body in changed:
                        fixed_list.append(f"{num or fn} {body}")

    save_state(st)
    log("round done:", stats)
    if fixed_list:
        pushover(build_pushover_message(stats, fixed_list))


def main():
    log("metadata-fixer starting; dirs:", DIRS, "interval:", INTERVAL)
    once = "--once" in sys.argv
    while True:
        try:
            round_once()
        except Exception as e:
            log("round error:", e)
        if once:
            break
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
