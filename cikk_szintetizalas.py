import json
import os
import time
import requests
import hashlib
import re
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor
from openai import OpenAI

# ==============================================================================
# 1. KONFIGURÁCIÓ
# ==============================================================================
MEMORY_FILE = "erdelyi_hirek_memoria.json"
OUTPUT_FILE = "src/data/news.json"
# Az AI által elutasított (nem összetartozó) csoportok ujjlenyomata: csak akkor küldjük
# újra, ha új cikk került beléjük.
REJECTED_FILE = "erdelyi_szintezis_elutasitott.json"
# Egy meglévő AI-cikket csak ennyi új forrás után írunk újra.
MIN_NEW_SOURCES_FOR_UPDATE = 2
# Egy AI-híváshoz legfeljebb ennyi forrást töltünk le és küldünk el.
MAX_SOURCES_PER_CALL = 6

os.makedirs("src/data", exist_ok=True)

OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
client = OpenAI(api_key=OPENAI_API_KEY)

MODEL_NAME = "gpt-6-luna"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
}

# ==============================================================================
# 2. SEGÉDFUNKCIÓK ÉS BIZTONSÁGI KORREKCIÓK
# ==============================================================================
def slugify(text: str) -> str:
    """Ékezetmentesíti és URL-baráttá alakítja a magyar és román karaktereket is."""
    if not text:
        return ""
    char_map = {
        'á': 'a', 'é': 'e', 'í': 'i', 'ó': 'o', 'ő': 'o', 'ú': 'u', 'ű': 'u', 'ü': 'u',
        'Á': 'a', 'É': 'e', 'Í': 'i', 'Ó': 'o', 'Ő': 'o', 'Ú': 'u', 'Ű': 'u', 'Ü': 'u',
        'ă': 'a', 'â': 'a', 'î': 'i', 'ș': 's', 'ş': 's', 'ț': 't', 'ţ': 't',
        'Ă': 'a', 'Â': 'a', 'Î': 'i', 'Ș': 's', 'Ş': 's', 'Ț': 't', 'Ţ': 't'
    }
    for orig, repl in char_map.items():
        text = text.replace(orig, repl)
    text = text.lower()
    text = re.sub(r'[^a-z0-9\s-]', '', text)
    return re.sub(r'[\s-]+', '-', text).strip('-')[:50]

def fix_hungarian_names_and_places(text: str) -> str:
    """Romániai és erdélyi városnevek, valamint nevek helyesírási korrekciója a magyar változathoz."""
    if not text:
        return text

    replacements = {
        "Peter Magyar": "Magyar Péter",
        "Péter Magyar": "Magyar Péter",
        "Viktor Orbán": "Orbán Viktor",
        "Cluj-Napoca": "Kolozsvár",
        "Cluj": "Kolozsvár",
        "Oradea": "Nagyvárad",
        "Târgu Mureș": "Marosvásárhely",
        "Târgu-Mureș": "Marosvásárhely",
        "Targu Mures": "Marosvásárhely",
        "Timisoara": "Temesvár",
        "Timișoara": "Temesvár",
        "Brașov": "Brassó",
        "Brasov": "Brassó",
        "Sibiu": "Nagyszeben",
        "Satu Mare": "Szatmárnémeti",
        "Baia Mare": "Nagybánya",
        "Bistrița": "Beszterce",
        "Sfântu Gheorghe": "Sepsiszentgyörgy",
        "Miercurea Ciuc": "Csíkszereda",
        "Odorheiu Secuiesc": "Székelyudvarhely",
        "Zalău": "Zilah",
        "Alba Iulia": "Gyulafehérvár",
        "Sighișoara": "Segesvár",
    }
    
    for wrong, correct in replacements.items():
        if wrong in text:
            text = text.replace(wrong, correct)
            
    return text

def calculate_fingerprint(articles_or_sources: list) -> str:
    links = [item.get("link", "") for item in articles_or_sources if item.get("link")]
    sorted_links = sorted(list(set(links)))
    return hashlib.md5("|".join(sorted_links).encode("utf-8")).hexdigest()

def group_links(articles: list) -> list:
    return sorted({a.get("link") for a in articles if a.get("link")})

def pick_articles(articles: list, limit: int = MAX_SOURCES_PER_CALL) -> list:
    """A legfrissebb cikkek, forrásonként előbb egy-egy, hogy minél több nézőpont beférjen."""
    newest = sorted(articles, key=lambda a: int(a.get("published_at", a.get("fetched_at", 0))), reverse=True)
    seen, first, rest = set(), [], []
    for a in newest:
        (rest if a.get("source") in seen else first).append(a)
        seen.add(a.get("source"))
    return (first + rest)[:limit]

def load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

def fetch_article_snippet_or_full(url: str, mode: str = "snippet") -> str:
    if not url:
        return ""
    try:
        response = requests.get(url, headers=HEADERS, timeout=8)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")
        text_blocks = [p.text.strip() for p in soup.find_all("p") if len(p.text.strip()) > 35]
        
        if mode == "snippet":
            return "\n\n".join(text_blocks[:2])[:500]
        else:
            return "\n\n".join(text_blocks)[:2000]
    except Exception as e:
        print(f"⚠️ Nem sikerült a cikk letöltése ({url}): {e}")
        return ""

def load_existing_synthesized_articles() -> dict:
    if os.path.exists(OUTPUT_FILE):
        try:
            with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                return {item["group_id"]: item for item in data if "group_id" in item}
        except Exception as e:
            print(f"⚠️ Nem sikerült beolvasni a meglévő {OUTPUT_FILE} fájlt: {e}")
    return {}

# ==============================================================================
# 3. CIKKFELDOLGOZÁS ÉS SZINTÉZIS (KÉTNYELVŰ ERDÉLY/RO)
# ==============================================================================
def process_group_direct(g_id: str, articles: list, send_articles: list, existing_synthesized: dict, group_fingerprint: str):
    """Visszatérés: (bejegyzés vagy None, állapot): "ok", "rejected" (új csoport, nem összetartozó),
    "nochange" (frissítés, de nincs új tény) vagy "error"."""
    is_update = bool(existing_synthesized and existing_synthesized.get("is_synthesized") and not existing_synthesized.get("rejected"))
    tag = "🔄 [FORRÁSBŐVÍTÉS / ÚJRAÍRÁS]" if is_update else "🆕 [ÚJ TÉMA GENERÁLÁSA]"
    
    print(f"\n{tag} Csoport [{g_id}] feldolgozása indult ({len(send_articles)}/{len(articles)} db forrás elküldve)...")
    
    category = articles[0].get("category", "Általános")
    latest_timestamp = max([int(a.get("published_at", a.get("fetched_at", time.time()))) for a in articles])

    all_group_sources = []
    seen_links = set()
    for art in articles:
        l = art.get("link", "")
        if l and l not in seen_links:
            seen_links.add(l)
            all_group_sources.append({
                "source": art.get("source", ""),
                "title": art.get("title", ""),
                "link": l
            })

    # Cikkenként egy letöltés; a kiválogatást (más eseményről szóló forrás kihagyása) a fő AI-hívás végzi.
    selected_articles_for_ai = [{
        "source": art.get("source", ""),
        "title": art.get("title", ""),
        "link": art.get("link", ""),
        "content": fetch_article_snippet_or_full(art.get("link", ""), mode="full") or art.get("summary", "")
    } for art in send_articles]

    new_sources_text = ""
    for idx, res in enumerate(selected_articles_for_ai, 1):
        new_sources_text += f"\n--- {idx}. FORRÁS ({res['source']}): {res['title']} ---\n{res['content']}\n"

    LEGAL_PARAPHRASE_INSTRUCTION = """
SZIGORÚ SZERZŐI JOGI ÉS MEGFOGALMAZÁSI SZABÁLYOK:
1. TELJES ÁTFOGALMAZÁS (PARAFRÁZIS): SZIGORÚAN TILOS a forrásszövegekből teljes mondatokat vagy egyedi szófordulatokat szó szerint átvenni!
2. KIZÁRÓLAG TÉNY-KIVONATOLÁS: A forrásokból kizárólag a puszta tényeket (dátumok, nevek, számok, helyszínek, események) használd fel.
3. SAJÁT SZAVAK ÉS MONDTASZERKEZET: A cikket teljesen új, saját mondatszerkezetekkel és újságírói megfogalmazással írd meg.
4. TÁRGYILAGOS HÍRSTÍLUS: Legyen szintetizált, tényalapú és független elemzés.
5. CÍMKÉK (TAGS): Generálj 3-5 releváns témacímkét (tags) kisbetűvel, ékezet- és diakritikusmentes URL-barát formában (pl. "kolozsvar", "rmdsz", "inflacio", "gsp").
"""

    if is_update:
        old_title_hu = existing_synthesized.get("title_hu", "")
        old_lead_hu = existing_synthesized.get("lead_hu", "")
        old_content_hu = existing_synthesized.get("content_hu", "")

        prompt = f"""
Te a Hírelemző szerkesztője vagy. Korábban már írtál egy pontokba szedett összefoglalót egy témában, de most ÚJ forrás(ok) érkeztek hozzá.

{LEGAL_PARAPHRASE_INSTRUCTION}

MÁR MEGLÉVŐ ÖSSZEFOGLALÓ (HU):
Cím: {old_title_hu}
Lead: {old_lead_hu}
Tartalom:
{old_content_hu}

ÚJONNAN ÉRKEZETT FORRÁSOK TARTALMA:
{new_sources_text}

FELADAT:
1. Vizsgáld meg az új forrásokat!
2. HA tartalmaz új tényt vagy adatot, EGÉSZÍTSD KI a meglévő pontokat teljesen új megfogalmazású gondolatjelekkel (•)!
3. HA nincs benne új információ, állítsd a "skip" mezőt true-ra!
4. Írd meg a frissített összefoglalót MAGYAR és ROMÁN nyelven is!

FORMÁTUMSZABÁLYOK:
- A "content_hu" és "content_ro" mezőben KIZÁRÓLAG gondolatjelekkel (•) kezdődő pontokat írj!
- A törzsszöveg ("content_hu" és "content_ro") hossza KÖZELÍTŐLEG 1200 KARAKTER LEGYEN (kb. 4-6 részletes gondolatjel)!
- MINDEN EGYES PONT LEGELEJÉN A KULCSÁLLÍTÁST KÖTELEZŐ FÉLKÖVÉR MARKDOWN-NAL (**szöveg**) KIEMELNED!

KIZÁRÓLAG az alábbi JSON szerkezetben válaszolj:
{{
  "skip": false,
  "tags": ["kolozsvar", "rmdsz", "autopalya"],
  "title_hu": "Frissített magyar cím",
  "lead_hu": "Frissített 2-3 mondatos magyar lead",
  "content_hu": "• **Dátum vagy Főállítás** első pont...\\n\\n• **Kulcsszó** második pont...",
  "title_ro": "Titlu actualizat în română",
  "lead_ro": "Lead de 2-3 propoziții în română",
  "content_ro": "• **Data sau Afirmația Cheie** primul punct în română...\\n\\n• **Cuvânt cheie** al doilea punct..."
}}
"""
    else:
        prompt = f"""
Te a Hírelemző portál vezető szerkesztője vagy. Az alábbiakban megadok több hírforrásból származó cikket egy témacsoportból.

{LEGAL_PARAPHRASE_INSTRUCTION}

FELADAT ÉS SZŰRÉS:
1. Szigorúan vizsgáld meg a megadott források tartalmát!
2. HA BÁRMELYIK FORRÁS NEM UGYANARRÓL AZ ESEMÉNYRŐL SZÓL, AZT TELJESEN HAGYD KI!
3. Fogalmazd át a tényeket saját szavaiddal 100%-ban újszerű mondatokba.
4. Készíts két teljes értékű összefoglalót: egyet MAGYARUL és egyet ROMÁNUL!

FORMÁTUMSZABÁLYOK:
- A "content_hu" és "content_ro" mezőkben KIZÁRÓLAG gondolatjelekkel (•) kezdődő pontokat írj!
- A törzsszöveg ("content_hu" és "content_ro") hossza KÖZELÍTŐLEG 1200 KARAKTER LEGYEN (kb. 4-6 részletes gondolatjel)!
- MINDEN EGYES PONT LEGELEJÉN A KULCSÁLLÍTÁST KÖTELEZŐ FÉLKÖVÉR MARKDOWN-NAL (**szöveg**) KIEMELNED!

KIZÁRÓLAG az alábbi JSON szerkezetben válaszolj:
{{
  "skip": false,
  "tags": ["kolozsvar", "rmdsz", "autopalya"],
  "title_hu": "A tényekre fókuszáló magyar cím",
  "lead_hu": "2-3 mondatos magyar összefoglaló lead",
  "content_hu": "• **Szeptember 30-án** az Orosz Föderáció újabb...\\n\\n• A **hőerőmű elleni támadás** következtében...",
  "title_ro": "Titlul în română focalizat pe fapte",
  "lead_ro": "Rezumat de 2-3 propoziții în română",
  "content_ro": "• Pe **30 septembrie** atacurile au vizat...\\n\\n• Centrala termică a fost grav afectată..."
}}

FORRÁSOK:
{new_sources_text}
"""

    try:
        print(f"🚀 Teljes AI szintetizálás hívása ({MODEL_NAME}) -> [{g_id}]...")
        response = client.chat.completions.create(
            model=MODEL_NAME,
            messages=[
                {"role": "system", "content": "Kizárólag érvényes JSON objektumot adj vissza!"},
                {"role": "user", "content": prompt}
            ],
            response_format={"type": "json_object"},
            max_completion_tokens=2500
        )
        content_str = response.choices[0].message.content
        parsed_article = json.loads(content_str)

        if parsed_article.get("skip") is True:
            return None, ("nochange" if is_update else "rejected")

        if is_update and existing_synthesized and "sources" in existing_synthesized:
            for s in existing_synthesized["sources"]:
                if s.get("link") and s.get("link") not in seen_links:
                    seen_links.add(s["link"])
                    all_group_sources.append(s)

        title_hu = fix_hungarian_names_and_places(parsed_article.get("title_hu", ""))
        title_ro = parsed_article.get("title_ro", "")
        
        raw_tags = parsed_article.get("tags", [])
        clean_tags = [slugify(t) for t in raw_tags if slugify(t)]
        if not clean_tags:
            clean_tags = [slugify(category)]

        short_id = g_id.replace("group_", "")[:6]
        title_for_slug = title_hu or title_ro
        clean_slug = slugify(title_for_slug)
        final_slug = f"{clean_slug}-{short_id}" if clean_slug else g_id

        synthesized_entry = {
            "group_id": g_id,
            "slug": final_slug,
            "tags": clean_tags,
            "fingerprint": group_fingerprint,
            # A csoport összes cikke az összefoglalás pillanatában: ehhez képest számoljuk az új forrásokat.
            "synth_links": group_links(articles),
            "category": category,
            "is_synthesized": True,
            "rejected": False,
            "sources_count": len(all_group_sources),
            "sources": all_group_sources,
            "published_at": latest_timestamp,
            "title_hu": title_hu,
            "lead_hu": fix_hungarian_names_and_places(parsed_article.get("lead_hu", "")),
            "content_hu": fix_hungarian_names_and_places(parsed_article.get("content_hu", "")),
            "title_ro": title_ro,
            "lead_ro": parsed_article.get("lead_ro", ""),
            "content_ro": parsed_article.get("content_ro", "")
        }
        return synthesized_entry, "ok"

    except Exception as e:
        print(f"⚠️ Hiba a(z) {g_id} feldolgozásakor: {e}")
        return None, "error"

# ==============================================================================
# 4. FŐ FOLYAMAT
# ==============================================================================
def run_synthesis_direct():
    print("==================================================================")
    print("🚀 ERDÉLY/RO HÍR SZINTETIZÁLÓ FOLYAMAT INDÍTÁSA")
    print("==================================================================")

    if not os.path.exists(MEMORY_FILE):
        print(f"⚠️ A memóriafájl ({MEMORY_FILE}) nem található! Leállás.")
        return

    with open(MEMORY_FILE, "r", encoding="utf-8") as f:
        memory = json.load(f)

    existing_articles = load_existing_synthesized_articles()

    grouped_data = {}
    for item in memory:
        g_id = item.get("group_id")
        if g_id:
            grouped_data.setdefault(g_id, []).append(item)

    multi_groups = []
    single_results = []
    baseline_links = {}
    rejected = load_json(REJECTED_FILE, {})
    
    CURRENT_TIME = int(time.time())
    AI_PROCESS_CUTOFF = CURRENT_TIME - (12 * 3600)
    RETENTION_CUTOFF = CURRENT_TIME - (24 * 3600)

    for g_id, articles in grouped_data.items():
        latest_timestamp = max([int(a.get("published_at", a.get("fetched_at", 0))) for a in articles])

        if latest_timestamp < RETENTION_CUTOFF:
            continue

        unique_sources = set(art.get("source") for art in articles if art.get("source"))
        if len(unique_sources) < 2:
            art = max(articles, key=lambda a: int(a.get("published_at", a.get("fetched_at", 0))))
            summ = fix_hungarian_names_and_places(art.get("summary", "") or "")
            lead = (summ[:200] + "…") if len(summ) > 200 else summ

            cat = art.get("category", "Általános")
            short_id = g_id.replace("group_", "")[:6]
            clean_slug = slugify(art.get("title", ""))
            final_slug = f"{clean_slug}-{short_id}" if clean_slug else g_id

            single_results.append({
                "group_id": g_id,
                "slug": final_slug,
                "tags": [slugify(cat)],
                "category": cat,
                "is_synthesized": False,
                "sources_count": 1,
                "sources": [{"source": art.get("source", ""), "title": art.get("title", ""), "link": art.get("link", "")}],
                "published_at": latest_timestamp,
                "title_hu": fix_hungarian_names_and_places(art.get("title", "")), 
                "lead_hu": lead, 
                "content_hu": summ,
                "title_ro": art.get("title", ""), 
                "lead_ro": lead, 
                "content_ro": summ,
            })
            continue

        current_fingerprint = calculate_fingerprint(articles)
        existing_synth = existing_articles.get(g_id)

        if existing_synth and existing_synth.get("is_synthesized"):
            known = set(existing_synth.get("synth_links") or [])
            if not known:
                # Régebbi AI-cikk: a mostani állapot lesz a kiindulópont, újraírás nélkül.
                baseline_links[g_id] = group_links(articles)
                continue
            new_articles = [a for a in articles if a.get("link") not in known]
            # Az új forrásokat a scraper már hozzáadja a forráslistához; újraírás csak érdemi bővülésnél.
            if len(new_articles) < MIN_NEW_SOURCES_FOR_UPDATE:
                continue
            send_articles = pick_articles(new_articles)
        else:
            if rejected.get(g_id) == current_fingerprint:
                continue
            send_articles = pick_articles(articles)

        if latest_timestamp >= AI_PROCESS_CUTOFF:
            multi_groups.append((g_id, articles, send_articles, existing_synth, current_fingerprint))

    synthesized_results = []
    if multi_groups:
        with ThreadPoolExecutor(max_workers=5) as executor:
            futures = [
                (g_id, articles, fingerprint, executor.submit(process_group_direct, g_id, articles, send, existing, fingerprint))
                for g_id, articles, send, existing, fingerprint in multi_groups
            ]
            for g_id, articles, fingerprint, future in futures:
                entry, status = future.result()
                if status == "ok":
                    synthesized_results.append(entry)
                elif status == "rejected":
                    rejected[g_id] = fingerprint
                elif status == "nochange":
                    baseline_links[g_id] = group_links(articles)
        print(f"🤖 AI-hívások: {len(multi_groups)} (frissítés csak {MIN_NEW_SOURCES_FOR_UPDATE}+ új forrásnál)")

    all_final_results = {}
    if os.path.exists(OUTPUT_FILE):
        try:
            with open(OUTPUT_FILE, "r", encoding="utf-8") as f:
                for item in json.load(f):
                    if "group_id" in item:
                        all_final_results[item["group_id"]] = item
        except Exception as e:
            print(f"⚠️ Nem sikerült beolvasni a korábbi {OUTPUT_FILE} fájlt: {e}")

    for item in single_results:
        all_final_results[item["group_id"]] = item
    for item in synthesized_results:
        all_final_results[item["group_id"]] = item
    for g_id, links in baseline_links.items():
        if g_id in all_final_results:
            all_final_results[g_id]["synth_links"] = links

    # Elutasított csoportok: csak a még élő csoportokat tartjuk meg.
    with open(REJECTED_FILE, "w", encoding="utf-8") as f:
        json.dump({g: fp for g, fp in rejected.items() if g in grouped_data}, f, ensure_ascii=False)

    fresh_items = [
        item for item in all_final_results.values() 
        if item.get("published_at", 0) >= RETENTION_CUTOFF and not item.get("rejected")
    ]

    for item in fresh_items:
        if "sources" in item and isinstance(item["sources"], list):
            item["sources_count"] = len(item["sources"])

    final_sorted_list = sorted(
        fresh_items, 
        key=lambda x: x.get("published_at", 0), 
        reverse=True
    )

    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        json.dump(final_sorted_list, f, ensure_ascii=False, indent=2)

    print("\n==================================================================")
    print(f"🎉 ERDÉLY/RO FOLYAMAT BEFEJEZŐDÖTT! Mentve: {len(final_sorted_list)} friss cikk.")
    print("==================================================================")

if __name__ == "__main__":
    run_synthesis_direct()
