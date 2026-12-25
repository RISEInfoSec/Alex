import json
from scripts import retained_dec21 as m
import pytest

def test_no_invented_result():
    row={"index":1,"decision":"eligible","reason":"Substantive methods contribution",
         "Category":"OSINT Methodology","Investigation_Type":"Other","OSINT_Source_Types":[]}
    response={"id":"resp_test","status":"completed","output_text":json.dumps({"records":[row]})}
    assert m.validate(response,[1])[1]==row
    with pytest.raises(ValueError):m.validate(response,[2])
    response["status"]="incomplete"
    with pytest.raises(ValueError):m.validate(response,[1])

def test_source_identity():
    assert m.key_url({"doi":"10.5281/zenodo.1234","source_url":""})=="https://doi.org/10.5281/zenodo.1234"
    assert m.key_url({"doi":"","source_url":""})==""
    checker=m.SourceChecker()
    with pytest.raises(ValueError, match="OpenAlex"): checker.safe_host("https://api.openalex.org/works")
    with pytest.raises(ValueError): checker.safe_host("https://user:password@example.com/")
    assert m.norm("Cyber-Security &amp; OSINT")=="cybersecurityosint"

def test_preserve_prior_csv(tmp_path):
    p=tmp_path/"corpus.csv";p.write_text("title,year,doi\nExisting,2026,10.1/old\n")
    m.write_csv(p,m.rows(p),[{"title":"New","year":"2026","doi":"10.1/new","Category":"Cybercrime & Fraud"}])
    assert m.rows(p)==[{"title":"Existing","year":"2026","doi":"10.1/old","Category":""},
                        {"title":"New","year":"2026","doi":"10.1/new","Category":"Cybercrime & Fraud"}]

def test_provider_hold_no_network(monkeypatch):
    checker=m.SourceChecker({"example.com":"HTTP 429"})
    monkeypatch.setattr(checker,"safe_host", lambda url:"example.com")
    monkeypatch.setattr(checker,"_send",lambda *a:pytest.fail("provider hold bypass"))
    result=checker.check({"source_url":"https://example.com/paper","title":"paper","doi":""})
    assert result["status"]=="held" and "origin held" in result["reason"]
