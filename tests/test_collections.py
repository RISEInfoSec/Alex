"""Membership, metadata, generation and artifact regressions; all offline."""
from __future__ import annotations

import csv
from datetime import datetime, timezone
import json
import os
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pandas as pd
import pytest
from bs4 import BeautifulSoup

from alex.collections import (
    BASE, COLLECTION_REDIRECTS, PAGE_SIZE, bibliography_schema_item, build, generate, load_editorial,
    named_collection_navigation, pagination, route, select_collections, source_collections,
)
from alex.pipelines import publish
from alex.taxonomy import CATEGORIES, INVESTIGATION_TYPES
from scripts.check_seo import check
from scripts.stage_site import stage, website_updated_at

ROOT = Path(__file__).resolve().parents[1]


def papers(count=61):
    return [{"id": n + 1, "title": f"Paper {n:03d} <evidence>", "author": 'A & B',
             "year": 2020.0 + n % 5, "category": "OSINT Methodology",
             "investigation_type": "Phishing Analysis" if n % 2 == 0 else "Other",
             "doi": f"10.1234/test{n}", "source_url": f"https://example.org/{n}",
             "summary": "An original abstract", "venue": "Original venue"} for n in range(count)]


def soup(outputs, path):
    return BeautifulSoup(outputs[path + "index.html"], "html.parser")


def test_taxonomy_preserves_classifier_schema():
    from alex.pipelines.classify import CLASSIFICATION_SCHEMA
    assert CLASSIFICATION_SCHEMA["properties"]["Category"]["enum"] == CATEGORIES
    assert CLASSIFICATION_SCHEMA["properties"]["Investigation_Type"]["enum"] == INVESTIGATION_TYPES
    assert len(CATEGORIES) == 15 and len(INVESTIGATION_TYPES) == 11


def test_dimensions_membership_counts_and_pagination(collection_site):
    source = papers()
    output = build(collection_site, source)
    category = soup(output, "research/categories/osint-methodology/")
    second = soup(output, "research/categories/osint-methodology/page/2/")
    investigation = soup(output, "research/investigations/phishing-analysis/")
    assert len(category.select("li.paper")) == PAGE_SIZE
    assert len(second.select("li.paper")) == 11
    assert len(investigation.select("li.paper")) == 31
    expected = {p["title"] for p in source if p["investigation_type"] == "Phishing Analysis"}
    assert {h.get_text() for h in investigation.select("li.paper h3")} == expected
    assert second.select_one('link[rel="canonical"]')["href"] == BASE + "research/categories/osint-methodology/page/2/"
    assert category.select_one('a[href="/research/categories/osint-methodology/page/2/"]')
    assert second.select_one('a[href="/research/categories/osint-methodology/"]')
    assert second.select_one('ol')["start"] == "51"
    assert '2024.0' not in category.get_text() and '2024' in category.get_text()
    assert "<evidence>" in category.get_text() and category.find("evidence") is None
    assert not category.find_all("script", src=True)


def test_real_accepted_membership_is_exact_across_all_pages():
    output = build(ROOT)
    with (ROOT / "data/accepted_classified.csv").open(newline="", encoding="utf-8") as f:
        accepted = list(csv.DictReader(f))
    from alex.metadata_holds import filter_records
    accepted = filter_records(accepted, ROOT / "config/corpus_metadata_holds.json")
    for collection in load_editorial(ROOT):
        field = {"category": "Category", "investigation_type": "Investigation_Type"}[collection["dimension"]]
        expected = sorted(r["title"] for r in accepted if r[field] == collection["value"])
        path = route(collection)
        actual = []
        for filename, html in output.items():
            if filename.startswith(path):
                actual.extend(h.get_text() for h in BeautifulSoup(html, "html.parser").select("li.paper h3"))
        assert sorted(actual) == expected


def test_schema_describes_only_visible_bibliography(collection_site):
    output = build(collection_site, papers())
    for path, raw in output.items():
        if not path.endswith(".html") or path in COLLECTION_REDIRECTS:
            continue
        page = BeautifulSoup(raw, "html.parser")
        data = json.loads(page.select_one('script[type="application/ld+json"]').string)
        assert data["@type"] == "CollectionPage"
        if "mainEntity" not in data:
            continue
        items = data["mainEntity"]
        visible = page.select("li.paper h3")
        assert items["numberOfItems"] == len(visible) == len(items["itemListElement"])
        for item, heading in zip(items["itemListElement"], visible):
            assert item["name"] == heading.get_text()
            assert item["url"] == heading.a["href"]
            assert item["item"]["name"] == heading.get_text()
            assert item["item"]["url"] == heading.a["href"]


def test_bibliographic_schema_preserves_provenance_and_omits_missing_facts():
    record = {"title": "An indexed work", "author": "A Person; A Research Group",
              "year": 2020.0, "doi": "10.1234/example", "retrieved": "2026-01-01"}
    item = bibliography_schema_item(record, 2)
    assert item["position"] == 2
    assert item["item"] == {"@type": "CreativeWork", "name": "An indexed work",
                            "author": [{"name": "A Person"}, {"name": "A Research Group"}],
                            "datePublished": "2020", "identifier": {"@type": "PropertyValue",
                            "propertyID": "DOI", "value": "10.1234/example"},
                            "url": "https://doi.org/10.1234/example"}
    incomplete = bibliography_schema_item({"title": "Unknown", "year": "", "doi": "invalid",
                                           "source_url": "javascript:bad", "retrieved": "2026-01-01"}, 1)
    assert incomplete["item"] == {"@type": "CreativeWork", "name": "Unknown"}


def test_empty_small_and_identical_memberships_are_omitted(collection_site):
    editorial = load_editorial(collection_site)
    assert not select_collections([], editorial)[0]
    assert not select_collections(papers(4), editorial)[0]
    source = papers(10)
    for p in source:
        p["investigation_type"] = "Phishing Analysis"
    active, notes = select_collections(source, editorial)
    assert len(active) == 1 and any("identical membership" in note for note in notes)
    # Overlap below identity preserves both dimensions and reports high overlap.
    source[0]["investigation_type"] = "Other"
    active, notes = select_collections(source, editorial)
    assert len(active) == 2 and any("90%" in note for note in notes)
    output = build(collection_site, [])
    assert {path for path in output if not path.startswith("research/collections/")} == {"research/index.html", "research/coverage.json", "research/new-publications/index.html", "sitemap.xml"}
    assert "No topic bibliographies" in output["research/index.html"]
    assert '/research/bibliography/' not in output["research/index.html"]


@pytest.mark.parametrize("change", [
    {"slug": "../escape"}, {"slug": "OSINT"}, {"value": "Invented category"},
    {"value": "Other"}, {"dimension": "tag"}, {"intro": ""}, {"related": ["categories/missing"]},
])
def test_invalid_editorial_fails_before_writing(collection_site, change):
    path = collection_site / "config/research_collections.json"
    config = json.loads(path.read_text())
    config["collections"][0].update(change)
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        generate(collection_site, papers())
    assert not (collection_site / "research").exists()


def test_duplicate_routes_and_metadata_are_rejected(collection_site):
    path = collection_site / "config/research_collections.json"
    config = json.loads(path.read_text())
    config["collections"].append(config["collections"][0])
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="Duplicate"):
        load_editorial(collection_site)


def test_duplicate_metadata_is_rejected(collection_site):
    path = collection_site / "config/research_collections.json"
    config = json.loads(path.read_text())
    config["collections"][1]["title"] = config["collections"][0]["title"]
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="titles must be unique"):
        load_editorial(collection_site)


def test_record_metadata_provenance_and_unsafe_links(collection_site):
    source = papers(10)
    record = source[0]
    record.update(author="", year="", apwg_year="2025", retrieved="2026-10-27", doi="", link="javascript:alert(1)",
                  source_url='data:text/html,unsafe', collection_source="APWG.org eCrimes Research",
                  collection_url="https://ecrimeresearch.org/", venue="Actual publication venue")
    output = build(collection_site, source)
    page = soup(output, "research/categories/osint-methodology/")
    paper = next(li for li in page.select("li.paper") if record["title"] in li.get_text())
    assert "Author metadata incomplete" in paper.get_text()
    assert "Publication year not recorded" in paper.get_text()
    assert "2025" not in paper.get_text() and "2026-10-27" not in paper.get_text()
    assert "Collection: APWG.org eCrimes Research" in paper.get_text()
    assert "Actual publication venue" in paper.get_text()
    assert all(not a["href"].startswith(("data:", "javascript:")) for a in paper.select("a"))


def test_determinism_regeneration_and_obsolete_page_cleanup(collection_site):
    source = papers(121)
    output = build(collection_site, source)
    reversed_source = list(reversed(source))
    for i, p in enumerate(reversed_source):
        p["id"] = i + 9000
    assert output == build(collection_site, reversed_source)
    generate(collection_site, source)
    generate(collection_site, source, check=True)
    generate(collection_site, papers(20))
    assert not (collection_site / "research/categories/osint-methodology/page/2/index.html").exists()
    assert "page/2/" not in (collection_site / "sitemap.xml").read_text()
    (collection_site / "research/index.html").write_text("stale")
    with pytest.raises(ValueError, match="Regenerate"):
        generate(collection_site, papers(20), check=True)


def test_publish_regenerates_counts_without_changing_accepted_records(collection_site, monkeypatch):
    data = collection_site / "data"
    data.mkdir()
    source = papers(51)
    rows = [{"title": p["title"], "authors": p["author"], "year": p["year"], "doi": p["doi"],
             "Category": p["category"], "Investigation_Type": p["investigation_type"]} for p in source]
    accepted = data / "accepted_classified.csv"
    pd.DataFrame(rows).to_csv(accepted, index=False)
    original = accepted.read_bytes()
    monkeypatch.setattr("alex.utils.io.ROOT", collection_site)
    publish.run()
    assert accepted.read_bytes() == original
    assert "51 papers" in (collection_site / "research/categories/osint-methodology/index.html").read_text()
    assert (collection_site / "research/categories/osint-methodology/page/2/index.html").exists()
    pd.DataFrame(rows[:20]).to_csv(accepted, index=False)
    publish.run()
    assert "20 papers" in (collection_site / "research/categories/osint-methodology/index.html").read_text()
    assert not (collection_site / "research/categories/osint-methodology/page/2/index.html").exists()


def test_both_pages_workflows_use_tested_staging_and_keep_deploy_controls():
    pages = (ROOT / ".github/workflows/pages.yml").read_text()
    pipeline = (ROOT / ".github/workflows/pipeline.yml").read_text()
    assert "group: pages\n  cancel-in-progress: true" in pages
    for workflow in (pages, pipeline):
        assert "ref: main" in workflow
        assert 'git rev-parse --verify HEAD' in workflow
        assert 'python3 scripts/stage_site.py --revision "$revision"' in workflow
        deploy = workflow.split('\n  deploy:', 1)[1]
        assert 'fetch-depth: 0' in deploy
        assert 'filter: blob:none' in deploy
        assert "path: _site" in workflow
    for filename in ("publish.yml", "pipeline.yml", "rebuild_site.yml", "apwg_approved_release.yml"):
        workflow = (ROOT / ".github/workflows" / filename).read_text()
        assert "git add -A research sitemap.xml" in workflow


def test_apwg_network_audits_are_manual_only():
    workflow = (ROOT / ".github/workflows/apwg_import_tests.yml").read_text()
    audit = workflow.split("  live_source_audit:", 1)[1].split("  classification_review:", 1)[0]
    review = workflow.split("  classification_review:", 1)[1]
    assert "if: ${{ github.event_name == 'workflow_dispatch' && inputs.run_live_source_audit == true }}" in audit
    assert "if: ${{ github.event_name == 'workflow_dispatch' && inputs.run_paid_classification == true &&" in review
    assert "  pull_request:" in workflow and "  test:" in workflow


def test_editorial_covers_every_named_controlled_taxonomy_value():
    editorial = load_editorial(ROOT)
    assert {c["value"] for c in editorial if c["dimension"] == "category"} == set(CATEGORIES) - {"Other"}
    assert {c["value"] for c in editorial if c["dimension"] == "investigation_type"} == set(INVESTIGATION_TYPES) - {"Other"}
    for field in ("intro", "scope", "use", "summary"):
        assert len({c[field] for c in editorial}) == len(editorial)


def test_complete_bibliography_covers_all_sources_and_miscellaneous_records():
    records = json.loads((ROOT / "data/papers.json").read_text())
    output = build(ROOT)
    visible = []
    for path, raw in output.items():
        if path.startswith("research/bibliography/") and path.endswith(".html"):
            visible.extend(h.get_text() for h in BeautifulSoup(raw, "html.parser").select("li.paper h3"))
    assert Counter(visible) == Counter(p["title"] for p in records)
    # This assertion explicitly includes records from every source and both-Other.
    for record in records:
        assert record["title"] in visible
    report = json.loads(output["research/coverage.json"])
    assert report["total_papers"] == report["complete_bibliography_records"] == len(records)
    expected_miscellaneous = sum(p["category"] == "Other" and p["investigation_type"] == "Other" for p in records)
    assert report["complete_bibliography_only_records"] == expected_miscellaneous
    assert report["topic_collections"] == len(load_editorial(ROOT))
    assert len(report["taxonomy"]) == len(CATEGORIES) + len(INVESTIGATION_TYPES)
    assert all(row["path"] is None for row in report["taxonomy"] if row["value"] == "Other")
    assert not any('/other/' in path for path in output)


def test_collection_membership_never_filters_by_source(collection_site):
    records = papers(12)
    records[0]["collection_source"] = "APWG.org eCrimes Research"
    records[1]["collection_source"] = "Independent research archive"
    records[2]["collection_source"] = ""
    output = build(collection_site, records)
    page = soup(output, "research/categories/osint-methodology/")
    assert Counter(h.get_text() for h in page.select('li.paper h3')) == Counter(p["title"] for p in records)
    assert "APWG.org eCrimes Research" in page.get_text()
    assert "Independent research archive" in page.get_text()


def test_miscellaneous_only_corpus_keeps_every_record_without_topic_stubs(collection_site):
    records = papers(4)
    for paper in records:
        paper["category"] = paper["investigation_type"] = "Other"
    output = build(collection_site, records)
    assert {path for path in output if not path.startswith("research/collections/")} == {'research/index.html', 'research/bibliography/index.html', 'research/coverage.json', 'research/new-publications/index.html', 'sitemap.xml'}
    report = json.loads(output['research/coverage.json'])
    assert report['complete_bibliography_only_records'] == 4
    assert len(soup(output, 'research/bibliography/').select('li.paper')) == 4
    assert 'Research category: Other' in soup(output, 'research/bibliography/').get_text()


def test_large_bibliography_pagination_is_bounded_and_has_crawlable_neighbors():
    complete = {'dimension': 'corpus'}
    for current in (1, 2, 36, 71, 72):
        page = BeautifulSoup(pagination(complete, current, 72), 'html.parser')
        assert len(page.select('a')) <= 8
        assert page.select_one('[aria-current="page"]').get_text() == f'Page {current}'
        if current > 1:
            assert page.find('a', string='Previous')['href'] == '/' + route(complete, current - 1)
        if current < 72:
            assert page.find('a', string='Next')['href'] == '/' + route(complete, current + 1)
        assert not any('?page=' in a['href'] for a in page.select('a'))


def test_every_static_bibliography_page_is_reachable_from_hub():
    output = build(ROOT)
    coverage = json.loads(output['research/coverage.json'])
    empty_pages = {group['path'] + 'index.html' for group in coverage['source_collections']
                   if group['path'] and not group['count']}
    expected = {path for path in output if path.endswith('.html')} - COLLECTION_REDIRECTS.keys() - empty_pages
    visited, pending = set(), ['research/index.html']
    while pending:
        path = pending.pop()
        if path in visited:
            continue
        visited.add(path)
        page = BeautifulSoup(output[path], 'html.parser')
        for link in page.select('a[href]'):
            href = link['href'].split('#', 1)[0]
            if not href.startswith('/research/'):
                continue
            target = href.lstrip('/') + ('index.html' if href.endswith('/') else '')
            if target in expected and target not in visited:
                pending.append(target)
    assert visited == expected


def test_source_collection_bibliography_matches_explicit_provenance():
    records = json.loads((ROOT / 'data/papers.json').read_text())
    output = build(ROOT)
    group = next(g for g in source_collections(ROOT, records) if g['label'] == 'APWG.org eCrimes Research')
    titles = []
    for path, raw in output.items():
        if path.startswith(route(group)) and path.endswith('.html'):
            page = BeautifulSoup(raw, 'html.parser')
            titles.extend(h.get_text() for h in page.select('li.paper h3'))
    assert Counter(titles) == Counter(p['title'] for p in records if p.get('collection_source') == 'APWG.org eCrimes Research')
    assert soup(output, 'research/').find('a', href='/research/collections/apwg-ecrime/')
    assert soup(output, 'research/collections/apwg-ecrime/').find('a', href='https://ecrimeresearch.org/ecrime-research-papers')


def test_prepared_named_collections_keep_stable_pages_and_original_archives(collection_site):
    output = build(collection_site, papers(10))
    hub = soup(output, 'research/')
    source_section = hub.select_one('#source-collections')
    assert not source_section.find('a')
    for group in source_collections(collection_site, []):
        if not group.get('show_when_empty'):
            assert route(group) + 'index.html' not in output
            continue
        page = soup(output, route(group))
        assert not page.select('li.paper')
        assert 'No papers accepted into ALEX yet' in page.get_text()
        assert page.find('a', href=group['archive_url'])
        assert route(group) in output['sitemap.xml']


def test_future_approved_collection_appears_and_cleans_up_automatically(collection_site):
    records = papers(3)
    records[0]['collection_source'] = 'SOUPS (Symposium On Usable Privacy and Security) and USENIX (the Advanced Computing Systems Association)'
    records[0]['collection_url'] = 'https://soups.page/'
    records[0]['venue'] = 'Original publication venue'
    original = json.dumps(records, sort_keys=True)
    output = build(collection_site, records)
    path = 'research/collections/soups/index.html'
    assert path in output and 'research/collections/soups/' in output['sitemap.xml']
    assert len(BeautifulSoup(output[path], 'html.parser').select('li.paper')) == 1
    assert 'Original publication venue' in BeautifulSoup(output[path], 'html.parser').get_text()
    assert json.dumps(records, sort_keys=True) == original
    generate(collection_site, records)
    generate(collection_site, papers(3))
    assert (collection_site / path).exists()
    assert 'No papers accepted into ALEX yet' in (collection_site / path).read_text()
    assert 'research/collections/soups/' in (collection_site / 'sitemap.xml').read_text()
    config_path = collection_site / 'config/research_collections.json'
    config = json.loads(config_path.read_text())
    config['source_collections'] = [g for g in config['source_collections'] if g['slug'] != 'soups']
    config_path.write_text(json.dumps(config))
    generate(collection_site, papers(3))
    assert not (collection_site / path).exists()


def test_candidate_source_activates_only_from_collection_attribution(collection_site):
    records = papers(3)
    records[0]['venue'] = 'Virus Bulletin'
    output = build(collection_site, records)
    assert not soup(output, 'research/collections/virus-bulletin/').select('li.paper')
    assert not soup(output, 'research/').find('a', href='/research/collections/virus-bulletin/')
    records[0]['collection_source'] = 'Virus Bulletin'
    output = build(collection_site, records)
    assert 'research/collections/virus-bulletin/index.html' in output
    assert soup(output, 'research/').find('a', href='/research/collections/virus-bulletin/')


def test_unprofiled_source_gets_original_links_without_boilerplate_page(collection_site):
    records = papers(3)
    records[0].update(collection_source='Another accepted archive', collection_url='https://example.org/archive')
    output = build(collection_site, records)
    hub = soup(output, 'research/')
    assert hub.find('a', string='Another accepted archive')['href'] == 'https://example.org/archive'
    assert sum(path.startswith('research/collections/') and path not in COLLECTION_REDIRECTS for path in output) == sum(g.get('show_when_empty', False) for g in source_collections(collection_site, []))
    report = json.loads(output['research/coverage.json'])
    entry = next(g for g in report['source_collections'] if g['label'] == 'Another accepted archive')
    assert entry['count'] == 1 and entry['path'] is None


@pytest.mark.parametrize('change', [
    {'slug': '../escape'}, {'archive_url': 'javascript:alert(1)'}, {'values': []},
    {'intro': ''}, {'show_when_empty': 'yes'}, {'values': ['SOUPS']},
])
def test_invalid_or_ambiguous_source_profiles_fail(collection_site, change):
    path = collection_site / 'config/research_collections.json'
    config = json.loads(path.read_text())
    config['source_collections'][0].update(change)
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError):
        build(collection_site, papers())


def test_actual_artifact_includes_all_pages_and_preserves_downloads(tmp_path):
    # Isolate staging; no network, deployment or source-corpus writes.
    for name in ("index.html", "robots.txt", "sitemap.xml", "data-license-v1.html"):
        shutil.copy2(ROOT / name, tmp_path / name)
    for name in ("assets", "config"):
        shutil.copytree(ROOT / name, tmp_path / name)
    (tmp_path / "data").mkdir()
    for name in ("accepted_classified.csv", "papers.json", "osint_cyber_papers.csv", "collection_status.json"):
        shutil.copy2(ROOT / "data" / name, tmp_path / "data" / name)
    stage(tmp_path, tmp_path / "_site")
    artifact = tmp_path / "_site"
    for path in build(tmp_path):
        assert (artifact / path).read_bytes() == (tmp_path / path).read_bytes()
    for name in ("papers.json", "osint_cyber_papers.csv", "collection_status.json"):
        assert (artifact / "data" / name).read_bytes() == (ROOT / "data" / name).read_bytes()
    publication = json.loads((artifact / "data/review-publications.json").read_text())
    import hashlib
    assert publication['papers_sha256'] == hashlib.sha256((artifact/'data/papers.json').read_bytes()).hexdigest()
    assert publication['records']
    assert not (artifact / "data/accepted_classified.csv").exists()
    assert not (artifact / "config").exists()
    # Stale artifacts are cleared and absent output pages are caught.
    (artifact / "research/stale.html").write_text("stale")
    stage(tmp_path, artifact)
    assert not (artifact / "research/stale.html").exists()
    (artifact / "research/categories/osint-methodology/index.html").unlink()
    with pytest.raises(AssertionError, match="Missing or stale"):
        check(artifact, source_root=tmp_path)

    version = '3.4.5'
    (tmp_path / 'config/site_version.json').write_text(json.dumps({'version': version}))
    revision = 'a' * 40
    stage(tmp_path, artifact, revision=revision, updated_at='2026-11-10T10:30:00+00:00')
    for page in ('index.html', 'data-license-v1.html', 'research/index.html', 'research/bibliography/index.html'):
        text = (artifact / page).read_text()
        assert f'Site version v{version}' in text
        assert 'Website updated: 2026-11-10 10:30 UTC' in text
        assert 'datetime="2026-11-10T10:30:00Z"' in text
        assert f'Site version {revision[:12]}' not in text
    assert 'data-site-version' not in (tmp_path / 'index.html').read_text()
    for name in ('papers.json', 'osint_cyber_papers.csv'):
        assert (artifact / 'data' / name).read_bytes() == (ROOT / 'data' / name).read_bytes()
    with pytest.raises(ValueError, match='full lowercase Git commit'):
        stage(tmp_path, artifact, revision='not-a-commit')


def test_website_update_time_ignores_research_data_commits(tmp_path):
    def git(*args, at=None):
        env = os.environ.copy()
        if at:
            env.update(GIT_AUTHOR_DATE=at, GIT_COMMITTER_DATE=at)
        return subprocess.check_output(
            ['git', '-c', 'user.name=ALEX test', '-c', 'user.email=alex-test@example.invalid', *args],
            cwd=tmp_path, env=env, text=True, stderr=subprocess.PIPE,
        ).strip()

    git('init', '-q')
    (tmp_path / 'index.html').write_text('website')
    (tmp_path / 'data').mkdir()
    (tmp_path / 'data/papers.json').write_text('[]')
    git('add', '.')
    git('commit', '-qm', 'Website', at='2026-11-01T10:00:00+00:00')
    (tmp_path / 'data/papers.json').write_text('[{}]')
    git('add', 'data/papers.json')
    git('commit', '-qm', 'Research collection', at='2026-11-02T10:00:00+00:00')
    assert datetime.fromisoformat(website_updated_at(tmp_path, git('rev-parse', 'HEAD'))) == datetime(2026, 11, 1, 10, tzinfo=timezone.utc)
    (tmp_path / 'index.html').write_text('website revision')
    git('add', 'index.html')
    git('commit', '-qm', 'Website revision', at='2026-11-03T10:00:00+00:00')
    head = git('rev-parse', 'HEAD')
    assert datetime.fromisoformat(website_updated_at(tmp_path, head)) == datetime(2026, 11, 3, 10, tzinfo=timezone.utc)
    (tmp_path / '.git/shallow').write_text(head + '\n')
    with pytest.raises(ValueError, match='Full Git history'):
        website_updated_at(tmp_path, head)


def test_named_source_navigation_is_alphabetical_and_publication_bound():
    names=['Virus Bulletin','SOUPS','SANS','M3AAWG','FIRST','Consensus','Bellingcat','APWG.org eCrimes Research']
    rows=[dict(title='Synthetic '+name,year=2026,collection_source=name,source_url='https://example.org/'+str(i)) for i,name in enumerate(names)]
    groups=source_collections(ROOT,rows)
    nav=BeautifulSoup(named_collection_navigation(groups),'html.parser')
    labels=[a.get_text(' ',strip=True).removesuffix(' →') for a in nav.select('a')]
    assert labels==['APWG eCrime','Bellingcat','FIRST','M3AAWG','SANS','SOUPS / USENIX','Virus Bulletin']
    assert named_collection_navigation(source_collections(ROOT, [])) == ''
    assert all('/research/collections/' in a['href'] for a in nav.select('a'))
    assert all(r['title'].startswith('Synthetic ') for r in rows)


def test_new_source_profiles_preserve_original_publisher_attribution():
    rows=[dict(title='Verified source',year=2026,collection_source='Consensus',venue='Original Journal',author='Original Author',source_url='https://publisher.example/paper')]
    original=json.loads(json.dumps(rows))
    groups=source_collections(ROOT,rows)
    assert not any(g['label'].casefold()=='consensus' for g in groups)
    output = build(ROOT, rows)
    assert 'Verified source' in output['research/bibliography/index.html']
    assert 'Original Journal' in output['research/bibliography/index.html']
    assert 'consensus/' not in output['sitemap.xml']
    assert 'http-equiv="refresh"' in output['research/collections/consensus/index.html']
    assert rows==original


def test_every_named_collection_is_reachable_and_terminology_is_consistent():
    output = build(ROOT)
    records = json.loads((ROOT / 'data/papers.json').read_text())
    groups = source_collections(ROOT, records)
    nav = BeautifulSoup(named_collection_navigation(groups), 'html.parser')
    assert len(nav.select('a')) == sum(g['profiled'] and bool(g['papers']) for g in groups)
    for link in nav.select('a'):
        path = link['href'].lstrip('/') + 'index.html'
        assert path in output
        page = BeautifulSoup(output[path], 'html.parser')
        assert page.select_one('footer a[href="/research/"]').get_text() == 'Named collections'
    for path, raw in output.items():
        if path.endswith('.html'):
            assert 'research collections' not in raw.casefold()
    homepage = BeautifulSoup((ROOT / 'index.html').read_text(), 'html.parser')
    assert homepage.select_one('.named-collections') == nav.nav
    assert homepage.select_one('.new-publications').find_next('nav')['class'] == ['named-collections']



def test_usenix_security_and_soups_share_one_collection(collection_site):
    path = 'research/collections/soups/'
    legacy = 'research/collections/usenix-security/'
    rows = papers(2)
    rows[0].update(collection_source='USENIX Security Symposium', venue='35th USENIX Security Symposium')
    rows[1].update(collection_source='SOUPS', venue='SOUPS proceedings')
    output = build(collection_site, rows)
    page = soup(output, path)
    assert page.h1.get_text() == 'SOUPS / USENIX collection'
    assert {heading.get_text() for heading in page.select('li.paper h3')} == {paper['title'] for paper in rows}
    assert all(paper['venue'] in page.get_text() for paper in rows)
    assert page.find('a', href='https://soups.page/')
    assert page.find('a', href='https://www.usenix.org/conference/usenixsecurity26/technical-sessions')
    source_section = soup(output, 'research/').select_one('#source-collections')
    assert source_section.find('a', href='/' + path).get_text() == 'SOUPS / USENIX'
    assert not source_section.find('a', href='/' + legacy)
    assert legacy not in output['sitemap.xml']
    assert soup(output, legacy).select_one('meta[http-equiv="refresh"]')['content'] == '0;url=/' + path
