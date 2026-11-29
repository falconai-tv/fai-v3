import html
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
from html.parser import HTMLParser

logger = logging.getLogger("FalconAI.SemanticMovieEngine")

_model = None
_EMBEDDINGS_DISABLED = False

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# Modelet provohen me radhë. Mund t'i ndryshosh nga Environment: MOVIE_LLM_MODELS="model1,model2"
MOVIE_LLM_MODELS = [
    m.strip()
    for m in os.getenv(
        "MOVIE_LLM_MODELS", "qwen/qwen3.6-27b,openai/gpt-oss-120b,openai/gpt-oss-20b"
    ).split(",")
    if m.strip()
]
MOVIE_LLM_TIMEOUT = 15

NOISE_TITLE_PATTERNS = (
    r"\bvs\.?\b",
    r"\beagles\b",
    r"\bcowboys\b",
    r"\bnfl\b",
    r"\bsuper bowl\b",
    r"\bhighlights?\b",
    r"\bepisode\s+\d+\b",
)

TAXONOMY = [
    "psychological drama",
    "internal grief and loss",
    "existential philosophical drama",
    "slow atmospheric cinema",
    "intellectual mystery thriller",
    "quiet melancholic drama",
    "dark lonely isolation drama",
    "meditative art film",
    "emotional family drama",
    "war trauma drama",
    "moral ambiguity thriller",
    "surreal dreamlike narrative",
    "coming of age drama",
    "redemption story drama",
    "revenge thriller",
    "heist thriller",
    "epic adventure",
    "romantic drama",
    "comedy",
    "dark comedy satire",
    "documentary style film",
    "biographical drama",
    "crime drama",
    "legal courtroom drama",
    "medical drama",
    "sports drama",
    "supernatural horror",
    "psychological horror",
    "slasher horror",
    "monster creature horror",
    "sci-fi dystopia",
    "space exploration sci-fi",
    "time travel sci-fi",
    "post-apocalyptic survival",
    "political thriller",
    "espionage spy thriller",
    "social commentary drama",
    "marriage falling apart drama",
    "addiction and recovery drama",
    "grief and mourning drama",
    "childhood trauma drama",
    "identity crisis drama",
    "memory and amnesia thriller",
    "small town mystery",
    "courtroom justice drama",
    "father son relationship drama",
    "mother daughter relationship drama",
    "friendship and loss drama",
    "class inequality drama",
    "immigrant experience drama",
    "quiet character study",
    "gifted genius drama",
    "mathematical genius science drama",
    "inspirational underdog drama",
    "workplace drama",
]

_TERM_SKIP_WORDS = {
    "and", "the", "of", "in", "to", "a", "an", "for", "with", "style", "story"
}

# Fjalë që nuk duhet të numërohen kur krahasohet pyetja me etiketat
_QUERY_STOPWORDS = _TERM_SKIP_WORDS | {
    "who", "that", "this", "but", "are", "was", "were", "from", "into", "his",
    "her", "their", "about", "film", "movie", "where", "when", "what", "which",
    "some", "something", "like", "has", "have", "had", "not", "you", "your",
    "one", "day", "works", "work", "very", "can", "will", "would", "could",
}


def _is_noisy_title(title: str) -> bool:
    low = (title or "").strip().lower()
    if not low or len(low) < 2:
        return True
    return any(re.search(pat, low) for pat in NOISE_TITLE_PATTERNS)


def _embeddings_enabled() -> bool:
    if _EMBEDDINGS_DISABLED:
        return False
    return os.getenv("FALCONAI_ENABLE_EMBEDDINGS", "0").strip().lower() in ("1", "true", "yes")


def _get_model():
    global _model, _EMBEDDINGS_DISABLED
    if not _embeddings_enabled():
        return None
    if _model is None:
        try:
            from sentence_transformers import SentenceTransformer

            logger.info("[SEMANTIC] Loading local embedding model (first call only)...")
            _model = SentenceTransformer("all-MiniLM-L6-v2")
            logger.info("[SEMANTIC] Model loaded.")
        except Exception as exc:
            _EMBEDDINGS_DISABLED = True
            logger.warning("[SEMANTIC] Embeddings unavailable, using lightweight fallback: %s", exc)
            return None
    return _model


@lru_cache(maxsize=1)
def _taxonomy_embeddings():
    model = _get_model()
    if model is None:
        return None
    return model.encode(TAXONOMY, normalize_embeddings=True)


def _cosine_sim_matrix(query_vec, matrix):
    return matrix @ query_vec


def _keyword_taxonomy_fallback(query: str, top_k: int = 3):
    q = (query or "").lower()
    tokens = {t for t in re.findall(r"\b[a-z]{3,}\b", q) if t not in _QUERY_STOPWORDS}
    scored = []
    for label in TAXONOMY:
        label_tokens = {
            t for t in re.findall(r"\b[a-z]{3,}\b", label.lower()) if t not in _QUERY_STOPWORDS
        }
        raw = 0.2 * len(tokens & label_tokens)
        if "internal" in q and ("internal" in label or "grief" in label or "psychological" in label):
            raw += 0.5
        if ("sits with you" in q or "days afterward" in q) and ("atmospheric" in label or "melancholic" in label):
            raw += 0.4
        scored.append((label, raw))

    scored.sort(key=lambda item: item[1], reverse=True)

    # Asnjë përputhje reale: mos kthe etiketa të rastësishme (p.sh. "internal grief")
    if not scored or scored[0][1] <= 0:
        return [("drama", 0.1)]

    return [(label, round(raw + 0.1, 3)) for label, raw in scored[:top_k] if raw > 0]


def expand_query_to_search_terms(query: str, top_k: int = 3):
    model = _get_model()
    tax_vecs = _taxonomy_embeddings()

    if model is not None and tax_vecs is not None:
        try:
            query_vec = model.encode([query], normalize_embeddings=True)[0]
            sims = _cosine_sim_matrix(query_vec, tax_vecs)
            top_indices = sorted(range(len(sims)), key=lambda idx: float(sims[idx]), reverse=True)[:top_k]
            terms = [(TAXONOMY[i], float(sims[i])) for i in top_indices]
            logger.info("[SEMANTIC] Query '%s' -> concrete terms: %s", query, terms)
            return terms
        except Exception as exc:
            logger.warning("[SEMANTIC] Embedding fallback triggered: %s", exc)

    terms = _keyword_taxonomy_fallback(query, top_k=top_k)
    logger.info("[SEMANTIC] Query '%s' -> lightweight terms: %s", query, terms)
    return terms


def _compact_tubi_term(term: str) -> str:
    words = [
        w for w in re.findall(r"\b[a-z]{3,}\b", (term or "").lower())
        if w not in _TERM_SKIP_WORDS
    ]
    return " ".join(words[:2]) or "drama"


class TubiJSONLDParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.json_data = []
        self.in_script = False
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            attrs_map = dict(attrs)
            if attrs_map.get("type") == "application/ld+json":
                self.in_script = True
                self._buf = []

    def handle_endtag(self, tag):
        if tag == "script" and self.in_script:
            self.in_script = False
            raw = "".join(self._buf).strip()
            self._buf = []
            if raw:
                try:
                    self.json_data.append(json.loads(raw))
                except Exception:
                    pass

    def handle_data(self, data):
        if self.in_script:
            self._buf.append(data)


_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def _iter_jsonld_items(block):
    if isinstance(block, list):
        for entry in block:
            yield from _iter_jsonld_items(entry)
    elif isinstance(block, dict):
        if "@graph" in block:
            yield from _iter_jsonld_items(block["@graph"])
        item_type = block.get("@type")
        types = item_type if isinstance(item_type, list) else [item_type]
        if any(t in ("Movie", "VideoObject", "CreativeWork") for t in types):
            yield block


def _fetch_tubi_candidates(search_text: str, matched_term: str, timeout: int = 4):
    """Shkarkon faqen e kërkimit të Tubi për një tekst dhe nxjerr kandidatët."""
    encoded = urllib.parse.quote(search_text)
    url = f"https://tubitv.com/search/{encoded}"
    candidates = []

    try:
        req = urllib.request.Request(url, headers=_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw_html = response.read(1_500_000).decode("utf-8", errors="ignore")

        parser = TubiJSONLDParser()
        parser.feed(raw_html)

        for block in parser.json_data:
            for item in _iter_jsonld_items(block):
                title = html.unescape(str(item.get("name") or "")).strip()
                if _is_noisy_title(title):
                    continue
                link = str(item.get("url") or url).strip()
                if not link.startswith("http"):
                    link = f"https://tubitv.com{link}"
                candidates.append({
                    "title": title,
                    "description": html.unescape(str(item.get("description") or "")).strip(),
                    "url": link,
                    "matched_term": matched_term,
                    "source": "Tubi JSON-LD",
                })

        if not candidates:
            pattern = r'<a[^>]+href="(/movies/\d+/[^"]+)"[^>]*>(.*?)</a>'
            for link, raw_title in re.findall(pattern, raw_html, re.DOTALL | re.IGNORECASE):
                clean_title = html.unescape(re.sub(r"<.*?>", " ", raw_title))
                clean_title = re.sub(r"\s+", " ", clean_title).strip()
                if not _is_noisy_title(clean_title):
                    candidates.append({
                        "title": clean_title,
                        "description": "",
                        "url": f"https://tubitv.com{link}",
                        "matched_term": matched_term,
                        "source": "Tubi DOM",
                    })

    except Exception as exc:
        logger.warning("[SEMANTIC] Scrape failed for '%s': %s", search_text, exc)

    return candidates


def _scrape_tubi(term: str, timeout: int = 4):
    return _fetch_tubi_candidates(_compact_tubi_term(term), term, timeout=timeout)


def _scrape_tubi_title(title: str, timeout: int = 4):
    """Kërkon një titull të plotë (jo version të shkurtuar) në Tubi."""
    return _fetch_tubi_candidates(title, "identified_by_llm", timeout=timeout)


def _scrape_all_terms(terms, per_term_limit=8):
    all_candidates = []
    workers = min(len(terms) or 1, 2)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_scrape_tubi, term): term for term, _ in terms}
        for future in as_completed(futures):
            try:
                results = future.result(timeout=6)
                all_candidates.extend(results[:per_term_limit])
            except Exception as exc:
                logger.warning("[SEMANTIC] Future failed: %s", exc)

    seen = set()
    deduped = []
    for c in all_candidates:
        if c["url"] not in seen:
            seen.add(c["url"])
            deduped.append(c)

    return deduped


def _lexical_score(query: str, cand: dict) -> float:
    q_words = set(re.findall(r"\b[a-z]{3,}\b", (query or "").lower()))
    text = f"{cand.get('title', '')} {cand.get('description', '')} {cand.get('matched_term', '')}".lower()
    c_words = set(re.findall(r"\b[a-z]{3,}\b", text))
    overlap = len(q_words & c_words)
    return round(min(0.99, 0.4 + overlap * 0.12), 3)


# ----------------------------------------------------------------------------
# Identifikimi i filmit me LLM (Groq)
# ----------------------------------------------------------------------------

_LLM_SYSTEM_PROMPT = (
    "You identify movies from vague or partial descriptions, like a film expert "
    "helping someone who forgot the title. Reply with ONLY a JSON object, no "
    "markdown and no explanation, in exactly this shape: "
    '{"titles":[{"title":"Example Title","year":1999}],"keywords":["drama","genius"]}. '
    "List up to 5 real films that best match the description, best match first. "
    "Only include films you are confident exist. Never invent titles. If you are "
    "not sure of any, return an empty titles list. keywords: 2 to 4 short genre or "
    "theme words that describe the request."
)


def _parse_llm_movies(raw: str):
    """Nxjerr titujt dhe fjalët kyçe nga përgjigja JSON e LLM-it."""
    if not raw:
        return None
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    match = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    titles = []
    seen = set()
    for entry in data.get("titles") or []:
        if isinstance(entry, str):
            title, year = entry.strip(), None
        elif isinstance(entry, dict):
            title = str(entry.get("title") or "").strip()
            year = entry.get("year")
        else:
            continue
        key = _norm_title(title)
        if not title or key in seen:
            continue
        seen.add(key)
        titles.append((title, year))

    keywords = [str(k).strip() for k in (data.get("keywords") or []) if str(k).strip()][:4]
    return {"titles": titles, "keywords": keywords}


def _llm_identify_movies(description: str):
    api_key = os.getenv("GROQ_API_KEY", "")
    if not api_key:
        logger.info("[SEMANTIC] GROQ_API_KEY not set, skipping LLM identification.")
        return None

    for model in MOVIE_LLM_MODELS:
        body = {
            "model": model,
            "messages": [
                {"role": "system", "content": _LLM_SYSTEM_PROMPT},
                {"role": "user", "content": description},
            ],
            "temperature": 0.2,
            "max_tokens": 800,
        }
        if "qwen3" in model:
            body["reasoning_effort"] = "none"
        elif "gpt-oss" in model:
            body["reasoning_effort"] = "low"

        req = urllib.request.Request(
            GROQ_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "FalconAI/3.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=MOVIE_LLM_TIMEOUT) as response:
                payload = json.loads(response.read().decode("utf-8"))
            content = (
                payload.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
            )
            parsed = _parse_llm_movies(content)
            if parsed is not None:
                logger.info("[SEMANTIC] LLM '%s' identified: %s", model, parsed["titles"])
                return parsed
            logger.warning("[SEMANTIC] LLM '%s' returned unparseable output.", model)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")[:200]
            logger.warning("[SEMANTIC] LLM '%s' failed (%s): %s", model, exc.code, detail)
            if exc.code in (401, 429):
                return None
        except Exception as exc:
            logger.warning("[SEMANTIC] LLM '%s' error: %s", model, exc)

    return None


def _norm_title(title: str) -> str:
    t = re.sub(r"\(.*?\)", " ", (title or "").lower())
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    return re.sub(r"^(the|a|an) ", "", t)


def _verify_titles_on_tubi(titles):
    """Kontrollon paralelisht cilat tituj gjenden në Tubi. Kthen {titull_i_normalizuar: kandidati}."""
    found = {}
    if not titles:
        return found

    with ThreadPoolExecutor(max_workers=min(len(titles), 4)) as executor:
        futures = {executor.submit(_scrape_tubi_title, title): title for title, _ in titles}
        for future in as_completed(futures):
            wanted = _norm_title(futures[future])
            if not wanted:
                continue
            try:
                candidates = future.result(timeout=8)
            except Exception as exc:
                logger.warning("[SEMANTIC] Tubi verification failed for '%s': %s", futures[future], exc)
                continue
            for cand in candidates:
                cand_norm = _norm_title(cand.get("title"))
                if not cand_norm:
                    continue
                is_match = cand_norm == wanted or (
                    len(wanted) >= 4 and (wanted in cand_norm or cand_norm in wanted)
                )
                if is_match and "/movies/" in (cand.get("url") or ""):
                    found[wanted] = cand
                    break
    return found


class SemanticMovieEngine:
    def __init__(self):
        pass

    def search(self, query: str, top_k: int = 5):
        if not query or not query.strip():
            return {"original_query": query, "results": []}

        llm = _llm_identify_movies(query)
        if llm and llm["titles"]:
            return self._search_via_llm(query, llm, top_k)

        return self._search_via_taxonomy(query, top_k)

    def _search_via_llm(self, query: str, llm: dict, top_k: int):
        titles = llm["titles"][: max(top_k, 1) + 2]
        verified = _verify_titles_on_tubi(titles)

        results = []
        for i, (title, year) in enumerate(titles):
            cand = verified.get(_norm_title(title))
            if cand:
                results.append({
                    "title": cand.get("title") or title,
                    "platform": "Tubi TV",
                    "url": cand["url"],
                    "description": cand.get("description", ""),
                    "match_score": round(0.98 - 0.02 * i, 3),
                    "matched_via_term": "identified_by_llm",
                    "source": cand.get("source", "Tubi"),
                    "verified_on_tubi": True,
                    "playable_in_webview": False,
                    "year": year,
                })
            else:
                results.append({
                    "title": title,
                    "platform": "Identified Title",
                    "url": "",
                    "description": "",
                    "match_score": round(0.8 - 0.03 * i, 3),
                    "matched_via_term": "identified_by_llm",
                    "source": "LLM identification",
                    "verified_on_tubi": False,
                    "playable_in_webview": False,
                    "year": year,
                })

        results.sort(key=lambda r: (not r["verified_on_tubi"], -r["match_score"]))

        response = {
            "original_query": query,
            "concrete_terms_used": llm.get("keywords", []),
            "results": results[:top_k],
        }
        if not any(r["verified_on_tubi"] for r in results[:top_k]):
            response["note"] = (
                "Titles were identified by AI, but no verified Tubi movie URL was found."
            )
        return response

    def _search_via_taxonomy(self, query: str, top_k: int):
        concrete_terms = expand_query_to_search_terms(query, top_k=2)
        candidates = _scrape_all_terms(concrete_terms, per_term_limit=6)

        if not candidates:
            return {
                "original_query": query,
                "concrete_terms_used": [t for t, _ in concrete_terms],
                "results": [],
                "note": "No live Tubi movie candidates found.",
            }

        model = _get_model()
        if model is not None:
            try:
                query_vec = model.encode([query], normalize_embeddings=True)[0]
                corpus_texts = [
                    f"{c['title']}. {c.get('description', '')}".strip()
                    for c in candidates
                ]
                candidate_vecs = model.encode(corpus_texts, normalize_embeddings=True)
                sims = _cosine_sim_matrix(query_vec, candidate_vecs)
                ranked = sorted(
                    zip(candidates, sims), key=lambda pair: float(pair[1]), reverse=True
                )
                results = [
                    {
                        "title": cand["title"],
                        "platform": "Tubi TV",
                        "url": cand["url"],
                        "description": cand.get("description", ""),
                        "match_score": round(float(score), 3),
                        "matched_via_term": cand["matched_term"],
                        "source": cand.get("source", "Tubi"),
                        "playable_in_webview": False,
                    }
                    for cand, score in ranked[:top_k]
                ]
                return {
                    "original_query": query,
                    "concrete_terms_used": [t for t, _ in concrete_terms],
                    "results": results,
                }
            except Exception as exc:
                logger.warning("[SEMANTIC] Embedding scoring failed, using lexical score: %s", exc)

        ranked_lex = sorted(
            ((cand, _lexical_score(query, cand)) for cand in candidates),
            key=lambda pair: pair[1],
            reverse=True,
        )
        results = [
            {
                "title": cand["title"],
                "platform": "Tubi TV",
                "url": cand["url"],
                "description": cand.get("description", ""),
                "match_score": score,
                "matched_via_term": cand["matched_term"],
                "source": cand.get("source", "Tubi"),
                "playable_in_webview": False,
            }
            for cand, score in ranked_lex[:top_k]
        ]
        return {
            "original_query": query,
            "concrete_terms_used": [t for t, _ in concrete_terms],
            "results": results,
        }


if __name__ == "__main__":
    engine = SemanticMovieEngine()
    q = "A mathematical genius works as a janitor at MIT and solves impossible equations on a blackboard"
    res = engine.search(q)
    print(json.dumps(res, indent=2))
