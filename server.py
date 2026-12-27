#!/usr/bin/env python3
"""news-getter: tiny local RSS/Atom reader. Stdlib only. Run: python3 server.py"""
import collections, csv, glob, html, json, math, os, re, sqlite3, threading, time, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(ROOT, "news.db")
DEFAULT_PROFILE = "world"          # lives in news.db; every other profile p lives in news-<p>.db
PROFILE_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,29}")
PORT = int(os.environ.get("PORT", "8765"))
REFRESH_EVERY = 30 * 60
KEEP_PER_SOURCE = 300
UA = "Mozilla/5.0 (compatible; news-getter/1.0)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, feed TEXT NOT NULL UNIQUE,
  lang TEXT DEFAULT 'en', category TEXT DEFAULT '', note TEXT DEFAULT '',
  position INTEGER DEFAULT 0, enabled INTEGER DEFAULT 1,
  etag TEXT, modified TEXT, last_fetch INTEGER, last_error TEXT);
CREATE TABLE IF NOT EXISTS items(
  id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, guid TEXT NOT NULL,
  title TEXT, short_title TEXT, url TEXT, published INTEGER, summary TEXT, content TEXT,
  read INTEGER DEFAULT 0, UNIQUE(source_id, guid));
CREATE INDEX IF NOT EXISTS items_pub ON items(published DESC);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS embeddings(item_id INTEGER PRIMARY KEY, vec BLOB);
"""


def mute_regex(terms):
    """Terms match at the start of a word ('fussball' hits 'Fussballer', not 'Transport');
    a leading '*' matches anywhere in a word ('*sport' hits 'Wintersport')."""
    parts = []
    for t in terms:
        t = t.strip().casefold()
        if not t:
            continue
        parts.append(re.escape(t[1:]) if t.startswith("*") and len(t) > 1 else r"(?<!\w)" + re.escape(t))
    return re.compile("|".join(parts)) if parts else None


# Per-article paywall markers that feeds really carry: title prefixes (Golem "(g+)", heise "heise+ |",
# Spiegel "(S+)", Tagesspiegel "(T+)") and category tags (Balkan Insight "... - Premium Only").
PAY_TITLE = re.compile(r"^\s*(\(\s*[gGsStT]\+\s*\)|heise\+\s*[|:]|\[\+\]|\(€\)|\(\+\))")
PAY_TAG = re.compile(r"premium only|paywall|members only|subscribers? only|plus-artikel|bezahlinhalt", re.I)


def is_paywalled(title, tags):
    return 1 if PAY_TITLE.search(title or "") or PAY_TAG.search(tags or "") else 0


STOP = set("""
about above after again against also always among another because been before being between both build but can could did does doing done down during each even ever every
from further get gets getting going had has have having here how however into its itself just keep know like made make makes many may might more most much must need never new next
not now off once only other our out over own part per same say says should since some such than that the their them then there these they this those through today too under until
upon use used uses using million millions millionen milliarde milliarden billion billions woche wochen week weeks said told tells according reported reports report very want was way well were what when where which while who whom why will with within without would year years yes you your
aber alle allem allen aller alles also andere anderen anderer anderes auch dass dann dazu dein deine denn der dem den des die das diese diesem diesen dieser dieses doch durch eine einem einen einer eines
euch eure für gegen haben hatte hier hinter ihre ihrem ihren ihrer ihres ist jede jedem jeden jeder jedes jetzt kann kein keine keinen keiner können machen mehr mein meine muss müssen nach neue neuen neuer neues nicht noch nur oder ohne sagt sein seine seinen seiner seit sich sie sind soll sollen sondern über um und uns unser unsere unter viel viele vom von vor war waren warum was weil weiter wenn wer werden wie wieder wieso wird wir wollen wurde wurden zum zur zwischen
mal macht gibt geht zeigt steht liegt bleibt wegen bereits immer schon sehr ganz etwa rund laut heute drei zwei
https http www points ycombinator first time appeared post posts read reading watch video comment comments item items link links click here story weiterlesen anzeige beitrag erschien zuerst
""".split())
BOILERPLATE = re.compile(r"(The post .*? appeared first on .*|Der Beitrag .*? erschien zuerst .*|Continue reading.*|Weiterlesen.*)$", re.I | re.S)
GENERIC_TAGS = {"allgemein", "uncategorized", "artikel", "news", "blog", "general", "nachrichten", "article", "articles", "sonstiges"}
WORD_RE = re.compile(r"[A-Za-zÄÖÜäöüß][A-Za-zÄÖÜäöüß\-]{3,}")


def topics(rows, source_name, n=3):
    """Top tags (used >=2x), then words that recur across >=2 articles (headline + teaser), for rows of one source."""
    skip_words = {w.lower() for w in WORD_RE.findall(source_name)}
    tag_count, tag_form = collections.Counter(), {}
    word_df, word_form = collections.Counter(), collections.defaultdict(collections.Counter)
    for r in rows:
        for t in {t.strip() for t in (r["tags"] or "").split("|") if t.strip()}:
            k = t.casefold()
            if k in GENERIC_TAGS or k == source_name.casefold() or PAY_TAG.search(t) or not 3 <= len(t) <= 30 or k.isdigit():
                continue
            tag_count[k] += 1
            tag_form.setdefault(k, t)
        teaser = BOILERPLATE.sub("", re.sub(r"<[^>]+>", " ", html.unescape(r["summary"] or "")))[:400]
        text = (r["title"] or "") + " " + teaser
        seen = set()
        for w in WORD_RE.findall(text):
            k = w.strip("-").casefold()
            if len(k) < 4 or k in STOP or k in skip_words:
                continue
            word_form[k][w] += 1
            seen.add(k)
        word_df.update(seen)
    out = [tag_form[k] for k, c in tag_count.most_common(n) if c >= 2]
    tag_keys = {t.casefold() for t in out}
    for k, c in word_df.most_common(n * 4):
        if len(out) >= n:
            break
        if c >= 2 and k not in tag_keys:
            out.append(word_form[k].most_common(1)[0][0])
    return out[:n]


class Conn(sqlite3.Connection):
    mute_terms = ()

    def setting(self, key, default=None):
        row = self.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


ctx = threading.local()   # the profile a request thread works on


def profile_path(profile):
    return DB_PATH if profile == DEFAULT_PROFILE else os.path.join(ROOT, f"news-{profile}.db")


def list_profiles():
    names = [os.path.basename(p)[5:-3] for p in glob.glob(os.path.join(ROOT, "news-*.db"))]
    return [DEFAULT_PROFILE] + sorted(n for n in names if PROFILE_RE.fullmatch(n))


def db(profile=None):
    c = sqlite3.connect(profile_path(profile or getattr(ctx, "profile", DEFAULT_PROFILE)), timeout=30, factory=Conn)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    row = c.execute("SELECT value FROM settings WHERE key='mute'").fetchone() if c.execute(
        "SELECT name FROM sqlite_master WHERE name='settings'").fetchone() else None
    c.mute_terms = json.loads(row["value"]) if row else []
    rx = mute_regex(c.mute_terms)
    c.create_function("muted", 2, lambda t, g: 1 if rx and rx.search(((t or "") + " " + (g or "").replace("|", " ")).casefold()) else 0)
    return c


def init_db(profile=DEFAULT_PROFILE):
    c = db(profile)
    c.executescript(SCHEMA)
    if "tags" not in [r["name"] for r in c.execute("PRAGMA table_info(items)")]:
        c.execute("ALTER TABLE items ADD COLUMN tags TEXT DEFAULT ''")
    if "site" not in [r["name"] for r in c.execute("PRAGMA table_info(sources)")]:
        c.execute("ALTER TABLE sources ADD COLUMN site TEXT")
    if "paywalled" not in [r["name"] for r in c.execute("PRAGMA table_info(items)")]:
        c.execute("ALTER TABLE items ADD COLUMN paywalled INTEGER DEFAULT 0")
    if "cluster" not in [r["name"] for r in c.execute("PRAGMA table_info(items)")]:
        c.execute("ALTER TABLE items ADD COLUMN cluster INTEGER")
    if "paywall_mode" not in [r["name"] for r in c.execute("PRAGMA table_info(sources)")]:
        c.execute("ALTER TABLE sources ADD COLUMN paywall_mode INTEGER DEFAULT 0")
        # outlets whose feeds only carry teasers of member-only articles
        c.execute("UPDATE sources SET paywall_mode=1 WHERE name IN ('Republik (CH)','Krautreporter')")
    for r in c.execute("SELECT id,title,tags,paywalled FROM items").fetchall():
        p = is_paywalled(r["title"], r["tags"])
        if p != r["paywalled"]:
            c.execute("UPDATE items SET paywalled=? WHERE id=?", (p, r["id"]))
    if profile == DEFAULT_PROFILE and c.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 0:
        path = os.path.join(ROOT, "sources.tsv")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                for i, r in enumerate(csv.DictReader(f, delimiter="\t")):
                    c.execute("INSERT OR IGNORE INTO sources(name,feed,lang,category,note,position) VALUES(?,?,?,?,?,?)",
                              (r["name"], r["feed"], r["lang"], r["category"], r["note"], i))
    c.execute("DELETE FROM items WHERE url LIKE '%youtube.com/shorts/%'")   # shorts are never shown
    c.commit()
    c.close()


# ---------- story clustering ----------

CLUSTER_GAP = 36 * 3600         # items further apart than this are not the same story
CLUSTER_MIN_SIM = 0.4
CLUSTER_RARE = 12               # a match needs a shared word in at most this many headlines (per 3000 stored)
CLUSTER_TITLE_NOISE = re.compile(r"^(anzeige|podcast|video|liveblog|live|kommentar|analyse|ticker)\s*[:|-]\s*", re.I)


def story_tokens(title):
    """Stems (first 6 letters) of the distinctive words of a headline. Feed tags are ignored: they are shared
    by unrelated articles of one source and would glue them together."""
    out = set()
    for w in WORD_RE.findall(CLUSTER_TITLE_NOISE.sub("", title or "")):
        k = w.strip("-").casefold()
        if len(k) >= 4 and k not in STOP:
            out.add(k[:6])
    return out


def cluster_items(rows):
    """rows: dicts with id, title, tags, published. Returns {id: cluster_id} for items that share a story with
    at least one other item. Two items match when they share >=2 distinctive word stems and their IDF-weighted
    cosine similarity is high enough; matches chain (single link) within CLUSTER_GAP of each other."""
    toks = {r["id"]: story_tokens(r["title"]) for r in rows}
    ident = {r["id"]: (r["source_id"], (r["title"] or "").casefold()) for r in rows}
    df = collections.Counter(t for ts in toks.values() for t in ts)
    n = len(rows)
    idf = {t: 1 + max(0.0, math.log(n / c)) for t, c in df.items()}
    norm = {i: sum(idf[t] ** 2 for t in ts) ** 0.5 for i, ts in toks.items()}
    parent = {r["id"]: r["id"] for r in rows}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    pub = {r["id"]: r["published"] for r in rows}
    by_tok = collections.defaultdict(list)
    for r in sorted(rows, key=lambda r: r["published"]):
        i = r["id"]
        shared = collections.defaultdict(list)
        for t in toks[i]:
            if df[t] > max(40, n // 20):   # words in a large share of all headlines carry no story signal
                continue
            for j in by_tok[t]:
                shared[j].append(t)
            by_tok[t].append(i)
        for j, ts in shared.items():
            if len(ts) < 2 or abs(pub[i] - pub[j]) > CLUSTER_GAP or ident[i] == ident[j]:
                continue   # identical titles from one source are a recurring series, not a story
            if min(df[t] for t in ts) > max(CLUSTER_RARE, CLUSTER_RARE * n // 3000):
                continue   # no name/place/event word in common, only generic vocabulary
            sim = sum(idf[t] ** 2 for t in ts) / (norm[i] * norm[j])
            if sim >= CLUSTER_MIN_SIM:
                parent[find(i)] = find(j)
    groups = collections.defaultdict(list)
    for i in parent:
        groups[find(i)].append(i)
    return {i: min(g) for g in groups.values() if len(g) > 1 for i in g}


# how finely topics are cut, chosen in the Topics view: max = most topics shown, min = smallest topic, edge/attach/merge = meaning engine
# similarities, wmerge = word engine merge similarity
LEVELS = {"broad":    {"max": 40, "min": 4, "edge": 0.65, "attach": 0.45, "merge": 0.72, "wmerge": 0.18},
          "balanced": {"max": 60, "min": 3, "edge": 0.60, "attach": 0.45, "merge": 0.80, "wmerge": 0.22},
          "fine":     {"max": 120, "min": 2, "edge": 0.60, "attach": 0.45, "merge": 0.85, "wmerge": 0.30}}
LABEL_MIN_IDF = 2.2    # words more common than this are too generic to name a topic
TOPIC_MIN_SOURCES = 1  # ... from at least this many sources
TOPIC_EDGE = 0.15      # minimum cosine similarity between two headlines to be linked
TOPIC_ATTACH = 0.08     # a leftover headline joins a story at least this similar
TOPIC_KNN = 8          # each headline keeps its closest few links


def topics_by_words(rows, baseline=(), level="balanced"):
    lv = LEVELS.get(level, LEVELS["balanced"])
    max_topics = lv["max"]
    """ENGINE 1, the fallback, no dependencies: groups by shared words only. rows: dicts with id, title, summary,
    source_id. TF-IDF vectors (headline words
    count double, teaser words once; idf is measured over the window plus older `baseline` titles, so everyday
    vocabulary carries no weight), a nearest-neighbour graph, and label propagation to find its communities.
    Returns ([{label, ids, stories}], unassigned_ids), biggest topic first."""
    forms = collections.defaultdict(collections.Counter)
    tf = {}
    for r in rows:
        teaser = BOILERPLATE.sub("", re.sub(r"<[^>]+>", " ", html.unescape(r["summary"] or "")))[:300]
        ts = {}
        for weight, text in ((2.0, CLUSTER_TITLE_NOISE.sub("", r["title"] or "")), (1.0, teaser)):
            for w in WORD_RE.findall(text):
                k = w.strip("-").casefold()
                if len(k) >= 4 and k not in STOP:
                    ts[k[:6]] = max(ts.get(k[:6], 0), weight)
                    forms[k[:6]][w.strip("-")] += 1
        tf[r["id"]] = ts
    df = collections.Counter(t for ts in tf.values() for t in ts)
    df.update(t for title in baseline for t in story_tokens(title))
    N = len(rows) + len(baseline)
    idf = {t: max(0.0, math.log(N / c)) for t, c in df.items()}
    vec, norm = {}, {}
    for i, ts in tf.items():
        v = {t: w * idf[t] for t, w in ts.items() if idf[t] > 1.0}
        vec[i], norm[i] = v, math.sqrt(sum(x * x for x in v.values())) or 1.0
    # nearest-neighbour graph through an inverted index; very common words do not create candidate pairs
    post = collections.defaultdict(list)
    for i, v in vec.items():
        for t in v:
            post[t].append(i)
    nbrs = {}
    for i, v in vec.items():
        dot = collections.defaultdict(float)
        for t, w in v.items():
            if len(post[t]) > max(60, len(rows) // 20):
                continue
            for j in post[t]:
                if j != i:
                    dot[j] += w * vec[j][t]
        sims = sorted(((d / (norm[i] * norm[j]), j) for j, d in dot.items()), reverse=True)[:TOPIC_KNN]
        nbrs[i] = [(j, sm) for sm, j in sims if sm >= TOPIC_EDGE]
    adj = collections.defaultdict(dict)   # symmetric
    for i, lst in nbrs.items():
        for j, sm in lst:
            adj[i][j] = adj[j][i] = sm
    # label propagation: ties broken by label id so runs are reproducible
    ids = sorted(vec)
    label = {i: i for i in ids}
    for _ in range(12):
        changed = 0
        for i in ids:
            if not adj[i]:
                continue
            votes = collections.Counter()
            for j, sm in adj[i].items():
                votes[label[j]] += sm
            best = max(votes.items(), key=lambda kv: (kv[1], -kv[0]))[0]
            if best != label[i]:
                label[i] = best
                changed += 1
        if not changed:
            break
    comm = collections.defaultdict(list)
    for i in ids:
        comm[label[i]].append(i)
    src = {r["id"]: r["source_id"] for r in rows}

    def make_label(members):
        # label words come from the headlines themselves (not teasers) and must be specific: a generic word such as
        # "said" or "found" is common everywhere, so its idf is low and it can never name a topic
        score = collections.Counter()
        for i in members:
            for t, w in tf[i].items():
                if w >= 2.0 and idf[t] >= LABEL_MIN_IDF:
                    score[t] += idf[t]
        cover = collections.Counter(t for i in members for t, w in tf[i].items() if w >= 2.0)
        top = [t for t, _ in score.most_common(12) if cover[t] >= max(2, len(members) * 0.25)][:3]
        return " · ".join(forms[t].most_common(1)[0][0] for t in top)

    def label_or_fallback(members):   # merged topics may share few label words
        return make_label(members) or " · ".join(forms[t].most_common(1)[0][0] for t, _ in sum(
            (collections.Counter({t: w * idf[t] for i in members for t, w in tf[i].items()}),), collections.Counter()).most_common(2))

    def centroid(members):
        c = collections.defaultdict(float)
        for i in members:
            for t, w in vec[i].items():
                c[t] += w / norm[i]
        z = math.sqrt(sum(x * x for x in c.values())) or 1.0
        return {t: x / z for t, x in c.items()}

    def cos(a, b):
        if len(a) > len(b):
            a, b = b, a
        return sum(x * b[t] for t, x in a.items() if t in b)

    # 1. stories: communities with enough headlines from enough sources
    stories, rest = [], []
    for members in sorted(comm.values(), key=len, reverse=True):
        if len(members) >= lv["min"] and len({src[i] for i in members}) >= TOPIC_MIN_SOURCES and make_label(members):
            stories.append(members)
        else:
            rest += members
    stories = stories[:150]
    # 2. leftovers join the story they resemble most
    cents = [centroid(m) for m in stories]
    left = []
    for i in rest:
        v = {t: w / norm[i] for t, w in vec[i].items()}
        best = max(((cos(v, c), k) for k, c in enumerate(cents)), default=(0, -1))
        if best[0] >= TOPIC_ATTACH:
            stories[best[1]].append(i)
        else:
            left.append(i)
    # 2b. sparse feeds (tech, physics): headlines rarely overlap enough to link up, so leftovers that share a
    # distinctive keyword form a story around it, best keyword first
    left_set = set(left)
    for _ in range(100):
        # only words from the headline itself (not the teaser) with a high idf, so no generic filler word can bind unrelated items
        cnt = collections.Counter(t for i in left_set for t in vec[i] if tf[i][t] >= 2.0 and idf[t] >= 2.0)
        cand = [(c * idf[t], t) for t, c in cnt.items() if lv["min"] <= c <= max(8, len(rows) // 8)]
        if not cand:
            break
        t = max(cand)[1]
        members = [i for i in sorted(left_set) if t in vec[i] and tf[i][t] >= 2.0]
        left_set -= set(members)
        stories.append(members)
    left = [i for i in left if i in left_set]
    # 3. related stories merge into broader topics (average-link agglomeration on centroids)
    groups = [{"ids": list(m), "stories": [list(m)]} for m in stories]
    for g in groups:
        g["cent"] = centroid(g["ids"])
    while len(groups) > 1:
        best, pair = 0.0, None
        for x in range(len(groups)):
            for y in range(x + 1, len(groups)):
                sm = cos(groups[x]["cent"], groups[y]["cent"])
                if sm > best:
                    best, pair = sm, (x, y)
        if best < lv["wmerge"]:
            break
        x, y = pair
        gx, gy = groups[x], groups.pop(y)
        gx["ids"] += gy["ids"]
        gx["stories"] += gy["stories"]
        gx["cent"] = centroid(gx["ids"])
    out = []
    for g in sorted(groups, key=lambda g: -len(g["ids"]))[:max_topics]:
        out.append({"label": label_or_fallback(g["ids"]), "ids": g["ids"],
                    "stories": [{"label": label_or_fallback(m), "ids": m} for m in sorted(g["stories"], key=len, reverse=True)]})
    kept = {i for t in out for i in t["ids"]}
    return out, [i for i in vec if i not in kept]


# ---------- ENGINE 2: topics by meaning (optional, needs fastembed) ----------
# Separate from the word engine above: no word counts, no stopwords. Headlines are compared only through their
# embedding vectors, and a topic is named by its most central real headline.

EMB_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"   # 384 dims, ~220 MB, Apache 2.0, DE+EN
_embedder, _embed_lock = None, threading.Lock()


def embeddings_available():
    try:
        import fastembed, numpy  # noqa: F401
        return True
    except ImportError:
        return False


def embed_rows(c, rows):
    """Optional: {item_id: unit vector} for rows, from a small local multilingual model (fastembed/ONNX, CPU).
    Vectors are cached in the profile database, so each headline is embedded once."""
    global _embedder
    import numpy as np
    ids = [r["id"] for r in rows]
    have = {}
    for k in range(0, len(ids), 500):
        part = ids[k:k + 500]
        for r in c.execute(f"SELECT item_id, vec FROM embeddings WHERE item_id IN ({','.join('?' * len(part))})", part):
            have[r["item_id"]] = np.frombuffer(r["vec"], dtype=np.float32)
    todo = [r for r in rows if r["id"] not in have]
    if todo:
        with _embed_lock:
            if _embedder is None:
                from fastembed import TextEmbedding
                _embedder = TextEmbedding(EMB_MODEL)
            vecs = list(_embedder.embed([CLUSTER_TITLE_NOISE.sub("", r["title"] or "") or "-" for r in todo]))
        for r, v in zip(todo, vecs):
            v = (v / (np.linalg.norm(v) or 1.0)).astype(np.float32)
            have[r["id"]] = v
            c.execute("INSERT OR REPLACE INTO embeddings VALUES(?,?)", (r["id"], v.tobytes()))
        c.commit()
    return have


def topics_by_meaning(rows, emb, level="balanced"):
    lv = LEVELS.get(level, LEVELS["balanced"])
    max_topics = lv["max"]
    """rows: dicts with id, title, source_id; emb: {id: unit vector}. Returns ([{label, ids, stories}], unassigned_ids)
    in the same shape as topics_by_words."""
    import numpy as np
    by = {r["id"]: r for r in rows}
    ids = sorted(i for i in by if i in emb)
    if len(ids) < lv["min"]:
        return [], ids
    E = np.stack([emb[i] for i in ids])
    n = len(ids)
    # 1. nearest-neighbour graph over semantic similarity
    adj = collections.defaultdict(dict)
    for a in range(0, n, 400):
        S = E[a:a + 400] @ E.T
        for r in range(S.shape[0]):
            S[r, a + r] = -1
            for col in np.argpartition(-S[r], min(TOPIC_KNN, n - 1))[:TOPIC_KNN]:
                if S[r, col] >= lv["edge"]:
                    adj[a + r][int(col)] = adj[int(col)][a + r] = max(adj[a + r].get(int(col), 0), float(S[r, col]))
    # 2. communities by label propagation (ties broken by index, so runs are reproducible)
    label = list(range(n))
    for _ in range(12):
        changed = 0
        for i in range(n):
            if adj[i]:
                votes = collections.Counter()
                for j, sm in adj[i].items():
                    votes[label[j]] += sm
                best = max(votes.items(), key=lambda kv: (kv[1], -kv[0]))[0]
                if best != label[i]:
                    label[i], changed = best, changed + 1
        if not changed:
            break
    comm = collections.defaultdict(list)
    for i in range(n):
        comm[label[i]].append(i)
    stories = [m for m in sorted(comm.values(), key=len, reverse=True) if len(m) >= lv["min"]][:150]
    taken = {i for m in stories for i in m}
    # 3. leftovers join the story whose centroid they are closest to
    def unit(m):
        c = E[m].sum(axis=0)
        return c / (np.linalg.norm(c) or 1.0)
    if stories:
        C = np.stack([unit(m) for m in stories])
        for i in range(n):
            if i not in taken:
                sims = C @ E[i]
                k = int(sims.argmax())
                if sims[k] >= lv["attach"]:
                    stories[k].append(i)
                    taken.add(i)
    # 4. close stories merge into broader topics (average link on centroids)
    groups = [{"m": list(m), "stories": [list(m)]} for m in stories]
    while len(groups) > 1:
        C = np.stack([unit(g["m"]) for g in groups])
        S = C @ C.T
        np.fill_diagonal(S, -1)
        x, y = np.unravel_index(int(S.argmax()), S.shape)
        if S[x, y] < lv["merge"]:
            break
        x, y = min(x, y), max(x, y)
        gy = groups.pop(y)
        groups[x]["m"] += gy["m"]
        groups[x]["stories"] += gy["stories"]

    def name(m):   # the most central headline, cleaned up and shortened
        k = int((E[m] @ unit(m)).argmax())
        return shorten(CLUSTER_TITLE_NOISE.sub("", by[ids[m[k]]]["title"] or ""), 70)

    out = []
    for g in sorted(groups, key=lambda g: -len(g["m"]))[:max_topics]:
        out.append({"label": name(g["m"]), "ids": [ids[i] for i in g["m"]],
                    "stories": [{"label": name(m), "ids": [ids[i] for i in m]}
                                for m in sorted(g["stories"], key=len, reverse=True)]})
    kept = {i for t in out for i in t["ids"]}
    return out, [i for i in by if i not in kept]


_tsne_cache = {}


def tsne(X, dim=2, perplexity=30, iters=500, seed=0):
    """t-SNE in plain numpy (no scikit-learn): keeps close headlines close, so clusters show up as islands.
    Exact O(n^2) per step, fine for a few thousand points. Deterministic."""
    import numpy as np
    n = len(X)
    if n < 6:
        return np.zeros((n, dim))
    Xc = (X - X.mean(axis=0)).astype(np.float64)
    _, _, Vt = np.linalg.svd(Xc, full_matrices=False)
    Z = Xc @ Vt[:min(50, Vt.shape[0])].T                   # first reduce to <=50 dimensions
    sq = (Z ** 2).sum(axis=1)
    D = np.maximum(sq[:, None] + sq[None, :] - 2 * Z @ Z.T, 0)
    target = np.log(min(perplexity, (n - 1) / 3))
    beta, lo, hi = np.full(n, 1.0 / (np.median(D[D > 0]) or 1.0)), np.zeros(n), np.full(n, np.inf)
    for _ in range(50):                                    # per-point bandwidth so each has the same perplexity
        P = np.exp(-D * beta[:, None])
        np.fill_diagonal(P, 0)
        sP = P.sum(axis=1) + 1e-12
        H = np.log(sP) + beta * (D * P).sum(axis=1) / sP
        up = H > target
        lo, hi = np.where(up, beta, lo), np.where(up, hi, beta)
        beta = np.where(up, np.where(np.isinf(hi), beta * 2, (beta + hi) / 2), (beta + lo) / 2)
    P = P / sP[:, None]
    P = np.maximum((P + P.T) / (2 * n), 1e-12)
    rng = np.random.RandomState(seed)
    Y = rng.normal(0, 1e-4, (n, dim))
    vel, gains = np.zeros_like(Y), np.ones_like(Y)
    lr = max(n / 48, 50)
    for it in range(iters):
        ys = (Y ** 2).sum(axis=1)
        num = 1.0 / (1.0 + np.maximum(ys[:, None] + ys[None, :] - 2 * Y @ Y.T, 0))
        np.fill_diagonal(num, 0)
        Q = np.maximum(num / num.sum(), 1e-12)
        PQ = ((12.0 if it < 150 else 1.0) * P - Q) * num
        grad = 4 * (PQ.sum(axis=1)[:, None] * Y - PQ @ Y)
        gains = np.where(np.sign(grad) != np.sign(vel), gains + 0.2, gains * 0.8).clip(0.01)
        vel = (0.5 if it < 150 else 0.8) * vel - lr * gains * grad
        Y += vel
        Y -= Y.mean(axis=0)
    return Y


def embedding_map(emb, tps, by_id, dim=3, projection=None):
    """Debug view: every embedded headline reduced to 3D, two ways. `pca` keeps the directions of largest overall
    spread; `sep` keeps the directions that best separate the topic centroids from each other."""
    import numpy as np
    ids = [i for i in by_id if i in emb][:3000]
    X = np.stack([emb[i] for i in ids])
    topic_of = {i: k for k, t in enumerate(tps) for i in t["ids"]}

    def scale(P):
        return (P / (np.abs(P).max() or 1.0)).round(3).tolist()

    mu = X.mean(axis=0)
    _, S, Vt = np.linalg.svd(X - mu, full_matrices=False)
    pca = scale((X - mu) @ Vt[:3].T)
    var = float((S[:3] ** 2).sum() / (S ** 2).sum())
    sep = pca
    cents = np.stack([X[[ids.index(i) for i in t["ids"] if i in emb]].mean(axis=0) for t in tps]) if len(tps) >= 4 else None
    if cents is not None:
        cm = cents.mean(axis=0)
        _, _, Vc = np.linalg.svd(cents - cm, full_matrices=False)
        sep = scale((X - cm) @ Vc[:3].T)
    out = {"pca": pca, "sep": sep}
    if projection == "tsne":
        key = (tuple(ids), dim)
        if key not in _tsne_cache:
            if len(_tsne_cache) > 4:
                _tsne_cache.clear()
            _tsne_cache[key] = tsne(X, dim)
        Y = _tsne_cache[key]
        out["tsne"] = scale(np.pad(Y, ((0, 0), (0, 3 - dim))))
    return {**out, "var": round(var, 3), "ids": ids,
            "topic": [topic_of.get(i, -1) for i in ids], "titles": [by_id[i]["title"] for i in ids],
            "labels": [t["label"] for t in tps]}


def build_topics(rows, baseline=(), emb=None, level="balanced"):
    """Picks the engine: by meaning when embeddings are given, otherwise by words."""
    return topics_by_meaning(rows, emb, level=level) if emb else topics_by_words(rows, baseline, level=level)


def recluster(c):
    """Cluster every stored item of an enabled source."""
    rows = [dict(r) for r in c.execute("SELECT i.id,i.source_id,i.title,i.published FROM items i "
                                       "JOIN sources s ON s.id=i.source_id WHERE s.enabled=1")]
    assign = cluster_items(rows)
    c.execute("UPDATE items SET cluster=NULL WHERE cluster IS NOT NULL")
    c.executemany("UPDATE items SET cluster=? WHERE id=?", [(cl, i) for i, cl in assign.items()])
    c.commit()


# ---------- text helpers ----------

def shorten(t, n=90):
    t = html.unescape(re.sub(r"\s+", " ", t or "")).strip()
    t = re.sub(r"\s+[|–—]\s+[^|–—]{2,40}$", "", t)
    if len(t) > n:
        t = t[:n].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return t


ALLOWED = {"p", "br", "a", "img", "ul", "ol", "li", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6",
           "em", "strong", "b", "i", "code", "pre", "figure", "figcaption", "hr", "table", "thead",
           "tbody", "tr", "td", "th", "sup", "sub", "span", "div"}
DROP = {"script", "style", "iframe", "object", "embed", "noscript", "svg", "form", "head"}
VOID = {"br", "img", "hr"}


class Sanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in DROP:
            self.skip += 1
            return
        if self.skip or tag not in ALLOWED:
            return
        a = dict(attrs)
        if tag == "a":
            href = (a.get("href") or "").strip()
            if re.match(r"(https?://|mailto:)", href, re.I):
                self.out.append(f'<a href="{html.escape(href, True)}" target="_blank" rel="noopener noreferrer">')
            else:
                self.out.append("<a>")
        elif tag == "img":
            pass  # images are never kept or loaded
        else:
            self.out.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if tag in DROP:
            self.skip = max(0, self.skip - 1)
        elif not self.skip and tag in ALLOWED and tag not in VOID:
            self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(html.escape(data))


def sanitize(s):
    p = Sanitizer()
    try:
        p.feed(s or "")
        p.close()
    except Exception:
        return html.escape(re.sub(r"<[^>]+>", " ", s or ""))
    return "".join(p.out)


# ---------- feed parsing ----------

def local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def inner(el):
    if el is None:
        return ""
    if len(el):
        return (el.text or "") + "".join(ET.tostring(c, encoding="unicode") for c in el)
    return el.text or ""


def parse_date(s):
    now = int(time.time())
    if not s:
        return now
    s = s.strip()
    dt = None
    try:
        dt = parsedate_to_datetime(s)
    except Exception:
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except Exception:
            return now
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return min(int(dt.timestamp()), now)


def parse_feed(data):
    data = data.lstrip()
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        text = data.decode("utf-8", "replace")
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        text = re.sub(r"&(?!(?:[a-zA-Z]+|#\d+|#x[0-9a-fA-F]+);)", "&amp;", text)
        text = re.sub(r"^<\?xml[^>]*\?>", "", text)
        root = ET.fromstring(text)
    out = []
    site = ""
    head = root.find("channel") if local(root.tag) == "rss" else root
    for ch in (head if head is not None else []):
        if local(ch.tag) == "link":
            href = ch.get("href")
            if href and ch.get("rel") in (None, "alternate"):
                site = href
            elif ch.text and ch.text.strip().startswith("http"):
                site = ch.text.strip()
            if site:
                break
    for e in root.iter():
        if local(e.tag) not in ("item", "entry"):
            continue
        f = {}
        link = ""
        tags = []
        for ch in e:
            n = local(ch.tag)
            if n in ("category", "subject"):
                t = (ch.get("term") or ch.text or "").strip()
                if t and t.lower() not in [x.lower() for x in tags]:
                    tags.append(t)
            elif n == "link":
                href = ch.get("href")
                if href:
                    if ch.get("rel") in (None, "alternate") or not link:
                        link = href
                elif ch.text and not link:
                    link = ch.text.strip()
            elif n == "group":   # YouTube: <media:group><media:description>, plain text
                for g in ch:
                    if local(g.tag) == "description" and g.text and "mdesc" not in f:
                        f["mdesc"] = html.escape(g.text.strip()).replace("\n", "<br>")
            elif n in ("title", "guid", "id", "pubDate", "published", "updated", "date",
                       "description", "summary", "content", "encoded") and n not in f:
                f[n] = inner(ch) if n in ("description", "summary", "content", "encoded") else (ch.text or "").strip()
        title = f.get("title", "")
        out.append({
            "guid": f.get("guid") or f.get("id") or link or title,
            "title": html.unescape(title),
            "url": link,
            "published": parse_date(f.get("pubDate") or f.get("published") or f.get("date") or f.get("updated")),
            "summary": f.get("description") or f.get("summary") or f.get("mdesc") or "",
            "content": f.get("encoded") or f.get("content") or "",
            "tags": "|" + "|".join(tags) + "|" if tags else "",
        })
    return out, site


# ---------- fetching ----------

refresh_locks = collections.defaultdict(threading.Lock)
statuses = collections.defaultdict(lambda: {"refreshing": False, "last": None})


def fetch_source(s):
    req = urllib.request.Request(s["feed"], headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, */*"})
    if s["site"]:  # no conditional GET until the outlet's homepage URL is known
        if s["etag"]:
            req.add_header("If-None-Match", s["etag"])
        if s["modified"]:
            req.add_header("If-Modified-Since", s["modified"])
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read(8_000_000)
            items, site = parse_feed(data)
            return s["id"], items, r.headers.get("ETag"), r.headers.get("Last-Modified"), None, site
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return s["id"], [], s["etag"], s["modified"], None, None
        return s["id"], [], None, None, f"HTTP {e.code}", None
    except Exception as e:
        return s["id"], [], None, None, f"{type(e).__name__}: {e}"[:200], None


def refresh_all(profile=DEFAULT_PROFILE):
    lock, status = refresh_locks[profile], statuses[profile]
    if not lock.acquire(blocking=False):
        return
    status["refreshing"] = True
    try:
        c = db(profile)
        srcs = c.execute("SELECT * FROM sources WHERE enabled=1").fetchall()
        with ThreadPoolExecutor(8) as ex:
            results = list(ex.map(fetch_source, srcs))
        for sid, items, etag, mod, err, site in results:
            for it in items:
                if is_short(it["url"]):
                    continue
                c.execute("""INSERT INTO items(source_id,guid,title,short_title,url,published,summary,content,tags,paywalled)
                             VALUES(?,?,?,?,?,?,?,?,?,?)
                             ON CONFLICT(source_id,guid) DO UPDATE SET tags=excluded.tags, paywalled=excluded.paywalled""",
                          (sid, it["guid"], it["title"], shorten(it["title"]), it["url"], it["published"],
                           sanitize(it["summary"]), sanitize(it["content"]), it["tags"],
                           is_paywalled(it["title"], it["tags"])))
            c.execute("UPDATE sources SET etag=?, modified=?, last_fetch=?, last_error=?, site=COALESCE(?, site) WHERE id=?",
                      (etag, mod, int(time.time()), err, site or None, sid))
            c.execute("""DELETE FROM items WHERE source_id=? AND id NOT IN
                         (SELECT id FROM items WHERE source_id=? ORDER BY published DESC LIMIT ?)""",
                      (sid, sid, KEEP_PER_SOURCE))
        c.commit()
        recluster(c)
        c.close()
        status["last"] = int(time.time())
    finally:
        status["refreshing"] = False
        lock.release()


def scheduler():
    while True:
        for profile in list_profiles():
            try:
                refresh_all(profile)
            except Exception as e:
                print(f"refresh error ({profile}):", e)
        time.sleep(REFRESH_EVERY)


# ---------- HTTP ----------

def site_url(s):
    origin = "{0.scheme}://{0.netloc}/".format(urlparse(s["feed"]))
    site = s["site"] or origin
    return origin if re.search(r"feed|rss", urlparse(site).path, re.I) else site


def item_json(r):
    return {"id": r["id"], "source_id": r["source_id"], "source": r["sname"], "title": r["short_title"] or r["title"],
            "orig": r["title"], "url": r["url"], "published": r["published"], "read": bool(r["read"]), "cluster": r["cluster"],
            "youtube": is_youtube(r["sfeed"]), "tags": [t for t in (r["tags"] or "").split("|") if t],
            "paywalled": bool(r["paywalled"] or r["pmode"])}


def is_short(url):
    return "youtube.com/shorts/" in (url or "")


def is_youtube(feed):
    return "youtube.com/feeds/" in (feed or "")


def yt_ok(feed, mode):
    """mode: '' (all), 'only' / '1' (YouTube channels only), 'no' (no YouTube)."""
    return not mode or (is_youtube(feed) if mode in ("only", "1") else not is_youtube(feed))


def yt_sql(mode):
    if not mode:
        return None
    return ("s.feed LIKE '%youtube.com/feeds/%'" if mode in ("only", "1") else "s.feed NOT LIKE '%youtube.com/feeds/%'")


ITEM_SQL = """SELECT i.*, s.name AS sname, s.feed AS sfeed, s.paywall_mode AS pmode FROM items i JOIN sources s ON s.id=i.source_id"""
NOPAY_SQL = "NOT (i.paywalled=1 OR s.paywall_mode=1)"


def parse_import(data):
    """-> [(name, feed, lang, category)] from an OPML file or the subscriptions.csv of a YouTube Takeout."""
    entries = []
    if data.lstrip().startswith("<"):
        for o in ET.fromstring(data.encode()).iter("outline"):
            if o.get("xmlUrl"):
                lang = o.get("language") if o.get("language") in ("de", "en") else "en"
                entries.append((o.get("title") or o.get("text") or o.get("xmlUrl"), o.get("xmlUrl"), lang,
                                o.get("category") or ""))
    else:
        for r in csv.DictReader(data.splitlines()):
            r = {k.strip().casefold(): (v or "").strip() for k, v in r.items() if k}
            if r.get("channel id"):
                entries.append((r.get("channel title") or r["channel id"],
                                "https://www.youtube.com/feeds/videos.xml?channel_id=" + r["channel id"],
                                "en", "YouTube"))
    return entries


def add_sources(c, entries):
    n = 0
    pos = c.execute("SELECT COALESCE(MAX(position),-1)+1 FROM sources").fetchone()[0]
    for name, feed, lang, cat in entries:
        cur = c.execute("INSERT OR IGNORE INTO sources(name,feed,lang,category,position) VALUES(?,?,?,?,?)",
                        (name, feed, lang, cat, pos + n))
        n += cur.rowcount
    c.commit()
    return n


def profile_slug(name):
    return re.sub(r"[^a-z0-9]+", "-", (name or "").casefold()).strip("-")[:30]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, obj, code=200, ctype="application/json", filename=None):
        b = obj if isinstance(obj, bytes) else json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "html" in ctype else ""))
        self.send_header("Content-Length", str(len(b)))
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(b)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def json_body(self):
        try:
            return json.loads(self.body() or b"{}")
        except Exception:
            return {}

    def route(self, method):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = u.path
        profile = (self.headers.get("X-Profile") or q.get("profile") or DEFAULT_PROFILE).strip()
        if p.startswith("/api/") and profile not in list_profiles():
            return self.send({"error": "unknown profile"}, 404)
        ctx.profile = self.profile = profile
        c = db(profile)
        try:
            if method == "GET" and p == "/":
                with open(os.path.join(ROOT, "index.html"), "rb") as f:
                    return self.send(f.read(), ctype="text/html")
            if method == "GET" and p == "/api/status":
                return self.send(statuses[profile])
            if method == "GET" and p == "/api/profiles":
                return self.send({"profiles": list_profiles(), "default": DEFAULT_PROFILE})
            if method == "POST" and p == "/api/profiles":
                b = self.json_body()
                slug = profile_slug(b.get("name"))
                if not PROFILE_RE.fullmatch(slug):
                    return self.send({"error": "Pick a name with letters or digits."}, 400)
                if slug in list_profiles():
                    return self.send({"error": f"Profile '{slug}' already exists."}, 409)
                init_db(slug)
                nc = db(slug)
                seed = b.get("opml")
                if not seed and os.path.exists(os.path.join(ROOT, f"sources-{slug}.opml")):   # sources-<name>.opml seeds it
                    with open(os.path.join(ROOT, f"sources-{slug}.opml"), encoding="utf-8") as f:
                        seed = f.read()
                n = add_sources(nc, parse_import(seed)) if seed else 0
                nc.close()
                threading.Thread(target=refresh_all, args=(slug,), daemon=True).start()
                return self.send({"id": slug, "added": n})
            m = re.fullmatch(r"/api/profiles/([a-z0-9_-]+)", p)
            if method == "DELETE" and m:
                if m.group(1) == DEFAULT_PROFILE or m.group(1) not in list_profiles():
                    return self.send({"error": "Cannot delete this profile."}, 400)
                if refresh_locks[m.group(1)].locked():
                    return self.send({"error": "It is refreshing right now, try again in a moment."}, 409)
                c.close()
                for suffix in ("", "-wal", "-shm"):
                    try:
                        os.remove(profile_path(m.group(1)) + suffix)
                    except FileNotFoundError:
                        pass
                return self.send({"ok": True})
            if p == "/api/embeddings":
                if method == "POST":
                    c.execute("INSERT OR REPLACE INTO settings VALUES('embeddings',?)", ("1" if self.json_body().get("enabled") else "0",))
                    c.commit()
                return self.send({"enabled": c.setting("embeddings") == "1", "available": embeddings_available(), "model": EMB_MODEL})
            if method == "GET" and p == "/api/mute":
                hidden = c.execute("SELECT COUNT(*) FROM items i JOIN sources s ON s.id=i.source_id "
                                   "WHERE s.enabled=1 AND muted(i.title, i.tags)").fetchone()[0]
                return self.send({"terms": c.mute_terms, "hidden": hidden})
            if method == "POST" and p == "/api/mute":
                terms = [str(t).strip() for t in self.json_body().get("terms", []) if str(t).strip()]
                c.execute("INSERT OR REPLACE INTO settings VALUES('mute',?)", (json.dumps(terms, ensure_ascii=False),))
                c.commit()
                return self.send({"ok": True})
            if method == "POST" and p == "/api/refresh":
                threading.Thread(target=refresh_all, args=(profile,), daemon=True).start()
                return self.send({"ok": True})
            if method == "GET" and p == "/api/sources":
                rows = c.execute("""SELECT s.*, (SELECT COUNT(*) FROM items WHERE source_id=s.id) AS n
                                    FROM sources s ORDER BY position, id""").fetchall()
                return self.send([{k: r[k] for k in ("id", "name", "feed", "lang", "category", "note", "position",
                                                     "enabled", "last_fetch", "last_error", "n", "paywall_mode")} | {"site": site_url(r)} for r in rows])
            if method == "POST" and p == "/api/sources":
                b = self.json_body()
                if not str(b.get("feed", "")).startswith(("http://", "https://")):
                    return self.send({"error": "feed URL required"}, 400)
                pos = c.execute("SELECT COALESCE(MAX(position),-1)+1 FROM sources").fetchone()[0]
                c.execute("INSERT OR IGNORE INTO sources(name,feed,lang,category,position) VALUES(?,?,?,?,?)",
                          (b.get("name") or b["feed"], b["feed"], b.get("lang", "en"), b.get("category", ""), pos))
                c.commit()
                threading.Thread(target=refresh_all, args=(profile,), daemon=True).start()
                return self.send({"ok": True})
            if method == "POST" and p == "/api/sources/bulk":
                b = self.json_body()
                ids = [int(i) for i in b.get("ids", [])]
                action, target = b.get("action"), b.get("to")
                if action not in ("delete", "move", "copy") or not ids:
                    return self.send({"error": "Nothing to do."}, 400)
                if action != "delete" and (target == profile or target not in list_profiles()):
                    return self.send({"error": "Pick another profile as the target."}, 400)
                done = skipped = 0
                if action != "delete":
                    tc = db(target)
                    try:
                        tpos = tc.execute("SELECT COALESCE(MAX(position),-1)+1 FROM sources").fetchone()[0]
                        for sid in ids:
                            s = c.execute("SELECT * FROM sources WHERE id=?", (sid,)).fetchone()
                            if not s:
                                continue
                            cur = tc.execute("""INSERT OR IGNORE INTO sources(name,feed,lang,category,note,position,enabled,
                                                paywall_mode,site) VALUES(?,?,?,?,?,?,?,?,?)""",
                                             (s["name"], s["feed"], s["lang"], s["category"], s["note"], tpos + done,
                                              s["enabled"], s["paywall_mode"], s["site"]))
                            if not cur.rowcount:
                                skipped += 1   # that feed is already in the target profile
                                continue
                            done += 1
                            for it in c.execute("SELECT * FROM items WHERE source_id=?", (sid,)):   # articles and read state travel along
                                tc.execute("""INSERT OR IGNORE INTO items(source_id,guid,title,short_title,url,published,summary,
                                              content,tags,paywalled,read) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                                           (cur.lastrowid, it["guid"], it["title"], it["short_title"], it["url"], it["published"],
                                            it["summary"], it["content"], it["tags"], it["paywalled"], it["read"]))
                        tc.commit()
                        recluster(tc)
                    finally:
                        tc.close()
                else:
                    done = len(ids)
                if action in ("delete", "move"):
                    for sid in ids:
                        c.execute("DELETE FROM items WHERE source_id=?", (sid,))
                        c.execute("DELETE FROM sources WHERE id=?", (sid,))
                    c.commit()
                    recluster(c)
                if action != "delete":
                    threading.Thread(target=refresh_all, args=(target,), daemon=True).start()
                return self.send({"done": done, "skipped": skipped})
            if method == "POST" and p == "/api/sources/enable-all":
                n = c.execute("UPDATE sources SET enabled=1 WHERE enabled=0").rowcount
                c.commit()
                if n:
                    threading.Thread(target=refresh_all, args=(profile,), daemon=True).start()
                return self.send({"enabled": n})
            if method == "POST" and p == "/api/sources/reorder":
                for pos, sid in enumerate(self.json_body().get("ids", [])):
                    c.execute("UPDATE sources SET position=? WHERE id=?", (pos, int(sid)))
                c.commit()
                return self.send({"ok": True})
            if method == "GET" and p == "/api/export-opml":
                rows = c.execute("SELECT * FROM sources ORDER BY position, id").fetchall()
                top = ET.Element("opml", version="2.0")
                ET.SubElement(ET.SubElement(top, "head"), "title").text = "news-getter sources"
                body = ET.SubElement(top, "body")
                for r in rows:
                    ET.SubElement(body, "outline", type="rss", text=r["name"], title=r["name"], xmlUrl=r["feed"],
                                  htmlUrl=site_url(r), language=r["lang"] or "", category=r["category"] or "")
                ET.indent(top)
                return self.send(b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(top, encoding="utf-8"),
                                 ctype="text/x-opml", filename="news-getter-sources.opml")
            if method == "GET" and p == "/api/export-all":
                # one file with every profile: sources (as they are), muted words and read state; article texts are re-fetched
                out = []
                for pid in list_profiles():
                    pc = db(pid)
                    try:
                        srcs = pc.execute("SELECT * FROM sources ORDER BY position, id").fetchall()
                        reads = {}
                        for r in pc.execute("SELECT s.feed AS feed, i.guid AS guid FROM items i JOIN sources s ON s.id=i.source_id WHERE i.read=1"):
                            reads.setdefault(r["feed"], []).append(r["guid"])
                        out.append({"id": pid, "mute": pc.mute_terms,
                                    "sources": [{k: s[k] for k in ("name", "feed", "lang", "category", "note", "position", "enabled",
                                                                   "paywall_mode", "site")} for s in srcs],
                                    "read": [{"feed": f, "guids": g} for f, g in reads.items()]})
                    finally:
                        pc.close()
                doc = {"format": "news-getter-backup", "version": 1, "exported": int(time.time()), "profiles": out}
                return self.send(json.dumps(doc, ensure_ascii=False).encode(), ctype="application/json", filename="news-getter-backup.json")
            if method == "POST" and p == "/api/import-opml":
                n = add_sources(c, parse_import(self.body().decode("utf-8-sig", "replace")))
                threading.Thread(target=refresh_all, args=(profile,), daemon=True).start()
                return self.send({"added": n})
            m = re.fullmatch(r"/api/sources/(\d+)", p)
            if m:
                sid = int(m.group(1))
                if method == "DELETE":
                    c.execute("DELETE FROM items WHERE source_id=?", (sid,))
                    c.execute("DELETE FROM sources WHERE id=?", (sid,))
                    c.commit()
                    return self.send({"ok": True})
                if method == "POST":
                    b = self.json_body()
                    for k in ("name", "category", "lang", "enabled", "paywall_mode"):
                        if k in b:
                            c.execute(f"UPDATE sources SET {k}=? WHERE id=?", (b[k], sid))
                    c.commit()
                    return self.send({"ok": True})
            if method == "GET" and p == "/api/stats":
                week_ago = int(time.time()) - 7 * 86400
                flt = " AND NOT muted(i.title, i.tags)" + (" AND " + NOPAY_SQL if q.get("nopay") else "")
                out = []
                for s in c.execute("SELECT * FROM sources WHERE enabled=1 ORDER BY position, id").fetchall():
                    if q.get("lang") and s["lang"] != q["lang"] or not yt_ok(s["feed"], q.get("yt")):
                        continue
                    base = "FROM items i JOIN sources s ON s.id=i.source_id WHERE i.source_id=?" + flt
                    last = c.execute("SELECT MAX(i.published) " + base, (s["id"],)).fetchone()[0]
                    rows = c.execute("SELECT i.title, i.tags, i.summary " + base + " AND i.published>=?",
                                     (s["id"], week_ago)).fetchall()
                    out.append({"id": s["id"], "name": s["name"], "lang": s["lang"], "last": last, "week": len(rows),
                                "topics": topics(rows, s["name"]) if rows else [], "error": s["last_error"],
                                "paywall": bool(s["paywall_mode"]), "youtube": is_youtube(s["feed"])})
                return self.send(out)
            if method == "GET" and p == "/api/topics":
                days = min(max(int(q.get("days", 3)), 1), 30)
                where = ["s.enabled=1", "NOT muted(i.title, i.tags)", f"i.published>={int(time.time()) - days * 86400}"]
                if q.get("lang"):
                    where.append("s.lang=?")
                if q.get("nopay"):
                    where.append(NOPAY_SQL)
                if yt_sql(q.get("yt")):
                    where.append(yt_sql(q.get("yt")))
                rows = c.execute(f"{ITEM_SQL} WHERE {' AND '.join(where)} ORDER BY i.published DESC",
                                 [q["lang"]] if q.get("lang") else []).fetchall()
                by_id = {r["id"]: r for r in rows}
                base = [r[0] for r in c.execute(
                    "SELECT i.title FROM items i JOIN sources s ON s.id=i.source_id WHERE s.enabled=1 AND i.published<? AND i.published>=?",
                    (int(time.time()) - days * 86400, int(time.time()) - 60 * 86400))]
                emb = None
                if c.setting("embeddings") == "1" and embeddings_available():
                    try:
                        emb = embed_rows(c, [dict(r) for r in rows])
                    except Exception as e:
                        print("embeddings failed, using keywords only:", e)
                tps, rest = build_topics([dict(r) for r in rows], base, emb=emb, level=q.get("detail", "balanced"))
                now = time.time()
                out = [{"label": t["label"], "n": len(t["ids"]),
                        "sources": len({by_id[i]["source_id"] for i in t["ids"]}),
                        "fresh": sum(1 for i in t["ids"] if now - by_id[i]["published"] < 12 * 3600),
                        "unread": sum(1 for i in t["ids"] if not by_id[i]["read"]),
                        "items": [item_json(by_id[i]) for i in t["ids"]],
                        "stories": [{"label": st["label"], "ids": st["ids"]} for st in t["stories"]]} for t in tps]
                res = {"total": len(rows), "days": days, "topics": out, "engine": "embeddings" if emb else "keywords",
                       "other": [item_json(by_id[i]) for i in rest]}
                if q.get("debug") and emb:
                    res["map"] = embedding_map(emb, tps, by_id, 2 if q.get("dim") == "2" else 3, q.get("proj"))
                return self.send(res)
            if method == "GET" and p == "/api/overview":
                per = min(int(q.get("per", 8)), 50)
                srcs = c.execute("SELECT * FROM sources WHERE enabled=1 ORDER BY position, id").fetchall()
                out = []
                for s in srcs:
                    if q.get("lang") and s["lang"] != q["lang"] or not yt_ok(s["feed"], q.get("yt")):
                        continue
                    rows = c.execute(ITEM_SQL + " WHERE i.source_id=? AND NOT muted(i.title, i.tags)"
                                        + (" AND " + NOPAY_SQL if q.get("nopay") else "")
                                        + " ORDER BY i.published DESC LIMIT ?", (s["id"], per)).fetchall()
                    out.append({"source": {"id": s["id"], "name": s["name"], "lang": s["lang"], "category": s["category"],
                                           "note": s["note"], "error": s["last_error"],
                                           "site": site_url(s), "youtube": is_youtube(s["feed"])},
                                "items": [item_json(r) for r in rows]})
                return self.send(out)
            if method == "GET" and p == "/api/items":
                where, args = ["s.enabled=1", "NOT muted(i.title, i.tags)"], []
                if q.get("source"):
                    where.append("i.source_id=?"); args.append(int(q["source"]))
                if q.get("lang"):
                    where.append("s.lang=?"); args.append(q["lang"])
                if q.get("unread"):
                    where.append("i.read=0")
                if q.get("nopay"):
                    where.append(NOPAY_SQL)
                if yt_sql(q.get("yt")):
                    where.append(yt_sql(q.get("yt")))
                if q.get("q"):
                    where.append("(i.title LIKE ? OR i.short_title LIKE ? OR i.tags LIKE ?)"); args += [f"%{q['q']}%"] * 3
                if q.get("sort") == "size":
                    # whole stories, most outlets first; paged by story so none is split across pages
                    rows = c.execute(f"{ITEM_SQL} WHERE {' AND '.join(where)} ORDER BY i.published DESC", args).fetchall()
                    stories = {}
                    for r in rows:
                        stories.setdefault(r["cluster"] or -r["id"], []).append(r)
                    ranked = sorted(stories.values(), key=lambda g: (-len({r["source_id"] for r in g}), -len(g), -g[0]["published"]))
                    off, lim, out, k = int(q.get("offset", 0)), min(int(q.get("limit", 60)), 200), [], int(q.get("offset", 0))
                    while k < len(ranked) and len(out) < lim:
                        out += [item_json(r) for r in ranked[k]]
                        k += 1
                    return self.send({"items": out, "next": k if k < len(ranked) else None})
                sql = f"{ITEM_SQL} WHERE {' AND '.join(where)} ORDER BY i.published DESC LIMIT ? OFFSET ?"
                rows = c.execute(sql, args + [min(int(q.get("limit", 60)), 200), int(q.get("offset", 0))]).fetchall()
                return self.send([item_json(r) for r in rows])
            m = re.fullmatch(r"/api/item/(\d+)", p)
            if method == "GET" and m:
                r = c.execute(ITEM_SQL + " WHERE i.id=?", (int(m.group(1)),)).fetchone()
                if not r:
                    return self.send({"error": "not found"}, 404)
                c.execute("UPDATE items SET read=1 WHERE id=?", (r["id"],))
                c.commit()
                body = re.sub(r"<img\b[^>]*>", "", r["content"] or r["summary"] or "")
                return self.send({**item_json(r), "html": body, "full": bool(r["content"]) and len(r["content"]) > 1500})
            self.send({"error": "not found"}, 404)
        except Exception as e:
            self.send({"error": str(e)}, 500)
        finally:
            c.close()

    def do_GET(self): self.route("GET")
    def do_POST(self): self.route("POST")
    def do_DELETE(self): self.route("DELETE")


if __name__ == "__main__":
    for _p in list_profiles():
        init_db(_p)
        _c = db(_p)
        recluster(_c)
        _c.close()
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"news-getter on http://127.0.0.1:{PORT}")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
