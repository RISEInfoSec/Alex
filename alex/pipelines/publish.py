from __future__ import annotations
from alex.resource_types import public_fields
import csv
import pandas as pd
from alex.editorial_exclusions import filter_frame
from alex.metadata_holds import filter_frame as filter_metadata_holds
import json
import os
from datetime import datetime, timezone
from alex.utils.io import load_df, save_df, save_json, root_file
from alex.utils.text import split_multi
from alex.collections import generate
from alex.publication_dates import row_publication_fields
from alex.research_context import historical_only


def _quality_tier(score: object) -> str:
    """Derive a display-tier from total_quality_score.

    Replaces the LLM-assigned Quality_Tier (which always returned "Standard"
    because the prompt offered no criteria). Bands chosen to match the
    distribution observed Apr 25–28: most papers cluster 50–70, so 75+ is
    the meaningful "high quality" cut and <60 separates exploratory work.
    """
    try:
        s = float(score) if score not in ("", None) else 0.0
    except (TypeError, ValueError):
        s = 0.0
    if s >= 75:
        return "High"
    if s >= 60:
        return "Standard"
    return "Exploratory"


def _paper_keys(paper: dict) -> set[str]:
    # Use bibliographic identity, never the sequential frontend id.
    keys = set()
    for field in ('doi', 'source_url', 'title'):
        value = str(paper.get(field, '')).strip().casefold()
        if value:
            keys.add(f'{field}:{value}')
    return keys


def run(record_collection: bool = False) -> None:
    public_csv = root_file("data", "osint_cyber_papers.csv")
    papers_json = root_file("data", "papers.json")
    status_path = root_file("data", "collection_status.json")
    previous = json.loads(papers_json.read_text()) if papers_json.exists() else []
    previous_keys = set().union(*(_paper_keys(p) for p in previous)) if previous else set()
    df = load_df(root_file("data", "accepted_classified.csv"))
    if df.empty:
        print("No classified accepted corpus to publish.")
        # Write empty outputs so downstream workflows can `git add` without
        # failing. The workflow's `git diff --cached --quiet || commit` guard
        # means nothing gets committed if content is unchanged.
        if not papers_json.exists():
            save_df(public_csv, pd.DataFrame())
            save_json(papers_json, [])
        generate(root_file(), previous)
        return

    df = filter_frame(df, root_file("config", "corpus_exclusions.json"))
    df = filter_metadata_holds(df, root_file("config", "corpus_metadata_holds.json"))

    # Pandas reads empty CSV cells as NaN, which json.dumps would emit as
    # literal `NaN` (invalid JSON). Coerce to empty strings before export.
    df = df.astype(object).where(df.notna(), "")

    # Keep exact CSV text for content-bound resources. Pandas inference can
    # turn an integer year into a float in a mixed corpus or treat "NA" as null.
    with root_file("data", "accepted_classified.csv").open(newline="", encoding="utf-8") as stream:
        csv.field_size_limit(100000000)
        raw_rows = list(csv.DictReader(stream))
    public = df.copy()

    papers = []
    for i, (_, row) in enumerate(public.iterrows()):
        doi = str(row.get("doi", "")).strip()
        src = str(row.get("source_url", "")).strip()
        verified_link = str(row.get("verified_public_link", "")).strip()
        link = src if verified_link and verified_link == src else (f"https://doi.org/{doi}" if doi else src)
        papers.append({
            "id": i + 1,
            "title": row.get("title", ""),
            "author": row.get("authors", ""),
            "year": row.get("year", ""),
            "apwg_year": row.get("apwg_year", ""),
            "publication_year_source": row.get("publication_year_source", ""),
            "venue": row.get("venue", ""),
            "summary": row.get("abstract", ""),
            "keywords": split_multi(row.get("Keywords", "")),
            "osint_source": split_multi(row.get("OSINT_Source_Types", "")),
            "category": row.get("Category", ""),
            "collection_source": row.get("collection_source", ""),
            "collection_url": row.get("collection_url", ""),
            "apwg_source_url": row.get("apwg_source_url", ""),
            "investigation_type": row.get("Investigation_Type", ""),
            "tags": split_multi(row.get("Tags", "")),
            "link": link,
            "source_url": src,
            "doi": doi,
            "seminal": str(row.get("Seminal_Flag", "FALSE")).upper() == "TRUE",
            "quality_tier": _quality_tier(row.get("total_quality_score", 0)),
            "retrieved": row.get("retrieved_at", ""),
        })
        # Preserve explicit optional editorial metadata without classifying by age.
        if row.get("publication_date", ""):
            papers[-1]["publication_date"] = str(row["publication_date"])
        if str(row.get("historical_only", "")).strip():
            papers[-1]["historical_only"] = historical_only(dict(row))
    for paper, (index, row) in zip(papers, public.iterrows()):
        paper.update(row_publication_fields(row))
        raw = raw_rows[index]
        fields = public_fields(raw)
        if fields:
            # Public content must be the same values whose binding was checked.
            for source, target in (("title", "title"), ("authors", "author"),
                                   ("abstract", "summary"), ("source_url", "source_url"),
                                   ("doi", "doi"), ("venue", "venue")):
                paper[target] = raw.get(source, "")
            paper["year"] = int(raw["year"]) if raw["year"].isdigit() else raw["year"]
            paper["link"] = "https://doi.org/" + raw["doi"] if raw.get("doi") else raw["source_url"]
            for key, value in raw.items():
                public.at[index, key] = value
        paper.update(fields)
    # Validate every resource before replacing either public output.
    save_df(public_csv, public)
    save_json(papers_json, papers)
    generate(root_file(), papers)
    if record_collection:
        run_id = os.environ.get("GITHUB_RUN_ID", "")
        old_status = json.loads(status_path.read_text()) if status_path.exists() else {}
        # Re-running the same Actions run must not overwrite its count with zero.
        if not run_id or old_status.get("run_id") != run_id:
            new_count = sum(not (_paper_keys(p) & previous_keys) for p in papers)
            save_json(status_path, {
                "last_collection": datetime.now(timezone.utc).isoformat(),
                "new_papers_added": new_count,
                "total_papers": len(papers),
                "run_id": run_id,
            })
    print(f"Published {len(papers)} papers")
