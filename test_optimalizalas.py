# Önellenőrzés a scraper és a szintézis optimalizálásához: python test_optimalizalas.py
# A nehéz függőségeket (openai, torch, sentence-transformers, feedparser) csonkok helyettesítik.
import json, os, sys, tempfile, time, types
import numpy as np

for name in ["openai", "torch", "sentence_transformers", "feedparser"]:
    sys.modules.setdefault(name, types.ModuleType(name))
sys.modules["openai"].OpenAI = lambda **kw: None
sys.modules["sentence_transformers"].SentenceTransformer = object
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cikk_szintetizalas as cs
import weboldalparolas as wp

os.chdir(tempfile.mkdtemp())
now = int(time.time())

# --- pick_articles: forrásonként előbb egy-egy, legfeljebb 6 ---
arts = [{"source": "A", "link": f"a{i}", "published_at": now - i} for i in range(5)] + [{"source": "B", "link": "b", "published_at": now - 100}]
assert [a["link"] for a in cs.pick_articles(arts, 3)] == ["a0", "b", "a1"]

# --- szintézis: hány AI-hívás megy ki ---
calls = []
def fake_create(**kw):
    calls.append(kw)
    body = {"skip": False, "tags": ["x"], "title_hu": "Cím", "lead_hu": "L", "content_hu": "• **a**", "title_ro": "T", "lead_ro": "L", "content_ro": "• a"}
    return types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=json.dumps(body)))])
cs.client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=fake_create)))
cs.fetch_article_snippet_or_full = lambda url, mode="snippet": "szöveg"
os.makedirs("src/data", exist_ok=True)

def art(g, src, link):
    return {"group_id": g, "source": src, "title": link, "link": link, "summary": "s", "fetched_at": now}
def run(memory):
    json.dump(memory, open(cs.MEMORY_FILE, "w"))
    calls.clear()
    cs.run_synthesis_direct()
    return {i["group_id"]: i for i in json.load(open(cs.OUTPUT_FILE))}

mem = [art("g1", "A", "1"), art("g1", "B", "2")]
out = run(mem)
assert len(calls) == 1 and out["g1"]["is_synthesized"] and out["g1"]["synth_links"] == ["1", "2"]
run(mem); assert len(calls) == 0, "változatlan csoport nem hív AI-t"
mem.append(art("g1", "C", "3"))
run(mem); assert len(calls) == 0, "1 új forrás még nem ír újra"
mem.append(art("g1", "D", "4"))
run(mem); assert len(calls) == 1 and "D" in calls[0]["messages"][1]["content"] and "(A)" not in calls[0]["messages"][1]["content"], "csak az új források mennek el"

# Elutasított új csoport: egyszer kérdezzük, új cikkig nem újra.
cs.client.chat.completions.create = lambda **kw: (calls.append(kw), types.SimpleNamespace(choices=[types.SimpleNamespace(message=types.SimpleNamespace(content='{"skip": true}'))]))[1]
mem2 = mem + [art("g2", "A", "x"), art("g2", "B", "y")]
run(mem2); assert len(calls) == 1
run(mem2); assert len(calls) == 0, "elutasított csoport nem megy újra"

# --- scraper: a mátrixos hasonlóság ugyanazt a csoportot választja, embedding nem kerül a memóriafájlba ---
vecs = {"régi": [1, 0, 0], "hasonló": [0.95, 0.05, 0], "más": [0, 1, 0]}
wp.get_embedding = lambda title, summary: vecs[title]
json.dump([{"group_id": "group_r", "source": "S1", "title": "régi", "link": "r", "summary": "", "category": "Általános", "fetched_at": now}], open(wp.MEMORY_FILE, "w"))
wp.PUBLIC_RSS_FEEDS = {"S2": "u"}
wp.fetch_single_feed = lambda _: [
    {"source": "S2", "title": t, "link": t, "summary": "", "image": "", "published_at": now, "category": "Általános"} for t in ["hasonló", "más"]]
wp.run_pipeline()
m = {x["link"]: x for x in json.load(open(wp.MEMORY_FILE))}
assert m["hasonló"]["group_id"] == "group_r" and m["más"]["group_id"] != "group_r"
assert not any("embedding" in x for x in m.values())
assert set(json.load(open(wp.EMBEDDING_CACHE_FILE))) == {"r", "hasonló", "más"}
print("OK")
