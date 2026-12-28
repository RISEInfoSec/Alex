import json
import pytest
from unittest.mock import patch, MagicMock
import pandas as pd
from alex.pipelines import quality_gate, publish, rescore
from alex.utils.io import validate_columns


@pytest.fixture(autouse=True)
def isolated_source_tier_registry(monkeypatch):
    """Pipeline fixtures may replace ROOT without supplying the real registry."""
    from pathlib import Path
    from alex import source_tiers
    registry = json.loads((Path(__file__).resolve().parents[1] / 'config' / 'source_tiers.json').read_text())['tiers']
    monkeypatch.setattr(source_tiers, 'source_tiers', lambda: registry)
    monkeypatch.setattr(rescore, 'source_tiers', lambda: registry)


@pytest.mark.parametrize('stage', ['chain', 'harvest'])
def test_literal_title_lookup_does_not_send_wildcard(stage):
    from alex.pipelines import citation_chain, harvest
    client = MagicMock()
    client.get_json.return_value = {'results': []}
    title = 'G*Power 3: A flexible statistical power analysis program*'
    if stage == 'chain':
        citation_chain._chain_one_candidate(client, title, '', 3, 5, False, '', 3, 5, set())
    else:
        harvest._harvest_one(client, {'title': title, 'doi': '', 'abstract': ''}, '', False, '')
    assert client.get_json.call_count == 1
    assert client.get_json.call_args.kwargs['params']['search'] == 'G Power 3: A flexible statistical power analysis program'


class TestQualityGate:
    def test_routing_logic(self, tmp_path):
        """Papers are routed to accept/review/reject based on score thresholds."""
        candidates = pd.DataFrame([
            {"title": "High Quality Paper on OSINT", "authors": "MIT University", "year": "2024",
             "venue": "IEEE Security & Privacy", "doi": "10.1234/a", "abstract": "OSINT methodology cybersecurity",
             "source_url": "", "discovery_source": "test", "discovery_query": "OSINT",
             "inclusion_path": "discovery", "citation_count": 100, "reference_count": 5},
            {"title": "Mediocre Paper", "authors": "John Rogers", "year": "2020",
             "venue": "Unknown Journal", "doi": "", "abstract": "",
             "source_url": "", "discovery_source": "test", "discovery_query": "test",
             "inclusion_path": "discovery", "citation_count": 0, "reference_count": 0},
        ])
        candidates_path = tmp_path / "data" / "discovery_candidates.csv"
        candidates_path.parent.mkdir(parents=True)
        candidates.to_csv(candidates_path, index=False)

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "venue_whitelist.json").write_text(json.dumps({"high_trust": ["IEEE"]}))
        (config_dir / "query_registry.json").write_text(json.dumps({"queries": ["OSINT", "cybersecurity"]}))
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "institution_bonus": 10.0,
            "auto_include_threshold": 75.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
        }))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            quality_gate.run()

        from alex.utils.io import load_df
        accepted = load_df(tmp_path / "data" / "accepted_candidates.csv")
        review = load_df(tmp_path / "data" / "review_queue.csv")
        rejected = load_df(tmp_path / "data" / "rejected_candidates.csv")
        metrics = load_df(tmp_path / "data" / "quality_metrics.csv")

        assert len(metrics) == 2
        assert "candidate_id" in metrics.columns
        assert "scored_at" in metrics.columns
        # accepted_candidates.csv is the enrichment pool (auto-include + review);
        # review_queue.csv is a subset. Every row ends up in either
        # enrichment-pool OR rejected.
        assert len(accepted) + len(rejected) == 2
        if len(review) > 0:
            assert set(review["title"]).issubset(set(accepted["title"]))
        # The IEEE paper with high citations from MIT should score highest
        high_score = metrics.loc[metrics["title"].str.contains("High Quality"), "total_quality_score"].iloc[0]
        low_score = metrics.loc[metrics["title"].str.contains("Mediocre"), "total_quality_score"].iloc[0]
        assert high_score > low_score

    def test_abstracts_dropped_where_they_cannot_matter(self, tmp_path):
        """Keeps the committed CSVs under GitHub's 100 MiB limit: abstracts
        are left out of quality_metrics/rejected_candidates, and blanked in
        discovery_candidates for rows rejected by a text veto (the verdict
        depends only on title+abstract, so the text is dead weight). Rows
        rejected on score keep theirs — citations can grow and flip them."""
        base = {"authors": "A", "year": "2020", "doi": "", "source_url": "",
                "discovery_source": "test", "discovery_query": "q",
                "inclusion_path": "discovery", "reference_count": 0}
        candidates = pd.DataFrame([
            {**base, "title": "OSINT in IEEE", "venue": "IEEE S&P",
             "abstract": "osint cybersecurity methods", "citation_count": 500},
            {**base, "title": "Fish stocks", "venue": "Ecology",
             "abstract": "we exploit fish stocks", "citation_count": 5},
            {**base, "title": "OSINT note", "venue": "Unknown",
             "abstract": "osint cybersecurity", "citation_count": 0},
        ])
        (tmp_path / "data").mkdir(parents=True)
        candidates.to_csv(tmp_path / "data" / "discovery_candidates.csv", index=False)
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "venue_whitelist.json").write_text(json.dumps({"high_trust": ["IEEE"]}))
        (config_dir / "query_registry.json").write_text(json.dumps({
            "queries": ["OSINT", "cybersecurity"], "core_keywords": ["osint"]}))
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "auto_include_threshold": 50.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
            "recent_paper_window_years": 0,
        }))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            quality_gate.run()

        data = tmp_path / "data"
        metrics = pd.read_csv(data / "quality_metrics.csv")
        reasons = dict(zip(metrics["title"], metrics["review_reason"].fillna("")))
        assert reasons["Fish stocks"] == "No core cyber/OSINT term"
        assert reasons["OSINT note"] == "Below quality threshold"
        assert "abstract" not in metrics.columns
        assert "abstract" not in pd.read_csv(data / "rejected_candidates.csv").columns
        # Harvest needs abstracts on the enrichment pool.
        accepted = pd.read_csv(data / "accepted_candidates.csv")
        assert accepted.loc[0, "abstract"] == "osint cybersecurity methods"

        dc = pd.read_csv(data / "discovery_candidates.csv", keep_default_na=False)
        abstracts = dict(zip(dc["title"], dc["abstract"]))
        assert abstracts == {
            "OSINT in IEEE": "osint cybersecurity methods",
            "Fish stocks": "",
            "OSINT note": "osint cybersecurity",
        }

    def test_preprint_routing_uses_separate_thresholds(self, tmp_path):
        """arXiv papers route on lower preprint thresholds so they don't
        get penalised for the structural lack of venue/citation signal."""
        # Two near-identical rows differing only in discovery_source. The
        # relevance-heavy arXiv preprint should auto-include under preprint
        # thresholds; the same content from a non-preprint source should
        # not reach the regular threshold.
        candidates = pd.DataFrame([
            {"title": "OSINT methodology", "authors": "A", "year": "2025",
             "venue": "arXiv", "doi": "", "abstract": "OSINT cybersecurity",
             "source_url": "", "discovery_source": "arXiv",
             "discovery_query": "OSINT", "inclusion_path": "discovery",
             "citation_count": 0, "reference_count": 0},
            {"title": "OSINT methodology elsewhere", "authors": "A", "year": "2025",
             "venue": "Unknown Journal", "doi": "", "abstract": "OSINT cybersecurity",
             "source_url": "", "discovery_source": "OpenAlex",
             "discovery_query": "OSINT", "inclusion_path": "discovery",
             "citation_count": 0, "reference_count": 0},
        ])
        (tmp_path / "data").mkdir(parents=True)
        candidates.to_csv(tmp_path / "data" / "discovery_candidates.csv", index=False)

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "venue_whitelist.json").write_text(json.dumps({"high_trust": ["IEEE"]}))
        (config_dir / "query_registry.json").write_text(json.dumps({"queries": ["OSINT", "cybersecurity"]}))
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "institution_bonus": 10.0,
            "auto_include_threshold": 75.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
        }))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            quality_gate.run()

        metrics = pd.read_csv(tmp_path / "data" / "quality_metrics.csv")
        preprint_row = metrics[metrics["discovery_source"] == "arXiv"].iloc[0]
        non_preprint_row = metrics[metrics["discovery_source"] == "OpenAlex"].iloc[0]

        assert bool(preprint_row["is_preprint"]) is True
        assert bool(non_preprint_row["is_preprint"]) is False
        # Same total (same venue+citation+relevance signal), different routing
        assert preprint_row["total_quality_score"] == non_preprint_row["total_quality_score"]
        assert preprint_row["recommended_action"] == "auto-include"
        assert non_preprint_row["recommended_action"] in ("human review", "reject")

    def test_anchor_term_rejects_generic_keyword_match(self, tmp_path):
        """A paper that overlaps with the registry only on generic words
        (social/network/internet/investigation) must be rejected. The
        anchor-term gate runs before the relevance floor and the threshold
        cascade, so even a high-score paper without a cyber/OSINT core
        term in title or abstract is dropped."""
        candidates = pd.DataFrame([
            {"title": "Linking Sustainable Entrepreneurial Intentions and Social Networking",
             "authors": "Some Researcher", "year": "2024",
             "venue": "IEEE Journal of Management", "doi": "10.1/x",
             "abstract": "We study social media's role in entrepreneurship.",
             "source_url": "", "discovery_source": "OpenAlex citation chain",
             "discovery_query": "social media", "inclusion_path": "forward chaining",
             "citation_count": 500, "reference_count": 0},
        ])
        (tmp_path / "data").mkdir(parents=True)
        candidates.to_csv(tmp_path / "data" / "discovery_candidates.csv", index=False)

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "venue_whitelist.json").write_text(json.dumps({"high_trust": ["IEEE"]}))
        (config_dir / "query_registry.json").write_text(json.dumps({
            "queries": ["social media intelligence", "OSINT"],
            "core_keywords": ["cyber", "osint", "malware", "threat intelligence"],
        }))
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "institution_bonus": 10.0,
            "auto_include_threshold": 60.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
            "relevance_floor": 1.0,
        }))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            quality_gate.run()

        metrics = pd.read_csv(tmp_path / "data" / "quality_metrics.csv")
        # The paper has nonzero relevance (matches "social", "media") but no
        # core anchor term — should reject with the anchor reason, not the
        # relevance-floor one.
        assert metrics.iloc[0]["recommended_action"] == "reject"
        assert metrics.iloc[0]["review_reason"] == "No core cyber/OSINT term"

    def test_relevance_floor_rejects_off_topic_high_score(self, tmp_path):
        """A paper with strong venue+citation signal but zero topic overlap
        must be rejected by the relevance floor — not promoted on prestige
        alone. Prevents the 'cited-by noise' failure mode (cardiology
        guidelines, capital-structure economics, biology surveys, etc.)."""
        candidates = pd.DataFrame([
            {"title": "Capital Structure in SMEs", "authors": "Some Researcher",
             "year": "2024", "venue": "IEEE Journal of Finance", "doi": "10.1/x",
             "abstract": "", "source_url": "", "discovery_source": "OpenAlex citation chain",
             "discovery_query": "OSINT", "inclusion_path": "forward chaining",
             "citation_count": 2000, "reference_count": 0},
        ])
        (tmp_path / "data").mkdir(parents=True)
        candidates.to_csv(tmp_path / "data" / "discovery_candidates.csv", index=False)

        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "venue_whitelist.json").write_text(json.dumps({"high_trust": ["IEEE"]}))
        (config_dir / "query_registry.json").write_text(json.dumps({"queries": ["OSINT", "cybersecurity"]}))
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "institution_bonus": 10.0,
            "auto_include_threshold": 60.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
            "relevance_floor": 1.0,
        }))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            quality_gate.run()

        metrics = pd.read_csv(tmp_path / "data" / "quality_metrics.csv")
        assert metrics.iloc[0]["recommended_action"] == "reject"
        assert metrics.iloc[0]["review_reason"] == "Below relevance floor"
        assert metrics.iloc[0]["relevance_score"] == 0.0
        # The total score is high (citation+venue alone gets it past auto),
        # but the floor catches it before the threshold cascade.
        assert metrics.iloc[0]["total_quality_score"] >= 60.0
        # And it must NOT be in the harvest enrichment pool. Empty CSV is the
        # expected output here — no rows accepted at all.
        from alex.utils.io import load_df
        accepted = load_df(tmp_path / "data" / "accepted_candidates.csv")
        assert accepted.empty


@pytest.mark.usefixtures("collection_site")
class TestPublish:
    def test_json_output_structure(self, tmp_path):
        classified = pd.DataFrame([{
            "title": "Test Paper", "authors": "Author A", "year": "2024",
            "venue": "IEEE", "doi": "10.1234/test", "abstract": "An abstract",
            "source_url": "https://example.com", "Category": "OSINT Methodology",
            "Investigation_Type": "Network Investigation",
            "OSINT_Source_Types": "Social Media; DNS/WHOIS",
            "Keywords": "OSINT; network", "Tags": "review",
            "Seminal_Flag": "TRUE",
            # quality_tier is now derived from total_quality_score, not stored.
            "total_quality_score": 80,
            "retrieved_at": "2026-09-28",
        }])
        classified_path = tmp_path / "data" / "accepted_classified.csv"
        classified_path.parent.mkdir(parents=True)
        classified.to_csv(classified_path, index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            publish.run()

        papers_json = json.loads((tmp_path / "data" / "papers.json").read_text())
        assert len(papers_json) == 1
        paper = papers_json[0]
        assert paper["title"] == "Test Paper"
        assert paper["link"] == "https://doi.org/10.1234/test"
        assert paper["seminal"] is True
        assert paper["quality_tier"] == "High"
        assert "Social Media" in paper["osint_source"]
        assert paper["retrieved"] == "2026-09-28"

    def test_json_output_is_valid_when_fields_are_missing(self, tmp_path):
        # Empty CSV cells become NaN in pandas; without coercion,
        # json.dumps emits literal `NaN` and the site fails to parse.
        classified = pd.DataFrame([{
            "title": "Sparse Paper", "authors": "", "year": "",
            "venue": "", "doi": "", "abstract": "", "source_url": "",
            "Category": "", "Investigation_Type": "",
            "OSINT_Source_Types": "", "Keywords": "", "Tags": "",
            "Seminal_Flag": "", "Quality_Tier": "",
        }])
        classified_path = tmp_path / "data" / "accepted_classified.csv"
        classified_path.parent.mkdir(parents=True)
        classified.to_csv(classified_path, index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            publish.run()

        raw = (tmp_path / "data" / "papers.json").read_text()
        assert "NaN" not in raw
        papers = json.loads(raw)
        assert papers[0]["title"] == "Sparse Paper"
        assert papers[0]["seminal"] is False

    def test_empty_input_produces_empty_outputs(self, tmp_path):
        # When accepted_classified.csv is missing (upstream had no data),
        # publish must still write both output files so the workflow's
        # `git add` step doesn't abort with "pathspec did not match".
        (tmp_path / "data").mkdir(parents=True)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            publish.run()

        assert (tmp_path / "data" / "osint_cyber_papers.csv").exists()
        assert (tmp_path / "data" / "papers.json").exists()
        assert json.loads((tmp_path / "data" / "papers.json").read_text()) == []


    def test_collection_counts_new_papers_and_preserves_count_on_retry(self, tmp_path, monkeypatch):
        data = tmp_path / "data"
        data.mkdir()
        (data / "papers.json").write_text(json.dumps([{"title": "Existing", "doi": "10.1/old"}]))
        pd.DataFrame([
            {"title": "Existing", "doi": "10.1/old"},
            {"title": "New", "doi": "10.1/new"},
        ]).to_csv(data / "accepted_classified.csv", index=False)
        monkeypatch.setenv("GITHUB_RUN_ID", "123")
        with patch("alex.utils.io.ROOT", tmp_path):
            publish.run(record_collection=True)
            first = json.loads((data / "collection_status.json").read_text())
            assert first["new_papers_added"] == 1
            publish.run(record_collection=True)
            assert json.loads((data / "collection_status.json").read_text()) == first
            publish.run()  # An asset rebuild is not a collection.
            assert json.loads((data / "collection_status.json").read_text()) == first
            monkeypatch.setenv("GITHUB_RUN_ID", "124")
            publish.run(record_collection=True)
            assert json.loads((data / "collection_status.json").read_text())["new_papers_added"] == 0

    def test_empty_publish_preserves_existing_corpus_and_status(self, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        papers = [{"title": "Keep this paper"}]
        (data / "papers.json").write_text(json.dumps(papers))
        (data / "osint_cyber_papers.csv").write_text("title\nKeep this paper\n")
        (data / "collection_status.json").write_text('{"new_papers_added": 3}')
        with patch("alex.utils.io.ROOT", tmp_path):
            publish.run(record_collection=True)
        assert json.loads((data / "papers.json").read_text()) == papers
        assert json.loads((data / "collection_status.json").read_text())["new_papers_added"] == 3


class TestValidateColumns:
    def test_all_columns_present(self):
        df = pd.DataFrame({"title": ["x"], "authors": ["y"]})
        assert validate_columns(df, ["title", "authors"]) == []

    def test_missing_columns_raises(self):
        df = pd.DataFrame({"title": ["x"]})
        with pytest.raises(ValueError, match="Missing columns.*authors"):
            validate_columns(df, ["title", "authors"], "test.csv")

    def test_empty_required_list(self):
        df = pd.DataFrame({"title": ["x"]})
        assert validate_columns(df, []) == []

    def test_context_in_error_message(self):
        df = pd.DataFrame()
        with pytest.raises(ValueError, match="my_file.csv"):
            validate_columns(df, ["col"], "my_file.csv")


class TestClassify:
    def test_classify_with_no_api_key_blocks_publication(self, tmp_path):
        """Without OPENAI_API_KEY, classify uses fallback defaults."""
        harvested = pd.DataFrame([{
            "title": "OSINT Methods for Cyber Investigations",
            "authors": "Alice Smith",
            "year": "2024",
            "venue": "IEEE S&P",
            "doi": "10.1234/test",
            "abstract": "A paper about open source intelligence.",
            "source_url": "https://example.com",
            "citation_count": 600,
            "reference_count": 10,
        }])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch.dict("os.environ", {"OPENAI_API_KEY": ""}, clear=False):
            from alex.pipelines import classify
            with pytest.raises(classify.OpenAIClassificationError, match="Missing OpenAI credential"):
                classify.run()

        assert not (tmp_path / "data" / "accepted_classified.csv").exists()

    def test_seminal_threshold_honours_config_override(self, tmp_path):
        """Until 2026-04-28 the seminal threshold was hardcoded `500` in
        classify.py and the same key in quality_weights.json was silently
        ignored. Verify the config now wins: with the threshold bumped to
        2000, a 600-citation paper must NOT be flagged as seminal."""
        harvested = pd.DataFrame([{
            "title": "Decent paper", "authors": "X", "year": "2024",
            "venue": "IEEE", "doi": "10.1/x", "abstract": "x",
            "source_url": "", "citation_count": 600, "reference_count": 0,
        }])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "institution_bonus": 10.0,
            "auto_include_threshold": 60.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
            "seminal_citation_threshold": 2000,  # bump above the row's 600
        }))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        # 600 < 2000 → must NOT be seminal under the overridden threshold.
        assert str(result.iloc[0]["Seminal_Flag"]).upper() == "FALSE"

    def test_call_openai_reads_structured_output_when_top_level_empty(self):
        """The Responses API returns the model's text under the structured
        `output[].content[].text` path. Through Apr 25 the API also populated
        the top-level `output_text` convenience field, then on Apr 27 our
        request shape started returning empty top-level `output_text` (100%
        of 519 calls). classify must read the canonical structured path,
        not just the convenience field — otherwise every paper silently
        gets the FALLBACK dict (Category="Other")."""
        from unittest.mock import MagicMock as _MM
        from alex.pipelines import classify as classify_mod

        # Real-shape response: top-level output_text empty, content under output[].content[].text
        mock_response = _MM()
        mock_response.ok = True
        mock_response.json.return_value = {
            "status": "completed", "id": "resp_test",
            "output": [{
                "type": "message",
                "status": "completed",
                "content": [{
                    "type": "output_text",
                    "text": '{"Category":"Digital Forensics & Evidence","Investigation_Type":"Dark Web Analysis","OSINT_Source_Types":["Dark Web"]}',
                }],
                "role": "assistant",
            }],
            "output_text": "",
            "usage": {"input_tokens": 50, "output_tokens": 30, "total_tokens": 80},
        }

        with patch("alex.pipelines.classify.requests.post", return_value=mock_response), \
             patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}, clear=False):
            result = classify_mod.call_openai({"title": "Dark Web OSINT", "abstract": "x"})

        # Bug repro: previously this returned FALLBACK ({"Category": "Other", ...})
        # because `data["output_text"]` was empty and the code stopped there.
        assert result["Category"] == "Digital Forensics & Evidence"
        assert result["Investigation_Type"] == "Dark Web Analysis"

    def test_call_openai_sends_json_schema_with_enum(self):
        """Strict json_schema enforcement is the only thing keeping Category /
        Investigation_Type from drifting back to model-invented near-duplicates
        (e.g. 'Cyber Threat Intelligence ' with trailing space, or 'DDoS attack
        prediction'). Verify the request body actually carries the schema with
        the enum constraints, not just free-form text."""
        from unittest.mock import MagicMock as _MM
        from alex.pipelines import classify as classify_mod

        captured: dict = {}

        def _capture(url, headers, json, timeout):
            captured["body"] = json
            mr = _MM()
            mr.ok = True
            mr.json.return_value = {
                "status": "completed", "id": "resp_test",
            "output": [{"content": [{"text": '{"Category":"Other","Investigation_Type":"Other","OSINT_Source_Types":[]}'}]}],
                "output_text": "",
                "usage": {},
            }
            return mr

        with patch("alex.pipelines.classify.requests.post", side_effect=_capture), \
             patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}, clear=False):
            classify_mod.call_openai({"title": "x", "abstract": "y"})

        text_format = captured["body"]["text"]["format"]
        assert text_format["type"] == "json_schema"
        assert text_format["strict"] is True
        schema = text_format["schema"]
        # Category and Investigation_Type must carry enum constraints; without
        # these the model will drift back to invented labels.
        assert "Other" in schema["properties"]["Category"]["enum"]
        assert "OSINT Methodology" in schema["properties"]["Category"]["enum"]
        assert "Cyber Threat Intelligence" in schema["properties"]["Category"]["enum"]
        assert "Network Investigation" in schema["properties"]["Investigation_Type"]["enum"]
        # Strict mode requires every property in `required` and additionalProperties=False.
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"].keys())
        assert "Keywords" not in schema["properties"]
        assert "Tags" not in schema["properties"]

    def test_call_openai_prefers_top_level_output_text_when_present(self):
        """Back-compat: if a future API version (or model) populates the
        top-level convenience field, we still read it directly without
        walking the structured array."""
        from unittest.mock import MagicMock as _MM
        from alex.pipelines import classify as classify_mod

        mock_response = _MM()
        mock_response.ok = True
        mock_response.json.return_value = {
            "status": "completed", "id": "resp_test",
            "output_text": '{"Category":"Cyber Threat Intelligence","Investigation_Type":"Other","OSINT_Source_Types":[]}',
            "output": [],
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        }

        with patch("alex.pipelines.classify.requests.post", return_value=mock_response), \
             patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}, clear=False):
            result = classify_mod.call_openai({"title": "x", "abstract": "y"})

        assert result["Category"] == "Cyber Threat Intelligence"

    def test_classify_with_mocked_openai(self, tmp_path):
        """With a mocked OpenAI response, classify populates fields correctly."""
        harvested = pd.DataFrame([{
            "title": "Dark Web OSINT",
            "authors": "Bob Jones",
            "year": "2023",
            "venue": "USENIX",
            "doi": "",
            "abstract": "Investigating dark web marketplaces.",
            "source_url": "https://example.com",
            "citation_count": 10,
            "reference_count": 5,
        }])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        mock_llm_response = {
            "Category": "Digital Forensics & Evidence",
            "Investigation_Type": "Dark Web Analysis",
            "OSINT_Source_Types": ["Dark Web", "Public Records"],
            "Keywords": ["dark web", "marketplace"],
            "Tags": ["forensics"],
        }

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value=mock_llm_response):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert len(result) == 1
        assert result.iloc[0]["Category"] == "Digital Forensics & Evidence"
        assert result.iloc[0]["Investigation_Type"] == "Dark Web Analysis"
        # Quality_Tier is no longer set on classified rows.
        assert "Dark Web" in result.iloc[0]["OSINT_Source_Types"]

    @pytest.mark.parametrize("doi", ["10.1234/legacy", ""])
    def test_reclassification_preserves_legacy_terms(self, tmp_path, doi):
        """Refreshing classification must not erase stored searchable terms."""
        from alex.pipelines import classify
        original = {
            "title": "Legacy OSINT paper", "authors": "Alice", "abstract": "OSINT",
            "venue": "Test", "citation_count": 12, "doi": doi,
            "Keywords": "SOCMINT; Open-source intelligence",
            "Tags": "Legacy tag; Cybercrime", "retrieved_at": "2025-01-02",
        }
        harvested = {k: v for k, v in original.items()
                     if k not in ("Keywords", "Tags", "retrieved_at")}
        (tmp_path / "data").mkdir()
        pd.DataFrame([original]).to_csv(
            tmp_path / "data/accepted_classified.csv", index=False)
        pd.DataFrame([harvested, {**harvested, "title": "New OSINT paper",
                                 "doi": "10.1234/new"}]).to_csv(
            tmp_path / "data/accepted_harvested.csv", index=False)
        response = {
            "Category": "OSINT Methodology", "Investigation_Type": "Other",
            "OSINT_Source_Types": [], "Keywords": ["invented"], "Tags": ["invented"],
        }
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.pipelines.classify.call_openai", return_value=response):
            classify.run()
        result = pd.read_csv(tmp_path / "data/accepted_classified.csv")
        result = result.astype(object).where(result.notna(), "")
        assert len(result) == 2
        old = result[result["title"] == original["title"]].iloc[0]
        new = result[result["title"] == "New OSINT paper"].iloc[0]
        for field in ("Keywords", "Tags"):
            assert old[field] == original[field]
            assert new[field] == ""
        assert old["retrieved_at"] == "2025-01-02"
        assert old["Category"] == "OSINT Methodology"

    def test_legacy_terms_not_copied_between_different_dois(self):
        from alex.pipelines import classify
        old = pd.DataFrame([{"title": "Same title", "doi": "10.1234/a",
                             "Keywords": "legacy", "Tags": "legacy"}])
        fresh = pd.DataFrame([{"title": "Same title", "doi": "10.1234/b",
                               "Keywords": "", "Tags": ""}])
        classify._preserve_legacy_terms(fresh, old)
        assert fresh.iloc[0]["Keywords"] == ""
        assert fresh.iloc[0]["Tags"] == ""

    def test_classify_missing_columns_raises(self, tmp_path):
        """Missing required columns should raise ValueError."""
        bad_df = pd.DataFrame([{"title": "Test"}])  # missing abstract, venue, authors, citation_count
        (tmp_path / "data").mkdir(parents=True)
        bad_df.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            from alex.pipelines import classify
            with pytest.raises(ValueError, match="Missing columns"):
                classify.run()

    def test_classify_empty_input_produces_empty_output(self, tmp_path):
        # Empty harvested + no existing corpus: create empty file so the
        # workflow's `git add` step doesn't fail on a missing pathspec.
        (tmp_path / "data").mkdir(parents=True)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            from alex.pipelines import classify
            classify.run()

        assert (tmp_path / "data" / "accepted_classified.csv").exists()

    def test_classify_empty_input_preserves_existing_corpus(self, tmp_path):
        # Additive model: an empty harvest run must NOT wipe the published
        # corpus. The existing accepted_classified.csv stays untouched.
        (tmp_path / "data").mkdir(parents=True)
        existing = pd.DataFrame([{"title": "Seed Paper", "doi": "10.1234/seed", "Category": "OSINT"}])
        existing.to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)
        mtime_before = (tmp_path / "data" / "accepted_classified.csv").stat().st_mtime_ns

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            from alex.pipelines import classify
            classify.run()

        mtime_after = (tmp_path / "data" / "accepted_classified.csv").stat().st_mtime_ns
        assert mtime_before == mtime_after  # untouched
        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert len(result) == 1
        assert result.iloc[0]["title"] == "Seed Paper"

    def test_classify_appends_to_existing_corpus(self, tmp_path):
        # Additive model: newly classified rows are merged into the existing
        # corpus, not overwriting it. Dedup by DOI; new DOI -> appended.
        (tmp_path / "data").mkdir(parents=True)
        existing = pd.DataFrame([{
            "title": "Old Paper", "authors": "A", "year": "2020", "venue": "",
            "doi": "10.1/old", "abstract": "", "source_url": "", "citation_count": 0,
            "Category": "Seed", "Investigation_Type": "", "OSINT_Source_Types": "",
            "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
        }])
        existing.to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)
        harvested = pd.DataFrame([{
            "title": "New Paper", "authors": "B", "year": "2025", "venue": "IEEE",
            "doi": "10.1/new", "abstract": "abstract", "source_url": "", "citation_count": 10,
        }])
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert len(result) == 2
        dois = set(result["doi"].astype(str).tolist())
        assert dois == {"10.1/old", "10.1/new"}

    def test_classify_new_wins_on_doi_conflict(self, tmp_path):
        # Same DOI in both existing and new: new classification replaces old.
        (tmp_path / "data").mkdir(parents=True)
        existing = pd.DataFrame([{
            "title": "Old Title", "authors": "A", "year": "2020", "venue": "",
            "doi": "10.1/same", "abstract": "", "source_url": "", "citation_count": 0,
            "Category": "Old Category", "Investigation_Type": "", "OSINT_Source_Types": "",
            "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
        }])
        existing.to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)
        harvested = pd.DataFrame([{
            "title": "Updated Title", "authors": "B", "year": "2025", "venue": "IEEE",
            "doi": "10.1/same", "abstract": "new", "source_url": "", "citation_count": 50,
        }])
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert len(result) == 1  # deduped
        assert result.iloc[0]["title"] == "Updated Title"  # new won

    def test_classify_stamps_retrieved_at_on_new_rows(self, tmp_path):
        # A paper entering the corpus for the first time is stamped with
        # today's UTC date; it's what the site shows as "Retrieved".
        from datetime import datetime, timezone
        (tmp_path / "data").mkdir(parents=True)
        harvested = pd.DataFrame([{
            "title": "New Paper", "authors": "B", "year": "2025", "venue": "IEEE",
            "doi": "10.1/new", "abstract": "abstract", "source_url": "", "citation_count": 10,
        }])
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        before = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        after = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        assert result.iloc[0]["retrieved_at"] in {before, after}  # midnight-safe

    def test_classify_preserves_retrieved_at_when_reclassified(self, tmp_path):
        # Rescore/reclassify replaces the row, but the paper was retrieved
        # when it first entered the corpus, so the original date carries over.
        (tmp_path / "data").mkdir(parents=True)
        existing = pd.DataFrame([{
            "title": "Old Title", "authors": "A", "year": "2020", "venue": "",
            "doi": "10.1/SAME", "abstract": "", "source_url": "", "citation_count": 0,
            "Category": "Old Category", "Investigation_Type": "", "OSINT_Source_Types": "",
            "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
            "retrieved_at": "2026-04-06",
        }])
        existing.to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)
        harvested = pd.DataFrame([{
            "title": "Updated Title", "authors": "B", "year": "2025", "venue": "IEEE",
            "doi": "10.1/same", "abstract": "new", "source_url": "", "citation_count": 50,
        }])
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert len(result) == 1
        assert result.iloc[0]["title"] == "Updated Title"
        assert result.iloc[0]["retrieved_at"] == "2026-04-06"

    def test_classify_drops_same_doi_twice_in_one_batch(self, tmp_path):
        # Upstream dedup is title-based, so one DOI can arrive twice under
        # title variants ("&amp;" vs "&"). The corpus keeps one row.
        (tmp_path / "data").mkdir(parents=True)
        harvested = pd.DataFrame([
            {"title": "Cyber & Informatics", "authors": "A", "year": "2025", "venue": "",
             "doi": "10.1/dup", "abstract": "a", "source_url": "", "citation_count": 1},
            {"title": "<b>Cyber &amp; Informatics</b>", "authors": "A", "year": "2025", "venue": "",
             "doi": "10.1/DUP", "abstract": "a", "source_url": "", "citation_count": 1},
        ])
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert len(result) == 1
        assert result.iloc[0]["title"] == "Cyber & Informatics"  # less markup wins

    def test_classify_collapses_existing_duplicates(self, tmp_path):
        # Duplicates already in the corpus are cleaned up on the next run,
        # even when this run's batch doesn't touch them.
        (tmp_path / "data").mkdir(parents=True)
        row = {
            "title": "Old Paper", "authors": "A", "year": "2020", "venue": "",
            "doi": "10.1/old", "abstract": "", "source_url": "", "citation_count": 0,
            "Category": "Seed", "Investigation_Type": "", "OSINT_Source_Types": "",
            "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
            "retrieved_at": "2026-04-06",
        }
        later = {**row, "retrieved_at": "2026-09-01"}
        pd.DataFrame([row, later]).to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)
        harvested = pd.DataFrame([{
            "title": "New Paper", "authors": "B", "year": "2025", "venue": "IEEE",
            "doi": "10.1/new", "abstract": "abstract", "source_url": "", "citation_count": 10,
        }])
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert sorted(result["doi"].astype(str)) == ["10.1/new", "10.1/old"]
        old = result[result["doi"] == "10.1/old"].iloc[0]
        assert old["retrieved_at"] == "2026-04-06"  # earliest date survives the collapse

    def test_drop_duplicate_papers_tolerates_a_blank_retrieved_at(self):
        # A hand-edited row may lack a date; the dated copy's date survives.
        from alex.pipelines.classify import _drop_duplicate_papers
        df = pd.DataFrame([
            {"title": "Same Paper", "doi": "10.1/x", "retrieved_at": "2026-04-06"},
            {"title": "Same Paper", "doi": "10.1/x", "retrieved_at": ""},
            {"title": "Other Paper", "doi": "10.1/y", "retrieved_at": float("nan")},
        ])
        out = _drop_duplicate_papers(df)
        assert len(out) == 2
        assert dict(zip(out["doi"], out["retrieved_at"])) == {"10.1/x": "2026-04-06", "10.1/y": ""}

    def test_classify_new_row_replaces_existing_outside_rescore_window(self, tmp_path):
        # A harvested row whose key isn't in rescore_metrics (e.g. harvest
        # found the DOI rescore didn't have) still replaces its existing row.
        (tmp_path / "data").mkdir(parents=True)
        run_id = "run-123"
        pd.DataFrame([{
            "title": "Same Paper", "authors": "A", "year": "2024", "venue": "",
            "doi": "10.1/same", "abstract": "", "source_url": "", "citation_count": 0,
            "Category": "Old", "Investigation_Type": "", "OSINT_Source_Types": "",
            "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
            "retrieved_at": "2026-05-11",
        }]).to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)
        pd.DataFrame([{
            "title": "Same Paper", "authors": "A", "year": "2024", "venue": "",
            "doi": "10.1/same", "abstract": "new", "source_url": "", "citation_count": 5,
            "rescore_run_id": run_id,
        }]).to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        pd.DataFrame([{
            "title": "Other Paper", "authors": "B", "year": "2024", "venue": "",
            "doi": "10.1/other", "abstract": "x", "source_url": "", "citation_count": 0,
            "total_quality_score": 80.0, "is_preprint": False, "rescore_run_id": run_id,
        }]).to_csv(tmp_path / "data" / "rescore_metrics.csv", index=False)
        (tmp_path / "data" / ".rescore_window.json").write_text(json.dumps({"run_id": run_id}))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert len(result) == 1
        assert result.iloc[0]["retrieved_at"] == "2026-05-11"

    def test_classify_prunes_rows_rescored_out_this_run(self, tmp_path):
        # If a previously published paper is reconsidered by the current
        # rescore window but does not survive back into accepted_harvested,
        # classify must remove it from the additive corpus.
        (tmp_path / "data").mkdir(parents=True)
        run_id = "run-123"
        existing = pd.DataFrame([
            {
                "title": "Dropped Paper", "authors": "A", "year": "2024", "venue": "IEEE",
                "doi": "10.1/drop", "abstract": "old abstract", "source_url": "", "citation_count": 10,
                "Category": "Old", "Investigation_Type": "", "OSINT_Source_Types": "",
                "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
            },
            {
                "title": "Historical Paper", "authors": "B", "year": "2023", "venue": "USENIX",
                "doi": "10.1/keep", "abstract": "historical abstract", "source_url": "", "citation_count": 5,
                "Category": "Seed", "Investigation_Type": "", "OSINT_Source_Types": "",
                "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
            },
        ])
        existing.to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)

        # The current rescore window reconsidered Dropped Paper but rejected it,
        # while newly accepting New Paper.
        accepted = pd.DataFrame([{
            "title": "New Paper", "authors": "C", "year": "2025", "venue": "IEEE",
            "doi": "10.1/new", "abstract": "new abstract", "source_url": "", "citation_count": 50,
            "rescore_run_id": run_id,
        }])
        accepted.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        rescored = pd.DataFrame([
            {
                "title": "Dropped Paper", "authors": "A", "year": "2024", "venue": "IEEE",
                "doi": "10.1/drop", "abstract": "newly rescored abstract", "source_url": "",
                "citation_count": 10, "total_quality_score": 20.0, "is_preprint": False,
                "rescore_run_id": run_id,
            },
            {
                "title": "New Paper", "authors": "C", "year": "2025", "venue": "IEEE",
                "doi": "10.1/new", "abstract": "new abstract", "source_url": "",
                "citation_count": 50, "total_quality_score": 80.0, "is_preprint": False,
                "rescore_run_id": run_id,
            },
        ])
        rescored.to_csv(tmp_path / "data" / "rescore_metrics.csv", index=False)
        (tmp_path / "data" / ".rescore_window.json").write_text(json.dumps({"run_id": run_id}))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        dois = set(result["doi"].astype(str).tolist())
        assert dois == {"10.1/keep", "10.1/new"}
        assert "10.1/drop" not in dois
        assert not (tmp_path / "data" / ".rescore_window.json").exists()

    def test_classify_empty_accepts_can_still_prune_rescored_out_rows(self, tmp_path):
        # If rescore rejects everything this run, classify still needs to prune
        # the current window from the existing corpus rather than returning
        # early and leaving stale rows published.
        (tmp_path / "data").mkdir(parents=True)
        run_id = "run-456"
        existing = pd.DataFrame([{
            "title": "Dropped Paper", "authors": "A", "year": "2024", "venue": "IEEE",
            "doi": "10.1/drop", "abstract": "old abstract", "source_url": "", "citation_count": 10,
            "Category": "Old", "Investigation_Type": "", "OSINT_Source_Types": "",
            "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
        }])
        existing.to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)
        pd.DataFrame(columns=["title", "rescore_run_id"]).to_csv(
            tmp_path / "data" / "accepted_harvested.csv", index=False
        )
        rescored = pd.DataFrame([{
            "title": "Dropped Paper", "authors": "A", "year": "2024", "venue": "IEEE",
            "doi": "10.1/drop", "abstract": "newly rescored abstract", "source_url": "",
            "citation_count": 10, "total_quality_score": 20.0, "is_preprint": False,
            "rescore_run_id": run_id,
        }])
        rescored.to_csv(tmp_path / "data" / "rescore_metrics.csv", index=False)
        (tmp_path / "data" / ".rescore_window.json").write_text(json.dumps({"run_id": run_id}))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        assert result.empty

    def test_classify_ignores_stale_rescore_metrics_without_window_token(self, tmp_path):
        # Manual classify runs should not prune against a stale metrics file if
        # the current rescore window token is absent.
        (tmp_path / "data").mkdir(parents=True)
        existing = pd.DataFrame([
            {
                "title": "Historical Paper", "authors": "B", "year": "2023", "venue": "USENIX",
                "doi": "10.1/keep", "abstract": "historical abstract", "source_url": "", "citation_count": 5,
                "Category": "Seed", "Investigation_Type": "", "OSINT_Source_Types": "",
                "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
            },
            {
                "title": "Dropped Paper", "authors": "A", "year": "2024", "venue": "IEEE",
                "doi": "10.1/drop", "abstract": "old abstract", "source_url": "", "citation_count": 10,
                "Category": "Old", "Investigation_Type": "", "OSINT_Source_Types": "",
                "Keywords": "", "Tags": "", "Quality_Tier": "Standard", "Seminal_Flag": "FALSE",
            },
        ])
        existing.to_csv(tmp_path / "data" / "accepted_classified.csv", index=False)
        accepted = pd.DataFrame([{
            "title": "New Paper", "authors": "C", "year": "2025", "venue": "IEEE",
            "doi": "10.1/new", "abstract": "new abstract", "source_url": "", "citation_count": 50,
        }])
        accepted.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        rescored = pd.DataFrame([
            {
                "title": "Dropped Paper", "authors": "A", "year": "2024", "venue": "IEEE",
                "doi": "10.1/drop", "abstract": "newly rescored abstract", "source_url": "",
                "citation_count": 10, "total_quality_score": 20.0, "is_preprint": False,
                "rescore_run_id": "stale-run",
            },
        ])
        rescored.to_csv(tmp_path / "data" / "rescore_metrics.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.call_openai", return_value={"Category":"Other", "Investigation_Type":"Other", "OSINT_Source_Types":[]}):
            from alex.pipelines import classify
            classify.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        dois = set(result["doi"].astype(str).tolist())
        assert dois == {"10.1/keep", "10.1/drop", "10.1/new"}

    def test_classify_parallel_processes_all_papers_and_sums_tokens(self, tmp_path):
        """Regression for issue #62 classify parallelisation: with multiple
        papers, every paper gets classified (output rows == input rows) and
        the token-usage report sums correctly in the happy path.

        Note: this test does NOT actively race _record_usage. With MagicMock
        returning instantly the int-add window is sub-microsecond and the
        GIL serialises it, so the totals would likely add up even without
        _TOKEN_USAGE_LOCK. The lock's correctness is defended by inspection
        (4 lines wrapping read-modify-write); this test guards the higher-
        level invariants that no row is silently dropped by a worker
        exception and that the totals are reported."""
        from alex.pipelines import classify as classify_mod

        # Eight rows so we exercise > 1 worker (CLASSIFY_WORKERS=8).
        harvested = pd.DataFrame([
            {
                "title": f"Paper {i}", "authors": f"A{i}", "year": "2024",
                "venue": "IEEE", "doi": f"10.1/p{i}", "abstract": f"abstract {i}",
                "source_url": "", "citation_count": 10 * i, "reference_count": 0,
            }
            for i in range(8)
        ])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        # Mock at the requests layer so _record_usage runs (concurrently)
        # for every call. Patching call_openai would skip the lock path.
        from unittest.mock import MagicMock as _MM
        mock_response = _MM()
        mock_response.ok = True
        mock_response.json.return_value = {
            "status": "completed", "id": "resp_test",
            "output": [{"content": [{"text": '{"Category":"Other","Investigation_Type":"Other","OSINT_Source_Types":[]}'}]}],
            "output_text": "",
            "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        }

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.requests.post", return_value=mock_response), \
             patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}, clear=False):
            classify_mod.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_classified.csv")
        # All 8 papers classified — none silently dropped by a worker exception.
        assert len(result) == 8
        assert set(result["doi"]) == {f"10.1/p{i}" for i in range(8)}
        # Token usage sums: 8 calls × 15 total = 120; without the lock, races
        # would non-deterministically undercount.
        assert classify_mod._TOKEN_USAGE["calls"] == 8
        assert classify_mod._TOKEN_USAGE["total_tokens"] == 8 * 15
        assert classify_mod._TOKEN_USAGE["input_tokens"] == 8 * 10
        assert classify_mod._TOKEN_USAGE["output_tokens"] == 8 * 5

    def test_classify_aborts_on_openai_quota_error_in_worker(self, tmp_path):
        """OpenAIQuotaError raised in any worker thread must propagate out
        of classify.run() so the workflow exits non-zero. The pre-fix
        silent-corruption mode (Apr 25 incident) stamped 1,499 papers as
        Category=Other when quota exhausted; the fix is the loud abort,
        and parallelisation must not regress that — fut.result() in the
        gather loop has to re-raise the worker's exception."""
        from alex.pipelines import classify as classify_mod

        harvested = pd.DataFrame([
            {
                "title": f"Paper {i}", "authors": "A", "year": "2024",
                "venue": "IEEE", "doi": f"10.1/p{i}", "abstract": "x",
                "source_url": "", "citation_count": 5, "reference_count": 0,
            }
            for i in range(4)
        ])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)

        from unittest.mock import MagicMock as _MM
        quota_response = _MM()
        quota_response.ok = False
        quota_response.status_code = 429
        quota_response.text = '{"error":{"code":"insufficient_quota"}}'
        quota_response.json.return_value = {"error": {"code": "insufficient_quota"}}

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.classify.requests.post", return_value=quota_response), \
             patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}, clear=False):
            with pytest.raises(classify_mod.OpenAIQuotaError):
                classify_mod.run()

        # accepted_classified.csv must NOT exist — save_df runs only after
        # the gather loop completes, and run() raises before reaching it.
        # If save_df ever moved earlier in the function, this assertion
        # would fail and force a re-think of the abort path.
        assert not (tmp_path / "data" / "accepted_classified.csv").exists()


class TestHarvest:
    def test_interrupted_output_write_preserves_previous_csv(self, tmp_path, monkeypatch):
        from alex.pipelines import harvest
        output = tmp_path / 'accepted_harvested.csv'
        output.write_bytes(b'previous completed output\n')
        def interrupted(_frame, stream, **_kwargs):
            stream.write('partial')
            raise OSError('synthetic write interruption')
        monkeypatch.setattr(pd.DataFrame, 'to_csv', interrupted)
        with pytest.raises(OSError, match='synthetic'):
            harvest._stage_complete_output(output, pd.DataFrame([{'title':'Synthetic'}]))
        assert output.read_bytes() == b'previous completed output\n'
        assert list(tmp_path.glob('.harvest-*.tmp')) == []

    def test_held_provider_does_not_complete_or_replace_output(self, tmp_path, monkeypatch):
        from alex.pipelines import harvest
        from alex.utils.harvest_checkpoint import HarvestCheckpointError
        data = tmp_path / 'data'; data.mkdir()
        pd.DataFrame([{'title':'Synthetic', 'doi':'', 'authors':'', 'venue':'', 'abstract':''}]).to_csv(data/'accepted_candidates.csv', index=False)
        output = data/'accepted_harvested.csv'
        output.write_bytes(b'previous completed output\n')
        monkeypatch.delenv('ALEX_DISCOVERY_SYNC', raising=False)
        monkeypatch.delenv('ALEX_HARVEST_SYNC', raising=False)
        monkeypatch.setattr('alex.utils.http.CACHE', tmp_path/'legacy.json')
        monkeypatch.setattr('alex.utils.http.time.sleep', lambda _: None)
        with patch('alex.utils.io.ROOT', tmp_path), \
             patch('alex.pipelines.harvest.connector_config.load', return_value={}), \
             patch('alex.utils.http._openalex_policy', return_value={'requests_enabled':False}), \
             patch('alex.utils.http.HttpClient._send_request', side_effect=AssertionError('network forbidden')):
            with pytest.raises(HarvestCheckpointError, match='Candidate harvest failed'):
                harvest.run()
        assert output.read_bytes() == b'previous completed output\n'
        assert '\"event\":\"complete\"' not in (data/'harvest_response_cache.jsonl').read_text()

    def test_candidate_failure_retains_real_checkpoint_without_completing(self, tmp_path, monkeypatch, caplog):
        import json
        from alex.pipelines import harvest
        from alex.utils.harvest_checkpoint import HarvestCheckpointError
        (tmp_path / 'data').mkdir()
        pd.DataFrame([
            {'title': 'Synthetic one', 'doi': '10.1/one', 'authors': 'A', 'venue': 'V', 'abstract': 'A'},
            {'title': 'Synthetic two', 'doi': '10.1/two', 'authors': 'B', 'venue': 'V', 'abstract': 'B'},
        ]).to_csv(tmp_path / 'data/accepted_candidates.csv', index=False)
        output = tmp_path / 'data/accepted_harvested.csv'
        output.write_text('title\nPreviously completed harvest\n')
        before = output.read_bytes()
        monkeypatch.delenv('ALEX_DISCOVERY_SYNC', raising=False)
        monkeypatch.delenv('ALEX_HARVEST_SYNC', raising=False)
        def one(client, row, *_args):
            if row['title'] == 'Synthetic two':
                raise ValueError('Synthetic two private failure')
            client._cache_put('synthetic-request', {'value': 'synthetic-response'})
            return row.to_dict()
        with patch('alex.utils.io.ROOT', tmp_path), \
             patch('alex.pipelines.harvest.connector_config.load', return_value={}), \
             patch('alex.pipelines.harvest._harvest_one', side_effect=one), \
             patch('requests.sessions.Session.request', side_effect=AssertionError('network forbidden')):
            with pytest.raises(HarvestCheckpointError, match='Candidate harvest failed'):
                harvest.run()
        events = [json.loads(line).get('event') for line in (tmp_path / 'data/harvest_response_cache.jsonl').read_text().splitlines()[1:]]
        assert 'response' in events
        assert 'complete' not in events
        assert output.read_bytes() == before
        assert 'Synthetic two private failure' not in caplog.text

    def test_candidate_failure_never_promotes_partial_harvest(self, tmp_path, caplog):
        from alex.pipelines import harvest
        from alex.utils.harvest_checkpoint import HarvestCheckpointError
        (tmp_path / 'data').mkdir()
        pd.DataFrame([
            {'title': 'First private title', 'doi': '10.1/first', 'authors': 'A', 'venue': 'V', 'abstract': 'A'},
            {'title': 'Second private title', 'doi': '10.1/second', 'authors': 'B', 'venue': 'V', 'abstract': 'B'},
        ]).to_csv(tmp_path / 'data/accepted_candidates.csv', index=False)
        output = tmp_path / 'data/accepted_harvested.csv'
        output.write_text('title\nPreviously completed harvest\n')
        before = output.read_bytes()
        def one(_client, row, *_args):
            if row['title'] == 'Second private title':
                raise ValueError('Second private title and sensitive provider detail')
            return row.to_dict()
        with patch('alex.utils.io.ROOT', tmp_path), \
             patch('alex.pipelines.harvest.connector_config.load', return_value={}), \
             patch('alex.pipelines.harvest.HttpClient') as client, \
             patch('alex.pipelines.harvest._harvest_one', side_effect=one):
            with pytest.raises(HarvestCheckpointError, match='Candidate harvest failed'):
                harvest.run()
        assert output.read_bytes() == before
        client.return_value.finish.assert_called_once_with(complete=False)
        assert 'Second private title' not in caplog.text

    def test_checkpoint_failure_aborts_without_replacing_output(self, tmp_path):
        from alex.pipelines import harvest
        from alex.utils.harvest_checkpoint import HarvestCheckpointError
        (tmp_path / 'data').mkdir()
        pd.DataFrame([{'title':'Paper','doi':'10.1/paper','authors':'A',
                       'venue':'V','abstract':'Existing abstract'}]).to_csv(
                           tmp_path / 'data/accepted_candidates.csv', index=False)
        output = tmp_path / 'data/accepted_harvested.csv'
        output.write_text('title\nPreviously completed harvest\n')
        before = output.read_bytes()
        with patch('alex.utils.io.ROOT',tmp_path), \
             patch('alex.pipelines.harvest.connector_config.load',return_value={}), \
             patch('alex.pipelines.harvest.HttpClient'), \
             patch('alex.connectors.crossref.get_by_doi',side_effect=HarvestCheckpointError('state conflict')):
            with pytest.raises(HarvestCheckpointError,match='Candidate harvest failed'):
                harvest.run()
        assert output.read_bytes() == before

    @pytest.mark.parametrize('returned', ['10.1234/other', '10.1234/test/', '', None])
    def test_crossref_identity_mismatch_blocks_overlay_and_provider_fallback(self, returned):
        from alex.pipelines import harvest
        from alex.utils.harvest_checkpoint import HarvestCheckpointError
        row = {'doi': '10.1234/test', 'title': 'Preserved title', 'abstract': '',
               'authors': 'Preserved author', 'year': 2026}
        prior = dict(row)
        response = {'DOI': returned, 'title': ['Preserved title'], 'type': 'book-chapter',
                    'abstract': 'Unverified alternate identity'}
        with patch('alex.connectors.crossref.get_by_doi', return_value=response), \
             patch('alex.connectors.openalex.search') as oa, \
             patch('alex.connectors.semantic_scholar.search') as ss:
            with pytest.raises(HarvestCheckpointError, match='Crossref DOI identity mismatch'):
                harvest._harvest_one(MagicMock(), row, '', True, 'unused-fixture')
        assert row == prior
        oa.assert_not_called()
        ss.assert_not_called()

    def test_crossref_identity_matching_is_case_insensitive_but_does_not_invent_aliases(self):
        from alex.pipelines.harvest import _same_crossref_work
        assert _same_crossref_work('10.1234/Test', {'DOI': '10.1234/test'})
        assert not _same_crossref_work('10.1234/test/', {'DOI': '10.1234/test'})
        assert not _same_crossref_work('10.1234/old', {'DOI': '10.1234/new'})
        assert not _same_crossref_work('10.1234/test', {})
        assert not _same_crossref_work('10.1234/test', None)

    def test_empty_crossref_metadata_is_not_a_not_found_or_fallback_permit(self):
        from alex.pipelines import harvest
        from alex.utils.harvest_checkpoint import HarvestCheckpointError
        with patch('alex.connectors.crossref.get_by_doi', return_value={}), \
             patch('alex.connectors.openalex.search') as oa:
            with pytest.raises(HarvestCheckpointError, match='Crossref DOI identity mismatch'):
                harvest._harvest_one(MagicMock(), {'doi': '10.1234/test', 'abstract': ''}, '', False, '')
        oa.assert_not_called()

    def test_crossref_mismatch_preserves_prior_output_and_finishes_incomplete(self, tmp_path):
        from alex.pipelines import harvest
        from alex.utils.harvest_checkpoint import HarvestCheckpointError
        data = tmp_path / 'data'
        data.mkdir()
        pd.DataFrame([{'doi': '10.1234/old', 'title': 'Retained input', 'authors': 'Owner',
                       'venue': '', 'abstract': ''}]).to_csv(data / 'accepted_candidates.csv', index=False)
        output = data / 'accepted_harvested.csv'
        output.write_text('original output must remain unchanged\n')
        before = output.read_bytes()
        with patch('alex.utils.io.ROOT', tmp_path), \
             patch('alex.pipelines.harvest.connector_config.load', return_value={}), \
             patch('alex.pipelines.harvest.HttpClient') as client, \
             patch('alex.connectors.crossref.get_by_doi', return_value={'DOI': '10.1234/new'}), \
             patch('alex.connectors.openalex.search') as oa:
            with pytest.raises(HarvestCheckpointError, match='Candidate harvest failed'):
                harvest.run()
        assert output.read_bytes() == before
        assert client.return_value.finish.call_args.kwargs['complete'] is False
        oa.assert_not_called()

    def test_harvest_crossref_fallback(self, tmp_path):
        """Harvest enriches papers via Crossref when DOI is present."""
        accepted = pd.DataFrame([{
            "title": "Test Paper",
            "authors": "Original Author",
            "year": "2024",
            "venue": "",
            "doi": "10.1234/test",
            "abstract": "",
            "source_url": "",
            "citation_count": 0,
            "reference_count": 0,
        }])
        (tmp_path / "data").mkdir(parents=True)
        accepted.to_csv(tmp_path / "data" / "accepted_candidates.csv", index=False)

        mock_crossref = {
            "DOI": "10.1234/test",
            "URL": "https://doi.org/10.1234/test",
            "container-title": ["IEEE S&P"],
            "author": [{"given": "Alice", "family": "Smith"}],
            "abstract": "<p>Enriched abstract from Crossref.</p>",
        }

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load", return_value={}), \
             patch("alex.connectors.crossref.get_by_doi", return_value=mock_crossref), \
             patch("alex.pipelines.harvest.HttpClient"):
            from alex.pipelines import harvest
            harvest.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_harvested.csv")
        assert len(result) == 1
        assert result.iloc[0]["venue"] == "IEEE S&P"
        assert result.iloc[0]["authors"] == "Alice Smith"
        assert "Enriched abstract" in result.iloc[0]["abstract"]
        assert result.iloc[0]["harvest_source"] == "Crossref DOI"

    def test_harvest_openalex_fallback_when_no_abstract(self, tmp_path):
        """When Crossref has no abstract, harvest falls through to OpenAlex."""
        accepted = pd.DataFrame([{
            "title": "Test Paper No DOI",
            "authors": "",
            "year": "2023",
            "venue": "",
            "doi": "",
            "abstract": "",
            "source_url": "",
            "citation_count": 0,
            "reference_count": 0,
        }])
        (tmp_path / "data").mkdir(parents=True)
        # Exercise the production CSV reader, including NaN empty cells.
        accepted.to_csv(tmp_path / "data" / "accepted_candidates.csv", index=False)

        mock_oa_work = {
            "title": "Test Paper No DOI",
            "abstract_inverted_index": {"Recovered": [0], "abstract": [1]},
            "primary_location": {
                "source": {"display_name": "OpenAlex Venue"},
                "landing_page_url": "https://openalex.org/W123",
            },
            "ids": {"doi": "https://doi.org/10.5678/oa"},
            "cited_by_count": 42,
            "referenced_works": ["W1", "W2"],
        }

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load", return_value={}), \
             patch("alex.connectors.crossref.get_by_doi", return_value=None), \
             patch("alex.connectors.openalex.search", return_value=[mock_oa_work]), \
             patch("alex.connectors.semantic_scholar.search", return_value=[]), \
             patch("alex.pipelines.harvest.HttpClient"):
            from alex.pipelines import harvest
            harvest.run()

        result = pd.read_csv(tmp_path / "data" / "accepted_harvested.csv")
        assert len(result) == 1
        assert result.iloc[0]["venue"] == "OpenAlex Venue"
        assert result.iloc[0]["citation_count"] == 42
        assert result.iloc[0]["abstract"] == "Recovered abstract"

    def test_harvest_missing_columns_raises(self, tmp_path):
        """Missing required columns should raise ValueError."""
        bad_df = pd.DataFrame([{"title": "Test"}])
        (tmp_path / "data").mkdir(parents=True)
        bad_df.to_csv(tmp_path / "data" / "accepted_candidates.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            from alex.pipelines import harvest
            with pytest.raises(ValueError, match="Missing columns"):
                harvest.run()

    def test_missing_input_preserves_prior_output(self, tmp_path):
        from alex.pipelines import harvest
        from alex.utils.harvest_checkpoint import HarvestCheckpointError
        (tmp_path / 'data').mkdir()
        output = tmp_path / 'data/accepted_harvested.csv'
        output.write_bytes(b'previous completed output\n')
        with patch('alex.utils.io.ROOT', tmp_path):
            with pytest.raises(HarvestCheckpointError, match='input missing'):
                harvest.run()
        assert output.read_bytes() == b'previous completed output\n'

    def _accepted_with_no_abstract(self, tmp_path):
        accepted = pd.DataFrame([{
            "title": "Untitled paper",
            "authors": "", "year": "2024", "venue": "",
            "doi": "", "abstract": "", "source_url": "",
            "citation_count": 0, "reference_count": 0,
        }])
        (tmp_path / "data").mkdir(parents=True)
        accepted.to_csv(tmp_path / "data" / "accepted_candidates.csv", index=False)

        def _load(path):
            return pd.read_csv(path, keep_default_na=False)
        return _load

    def test_harvest_skips_s2_when_disabled_in_config(self, tmp_path, monkeypatch):
        # S2 disabled (default) -> per-candidate fallback never fires, even
        # if the candidate is missing an abstract.
        monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "k_test")
        loader = self._accepted_with_no_abstract(tmp_path)
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load",
                   return_value={"connectors": {"semantic_scholar": {"enabled": False}}}), \
             patch("alex.pipelines.harvest.load_df", side_effect=loader), \
             patch("alex.connectors.crossref.get_by_doi", return_value=None), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.connectors.semantic_scholar.search") as s2_mock, \
             patch("alex.pipelines.harvest.HttpClient"):
            from alex.pipelines import harvest
            harvest.run()
        s2_mock.assert_not_called()

    def test_harvest_skips_s2_when_enabled_but_no_key(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SEMANTIC_SCHOLAR_API_KEY", raising=False)
        loader = self._accepted_with_no_abstract(tmp_path)
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load",
                   return_value={"connectors": {"semantic_scholar": {"enabled": True}}}), \
             patch("alex.pipelines.harvest.load_df", side_effect=loader), \
             patch("alex.connectors.crossref.get_by_doi", return_value=None), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.connectors.semantic_scholar.search") as s2_mock, \
             patch("alex.pipelines.harvest.HttpClient"):
            from alex.pipelines import harvest
            harvest.run()
        s2_mock.assert_not_called()

    def test_harvest_calls_s2_when_enabled_and_keyed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "k_test")
        loader = self._accepted_with_no_abstract(tmp_path)
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load",
                   return_value={"connectors": {"semantic_scholar": {"enabled": True}}}), \
             patch("alex.pipelines.harvest.load_df", side_effect=loader), \
             patch("alex.connectors.crossref.get_by_doi", return_value=None), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.connectors.semantic_scholar.search", return_value=[]) as s2_mock, \
             patch("alex.pipelines.harvest.HttpClient"):
            from alex.pipelines import harvest
            harvest.run()
        s2_mock.assert_called()

    def test_skips_crossref_for_zenodo_and_arxiv_dois(self, tmp_path):
        # Crossref returns 404 for non-Crossref-indexed DOIs (Zenodo,
        # arXiv); each wasted call costs ~0.5s polite delay + network
        # latency. The prefix filter short-circuits before the call.
        accepted = pd.DataFrame([
            {"title": "Zenodo paper", "authors": "", "year": "2024", "venue": "",
             "doi": "10.5281/zenodo.1467897", "abstract": "", "source_url": "",
             "citation_count": 0, "reference_count": 0},
            {"title": "arXiv paper", "authors": "", "year": "2024", "venue": "",
             "doi": "10.48550/arxiv.2604.12345", "abstract": "", "source_url": "",
             "citation_count": 0, "reference_count": 0},
            {"title": "Real Crossref paper", "authors": "", "year": "2024", "venue": "",
             "doi": "10.1145/legit.doi", "abstract": "", "source_url": "",
             "citation_count": 0, "reference_count": 0},
        ])
        (tmp_path / "data").mkdir(parents=True)
        accepted.to_csv(tmp_path / "data" / "accepted_candidates.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load", return_value={}), \
             patch("alex.connectors.crossref.get_by_doi", return_value=None) as cr_mock, \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.pipelines.harvest.HttpClient"):
            from alex.pipelines import harvest
            harvest.run()

        # Only the legit Crossref-prefix DOI should reach the connector.
        called_dois = [c.args[1] for c in cr_mock.call_args_list]
        assert called_dois == ["10.1145/legit.doi"]

    def test_skips_crossref_for_nan_doi_string(self, tmp_path):
        # Empty CSV cells round-trip through pandas as float NaN; clean()
        # now returns "" for those, so harvest should not see "nan" reach
        # the Crossref call. This is the regression test for the bug that
        # made harvest ~3-5 min slower per run with empty-DOI rows.
        accepted = pd.DataFrame([{
            "title": "No DOI paper", "authors": "", "year": "2024",
            "venue": "", "doi": "", "abstract": "", "source_url": "",
            "citation_count": 0, "reference_count": 0,
        }])
        (tmp_path / "data").mkdir(parents=True)
        accepted.to_csv(tmp_path / "data" / "accepted_candidates.csv", index=False)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load", return_value={}), \
             patch("alex.connectors.crossref.get_by_doi", return_value=None) as cr_mock, \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.pipelines.harvest.HttpClient"):
            from alex.pipelines import harvest
            harvest.run()

        cr_mock.assert_not_called()


class TestHarvestParallelism:
    """Per-candidate parallelism via ThreadPoolExecutor."""

    def _accepted_csv(self, tmp_path, n=3):
        rows = [{
            "title": f"Paper {i}", "authors": "", "year": "2024", "venue": "",
            "doi": f"10.1145/p{i}", "abstract": "", "source_url": "",
            "citation_count": 0, "reference_count": 0,
        } for i in range(n)]
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows).to_csv(tmp_path / "data" / "accepted_candidates.csv", index=False)

    def test_candidates_run_in_parallel_thread_pool(self, tmp_path):
        # N rows -> N submissions to the executor. Mirrors the per-query
        # parallelism test in TestDiscoveryConnectorGating.
        self._accepted_csv(tmp_path, n=3)

        from concurrent.futures import ThreadPoolExecutor
        original_submit = ThreadPoolExecutor.submit
        submitted = []

        def tracking_submit(self, fn, *args, **kwargs):
            submitted.append(fn)
            return original_submit(self, fn, *args, **kwargs)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load", return_value={}), \
             patch("alex.connectors.crossref.get_by_doi", return_value=None), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.pipelines.harvest.HttpClient"), \
             patch.object(ThreadPoolExecutor, "submit", tracking_submit):
            from alex.pipelines import harvest
            harvest.run()

        assert len(submitted) == 3

    def test_output_order_matches_input_order(self, tmp_path):
        # Even with parallel execution, output rows must appear in the same
        # order as input rows — collecting futures by submission order
        # preserves this contract.
        self._accepted_csv(tmp_path, n=5)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.harvest.connector_config.load", return_value={}), \
             patch("alex.connectors.crossref.get_by_doi", return_value=None), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.pipelines.harvest.HttpClient"):
            from alex.pipelines import harvest
            harvest.run()

        out = pd.read_csv(tmp_path / "data" / "accepted_harvested.csv")
        # Input was Paper 0, 1, 2, 3, 4 — output must keep that order.
        assert list(out["title"]) == [f"Paper {i}" for i in range(5)]

    def test_per_row_failure_preserves_previous_output(self, tmp_path):
        self._accepted_csv(tmp_path, n=3)
        output = tmp_path / "data" / "accepted_harvested.csv"
        output.write_text("title\nPreviously completed harvest\n")
        before = output.read_bytes()
        from alex.pipelines import harvest as harvest_mod
        from alex.utils.harvest_checkpoint import HarvestCheckpointError

        def fail_one(_client, row, *_args):
            if row.get("title") == "Paper 1":
                raise RuntimeError("simulated transient failure")
            return row.to_dict()

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.pipelines.harvest.connector_config.load", return_value={}), \
             patch("alex.pipelines.harvest.HttpClient") as client, \
             patch("alex.pipelines.harvest._harvest_one", side_effect=fail_one):
            with pytest.raises(HarvestCheckpointError, match="Candidate harvest failed"):
                harvest_mod.run()
        assert output.read_bytes() == before
        client.return_value.finish.assert_called_once_with(complete=False)



class TestDiscoveryAbstractEnrichment:
    def test_enriches_row_missing_abstract_with_doi(self):
        from alex.pipelines.discovery import _enrich_missing_abstracts

        rows = [
            {"doi": "10.1234/has-abstract", "abstract": "already present"},
            {"doi": "10.1234/needs-abstract", "abstract": ""},
            {"doi": "", "abstract": ""},  # no DOI -> skipped
        ]
        mock_work = {"abstract_inverted_index": {"Cybersecurity": [0], "research": [1]}}

        with patch(
            "alex.pipelines.discovery.openalex.get_many_by_doi",
            return_value={"10.1234/needs-abstract": mock_work},
        ) as mock_get:
            _enrich_missing_abstracts(rows, client=MagicMock(), mailto="")

        # One batched call regardless of row count
        assert mock_get.call_count == 1
        # Only the abstract-less DOI is requested (deduped)
        called_dois = mock_get.call_args.args[1]
        assert called_dois == ["10.1234/needs-abstract"]

        assert rows[0]["abstract"] == "already present"  # untouched
        assert rows[1]["abstract"] == "Cybersecurity research"  # filled
        assert rows[2]["abstract"] == ""  # skipped (no DOI)

    def test_lookup_returning_no_abstract_leaves_row_unchanged(self):
        from alex.pipelines.discovery import _enrich_missing_abstracts

        rows = [{"doi": "10.1234/no-abstract-returned", "abstract": ""}]

        with patch(
            "alex.pipelines.discovery.openalex.get_many_by_doi",
            return_value={"10.1234/no-abstract-returned": {"abstract_inverted_index": {}}},
        ):
            _enrich_missing_abstracts(rows, client=MagicMock(), mailto="")

        assert rows[0]["abstract"] == ""

    def test_dedupes_dois_across_rows(self):
        # Same DOI from two connectors should only be requested once.
        from alex.pipelines.discovery import _enrich_missing_abstracts

        rows = [
            {"doi": "10.1234/dup", "abstract": ""},
            {"doi": "https://doi.org/10.1234/DUP", "abstract": ""},  # prefix + case variant
            {"doi": "10.1234/other", "abstract": ""},
        ]
        with patch(
            "alex.pipelines.discovery.openalex.get_many_by_doi",
            return_value={},
        ) as mock_get:
            _enrich_missing_abstracts(rows, client=MagicMock(), mailto="")

        called_dois = mock_get.call_args.args[1]
        # 10.1234/dup appears in two rows but is requested once after normalisation
        assert sorted(called_dois) == ["10.1234/dup", "10.1234/other"]

    def test_skips_call_when_no_rows_need_enrichment(self):
        from alex.pipelines.discovery import _enrich_missing_abstracts

        rows = [
            {"doi": "10.1/x", "abstract": "present"},
            {"doi": "", "abstract": ""},
        ]
        with patch("alex.pipelines.discovery.openalex.get_many_by_doi") as mock_get:
            _enrich_missing_abstracts(rows, client=MagicMock(), mailto="")
        mock_get.assert_not_called()


class TestDiscoveryConnectorGating:
    """Discovery should respect the connectors block in query_registry.json."""

    def _write_config(self, tmp_path, connectors):
        config_dir = tmp_path / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "query_registry.json").write_text(json.dumps({
            "queries": ["osint"],
            "connectors": connectors,
        }))
        (config_dir / "arxiv_categories.json").write_text(json.dumps({
            "categories": ["cs.CR"], "min_keyword_matches": 2,
        }))
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)

    def _patch_paths(self, tmp_path):
        return [
            patch("alex.utils.io.ROOT", tmp_path),
            patch("alex.utils.io.DATA_DIR", tmp_path / "data"),
            patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"),
        ]

    def test_disabled_connectors_are_not_called(self, tmp_path):
        self._write_config(tmp_path, {
            "openalex": {"enabled": True},
            "crossref": {"enabled": False},
            "semantic_scholar": {"enabled": False},
            "core": {"enabled": False},
            "zenodo": {"enabled": False},
            "github": {"enabled": False},
            "arxiv_rss": {"enabled": False},
        })

        with self._patch_paths(tmp_path)[0], \
             self._patch_paths(tmp_path)[1], \
             self._patch_paths(tmp_path)[2], \
             patch("alex.pipelines.discovery.openalex.search", return_value=[]) as oa, \
             patch("alex.pipelines.discovery.crossref.search") as cr, \
             patch("alex.pipelines.discovery.semantic_scholar.search") as s2, \
             patch("alex.pipelines.discovery.core.search") as core_mock, \
             patch("alex.pipelines.discovery.zenodo.search") as zen, \
             patch("alex.pipelines.discovery.github_search.search") as gh, \
             patch("alex.pipelines.discovery.arxiv.search_recent") as rss:
            from alex.pipelines import discovery
            discovery.run()

        oa.assert_called()
        cr.assert_not_called()
        s2.assert_not_called()
        core_mock.assert_not_called()
        zen.assert_not_called()
        gh.assert_not_called()
        rss.assert_not_called()

    def test_semantic_scholar_skipped_when_enabled_but_no_api_key(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SEMANTIC_SCHOLAR_API_KEY", raising=False)
        self._write_config(tmp_path, {
            "openalex": {"enabled": False},
            "crossref": {"enabled": False},
            "semantic_scholar": {"enabled": True},
            "core": {"enabled": False},
            "zenodo": {"enabled": False},
            "github": {"enabled": False},
            "arxiv_rss": {"enabled": False},
        })

        with self._patch_paths(tmp_path)[0], \
             self._patch_paths(tmp_path)[1], \
             self._patch_paths(tmp_path)[2], \
             patch("alex.pipelines.discovery.semantic_scholar.search") as s2:
            from alex.pipelines import discovery
            from alex.utils.discovery_checkpoint import DiscoveryIncomplete
            with pytest.raises(DiscoveryIncomplete):
                discovery.run()

        s2.assert_not_called()

    def test_semantic_scholar_called_when_key_present(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "k_test")
        self._write_config(tmp_path, {
            "openalex": {"enabled": False},
            "crossref": {"enabled": False},
            "semantic_scholar": {"enabled": True},
            "core": {"enabled": False},
            "zenodo": {"enabled": False},
            "github": {"enabled": False},
            "arxiv_rss": {"enabled": False},
        })

        with self._patch_paths(tmp_path)[0], \
             self._patch_paths(tmp_path)[1], \
             self._patch_paths(tmp_path)[2], \
             patch("alex.pipelines.discovery.semantic_scholar.search", return_value=[]) as s2:
            from alex.pipelines import discovery
            discovery.run()

        s2.assert_called()
        assert s2.call_args.kwargs.get("api_key") == "k_test"

    def test_connectors_run_in_parallel_per_query(self, tmp_path):
        # All enabled sources for one query should be submitted to the
        # thread pool together, not called sequentially.
        config_dir = tmp_path / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "query_registry.json").write_text(json.dumps({
            "queries": ["q1"],
            "connectors": {
                "openalex": {"enabled": True},
                "crossref": {"enabled": True},
                "semantic_scholar": {"enabled": False},
                "core": {"enabled": False},
                "zenodo": {"enabled": True},
                "github": {"enabled": True},
                "arxiv_rss": {"enabled": False},
            },
        }))
        (config_dir / "arxiv_categories.json").write_text(json.dumps({
            "categories": ["cs.CR"], "min_keyword_matches": 2,
        }))
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)

        # Patch the executor so we can confirm tasks are submitted as a batch
        from concurrent.futures import ThreadPoolExecutor
        original_submit = ThreadPoolExecutor.submit
        submitted = []

        def tracking_submit(self, fn, *args, **kwargs):
            submitted.append(fn)
            return original_submit(self, fn, *args, **kwargs)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.discovery.openalex.search", return_value=[]), \
             patch("alex.pipelines.discovery.crossref.search", return_value=[]), \
             patch("alex.pipelines.discovery.zenodo.search", return_value=[]), \
             patch("alex.pipelines.discovery.github_search.search", return_value=[]), \
             patch.object(ThreadPoolExecutor, "submit", tracking_submit):
            from alex.pipelines import discovery
            discovery.run()

        # Four enabled connectors -> four parallel submissions for the one query
        assert len(submitted) == 4

    def test_core_circuit_break_after_consecutive_empty(self, tmp_path):
        # Three queries; CORE returns empty for all → after threshold the
        # later queries don't call CORE at all.
        config_dir = tmp_path / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "query_registry.json").write_text(json.dumps({
            "queries": ["q1", "q2", "q3", "q4", "q5"],
            "connectors": {
                "openalex": {"enabled": False},
                "crossref": {"enabled": False},
                "semantic_scholar": {"enabled": False},
                "core": {"enabled": True, "circuit_break_5xx": 2},
                "zenodo": {"enabled": False},
                "github": {"enabled": False},
                "arxiv_rss": {"enabled": False},
            },
        }))
        (config_dir / "arxiv_categories.json").write_text(json.dumps({
            "categories": ["cs.CR"], "min_keyword_matches": 2,
        }))
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.discovery.core.search", return_value=[]) as core_mock:
            from alex.pipelines import discovery
            from alex.utils.discovery_checkpoint import DiscoveryIncomplete
            with pytest.raises(DiscoveryIncomplete):
                discovery.run()

        # Threshold is 2 → first two queries call CORE, then circuit trips
        # and remaining three are skipped.
        assert core_mock.call_count == 2


class TestCitationChainConnectorGating:
    """Citation chain must honour the same S2 gate as discovery and harvest.
    Backward chaining via S2 issues up to 16 calls per candidate; without an
    API key those all 429 and the retry layer multiplies the burn."""

    def _candidates_csv(self, tmp_path):
        df = pd.DataFrame([{
            "title": "Seed paper", "authors": "", "year": "2024",
            "venue": "", "doi": "", "abstract": "", "source_url": "",
            "discovery_source": "test", "discovery_query": "test",
            "inclusion_path": "discovery", "citation_count": 100,
            "reference_count": 0,
        }])
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        df.to_csv(tmp_path / "data" / "discovery_candidates.csv", index=False)

    def test_skips_s2_when_disabled_in_config(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "k_test")
        self._candidates_csv(tmp_path)
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.citation_chain.connector_config.load",
                   return_value={"connectors": {"semantic_scholar": {"enabled": False}}}), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.connectors.openalex.fetch_cited_by", return_value=[]), \
             patch("alex.connectors.semantic_scholar.search") as s2_search, \
             patch("alex.connectors.semantic_scholar.get_paper") as s2_paper, \
             patch("alex.pipelines.citation_chain.verify_citation_start"), \
             patch("alex.pipelines.citation_chain.HttpClient"):
            from alex.pipelines import citation_chain
            citation_chain.run()
        s2_search.assert_not_called()
        s2_paper.assert_not_called()

    def test_skips_s2_when_enabled_but_no_key(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SEMANTIC_SCHOLAR_API_KEY", raising=False)
        self._candidates_csv(tmp_path)
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.citation_chain.connector_config.load",
                   return_value={"connectors": {"semantic_scholar": {"enabled": True}}}), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.connectors.openalex.fetch_cited_by", return_value=[]), \
             patch("alex.connectors.semantic_scholar.search") as s2_search, \
             patch("alex.connectors.semantic_scholar.get_paper") as s2_paper, \
             patch("alex.pipelines.citation_chain.verify_citation_start"), \
             patch("alex.pipelines.citation_chain.HttpClient"):
            from alex.pipelines import citation_chain
            citation_chain.run()
        s2_search.assert_not_called()
        s2_paper.assert_not_called()

    def test_calls_s2_with_key_when_enabled(self, tmp_path, monkeypatch):
        monkeypatch.setenv("SEMANTIC_SCHOLAR_API_KEY", "k_test")
        self._candidates_csv(tmp_path)
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.citation_chain.connector_config.load",
                   return_value={"connectors": {"semantic_scholar": {"enabled": True}}}), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.connectors.openalex.fetch_cited_by", return_value=[]), \
             patch("alex.connectors.semantic_scholar.search", return_value=[]) as s2_search, \
             patch("alex.pipelines.citation_chain.verify_citation_start"), \
             patch("alex.pipelines.citation_chain.HttpClient"):
            from alex.pipelines import citation_chain
            citation_chain.run()
        s2_search.assert_called()
        assert s2_search.call_args.kwargs.get("api_key") == "k_test"


class TestCitationChainParallelismAndTuning:
    """Per-candidate parallelism + configurable OpenAlex/S2 fan-out."""

    def test_candidate_exception_never_replaces_input(self, tmp_path, caplog):
        from alex.pipelines import citation_chain
        self._candidates_csv(tmp_path, n=1)
        path = tmp_path / 'data' / 'discovery_candidates.csv'
        before = path.read_bytes()
        with patch('alex.utils.io.ROOT', tmp_path), \
             patch('alex.pipelines.citation_chain.connector_config.load', return_value={}), \
             patch('alex.pipelines.citation_chain.verify_citation_start'), \
             patch('alex.pipelines.citation_chain.HttpClient'), \
             patch('alex.pipelines.citation_chain._chain_one_candidate', side_effect=ValueError('private synthetic failure')):
            with pytest.raises(citation_chain.CitationIncomplete):
                citation_chain.run()
        assert path.read_bytes() == before
        assert 'private synthetic failure' not in caplog.text

    def _candidates_csv(self, tmp_path, n=3):
        rows = [{
            "title": f"Seed paper {i}", "authors": "", "year": "2024",
            "venue": "", "doi": "", "abstract": "", "source_url": "",
            "discovery_source": "test", "discovery_query": "test",
            "inclusion_path": "discovery", "citation_count": 100 - i,
            "reference_count": 0,
        } for i in range(n)]
        (tmp_path / "data").mkdir(parents=True, exist_ok=True)
        pd.DataFrame(rows).to_csv(tmp_path / "data" / "discovery_candidates.csv", index=False)

    def test_candidates_run_in_parallel_thread_pool(self, tmp_path):
        # Three candidates -> three submissions to the executor. Mirrors the
        # discovery-side test_connectors_run_in_parallel_per_query shape.
        self._candidates_csv(tmp_path, n=3)

        from concurrent.futures import ThreadPoolExecutor
        original_submit = ThreadPoolExecutor.submit
        submitted = []

        def tracking_submit(self, fn, *args, **kwargs):
            submitted.append(fn)
            return original_submit(self, fn, *args, **kwargs)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.citation_chain.connector_config.load", return_value={}), \
             patch("alex.connectors.openalex.search", return_value=[]), \
             patch("alex.connectors.openalex.fetch_cited_by", return_value=[]), \
             patch("alex.pipelines.citation_chain.verify_citation_start"), \
             patch("alex.pipelines.citation_chain.HttpClient"), \
             patch.object(ThreadPoolExecutor, "submit", tracking_submit):
            from alex.pipelines import citation_chain
            citation_chain.run()

        assert len(submitted) == 3

    def test_openalex_search_limit_is_configurable(self, tmp_path):
        self._candidates_csv(tmp_path, n=1)
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.citation_chain.connector_config.load",
                   return_value={"connectors": {"openalex": {"citation_chain_search_limit": 1}}}), \
             patch("alex.connectors.openalex.search", return_value=[]) as oa_search, \
             patch("alex.connectors.openalex.fetch_cited_by", return_value=[]), \
             patch("alex.pipelines.citation_chain.verify_citation_start"), \
             patch("alex.pipelines.citation_chain.HttpClient"):
            from alex.pipelines import citation_chain
            citation_chain.run()
        # Config value 1 should land as per_page=1 on the OpenAlex search call
        assert oa_search.call_args.kwargs.get("per_page") == 1

    def test_openalex_cited_by_limit_caps_results_per_work(self, tmp_path):
        # Belt-and-suspenders: with PR #65 the limit is enforced server-side
        # via per-page on the OpenAlex query, but the client-side [:N] slice
        # remains as a defence against a mock or upstream contract change
        # that returns more. This test patches fetch_cited_by directly and
        # so exercises ONLY the slice (per-page propagation is tested
        # separately in test_cited_by_limit_propagates_to_per_page_param).
        self._candidates_csv(tmp_path, n=1)
        mock_work = {
            "ids": {"doi": "https://doi.org/10.1/seed"},
            "cited_by_api_url": "https://openalex.example/cited_by",
            "primary_location": {"source": {"display_name": "V"}, "landing_page_url": "u"},
        }
        cited = [{"title": f"Cited {i}", "publication_year": 2024,
                  "primary_location": {"source": {"display_name": "V"},
                                       "landing_page_url": "u"},
                  "ids": {"doi": ""}, "cited_by_count": 0,
                  "referenced_works": [], "authorships": []} for i in range(10)]

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.citation_chain.connector_config.load",
                   return_value={"connectors": {"openalex": {"citation_chain_cited_by_limit": 2}}}), \
             patch("alex.connectors.openalex.search", return_value=[mock_work]), \
             patch("alex.connectors.openalex.fetch_cited_by", return_value=cited), \
             patch("alex.pipelines.citation_chain.verify_citation_start"), \
             patch("alex.pipelines.citation_chain.HttpClient"):
            from alex.pipelines import citation_chain
            citation_chain.run()

        out = pd.read_csv(tmp_path / "data" / "discovery_candidates.csv")
        # 1 seed + 2 chained = 3 rows total (cap honoured)
        assert len(out) == 3

    def test_cited_by_limit_propagates_to_per_page_param(self, tmp_path):
        # Server-side half of the limit: PR #65 has citation_chain pass
        # `per_page=oa_cited_by_limit` to fetch_cited_by so OpenAlex itself
        # bounds the response. Without this propagation the perf fix is
        # invisible upstream and we silently regress to the 25-result
        # default page on heavy seeds. The earlier per-PR test in
        # tests/test_connectors.py covers the connector→OpenAlex hop;
        # this one closes the citation_chain→connector hop.
        self._candidates_csv(tmp_path, n=1)
        mock_work = {
            "ids": {"doi": "https://doi.org/10.1/seed"},
            "cited_by_api_url": "https://openalex.example/cited_by",
            "primary_location": {"source": {"display_name": "V"}, "landing_page_url": "u"},
        }

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.citation_chain.connector_config.load",
                   return_value={"connectors": {"openalex": {"citation_chain_cited_by_limit": 7}}}), \
             patch("alex.connectors.openalex.search", return_value=[mock_work]), \
             patch("alex.connectors.openalex.fetch_cited_by", return_value=[]) as fcb, \
             patch("alex.pipelines.citation_chain.verify_citation_start"), \
             patch("alex.pipelines.citation_chain.HttpClient"):
            from alex.pipelines import citation_chain
            citation_chain.run()

        fcb.assert_called()
        assert fcb.call_args.kwargs.get("per_page") == 7
        # `select` carries the trimmed field list; assert it's non-empty so
        # a future refactor that drops the kwarg can't silently regress to
        # the full-payload default.
        assert fcb.call_args.kwargs.get("select")

    def test_cited_by_select_covers_all_pipeline_reads(self):
        """Schema-drift guard: every top-level field citation_chain reads
        off a `cited` work must be in `_CITED_BY_FIELDS`. Otherwise OpenAlex
        omits it from the response (because of the `select` filter) and
        the chain silently writes empty values. If you add a new
        `cited.get(...)` read in citation_chain.py, add the same key here
        AND to `_CITED_BY_FIELDS` — the test forces both."""
        from alex.pipelines.citation_chain import _CITED_BY_FIELDS
        selected = {f.strip() for f in _CITED_BY_FIELDS.split(",") if f.strip()}
        # Top-level fields read off `cited` in _chain_one_candidate, including
        # indirect reads via openalex helpers (author_names → authorships;
        # venue_name + landing_url → primary_location; doi → ids).
        required = {
            "title",
            "authorships",
            "publication_year",
            "primary_location",
            "ids",
            "cited_by_count",
            "referenced_works",
        }
        missing = required - selected
        assert not missing, (
            f"_CITED_BY_FIELDS missing {missing}. Update both the constant "
            f"in citation_chain.py and the `required` set in this test "
            f"when adding a new `cited.get(...)` read."
        )

    def test_dedup_against_existing_corpus_works_after_parallelism(self, tmp_path):
        # Two seeds, both citing the SAME work — the chained candidate must
        # only appear once in the output, regardless of which thread saw it
        # first. This is the test that catches a thread-unsafe `seen` set.
        self._candidates_csv(tmp_path, n=2)
        mock_work = {
            "ids": {"doi": ""}, "cited_by_api_url": "https://openalex.example/cited_by",
            "primary_location": {"source": {"display_name": "V"}, "landing_page_url": "u"},
        }
        duplicate_cited = [{
            "title": "The same cited paper",
            "publication_year": 2024,
            "primary_location": {"source": {"display_name": "V"}, "landing_page_url": "u"},
            "ids": {"doi": ""}, "cited_by_count": 0,
            "referenced_works": [], "authorships": [],
        }]

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"), \
             patch("alex.pipelines.citation_chain.connector_config.load", return_value={}), \
             patch("alex.connectors.openalex.search", return_value=[mock_work]), \
             patch("alex.connectors.openalex.fetch_cited_by", return_value=duplicate_cited), \
             patch("alex.pipelines.citation_chain.verify_citation_start"), \
             patch("alex.pipelines.citation_chain.HttpClient"):
            from alex.pipelines import citation_chain
            citation_chain.run()

        out = pd.read_csv(tmp_path / "data" / "discovery_candidates.csv")
        # 2 seeds + 1 unique chained candidate (the dup must be collapsed)
        assert len(out) == 3
        assert (out["title"] == "The same cited paper").sum() == 1


class TestRescore:
    def _setup_config(self, tmp_path):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "venue_whitelist.json").write_text(json.dumps({"high_trust": ["IEEE"]}))
        (config_dir / "query_registry.json").write_text(json.dumps({"queries": ["OSINT", "cybersecurity"]}))
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "institution_bonus": 10.0,
            "auto_include_threshold": 75.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
        }))

    def test_empty_input_preserves_existing(self, tmp_path):
        # No harvested file -> create empty and return (matches pattern of
        # the rest of the pipeline's empty-input handling).
        (tmp_path / "data").mkdir(parents=True)
        self._setup_config(tmp_path)
        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            rescore.run()
        # Even on an empty run, emit the metrics placeholder so workflow
        # `git add` steps do not fail on a missing path.
        assert (tmp_path / "data" / "rescore_metrics.csv").exists()
        metrics = pd.read_csv(tmp_path / "data" / "rescore_metrics.csv")
        assert metrics.empty
        assert not (tmp_path / "data" / ".rescore_window.json").exists()

    def test_filters_to_auto_include_tier(self, tmp_path):
        # Two rows: one that meets the regular auto-include with full abstract,
        # one that falls below and should drop out after rescoring.
        harvested = pd.DataFrame([
            {"title": "OSINT methodology and cybersecurity",
             "authors": "A", "year": "2025", "venue": "IEEE S&P",
             "doi": "10.1/x", "abstract": "OSINT methodology cybersecurity",
             "source_url": "", "discovery_source": "OpenAlex",
             "citation_count": 200, "is_preprint": False},
            {"title": "Unrelated cooking recipes",
             "authors": "B", "year": "2025", "venue": "Food Journal",
             "doi": "10.1/y", "abstract": "broccoli and cheese",
             "source_url": "", "discovery_source": "OpenAlex",
             "citation_count": 0, "is_preprint": False},
        ])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        self._setup_config(tmp_path)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            rescore.run()

        accepted = pd.read_csv(tmp_path / "data" / "accepted_harvested.csv")
        metrics = pd.read_csv(tmp_path / "data" / "rescore_metrics.csv")
        token = json.loads((tmp_path / "data" / ".rescore_window.json").read_text())
        assert accepted.iloc[0]["rescore_run_id"] == token["run_id"]
        assert metrics["rescore_run_id"].nunique() == 1
        assert metrics["rescore_run_id"].iloc[0] == token["run_id"]
        assert len(accepted) == 1
        assert "OSINT" in accepted.iloc[0]["title"]
        # rescore_metrics keeps both rows for audit
        assert len(metrics) == 2

    def test_empty_abstract_drops_paper(self, tmp_path):
        # A paper that survived harvest without an abstract has nothing useful
        # for classify (model defaults to Category="Other" on title alone) or
        # for a corpus reader (no summary on the site). Drop it post-rescore.
        harvested = pd.DataFrame([{
            "title": "OSINT methodology survey",
            "authors": "A", "year": "2025", "venue": "IEEE S&P",
            "doi": "10.1/x", "abstract": "",  # empty after harvest
            "source_url": "", "discovery_source": "OpenAlex",
            "citation_count": 100, "is_preprint": False,
        }])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "venue_whitelist.json").write_text(json.dumps({"high_trust": ["IEEE"]}))
        (config_dir / "query_registry.json").write_text(json.dumps({
            "queries": ["OSINT", "cybersecurity"],
            "core_keywords": ["osint", "cyber"],
        }))
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "institution_bonus": 10.0,
            "auto_include_threshold": 60.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
            "relevance_floor": 1.0,
        }))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            rescore.run()

        accepted = pd.read_csv(tmp_path / "data" / "accepted_harvested.csv")
        # Empty-abstract paper is dropped despite passing relevance and core-term.
        assert accepted.empty

    def test_relevance_floor_demotes_off_topic(self, tmp_path):
        # Same shape as quality_gate's floor test: a citation-chain pull with
        # high venue + citations + zero relevance must be demoted by rescore,
        # not slipped into the auto-include set on prestige alone.
        harvested = pd.DataFrame([{
            "title": "Capital Structure in SMEs",
            "authors": "X", "year": "2024", "venue": "IEEE Journal of Finance",
            "doi": "10.1/zzz", "abstract": "",
            "source_url": "", "discovery_source": "OpenAlex citation chain",
            "citation_count": 2000, "is_preprint": False,
        }])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "venue_whitelist.json").write_text(json.dumps({"high_trust": ["IEEE"]}))
        (config_dir / "query_registry.json").write_text(json.dumps({"queries": ["OSINT", "cybersecurity"]}))
        (config_dir / "quality_weights.json").write_text(json.dumps({
            "venue": 0.35, "citations": 0.40, "relevance": 0.25,
            "institution_bonus": 10.0,
            "auto_include_threshold": 60.0, "review_threshold": 45.0,
            "preprint_auto_include_threshold": 35.0, "preprint_review_threshold": 20.0,
            "relevance_floor": 1.0,
        }))

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            rescore.run()

        accepted = pd.read_csv(tmp_path / "data" / "accepted_harvested.csv")
        metrics = pd.read_csv(tmp_path / "data" / "rescore_metrics.csv")
        # Demoted: drops out of accepted_harvested even though total >= auto.
        assert accepted.empty
        # Audit row still present in rescore_metrics.
        assert len(metrics) == 1
        assert metrics.iloc[0]["relevance_score"] == 0.0

    def test_preprint_threshold_applied(self, tmp_path):
        # An arXiv preprint with no citations but relevant title clears the
        # preprint threshold even though it wouldn't clear the regular one.
        harvested = pd.DataFrame([{
            "title": "OSINT cybersecurity methodology",
            "authors": "A", "year": "2025", "venue": "arXiv",
            "doi": "", "abstract": "OSINT investigation cybersecurity",
            "source_url": "", "discovery_source": "arXiv",
            "citation_count": 0, "is_preprint": True,
        }])
        (tmp_path / "data").mkdir(parents=True)
        harvested.to_csv(tmp_path / "data" / "accepted_harvested.csv", index=False)
        self._setup_config(tmp_path)

        with patch("alex.utils.io.ROOT", tmp_path), \
             patch("alex.utils.io.DATA_DIR", tmp_path / "data"), \
             patch("alex.utils.io.CONFIG_DIR", tmp_path / "config"):
            rescore.run()

        accepted = pd.read_csv(tmp_path / "data" / "accepted_harvested.csv")
        metrics = pd.read_csv(tmp_path / "data" / "rescore_metrics.csv")
        token = json.loads((tmp_path / "data" / ".rescore_window.json").read_text())
        assert len(accepted) == 1
        assert bool(accepted.iloc[0]["is_preprint"]) is True
        assert accepted.iloc[0]["rescore_run_id"] == token["run_id"]
        assert metrics["rescore_run_id"].iloc[0] == token["run_id"]


def test_apwg_collection_match_preserves_existing_publication_identity():
    from alex.pipelines.apwg_import import merge_corpus, LABEL
    existing = pd.DataFrame([{
        'title': 'Existing research', 'doi': '10.1234/existing',
        'venue': 'Original research venue', 'publisher': 'Original publisher',
        'year': 2007, 'abstract': 'Original abstract', 'Category': 'OSINT Methodology',
    }])
    incoming = [{'title': 'Existing research', 'doi': '10.1234/existing',
                 'venue': 'Different recovered venue', 'publisher': 'Different publisher',
                 'year': 2008, 'apwg_year': 2008, 'collection_source': LABEL}]
    merged, report = merge_corpus(existing, incoming)
    assert report['new_records'] == 0
    assert merged.iloc[0]['venue'] == 'Original research venue'
    assert merged.iloc[0]['publisher'] == 'Original publisher'
    assert merged.iloc[0]['year'] == 2007
    assert merged.iloc[0]['abstract'] == 'Original abstract'
    assert merged.iloc[0]['Category'] == 'OSINT Methodology'
    assert merged.iloc[0]['collection_source'] == LABEL


def test_authorized_apwg_release_preserves_full_master_and_adds_only_approved(tmp_path,monkeypatch):
    import csv
    from shutil import copyfile
    from alex.pipelines.apwg_release import apply_release
    from alex.utils.io import root_file
    corpus=tmp_path/'accepted.csv'
    # Reconstruct the pre-release fixture after the authorized release has
    # reached main; future regression runs must not re-import live records.
    import json
    bundle=json.loads(root_file('config','apwg_releases','2026-10-26-approved.json').read_text())
    released={r['doi'].lower() for r in bundle['records']}
    with root_file('data','accepted_classified.csv').open() as f:
        reader=csv.DictReader(f);fields=reader.fieldnames
        existing=[r for r in reader if r.get('doi','').lower() not in released]
    with corpus.open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader();writer.writerows(existing)
    monkeypatch.setenv('APWG_ENABLE_IMPORT','1')
    result=apply_release(root_file('config','apwg_releases','2026-10-26-approved.json'),corpus,tmp_path/'receipt.json',True)
    with corpus.open() as f:
        actual=list(csv.DictReader(f))
    assert result['records_added']==90 and len(actual)==len(existing)+90
    assert all(all(actual[i][k]==v for k,v in row.items()) for i,row in enumerate(existing))
def test_apwg_archive_carries_independent_venue_into_quality_review():
    from alex.pipelines import apwg_import
    from alex.pipelines.apwg_quality_review import assess
    c = next(c for c in apwg_import._verified_corrections().values()
             if c['url_suffix'] == '/02_liao6.pdf')
    html = '<a href="https://docs.apwg.org/ecrimeresearch/2025/02_liao6.pdf">' + c['archive_title'] + '</a>'
    row = apwg_import.archive_papers(html, 2025, 'https://ecrimeresearch.org/2025-accepted-research-papers')[0]
    assert row['venue'] == c['venue']
    assert row['publisher'] == 'IEEE'
    assert row['collection_source'] == 'APWG.org eCrimes Research'
    assert assess(row)['quality_venue_score'] == 100



@pytest.mark.usefixtures("collection_site")
def test_human_approved_apwg_release_exports_only_authorized_papers(tmp_path, monkeypatch):
    import csv
    from alex.pipelines.apwg_release import apply_release
    from alex.utils.io import root_file
    manifest = root_file('config','apwg_releases','2026-10-27-approved.json')
    bundle = json.loads(manifest.read_text())
    released = {r['doi'].lower() for r in bundle['records']}
    original_public = json.loads(root_file('data','papers.json').read_text())
    original_public = [r for r in original_public if r.get('doi','').lower() not in released]
    # Removing an older release reindexes later records in this fixture.
    original_public = [{**r, 'id': i + 1} for i, r in enumerate(original_public)]
    with root_file('data','accepted_classified.csv').open() as f:
        reader = csv.DictReader(f); fields = reader.fieldnames
        original = [r for r in reader if r.get('doi','').lower() not in released]
    corpus = tmp_path/'data'/'accepted_classified.csv';corpus.parent.mkdir()
    with corpus.open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=fields);w.writeheader();w.writerows(original)
    (tmp_path/'data'/'papers.json').write_text(json.dumps(original_public))
    import shutil
    shutil.copy2(root_file('config','corpus_metadata_holds.json'), tmp_path/'config/corpus_metadata_holds.json')
    monkeypatch.setenv('APWG_ENABLE_IMPORT','1')
    apply_release(manifest,corpus,tmp_path/'receipt.json',True)
    monkeypatch.setattr('alex.utils.io.ROOT',tmp_path)
    publish.run(record_collection=True)
    exported=json.loads((tmp_path/'data'/'papers.json').read_text())
    assert len(exported)==len(original_public)+65
    assert exported[:len(original_public)]==original_public
    assert {r['doi'].lower() for r in exported[len(original_public):]}==released
    assert all(r['summary'] and r['category'] and r['investigation_type'] for r in exported)
    assert json.loads((tmp_path/'data'/'collection_status.json').read_text())['new_papers_added']==65

@pytest.mark.usefixtures('collection_site')
def test_human_exclusion_cannot_be_republished_from_restored_csv(tmp_path,monkeypatch):
    """A stale CSV must not undo an explicit human removal."""
    from alex.utils.io import root_file
    (tmp_path/'data').mkdir()
    pd.DataFrame([dict(title='Excluded cyber paper',authors='Author',year=2026,abstract='Cyber research',doi='10.1234/excluded',source_url='https://example.org/excluded',Category='Other',Investigation_Type='Other'),dict(title='Retained cyber paper',authors='Author',year=2026,abstract='Cyber research',doi='10.1234/retained',source_url='https://example.org/retained',Category='Other',Investigation_Type='Other')]).to_csv(tmp_path/'data/accepted_classified.csv',index=False)
    (tmp_path/'config/corpus_exclusions.json').write_text(json.dumps({'schema_version':1,'records':[dict(title='Excluded cyber paper',year=2026,doi='10.1234/excluded',decision='rejected',submission_id='submission',reviewed_content_sha256='reviewhash')]}))
    monkeypatch.setattr('alex.utils.io.ROOT',tmp_path)
    publish.run()
    assert [r['title'] for r in json.loads((tmp_path/'data/papers.json').read_text())]==['Retained cyber paper']


def test_publish_preserves_optional_metadata_without_age_classification(tmp_path, monkeypatch):
    (tmp_path / 'data').mkdir()
    rows = [{'title': 'Continuing value', 'year': 1990, 'publication_date': '1990-11-02'},
            {'title': 'Historical', 'year': 2010, 'historical_only': 'true'}]
    pd.DataFrame(rows).to_csv(tmp_path / 'data/accepted_classified.csv', index=False)
    monkeypatch.setattr(publish, 'root_file', lambda *parts: tmp_path.joinpath(*parts))
    monkeypatch.setattr(publish, 'generate', lambda *args: None)
    publish.run()
    papers = json.loads((tmp_path / 'data/papers.json').read_text())
    assert papers[0]['publication_date'] == '1990-11-02'
    assert 'historical_only' not in papers[0]
    assert papers[1]['historical_only'] is True


@pytest.mark.parametrize("input_doi,returned_doi,returned_title,accepted", [
    ("10.1/original", "10.1/other", "OSINT Investigation", False),
    ("", "10.1/other", "Unrelated chemistry", False),
    ("https://doi.org/10.1/ORIGINAL", "10.1/original", "Alternate title", True),
    ("", "10.1/original", "OSINT: Investigation", True),
])
def test_harvest_openalex_search_requires_identity(input_doi, returned_doi, returned_title, accepted):
    from alex.pipelines.harvest import _harvest_one
    row = {"title": "OSINT Investigation", "doi": input_doi, "abstract": float("nan"),
           "source_url": "https://original.example/item", "venue": "Original venue"}
    work = {"title": returned_title, "ids": {"doi": "https://doi.org/" + returned_doi},
            "abstract_inverted_index": {"Evidence": [0], "supported": [1]},
            "primary_location": {"landing_page_url": "https://result.example/item"}}
    with patch("alex.connectors.crossref.get_by_doi", return_value=None), \
         patch("alex.connectors.openalex.search", return_value=[work]), \
         patch("alex.connectors.semantic_scholar.search") as s2:
        result = _harvest_one(None, row, "", False, "")
    assert result["abstract"] == ("Evidence supported" if accepted else "")
    if not accepted:
        assert result["doi"] == input_doi
        assert result["source_url"] == row["source_url"]
        assert result["venue"] == row["venue"]
    s2.assert_not_called()


def test_trusted_source_cannot_override_document_type_review(tmp_path, monkeypatch):
    """Source-tier priority never turns a dataset into an approved paper."""
    from alex.pipelines import quality_gate as gate
    original = gate.root_file
    monkeypatch.setattr(gate, 'root_file', lambda *parts: tmp_path.joinpath(*parts) if parts[0] == 'data' else original(*parts))
    monkeypatch.setattr(gate, 'load_keys', lambda path: set())
    (tmp_path / 'data').mkdir()
    pd.DataFrame([{'title': 'Cybercrime phishing investigation dataset', 'authors': 'Researcher',
                   'year': 2025, 'venue': 'eCrime', 'citation_count': 100,
                   'abstract': 'Cybercrime and phishing investigation dataset.',
                   'source_url': 'https://www.first.org/resources/example',
                   'discovery_source': 'Crossref', 'discovery_resource_type': 'dataset'}]).to_csv(
                       tmp_path / 'data' / 'discovery_candidates.csv', index=False)
    gate.run()
    review = pd.read_csv(tmp_path / 'data' / 'review_queue.csv')
    assert len(review) == 1
    assert review.iloc[0]['source_tier'] == 'trusted_curated'
    assert review.iloc[0]['recommended_action'] == 'human review'
    assert bool(review.iloc[0]['document_type_review_required'])


def test_scoped_weekly_series_never_enriches_through_openalex(tmp_path, monkeypatch):
    from datetime import date
    from alex.pipelines import discovery
    from alex.utils import io
    from scripts.weekly_series import window_manifest

    monkeypatch.setattr(io, 'ROOT', tmp_path)
    monkeypatch.setenv('ALEX_OPENALEX_STATE_PATH', str(tmp_path / 'governor.json'))
    config = tmp_path / 'config'
    config.mkdir()
    (tmp_path / 'data').mkdir()
    registry = {'queries': ['phishing'], 'connectors': {name: {'enabled': name in ('openalex', 'crossref')}
                 for name in ('openalex', 'crossref', 'arxiv', 'github', 'zenodo', 'core', 'semantic_scholar')}}
    (config / 'query_registry.json').write_text(json.dumps(registry))
    monkeypatch.setattr(discovery.crossref, 'search', lambda *a, **kw: [
        {'title': ['Reviewed paper'], 'DOI': '10.1234/test', 'URL': 'https://doi.org/10.1234/test'}])
    for op in ('search', 'get_many_by_doi'):
        monkeypatch.setattr(discovery.openalex, op, lambda *a, **kw: pytest.fail('OpenAlex called'))
    series = window_manifest(date(2026, 11, 23))
    discovery.run(series=series)
    receipt = json.loads((tmp_path / 'data/discovery_run_receipt.json').read_text())
    assert receipt['status'] == 'complete' and receipt['all_source_coverage'] == 'incomplete'
    assert receipt['new_candidates'] == 1 and receipt['openalex_request_count'] == 0
    assert receipt['series']['historical_pipeline']['status'] == 'incomplete'
    checkpoint = tmp_path / 'data/discovery_checkpoint.json'
    old = json.loads(checkpoint.read_text())
    old.pop('series')
    checkpoint.write_text(json.dumps(old))
    with pytest.raises(ValueError, match='outside the approved series'):
        discovery.run(series=series)


def test_one_time_series_window_and_source_policy(monkeypatch, tmp_path):
    from datetime import date
    from alex.pipelines import discovery
    from alex.utils.discovery_checkpoint import DiscoveryIncomplete
    from alex.utils import io
    from scripts.weekly_series import EXTRA_CRON, scheduled_window, window_manifest

    created = '2026-11-24T08:03:34Z'
    end = scheduled_window(created, EXTRA_CRON)
    assert end == date(2026, 11, 24)
    assert scheduled_window('2027-11-24T08:00:00Z', EXTRA_CRON) is None
    assert scheduled_window('2026-11-30T03:23:52Z', '23 3 * * 1') == date(2026, 11, 30)
    assert scheduled_window(created, '', '2026-11-24') == end
    series = window_manifest(end)
    assert series['window'] == {'from_date': '2026-11-17', 'until_date': '2026-11-24'}
    assert not series['held_sources'] and not series['publication_authorized']
    monkeypatch.setattr(io, 'ROOT', tmp_path)
    (tmp_path / 'config').mkdir()
    (tmp_path / 'data').mkdir()
    registry = {'queries': ['OSINT'], 'connectors': {name: {'enabled': name == 'openalex'}
                for name in ('openalex', 'crossref', 'arxiv', 'github', 'zenodo', 'core', 'semantic_scholar')}}
    (tmp_path / 'config/query_registry.json').write_text(json.dumps(registry))
    with pytest.raises(DiscoveryIncomplete):
        discovery.run(series=series)
    receipt = json.loads((tmp_path / 'data/discovery_run_receipt.json').read_text())
    assert receipt['status'] != 'complete' and receipt['openalex_request_count'] == 0
    assert 'openalex_shared_coordinator_required' in receipt['deferred_tasks'].values()


def test_weekly_recorder_confirms_each_source_head_once(tmp_path, monkeypatch):
    from alex.utils import weekly_openalex as oa
    base = tmp_path / 'base'
    base.write_text('1' * 40)
    ops = []
    def call(op, **kw):
        ops.append((op, kw))
        if op == 'request':
            assert kw['item']['from_date'] == '2026-11-17'
            assert 'mailto' not in kw['item']
            return {'status': 'recorded'}
        return {'status': 'snapshot_prepared' if op == 'prepare_snapshot' else 'snapshot_confirmed',
                'sequence': 0, 'sha256': 'a' * 64}
    monkeypatch.setattr(oa, 'call', call)
    recorder = oa.WeeklyRecorder({'from_date':'2026-11-17','until_date':'2026-11-24'}, base)
    def lookup():
        recorder.request('https://api.openalex.org/works', {'search':'OSINT','page':1,'per-page':25},lambda:300)
    lookup()
    lookup()
    base.write_text('2' * 40)
    lookup()
    assert [op for op,_ in ops] == ['prepare_snapshot','confirm_snapshot','request','request',
                                    'prepare_snapshot','confirm_snapshot','request']


def test_weekly_job_identity_is_reused_only_with_time_for_a_recorder_operation(monkeypatch):
    import base64
    import json
    from unittest.mock import Mock
    from alex.utils import weekly_openalex as oa

    def identity(expires):
        payload = json.dumps({'aud': oa.GATEWAY, 'exp': expires}).encode()
        return 'header.' + base64.urlsafe_b64encode(payload).decode().rstrip('=') + '.signature'

    issue = Mock(side_effect=[identity(1200), identity(1400)])
    clock = Mock(return_value=1000)
    monkeypatch.setattr(oa, '_oidc', issue)
    monkeypatch.setattr(oa.time, 'time', clock)
    session = oa.JobIdentity()
    first = session.get()
    clock.return_value = 1074
    assert session.get() == first and issue.call_count == 1
    clock.return_value = 1075
    assert session.get() != first and issue.call_count == 2


def test_weekly_identity_failure_stops_before_the_recorder_post(monkeypatch):
    from unittest.mock import Mock
    from alex.utils import weekly_openalex as oa

    monkeypatch.setenv('ACTIONS_ID_TOKEN_REQUEST_URL', 'https://example.invalid/identity')
    monkeypatch.setenv('ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'test')
    monkeypatch.setenv('ALEX_SITE_SERVICE_BEARER', 'test')
    monkeypatch.setattr(oa.requests, 'get', Mock(return_value=Mock(status_code=429)))
    post = Mock()
    monkeypatch.setattr(oa.requests, 'post', post)
    with pytest.raises(oa.GatewayUnavailable, match='openalex_github_identity_http_429'):
        oa.call('request', job_identity=oa.JobIdentity())
    post.assert_not_called()


def test_weekly_identity_service_retries_only_transient_issuance(monkeypatch):
    from unittest.mock import Mock
    from alex.utils import weekly_openalex as oa

    monkeypatch.setenv('ACTIONS_ID_TOKEN_REQUEST_URL', 'https://example.invalid/identity')
    monkeypatch.setenv('ACTIONS_ID_TOKEN_REQUEST_TOKEN', 'test')
    recovered = Mock(status_code=200)
    recovered.json.return_value = {'value': 'test-token'}
    issue = Mock(side_effect=[Mock(status_code=503, headers={'Retry-After': '2'}), recovered])
    monkeypatch.setattr(oa.requests, 'get', issue)
    pause = Mock()
    monkeypatch.setattr(oa.time, 'sleep', pause)
    assert oa._oidc() == 'test-token'
    assert issue.call_count == 2
    pause.assert_called_once_with(2)


def test_weekly_doi_reconciliation_preserves_unresolved_receipt_and_window():
    import hashlib
    from alex.utils.weekly_doi_reconciliation import selected_dois, for_series
    import pytest
    from pathlib import Path
    config = Path(__file__).resolve().parents[1]
    series = {'series': 'weekly-series-v1', 'window': {'until_date': '2026-11-24'},
              'publication_authorized': False}
    policy = for_series(series, config)
    assert len(set(policy['authorized_new_dois'])) == 99
    assert set(policy['authorized_new_dois']).isdisjoint(policy['unresolved'])
    assert policy['unresolved']['10.5281/zenodo.24305519'] == {
        'status': 'provider_response_unresolved',
        'request_id': 'ecd4cb0cffddb39ad4428c0d93005ea74407fe2ecfbdc0cf5ee1d85df90957cd',
        'evidence_sha256': 'f063fd1181776a21f318a7009fbd2d886ef8efa26961a7dfb7dd29efdab25405',
        'origin_run': '46410874975',
    }
    assert policy['unresolved']['10.5281/zenodo.24305128']['evidence_sha256'] == 'c2a1bb584f1ab268186bbac2754f0d42b1e885514b474548de9a8a10be2f3c3d'
    assert {'10.5281/zenodo.24298077', '10.5281/zenodo.24305128'}.isdisjoint(policy['authorized_new_dois'])
    assert policy['unresolved']['10.5281/zenodo.24297018'] == {
        'status': 'provider_response_unresolved',
        'request_id': 'be258566f863ea576e648d0a55487d7003f83ce43089ad7db2e807e167bde1a8',
        'evidence_sha256': '1ef1b2d1458daa3ec6e710f1a2cd94d374e8fad7636d2006214e5e7b9b72519a',
        'origin_run': '46086341965',
    }
    assert {'10.5281/zenodo.24247756', '10.5281/zenodo.24296646'}.isdisjoint(policy['authorized_new_dois'])
    assert policy['unresolved']['10.5281/zenodo.24244940'] == {
        'status': 'provider_response_unresolved',
        'request_id': '1197cef28942aafa238a63505ddea6a140b9e3a5d8ff167cb2184da3a1cd00d6',
        'evidence_sha256': '7d7e91b2bc895bb9d9bfaa9de360fd80e700007ac358b86519ed136d7e4019b0',
        'origin_run': '45915625114',
    }
    assert not set(policy['unresolved']).intersection(policy['authorized_new_dois'])
    assert policy['unresolved']['10.5281/zenodo.24244352'] == {
        'status': 'provider_response_unresolved',
        'request_id': 'fd80dffaff01b1976b06a7813f88240f61bd88f35d41e201a44da8e04d3e1385',
        'evidence_sha256': 'e594db777935bf15cb96b7b8e4a6b07b3515a9d615809f97b198ff70a6342c23',
        'origin_run': '45726101664',
    }
    assert '10.5281/zenodo.23179613' not in policy['authorized_new_dois']
    assert policy['unresolved']['10.5281/zenodo.23179613']['evidence_sha256'] == '0e84df4ceb034f0d5d3d0f34f7d403f56ab25e2c1bb3b69d55f2e101262a041e'
    assert for_series({**series, 'window': {'until_date': '2026-11-29'}}, config) is None
    tiny = {'unresolved': {'10.1/b': {}}, 'authorized_new_dois': ['10.1/c'],
            'workset_sha256': hashlib.sha256(b'10.1/a\n10.1/b\n10.1/c').hexdigest()}
    assert selected_dois(['10.1/c', '10.1/a', '10.1/b'], tiny) == ['10.1/a', '10.1/c']
    with pytest.raises(ValueError, match='workset changed'):
        selected_dois(['10.1/a', '10.1/c'], tiny)


def test_reconciled_doi_cache_miss_cannot_send_outside_owner_workset():
    import hashlib
    import json
    from threading import RLock
    from unittest.mock import Mock
    import pytest
    from alex.utils.discovery_checkpoint import DiscoveryClient, DiscoveryDeferred
    client = object.__new__(DiscoveryClient)
    client.guard = RLock()
    client.cache_hits = 0
    client.state = {'responses': {}}
    client.recovery_urls = {'https://api.openalex.org/works/https://doi.org/10.1/new'}
    client._recorded_openalex = Mock(side_effect=AssertionError('unexpected provider call'))
    outside = 'https://api.openalex.org/works/https://doi.org/10.1/already-sent'
    with pytest.raises(DiscoveryDeferred, match='outside_approved'):
        client._read('get_json', outside)
    key = hashlib.sha256(json.dumps(['get_json', outside, {}], sort_keys=True).encode()).hexdigest()
    client.state['responses'][key] = {'id': 'verified-prior-result'}
    assert client._read('get_json', outside) == {'id': 'verified-prior-result'}
    client._recorded_openalex.assert_not_called()
