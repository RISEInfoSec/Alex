"""Owner-authorized second pass over exactly 528 retained evidence/quality holds.

No weekly discovery, no old request replay, no format/source-hold release.
Only material additional evidence can lead to a new editorial assessment.
"""
import csv
import gzip
import hashlib
import io
import json
import os
import re
import subprocess
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from scripts import retained_dec21 as m

ROOT = Path.cwd()
OLD = ROOT / "data/retained_assessment_20261221"
OUT = ROOT / "data/retained_review_20261221"
MANIFEST = ROOT / "config/retained_review_20261221.json"
CHECKPOINT = "adc8f06cdaea6af27226cf1abc079ac57dee5071"
TOTAL = 528
QUALITY_HOLD = "Substantively relevant but existing quality/relevance gate needs evidence"
BATCH_SIZE = 40
DOI_HOSTS = {"doi.org", "dx.doi.org", "www.doi.org"}
OPENALEX_HOSTS = {"api.openalex.org", "openalex.org", "www.openalex.org"}


def read(path):
    return json.loads(path.read_text())


def select_group(item):
    if item.get("status") != "held" or item.get("source_proof"):
        return None
    if item.get("reason") == QUALITY_HOLD:
        return "quality_gate"
    if (item.get("assessment", {}).get("decision") == "needs_evidence"
            and not item.get("reason", "").startswith(("Declared source type", "Harvest source type"))):
        return "needs_evidence"
    return None


def verified_workset(candidates):
    manifest = read(MANIFEST)
    assert manifest["source_blob"] == m.BLOB
    assert m.git("hash-object", str(OLD / "summary.json")) == manifest["baseline_summary_sha"]
    assert read(OLD / "summary.json")["assessed"] == m.N
    assert {p.name for p in OLD.glob("batch-*.json")} == {p["name"] for p in manifest["receipts"]}
    old = {}
    selected = []
    for ref in manifest["receipts"]:
        path = OLD / ref["name"]
        assert m.git("hash-object", str(path)) == ref["sha"]
        batch = read(path)
        assert batch["source_blob"] == m.BLOB and batch["publication"]["status"] != "pending"
        for item in batch["records"]:
            i = item["index"]
            assert i not in old and m.digest(candidates[i]) == item["record_sha256"]
            old[i] = item
            group = select_group(item)
            if group:
                selected.append({"index": i, "record_sha256": item["record_sha256"],
                                 "batch": ref["name"], "batch_sha": ref["sha"], "group": group})
    assert set(old) == set(range(1, m.N + 1))
    assert sorted(selected, key=lambda x: x["index"]) == manifest["records"]
    assert Counter(x["group"] for x in selected) == {"quality_gate": 322, "needs_evidence": 206}
    assert not set(m.AMBIGUOUS_INDICES).intersection(x["index"] for x in selected)
    for i in m.AMBIGUOUS_INDICES:
        assert old[i]["status"] == "held" and old[i]["paid_request_sha256"] == m.AMBIGUOUS_KEY
        assert old[i]["reason"] == m.AMBIGUOUS_REASON
    return sorted(selected, key=lambda x: x["index"]), old


def direct_url(url):
    if not isinstance(url, str):
        return ""
    try:
        p = urlsplit(url.strip())
        if (p.scheme == "https" and p.hostname and not p.username and not p.password
                and p.port in (None, 443)
                and p.hostname.lower().rstrip(".") not in DOI_HOSTS | OPENALEX_HOSTS):
            return url.strip()
    except ValueError:
        pass
    return ""


def iter_records(value):
    """Only known retained provider response envelopes, not arbitrary nested links."""
    if isinstance(value, list):
        for x in value:
            yield from iter_records(x)
    elif isinstance(value, dict):
        if "title" in value or "display_name" in value or "metadata" in value:
            yield value
        for name in ("message", "items", "results", "hits", "records", "data"):
            if isinstance(value.get(name), (list, dict)):
                yield from iter_records(value[name])


def metadata_from(raw):
    """Return only explicit record fields; no DOI resolution or inferred URL."""
    if isinstance(raw.get("metadata"), dict):
        md = raw["metadata"]
        title, doi = md.get("title"), md.get("doi") or raw.get("doi")
        typ = md.get("resource_type") or {}
        typ = typ.get("subtype") or typ.get("type") if isinstance(typ, dict) else ""
        links = raw.get("links") or {}
        url = links.get("html") or links.get("self_html")
        # Zenodo's record description is retained source metadata (not full text).
        return ("Zenodo", title, doi, url, md.get("description"), typ)
    if isinstance(raw.get("title"), list) and raw.get("DOI"):
        title = raw["title"][0] if raw["title"] else ""
        resource = raw.get("resource") or {}
        primary = resource.get("primary") or {}
        return ("Crossref", title, raw["DOI"], primary.get("URL"), raw.get("abstract"), raw.get("type"))
    if isinstance(raw.get("primary_location"), dict) and isinstance(raw.get("title"), str):
        # Use a recorded primary landing URL only. No new OpenAlex traffic.
        return ("retained OpenAlex", raw["title"], raw.get("doi"),
                raw["primary_location"].get("landing_page_url"), None, raw.get("type"))
    return None


def checkpoint_index(state, work, candidates):
    by_doi = defaultdict(list)
    by_title = defaultdict(list)
    for ref in work:
        i = ref["index"]
        row = candidates[i]
        doi = m.canonical_doi(row.get("doi", ""))
        if doi:
            by_doi[doi].append(i)
        else:
            by_title[m.norm(row["title"])].append(i)
    matches = defaultdict(list)
    for response_key, value in state["responses"].items():
        for raw in iter_records(value):
            entry = metadata_from(raw)
            if not entry:
                continue
            provider, title, doi, url, abstract, typ = entry
            if not isinstance(title, str) or not title.strip():
                continue
            d = m.canonical_doi(doi or "")
            for i in (by_doi.get(d, []) if d else []) + by_title.get(m.norm(title), []):
                row = candidates[i]
                # A DOI-bearing record must match both DOI and title exactly.
                if m.norm(row["title"]) != m.norm(title):
                    continue
                if m.canonical_doi(row.get("doi", "")) and m.canonical_doi(row["doi"]) != d:
                    continue
                evidence = {"provider": provider, "checkpoint_blob": CHECKPOINT,
                            "response_key": response_key, "record_sha256": m.digest(raw),
                            "title": title, "doi": d, "source_url": direct_url(url),
                            "abstract": clean_abstract(abstract), "declared_type": str(typ or "")}
                if evidence not in matches[i]:
                    matches[i].append(evidence)
    return matches


def clean_abstract(value):
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", BeautifulSoup(value, "html.parser").get_text(" ", strip=True)).strip()


def material_addition(before, after):
    """Do not pay for a cosmetic rephrasing or same retained model input."""
    before = re.sub(r"\s*(?:\[truncated\]|\.\.\.|…)\s*$", "", clean_abstract(before))
    old, new = m.norm(before), m.norm(clean_abstract(after))
    if len(new) < 100 or new == old or m.plain(before, 4000) == m.plain(after, 4000) or m.norm(m.plain(before, 4000))[:3800] == m.norm(m.plain(after, 4000))[:3800]:
        return False
    if len(old) < 100:
        return len(new) >= len(old) + 75
    # Require a meaningful extension of the prior scholarly abstract, not
    # replacement with unrelated text or a keyword-stuffed page description.
    return old in new and len(new) >= len(old) + max(60, int(len(old) * .10))


def landing_abstract(body, row):
    """Only an explicit abstract on an exactly identity-matched HTML record."""
    if not body or body.startswith(b"%PDF"):
        return ""
    soup = BeautifulSoup(body, "html.parser")
    meta = defaultdict(list)
    for tag in soup.find_all("meta"):
        name = (tag.get("name") or tag.get("property") or "").lower()
        meta[name].append(tag.get("content", ""))
    titles = [x for k in ("citation_title", "dc.title", "dcterms.title", "og:title") for x in meta[k]]
    titles += [x.get_text(" ", strip=True) for x in soup.find_all(["h1", "title"])[:8]]
    doi = m.canonical_doi(row.get("doi", ""))
    dois = [m.canonical_doi(x) for k in ("citation_doi", "dc.identifier", "prism.doi") for x in meta[k]]
    if not any(m.norm(x) == m.norm(row["title"]) for x in titles) and not (doi and doi in dois):
        return ""
    values = [clean_abstract(x) for k in ("citation_abstract", "dc.abstract", "dcterms.abstract") for x in meta[k]]
    # Explicitly marked abstract, not arbitrary content or page description.
    for tag in soup.select("blockquote.abstract, section.abstract, div.abstract, [id='abstract'], [id='Abstract'], [role='doc-abstract']"):
        if tag.name in ("div", "section", "blockquote"):
            value = clean_abstract(str(tag))
            values.append(re.sub(r"^abstract\s*[:—–-]?\s*", "", value, flags=re.I))
    return max((x for x in values if 100 <= len(x) <= 16000), key=len, default="")


class EvidenceChecker(m.SourceChecker):
    def __init__(self, holds):
        super().__init__(holds)
        self.local = threading.local()

    def fetch(self, url, *args, **kwargs):
        host = urlsplit(url).hostname or ""
        if host.lower().rstrip(".") in DOI_HOSTS | OPENALEX_HOSTS:
            raise ValueError("Held DOI resolver or OpenAlex origin; no request")
        if host.lower().rstrip(".") in self.holds:
            raise ValueError("origin held: " + self.holds[host.lower().rstrip(".")])
        reply = super().fetch(url, *args, **kwargs)
        self.local.body = reply[2]
        return reply

    def inspect(self, row, evidence):
        # Preserve explicit original links when directly usable. An independently
        # retained primary publisher URL is not a request to the held DOI resolver.
        original = m.key_url(row)
        url = direct_url(original)
        ranked = sorted(evidence, key=lambda e: (
            e["provider"] != row.get("discovery_source"),
            e["provider"] == "retained OpenAlex", e["source_url"], e["record_sha256"]))
        if not url:
            url = next((e["source_url"] for e in ranked if e["source_url"]), "")
        if not url:
            return {"status": "held", "reason": "No independently retained direct paper URL; DOI resolver/source hold not bypassed",
                    "original_url": original, "retained_metadata": ranked}
        # Retained evidence of non-paper type forbids paper-route release.
        for entry in ranked:
            if entry["declared_type"] and m.paper_route_hold({"discovery_resource_type": entry["declared_type"]}):
                return {"status": "held", "reason": "Retained provider type requires separate format review: " + entry["declared_type"],
                        "original_url": original, "retained_metadata": ranked}
        self.local.body = b""
        proof = self.check({**row, "source_url": url})
        if proof["status"] != "verified":
            return {"status": "held", "reason": proof["reason"], "source_proof": proof,
                    "original_url": original, "retained_metadata": ranked}
        # Do not follow redirects to OpenAlex, a held origin or a DOI resolver.
        # SourceChecker enforces origin holds and rejects OpenAlex before send.
        landing = landing_abstract(self.local.body, row)
        options = [("verified source abstract", landing, proof["body_sha256"])]
        for entry in ranked:
            options.append((entry["provider"] + " retained abstract", entry["abstract"], entry["record_sha256"]))
        fresh = [x for x in options if material_addition(row.get("abstract"), x[1])]
        if not fresh:
            return {"status": "held", "reason": "Identity verified; no materially additional scholarly abstract over prior evidence",
                    "source_proof": proof, "original_url": original, "retained_metadata": ranked}
        source, abstract, sha = max(fresh, key=lambda x: len(m.norm(x[1])))
        return {"status": "additional_evidence", "source_proof": proof, "original_url": original,
                "retained_metadata": ranked, "abstract_source": source, "abstract_evidence_sha256": sha,
                "additional_abstract": abstract}


def new_payload(group, evidence, originals, examples, repair_of=None):
    body = m.payload(group, examples)
    body["input"][0]["content"][0]["text"] += (
        " This is a separate owner-authorized evidence reassessment. Consider the original hold and"
        " the materially additional identity-matched scholarly abstract; do not treat a prior"
        " judgment as evidence, change the quality gate, or waive any source restriction.")
    raw = json.loads(body["input"][1]["content"][0]["text"])
    raw["authorization_scope"] = "Dec21 retained 528 evidence review"
    for candidate in raw["candidates"]:
        i = candidate["index"]
        candidate["original_hold_reason"] = originals[i]["reason"]
        candidate["original_record_sha256"] = originals[i]["record_sha256"]
        candidate["additional_evidence_sha256"] = evidence[i]["abstract_evidence_sha256"]
    if repair_of:
        raw["reconciliation_of_request_sha256"] = repair_of
        body["input"][0]["content"][0]["text"] += " Return exactly one record with the supplied index; reconcile an identified completed response only."
    body["input"][1]["content"][0]["text"] = json.dumps(raw, ensure_ascii=False)
    assert m.digest(body) != m.AMBIGUOUS_KEY
    assert not {i for i, _ in group}.intersection(m.AMBIGUOUS_INDICES)
    return body


def resolve(work, ledger_root):
    """Same exact-response ledger; no retry of unknown paid outcomes."""
    if not work:
        return {}, []
    replies, pending, proofs = m.reconcile_requests(work, ledger_root)
    if pending:
        if not os.getenv("OPENAI_API_KEY"):
            raise RuntimeError("Missing OpenAI credential")
        ledger = m.Ledger(ledger_root, [m.digest(b) for _, b in pending],
                         publish=lambda: m.commit([ledger_root], "Checkpoint 528 review paid evidence"))
        failed = True
        try:
            # Serial sends keep evidence boundaries simple. Reserve all first.
            for group, body in pending:
                partial, proof = ledger.perform(body, lambda: m.classify._send_openai(body, {
                    "Authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
                    "Content-Type": "application/json"}), lambda r: m.partial_assessment(r, [i for i, _ in group]))
                replies.update(partial)
                proofs.append({"request_sha256": m.digest(body), "prior_status": "newly_received", **proof})
            failed = False
        finally:
            ledger.finish(failed=failed)
            print("PAID_USAGE", json.dumps(m.classify._TOKEN_USAGE), flush=True)
    return replies, proofs


def gates(q):
    return q["core_gate"] and q["relevance_gate"] and q["total_quality_score"] >= q["review_threshold"]


def target_row(row, item, judgment, weights):
    target = {k: v for k, v in row.items() if k in (
        "title", "authors", "affiliations", "year", "venue", "doi", "abstract", "source_url",
        "discovery_source", "discovery_resource_type", "discovery_resource_subtype",
        "citation_count", "reference_count", "publication_date", "publication_date_source",
        "publication_date_status", "publication_date_basis")}
    proof = item["evidence"]["source_proof"]
    target["abstract"] = m.plain(row["abstract"], 16000)
    target.update(source_url=proof["url"], verified_public_link=proof["url"],
                  venue=row.get("venue") or ("Zenodo" if row["discovery_source"] == "Zenodo" else
                                            "arXiv" if row["discovery_source"] == "arXiv" else ""),
                  retrieved_at=datetime.now(timezone.utc).date().isoformat(),
                  Category=judgment["Category"], Investigation_Type=judgment["Investigation_Type"],
                  OSINT_Source_Types="; ".join(judgment["OSINT_Source_Types"]),
                  total_quality_score=item["quality"]["total_quality_score"],
                  Seminal_Flag="TRUE" if m.safe_float(row["citation_count"]) >= weights["seminal_citation_threshold"] else "FALSE",
                  inclusion_path="owner_authorized_retained_assessment",
                  review_candidate_id="retained-20261221-" + str(item["index"]),
                  review_content_sha256=item["record_sha256"])
    return target


def strict_live(added):
    proof = m.verify_deployed(added)
    head = m.git("rev-parse", "HEAD")
    for _ in range(40):
        response = m.requests.get("https://alex.riseinfosec.org/data/papers.json",
                                  params={"retained_review": head}, headers={"Cache-Control": "no-cache"}, timeout=30)
        response.raise_for_status()
        live = response.json()
        if all(any(m.norm(p["title"]) == m.norm(r["title"]) and p.get("link") == r["verified_public_link"]
                   and p.get("category") == r["Category"] for p in live) for r in added):
            run_json = subprocess.check_output(["gh", "run", "list", "--workflow", "pages.yml", "--branch", "main",
                                                "--limit", "30", "--json", "databaseId,headSha,status,conclusion,url"], text=True)
            success = next((r for r in json.loads(run_json) if r["headSha"] == head and
                            r["status"] == "completed" and r["conclusion"] == "success"), None)
            if success:
                return {**proof, "public_count": len(live), "exact_title_link_category_verified": len(added),
                        "pages_run": success["url"], "head_sha": head}
        time.sleep(10)
    raise RuntimeError("Exact live title/link/category or Pages workflow success not verified")


def main():
    csv.field_size_limit(100000000)
    candidates = dict(m.load_candidates())
    work, old = verified_workset(candidates)
    weights = m.read_config("quality_weights.json")
    registry = m.read_config("query_registry.json")
    whitelist = m.read_config("venue_whitelist.json")["high_trust"]
    config_holds = {m.canonical_doi(r["doi"]) for r in m.load_holds(ROOT / "config/corpus_metadata_holds.json")}
    excluded = m.load_keys(ROOT / "config/corpus_exclusions.json")
    feedback = m.read_config("editorial_relevance_feedback.json")["audit_examples"]
    examples = [{"title": m.plain(r["title"], 200), "decision": label, "rationale": m.plain(r.get("audit_reason"), 220)}
                for label in ("keep", "remove") for r in [x for x in feedback if x.get("human_decision") == label][:6]]
    OUT.mkdir(parents=True, exist_ok=True)
    holds_path = OUT / "origin-holds.json"
    holds = read(OLD / "origin-holds.json")
    if holds_path.exists():
        holds.update(read(holds_path))
    checker = EvidenceChecker(holds)
    b = subprocess.check_output(["git", "show", CHECKPOINT])
    assert hashlib.sha1(b"blob " + str(len(b)).encode() + b"\0" + b).hexdigest() == CHECKPOINT
    state = json.loads(gzip.decompress(b))
    metadata = checkpoint_index(state, work, candidates)
    del state, b
    work_ids = {r["index"] for r in work}
    results = {}
    for p in sorted(OUT.glob("batch-*.json")):
        receipt = read(p)
        assert receipt["source_blob"] == m.BLOB and receipt["publication"]["status"] != "pending", "Prior publication requires live reconciliation"
        for r in receipt["records"]:
            assert r["index"] in work_ids and r["index"] not in results and r["record_sha256"] == old[r["index"]]["record_sha256"]
            results[r["index"]] = r
    ledger_root = OUT / "paid"
    native_run = os.environ.get("GITHUB_RUN_ID", "retained-review")
    for start in range(0, TOTAL, BATCH_SIZE):
        batch = work[start:start + BATCH_SIZE]
        ids = [r["index"] for r in batch]
        if set(ids) <= results.keys():
            continue
        assert not set(ids) & results.keys(), "Partial receipt cannot be replayed"
        name = str(start // BATCH_SIZE + 1).zfill(3)
        path = OUT / ("batch-" + name + ".json")
        evidence_path = OUT / ("evidence-" + name + ".json")
        existing = m.rows(m.CSV)
        known = m.public_keys(existing)
        decisions = {}
        for ref in batch:
            i = ref["index"]
            row = candidates[i]
            record = {"index": i, "title": row["title"], "doi": row["doi"], "record_sha256": ref["record_sha256"],
                      "original_receipt": ref["batch"], "original_hold_group": ref["group"], "original_reason": old[i]["reason"],
                      "original_quality": old[i]["quality"], "quality": m.score(row, weights, registry, whitelist)}
            keys = m.identity(row)
            reason = m.paper_route_hold(row)
            if keys & excluded:
                record.update(status="excluded", reason="Existing explicit editorial exclusion")
            elif keys & known:
                record.update(status="duplicate", reason="Already in accepted corpus")
            elif m.canonical_doi(row["doi"]) in config_holds:
                record.update(status="held", reason="Existing metadata hold")
            elif m.canonical_doi(row["doi"]) == "10.5281/zenodo.21127313":
                record.update(status="held", reason="Known unresolved discovery provider evidence")
            elif reason:
                record.update(status="held", reason=reason)
            elif not all(str(row.get(k) or "").strip() for k in ("title", "authors", "year")) or len(row["title"]) > 500:
                record.update(status="held", reason="Essential bibliographic identity unresolved")
            decisions[i] = record
        if evidence_path.exists():
            evidence_receipt = read(evidence_path)
            assert evidence_receipt["source_blob"] == m.BLOB
            assert evidence_receipt["identities"] == {str(i): old[i]["record_sha256"] for i in ids}
            evidence = {int(k): v for k, v in evidence_receipt["evidence"].items()}
            # No newly introduced or missing evidence on resume.
            assert set(evidence) == set(evidence_receipt["evidence_ids"])
        else:
            need = [i for i in ids if "status" not in decisions[i]]
            with ThreadPoolExecutor(max_workers=8) as pool:
                evidence = dict(zip(need, pool.map(lambda i: checker.inspect(candidates[i], metadata.get(i, [])), need)))
            m.atomic(evidence_path, {"source_blob": m.BLOB, "checkpoint_blob": CHECKPOINT,
                                    "identities": {str(i): old[i]["record_sha256"] for i in ids},
                                    "evidence_ids": sorted(evidence), "evidence": evidence, "created_at": m.utc()})
            m.atomic(holds_path, checker.holds)
            m.commit([evidence_path, holds_path], "Retain exact 528 review source evidence " + name)
        assess = []
        for i in ids:
            item = decisions[i]
            if "status" in item:
                continue
            ev = evidence.get(i)
            if ev is None:
                raise RuntimeError("Pre-paid checkpoint has no evidence for candidate " + str(i))
            item["evidence"] = ev
            if ev["status"] != "additional_evidence":
                item.update(status="held", reason=ev["reason"])
                continue
            row = {**candidates[i], "abstract": ev["additional_abstract"], "source_url": ev["source_proof"]["url"]}
            if m.identity(row) & excluded:
                item.update(status="excluded", reason="Existing editorial exclusion on verified direct source")
                continue
            if m.identity(row) & known:
                item.update(status="duplicate", reason="Verified direct source already in corpus")
                continue
            item["quality"] = m.score(row, weights, registry, whitelist)
            # Still below gate: no new paid call can authorize release.
            if not gates(item["quality"]):
                item.update(status="held", reason="Additional abstract obtained; unchanged quality/relevance gate still fails")
                continue
            assess.append((i, row))
        bodies = [(g, new_payload(g, evidence, old, examples)) for g in [assess[j:j+4] for j in range(0, len(assess), 4)]]
        replies, reconciliation = resolve(bodies, ledger_root)
        repairs = [([pair], new_payload([pair], evidence, old, examples, repair_of=m.digest(body)))
                   for group, body in bodies for pair in group if pair[0] not in replies]
        more, proofs = resolve(repairs, ledger_root)
        replies.update(more)
        reconciliation.extend(proofs)
        added = []
        for i, row in assess:
            item = decisions[i]
            j = replies.get(i)
            if not j:
                item.update(status="held", reason="Completed paid response did not uniquely identify candidate after exact reconciliation")
            else:
                item["assessment"] = j
                if j["decision"] in ("irrelevant", "nonresearch"):
                    item.update(status=j["decision"], reason=j["reason"])
                elif j["decision"] != "eligible":
                    item.update(status="held", reason=j["reason"])
                elif m.identity(row) & known:
                    item.update(status="duplicate", reason="Duplicate qualifying record in batch")
                else:
                    target = target_row(row, item, j, weights)
                    if not target["venue"]:
                        item.update(status="held", reason="Publication venue/source identity unresolved")
                    else:
                        added.append(target)
                        known.update(m.identity(row))
                        item.update(status="eligible", reason=j["reason"])
        records = [decisions[i] for i in ids]
        receipt = {"source_blob": m.BLOB, "total_workset": TOTAL, "created_at": m.utc(),
                   "authorization": "Owner authorized exactly 528 Dec 21 quality/evidence holds for reassessment; weekly discovery unchanged",
                   "records": records, "paid_reconciliation": reconciliation,
                   "counts": dict(Counter(r["status"] for r in records)), "publication": {"status": "pending" if added else "no_eligible_additions"}}
        if added:
            prior_public = read(ROOT / "data/papers.json")
            m.write_csv(m.CSV, existing, added)
            os.environ["GITHUB_RUN_ID"] = native_run + "-review-" + name
            m.publish.run(record_collection=True)
            public = read(ROOT / "data/papers.json")
            keys = m.public_keys(public)
            assert all(m.identity(r) & keys for r in prior_public)
            assert len(public) == len(prior_public) + len(added)
            assert all(any(m.norm(p["title"]) == m.norm(r["title"]) and p.get("link") == r["verified_public_link"]
                           and p.get("category") == r["Category"] for p in public) for r in added)
            subprocess.run(["python", "scripts/stage_site.py"], check=True)
            m.atomic(path, receipt)
            m.commit([OUT, m.CSV, "data/papers.json", "data/osint_cyber_papers.csv", "data/collection_status.json",
                      "research", "sitemap.xml"], "Publish qualifying 528 review batch " + name)
            receipt["publication"] = strict_live(added)
            for item in records:
                if item["status"] == "eligible":
                    item["status"] = "published"
            receipt["counts"] = dict(Counter(r["status"] for r in records))
        m.atomic(path, receipt)
        results.update({r["index"]: r for r in records})
        summary = {"source_blob": m.BLOB, "total": TOTAL, "assessed": len(results), "remaining": TOTAL - len(results),
                   "counts": dict(Counter(r["status"] for r in results.values())),
                   "held_reasons": dict(Counter(r["reason"] for r in results.values() if r["status"] == "held")),
                   "new_model_assessments": sum("assessment" in r for r in results.values()),
                   "updated_at": m.utc()}
        m.atomic(OUT / "summary.json", summary)
        m.commit([OUT], "Record verified 528 review batch " + name)
        print("BATCH", json.dumps({k:v for k,v in summary.items() if k != "held_reasons"}), flush=True)
    assert set(results) == work_ids
    print("COMPLETE", json.dumps(read(OUT / "summary.json")), flush=True)


if __name__ == "__main__":
    main()
