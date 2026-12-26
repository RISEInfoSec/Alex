from scripts import retained_review_dec21 as r
from scripts import retained_dec21 as m
import pytest
from unittest.mock import patch


def test_scope_excludes_ambiguous_exclusions_and_source_format_holds():
    assert r.select_group({"status": "held", "reason": r.QUALITY_HOLD}) == "quality_gate"
    assert r.select_group({"status": "held", "assessment": {"decision": "needs_evidence"}}) == "needs_evidence"
    assert not r.select_group({"status": "held", "reason": m.AMBIGUOUS_REASON, "paid_request_sha256": m.AMBIGUOUS_KEY})
    assert not r.select_group({"status": "held", "assessment": {"decision": "needs_evidence"}, "source_proof": {"status": "held"}})
    assert not r.select_group({"status": "held", "assessment": {"decision": "needs_evidence"}, "reason": "Declared source type requires separate format review: book"})
    assert not r.select_group({"status": "excluded", "reason": r.QUALITY_HOLD})


def test_no_resolver_or_openalex_or_insecure_link():
    for url in ["https://doi.org/10.1/2", "https://api.openalex.org/works/5",
                "https://doi.org./10.1/2", "https://user@journal.org/paper", "http://journal.org/paper"]:
        assert not r.direct_url(url)
    assert r.direct_url("https://journal.org/paper") == "https://journal.org/paper"
    checker = r.EvidenceChecker({"journal.org": "HTTP 403"})
    with patch.object(m.SourceChecker, "fetch", side_effect=AssertionError("network")):
        with pytest.raises(ValueError, match="origin held"):
            checker.fetch("https://journal.org/1")
        with pytest.raises(ValueError, match="no request"):
            checker.fetch("https://doi.org/1")


def test_only_exact_checkpoint_record_metadata_can_establish_link():
    title = "A substantial research paper"
    candidate = {"title": title, "doi": "10.1/abc"}
    exact = {"title": [title], "DOI": "10.1/abc",
             "resource": {"primary": {"URL": "https://publisher.org/article"}}, "type": "journal-article"}
    bad_doi = {**exact, "DOI": "10.1/wrong"}
    bad_title = {**exact, "title": ["Not this paper"]}
    data = {"responses": {"key": {"message": {"items": [exact, bad_doi, bad_title]}}}}
    matches = r.checkpoint_index(data, [{"index": 1}], {1: candidate})
    assert len(matches[1]) == 1 and matches[1][0]["source_url"] == "https://publisher.org/article"
    assert matches[1][0]["record_sha256"] == m.digest(exact)


def test_additional_abstract_must_be_material():
    text = "This paper evaluates an intrusion detection approach. " * 6
    assert not r.material_addition(text, text)
    assert not r.material_addition(text, "  " + text + "  ")
    assert not r.material_addition(text, "unrelated content " * 50)
    assert r.material_addition("", text)
    assert r.material_addition(text, text + "The empirical evaluation uses a documented network security benchmark with measured false positive rates. " * 3)


def test_source_abstract_must_be_identity_matched_and_explicit():
    text = "This research examines network security evaluation across several intrusion detection approaches. " * 5
    row = {"title": "Exact title", "doi": "10.1/abc"}
    page = ('<meta name="citation_title" content="Exact title"><section class="abstract">' + text + '</section>').encode()
    assert r.landing_abstract(page, row).startswith("This research")
    assert not r.landing_abstract(page.replace(b"Exact title", b"Wrong title"), row)
    assert not r.landing_abstract(page.replace(b'class="abstract"', b'class="description"'), row)


def test_fails_unchanged_quality_gate():
    good = {"core_gate": True, "relevance_gate": True, "total_quality_score": 21, "review_threshold": 20}
    assert r.gates(good)
    assert not r.gates({**good, "core_gate": False})
    assert not r.gates({**good, "total_quality_score": 19.99})


def test_paid_payload_is_new_exact_evidence_scope_and_excludes_quarantine():
    row = {"title": "A paper", "abstract": "new evidence"}
    old = {1: {"reason": "quality hold", "record_sha256": "x"}}
    evidence = {1: {"abstract_evidence_sha256": "a"}}
    body = r.new_payload([(1, row)], evidence, old, [])
    assert m.digest(body) != m.digest(m.payload([(1, row)], []))
    with pytest.raises(AssertionError):
        i = m.AMBIGUOUS_INDICES[0]
        r.new_payload([(i, row)], {i: evidence[1]}, {i: old[1]}, [])
