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

def test_partial_assessment_preserves_usable_record_and_identifies_omission():
    row={"index":1,"decision":"eligible","reason":"Substantive methods contribution",
         "Category":"OSINT Methodology","Investigation_Type":"Other","OSINT_Source_Types":[]}
    response={"id":"resp_test","status":"completed","output_text":json.dumps({"records":[row,{**row,"index":2},{**row,"index":2},{**row,"index":99}]})}
    replies,proof=m.partial_assessment(response,[1,2,3])
    assert list(replies)==[1]
    assert proof["unresolved_indices"]==[2,3] and proof["duplicate_indices"]==[2]
    assert proof["unexpected_indices"]==[99]

def test_reconcile_received_held_entry_does_not_resend(tmp_path):
    row={"index":1,"decision":"eligible","reason":"Substantive methods contribution",
         "Category":"OSINT Methodology","Investigation_Type":"Other","OSINT_Source_Types":[]}
    response={"id":"resp_test","status":"completed","output_text":json.dumps({"records":[row]})}
    body={"test":True}; key=m.digest(body)
    p=tmp_path/"data/classification_request_ledger.json";p.parent.mkdir()
    entry={"status":"held","response":response,"response_sha256":m.digest(response)}
    p.write_text(json.dumps({"entries":{key:entry}}))
    original=p.read_bytes()
    replies,pending,proofs=m.reconcile_requests([([(1,{}),(2,{})],body)],tmp_path)
    assert replies[1]==row and not pending and proofs[0]["unresolved_indices"]==[2]
    assert p.read_bytes()==original
    p.write_text(json.dumps({"entries":{key:{"status":"held"}}}))
    with pytest.raises(RuntimeError,match="not independently verified"):
        m.reconcile_requests([([(1,{}),(2,{})],body)],tmp_path)


def test_exact_network_ambiguity_quarantined_without_retry_or_repair(tmp_path,monkeypatch):
    body={"known":"network failure"}
    key=m.digest(body)
    sibling_body={"known":"complete sibling"}
    sibling_key=m.digest(sibling_body)
    invocation="blocked-test"
    monkeypatch.setattr(m,"AMBIGUOUS_KEY",key)
    monkeypatch.setattr(m,"AMBIGUOUS_INDICES",(1,2))
    monkeypatch.setattr(m,"AMBIGUOUS_INVOCATION",invocation)
    group=[(1,{}),(2,{})]
    sibling_group=[(3,{})]
    row={"index":3,"decision":"eligible","reason":"Substantive methods contribution",
         "Category":"OSINT Methodology","Investigation_Type":"Other","OSINT_Source_Types":[]}
    response={"id":"resp_test","status":"completed","output_text":json.dumps({"records":[row]})}
    state={"entries":{key:{"status":"held","request_sha256":key,"invocation":invocation,
                            "error_type":"OpenAIClassificationError","started_at":"2026-12-25T15:24:36Z"},
                     sibling_key:{"status":"complete","response":response,"response_sha256":m.digest(response)}},
           "invocations":{invocation:{"status":"blocked","completed_at":"2026-12-25T15:25:36Z",
                                        "request_keys":[key,sibling_key]}}}
    p=tmp_path/"data/classification_request_ledger.json";p.parent.mkdir()
    p.write_text(json.dumps(state))
    original=p.read_bytes()
    bodies=[(group,body),(sibling_group,sibling_body)]
    m.guard_ambiguous_batch(bodies,tmp_path,{})
    replies,pending,proofs=m.reconcile_requests(bodies,tmp_path)
    assert replies=={3:row} and not pending
    assert proofs[0]["held_indices"]==[1,2] and proofs[0]["request_sha256"]==key
    assert m.repair_requests(bodies,replies,proofs,[])==[]
    assert p.read_bytes()==original
    prior={i:{"status":"held","paid_request_sha256":key,"reason":m.AMBIGUOUS_REASON} for i in (1,2)}
    m.guard_ambiguous_batch([],tmp_path,prior)
    with pytest.raises(RuntimeError,match="dispositions"):
        m.guard_ambiguous_batch([],tmp_path,{1:prior[1]})
    with pytest.raises(RuntimeError,match="grouping changed"):
        m.guard_ambiguous_batch([(group,body)],tmp_path,{})
    with pytest.raises(RuntimeError,match="evidence does not match"):
        m.reconcile_requests([([(1,{}),(4,{})],body)],tmp_path)
    state["entries"][key]["http_status"]=429
    p.write_text(json.dumps(state))
    with pytest.raises(RuntimeError,match="evidence does not match"):
        m.reconcile_requests(bodies,tmp_path)

