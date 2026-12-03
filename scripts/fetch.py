#!/usr/bin/env python3
"""Dergilerde yeni çıkan (online-first / in press dahil) makaleleri bulur.

CrossRef'ten DOI kayıt tarihine göre yeni makaleleri çeker, daha önce
görülenleri (data/articles.json) eler, özeti eksik olanları PubMed ve
OpenAlex'ten tamamlar ve sonucu data/pending.json dosyasına yazar.
Sadece standart kütüphane kullanır.
"""
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
# İletişim adresi isteğe bağlı: bulut ortamında CONTACT_EMAIL tanımlanırsa CrossRef/OpenAlex'e bildirilir.
# Depoda kişisel adres tutulmaz.
MAILTO = os.environ.get("CONTACT_EMAIL", "").strip()
UA = f"dergi-takip/1.0 (mailto:{MAILTO})" if MAILTO else "dergi-takip/1.0"
POLITE = {"mailto": MAILTO} if MAILTO else {}
FIRST_RUN_DAYS = 7
OVERLAP_DAYS = 3
FULL_ABSTRACT = 300      # bundan kısa özetler "eksik" sayılır
RECHECK_DAYS = 14        # eksik özetler bu kadar gün her çalışmada yeniden aranır
RECHECK_MAX = 60         # bir çalışmada en fazla bu kadar eski makale yeniden aranır (en eskiler önce)
ENRICH_BUDGET = 10 * 60  # özet tamamlama kaynaklarına ayrılan toplam süre (saniye)
SOURCE_MAX_FAILS = 3     # bir kaynak art arda bu kadar hata verirse o çalışmada bırakılır

# Özet kaynakları (PubMed, OpenAlex, Europe PMC, Cambridge) isteğe bağlıdır: biri çökerse ya da
# süre biterse tarama yine tamamlanır, eksik kalan özetler ertesi gün yeniden aranır.
enrich_deadline = None
source_fails = {}


def source_ok(name):
    if enrich_deadline is not None and time.monotonic() > enrich_deadline:
        return False
    return source_fails.get(name, 0) < SOURCE_MAX_FAILS


def source_result(name, error=None):
    if error is None:
        source_fails[name] = 0
        return
    source_fails[name] = source_fails.get(name, 0) + 1
    note = " Bu çalışmada bırakılıyor." if source_fails[name] >= SOURCE_MAX_FAILS else ""
    print(f"  {name} hatası: {error}.{note}", file=sys.stderr)

SKIP_TITLE = re.compile(
    r"^\s*(corrigendum|erratum|correction|errors? in\b|incorrect|missing\b|"
    r"retraction|retracted|expression of concern|notice of|withdrawn|"
    r"editorial board|issue information|table of contents|cover\b|"
    r"guide for authors|welcome letter|masthead|contents\b|in this issue|subscribers? page|"
    r"front matter|back matter|author index|reviewer acknowledg|subscribers['’]? page|"
    r"title page for abstracts|information for (readers|authors)|board of directors|"
    r"(\d{4} )?calendar of events|[A-Z]{1,3}\d+\.\s)",
    re.I,
)


def is_congress_abstract(title):
    """Kongre bildirileri: 'ID# 2181425 ...', 'OP001 ...' ya da tamamı büyük harfle yazılmış başlıklar."""
    letters = [c for c in title if c.isalpha()]
    if re.match(r"^\s*ID#\s*\d+", title):
        return True
    # Dergi duyuruları (başlığın herhangi bir yerinde)
    if re.search(r"\b(board of directors|calendar of events|editorial board)\b", title, re.I):
        return True
    # Bildiri kodu ile başlayanlar: "OP001 …", "P123 …", "PS-045: …"
    if re.match(r"^\s*[A-Z]{1,4}-?\d{3,4}[.:]?\s", title):
        return True
    return len(letters) > 15 and sum(c.isupper() for c in letters) / len(letters) > 0.85


def get(url, retries=3, timeout=60):
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            if attempt == retries - 1:
                raise
            print(f"  tekrar deneniyor ({e})", file=sys.stderr)
            time.sleep(3 * (attempt + 1))


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    text = re.sub(r"^\s*(abstract|summary)\s*", "", text, flags=re.I)
    return re.sub(r"\s+", " ", text).strip()


def load_json(path, default):
    return json.loads(path.read_text("utf-8")) if path.exists() else default


def crossref(journal, since):
    filt = ",".join([f"issn:{i}" for i in journal["issn"]] + [f"from-created-date:{since}"])
    items, cursor = [], "*"
    while True:
        q = urllib.parse.urlencode({
            "filter": filt, "rows": 200, "cursor": cursor, **POLITE,
            "select": "DOI,title,author,created,abstract,type",
        })
        msg = json.loads(get(f"https://api.crossref.org/works?{q}"))["message"]
        items += msg["items"]
        if len(msg["items"]) < 200:
            return items
        cursor = msg["next-cursor"]


def authors(item):
    names = []
    for a in item.get("author", []):
        n = " ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name", "")
        if n:
            names.append(n)
    if len(names) > 3:
        return ", ".join(names[:3]) + " ve ark."
    return ", ".join(names)


def quick(url):
    """Özet kaynakları için kısa zaman aşımı ve tek tekrar."""
    return get(url, retries=2, timeout=20)


def pubmed_abstracts(dois):
    """DOI -> (özet, pmid)"""
    found = {}
    for i in range(0, len(dois), 40):
        if not source_ok("PubMed"):
            break
        chunk = dois[i:i + 40]
        try:
            term = " OR ".join(f'"{d}"[doi]' for d in chunk)
            q = urllib.parse.urlencode({"db": "pubmed", "term": term, "retmax": 200, "retmode": "json"})
            ids = json.loads(quick(f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi?{q}"))["esearchresult"]["idlist"]
            time.sleep(0.4)
            if ids:
                q = urllib.parse.urlencode({"db": "pubmed", "id": ",".join(ids), "retmode": "xml"})
                root = ET.fromstring(quick(f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?{q}"))
                time.sleep(0.4)
                for art in root.iter("PubmedArticle"):
                    doi = next((x.text for x in art.iter("ArticleId") if x.get("IdType") == "doi" and x.text), None)
                    parts = []
                    for a in art.iter("AbstractText"):
                        txt = "".join(a.itertext()).strip()
                        label = a.get("Label")
                        parts.append(f"{label}: {txt}" if label else txt)
                    pmid = art.findtext(".//PMID")
                    if doi:
                        found[doi.lower()] = (" ".join(parts).strip(), pmid)
            source_result("PubMed")
        except Exception as e:
            source_result("PubMed", e)
    return found


def openalex_abstracts(dois):
    found = {}
    for i in range(0, len(dois), 40):
        if not source_ok("OpenAlex"):
            break
        chunk = dois[i:i + 40]
        try:
            q = urllib.parse.urlencode({
                "filter": "doi:" + "|".join(chunk), "per-page": 50,
                "select": "doi,abstract_inverted_index", **POLITE,
            })
            for w in json.loads(quick(f"https://api.openalex.org/works?{q}")).get("results", []):
                inv = w.get("abstract_inverted_index")
                if not inv or not w.get("doi"):
                    continue
                words = sorted((p, word) for word, ps in inv.items() for p in ps)
                found[w["doi"].replace("https://doi.org/", "").lower()] = " ".join(x for _, x in words)
            source_result("OpenAlex")
        except Exception as e:
            source_result("OpenAlex", e)
    return found


def europepmc_abstracts(dois):
    """Tek istekte 20 DOI sorulur."""
    found = {}
    for i in range(0, len(dois), 20):
        if not source_ok("Europe PMC"):
            break
        chunk = dois[i:i + 20]
        try:
            q = urllib.parse.urlencode({"query": " OR ".join(f'DOI:"{d}"' for d in chunk),
                                        "format": "json", "resultType": "core", "pageSize": 100})
            for r in json.loads(quick(f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?{q}"))["resultList"]["result"]:
                if r.get("doi") and r.get("abstractText"):
                    found[r["doi"].lower()] = clean(r["abstractText"])
            source_result("Europe PMC")
        except Exception as e:
            source_result("Europe PMC", e)
        time.sleep(0.3)
    return found


def cambridge_abstracts(dois):
    """Cambridge sayfaları özeti citation_abstract etiketinde verir (diğer yayıncılar bot erişimini engelliyor)."""
    found = {}
    for d in dois:
        if not d.startswith("10.1017/") and not d.startswith("10.1192/"):
            continue
        if not source_ok("Cambridge"):
            break
        try:
            page = quick(f"https://doi.org/{d}").decode("utf-8", "ignore")
            m = re.search(r'<meta[^>]+name="citation_abstract"[^>]+content="([^"]*)"', page, re.I)
            if m:
                found[d] = clean(m.group(1))
            source_result("Cambridge")
        except Exception as e:
            source_result("Cambridge", e)
        time.sleep(0.5)
    return found


def looks_intro(text):
    """Gerçek özet değil de makalenin giriş paragrafı mı? (Letter'larda OpenAlex/PubMed bunu verir.)"""
    has_refs = re.search(r"\[\d+(?:\s*[,–-]\s*\d+)*\]", text)
    has_sections = re.search(r"\b(results?|conclusions?|findings|methods?)\s*:", text, re.I)
    return bool(has_refs) and not has_sections


def is_complete(text):
    return len(text or "") >= FULL_ABSTRACT and not looks_intro(text)


def find_abstracts(items):
    """items: [{doi, abstract}] — eksik özetleri sırayla diğer kaynaklarda arar.
    Gerçek özet, giriş paragrafına tercih edilir; aynı türdeyse uzun olan tutulur."""
    def need():
        return [a["doi"] for a in items if not is_complete(a.get("abstract") or "")]

    def take(found):
        for a in items:
            ab, cur = found.get(a["doi"]) or "", a.get("abstract") or ""
            if (is_complete(ab), len(ab)) > (is_complete(cur), len(cur)):
                a["abstract"] = ab

    if need():
        try:
            pm = pubmed_abstracts(need())
            for a in items:
                if a["doi"] in pm:
                    a["pmid"] = pm[a["doi"]][1]
            take({d: v[0] for d, v in pm.items()})
        except Exception as e:
            print(f"PubMed hatası: {e}", file=sys.stderr)
    for source, fn in (("Europe PMC", europepmc_abstracts), ("OpenAlex", openalex_abstracts), ("Cambridge", cambridge_abstracts)):
        if not need():
            break
        try:
            take(fn(need()))
        except Exception as e:
            print(f"{source} hatası: {e}", file=sys.stderr)


def main():
    journals = load_json(ROOT / "journals.json", [])
    articles = load_json(DATA / "articles.json", [])
    state = load_json(DATA / "state.json", {})
    seen = {a["doi"].lower() for a in articles}
    today = dt.date.today()

    new = []
    for j in journals:
        last = state.get("last_run", {}).get(j["id"])
        if last:
            since = dt.date.fromisoformat(last) - dt.timedelta(days=OVERLAP_DAYS)
        else:
            since = today - dt.timedelta(days=FIRST_RUN_DAYS)
        try:
            items = crossref(j, since.isoformat())
        except Exception as e:
            print(f"HATA {j['name']}: {e}", file=sys.stderr)
            continue
        count = 0
        for it in items:
            doi = it["DOI"].lower()
            title = clean((it.get("title") or [""])[0])
            if doi in seen or not title or SKIP_TITLE.match(title) or title.lower() == j["name"].lower():
                continue
            if is_congress_abstract(title):
                continue
            if j.get("title_filter") and not re.search(j["title_filter"], title, re.I):
                continue
            if it.get("type") not in ("journal-article", None):
                continue
            seen.add(doi)
            parts = it["created"]["date-parts"][0]
            new.append({
                "doi": doi,
                "journal": j["id"],
                "title": title,
                "authors": authors(it),
                "online": "-".join(f"{p:02d}" for p in parts),
                "abstract": clean(it.get("abstract")),
            })
            count += 1
        state.setdefault("last_run", {})[j["id"]] = today.isoformat()
        print(f"{j['name']}: {count} yeni")
        time.sleep(1)

    global enrich_deadline
    enrich_deadline = time.monotonic() + ENRICH_BUDGET
    find_abstracts(new)

    # Özeti eksik kalan eski makaleler: özet sonradan PubMed vb. kaynaklara düşebilir
    recheck = load_json(DATA / "recheck.json", {})
    by_doi = {a["doi"]: a for a in articles}
    cutoff = (today - dt.timedelta(days=RECHECK_DAYS)).isoformat()
    recheck = {d: r for d, r in recheck.items() if d in by_doi and r["since"] >= cutoff}
    oldest = sorted(recheck, key=lambda d: recheck[d]["since"])[:RECHECK_MAX]
    old = [{"doi": d, "abstract": ""} for d in oldest]
    updated = []
    if old:
        find_abstracts(old)
        for o in old:
            r = recheck[o["doi"]]
            if is_complete(o["abstract"]):
                a = by_doi[o["doi"]]
                updated.append({k: a[k] for k in ("doi", "journal", "title", "authors", "online") if k in a}
                               | {"abstract": o["abstract"], "update": True, **({"pmid": o["pmid"]} if o.get("pmid") else {})})
                del recheck[o["doi"]]
    for a in new:
        if not is_complete(a["abstract"]):
            recheck[a["doi"]] = {"since": today.isoformat(), "len": len(a["abstract"])}

    # Önceki çalışmadan kalıp özetlenmemiş olanlar da korunur
    pending = load_json(DATA / "pending.json", [])
    pending_dois = {p["doi"] for p in pending}
    pending += [a for a in new + updated if a["doi"] not in pending_dois]
    (DATA / "pending.json").write_text(json.dumps(pending, ensure_ascii=False, indent=1), "utf-8")
    (DATA / "recheck.json").write_text(json.dumps(recheck, indent=1), "utf-8")
    (DATA / "state.json").write_text(json.dumps(state, indent=1), "utf-8")
    if time.monotonic() > enrich_deadline:
        print("Not: özet tamamlama süresi doldu; kalan makaleler yarın yeniden aranacak.")
    skipped = [n for n, c in source_fails.items() if c >= SOURCE_MAX_FAILS]
    if skipped:
        print("Not: bu çalışmada hata veren kaynaklar atlandı: " + ", ".join(skipped))
    full = sum(1 for a in new if is_complete(a["abstract"]))
    print(f"Toplam {len(new)} yeni makale ({full} tanesinin tam özeti var).")
    print(f"Sonradan özeti bulunan eski makale: {len(updated)}. Özeti hâlâ beklenen: {len(recheck)}.")
    print(f"Özet yazılacak toplam: {len(pending)} (\"update\": true olanlar mevcut özetin yerine yazılacak)")


if __name__ == "__main__":
    main()
