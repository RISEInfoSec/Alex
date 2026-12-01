# APWG eCrime 2026 annual archive check

Checked **1 December 2026** using **America/Toronto** to select the current
conference year.

## Sources and scope

- Archive hub: https://ecrimeresearch.org/ecrime-research-papers
- Official 2026 event page: https://ecrimeresearch.org/events/ecrime2026
- Official accepted-paper page:
  https://apwg.org/ecrime-2026-lisboa-accepted-peer-reviewed-submissions
- Repository baseline:
  https://github.com/RISEInfoSec/Alex/commit/173bb3a8da1b16fa505ff7efd8921f92d2207e0d
- Live corpus checked:
  https://alex.riseinfosec.org/data/papers.json

The archive hub still ended at 2025. It was not treated as evidence of an empty
2026 conference year. The 2026 event page linked an official APWG page described
as the final roll of accepted peer-reviewed submissions. That page listed 14
papers, so the direct official listing is the coverage basis for this check.

Only records with `apwg_year=2026` were examined. Earlier conference years were
not backfilled.

## Result

- Official 2026 listings: **14**
- Exact live-corpus matches suppressed: **1**
- Genuinely new review candidates: **13**
- Ambiguous duplicate holds: **0**
- Live-corpus additions: **0**
- Publication approvals: **0**

**DarKnight: Retrieval-Guided Agentic Framework for Breaking Dark Web CAPTCHA
Gates** already exists in ALEX under DOI
`10.48550/arxiv.2610.19830`. The existing record is preserved and was not
re-added or overwritten.

The 13 new titles had no exact normalized-title match in the live corpus,
`config/apwg_pending_review.json`, `config/apwg_editorial_decisions.json`, or
the inspected APWG branches. The highest non-exact live-corpus title similarity
was 0.482. This diagnostic is not proof that every possible duplicate has been
eliminated; duplicate review remains a release prerequisite.

## Review queue

1. PhishTrace: Characterizing Phishing Websites from Dynamic Features
2. Understanding the Security Impact of Blocklist-based Anti-phishing Intelligence Services in Practice
3. All the Pieces Matter! A Six-stage Analysis of an Underground Fraud Ecosystem on Dread
4. A Tree-Structured Approach for Phishing Template and Attacker Attribution Analysis
5. Visa-Related Online Help-Seeking and Digital Scam Exposure: A Cross-Platform Security Measurement
6. "I'm in Boss. What Next?": Characterizing the Telegram Scam Support Ecosystem
7. Built to Last? Registration and DNS Strategies in Phishing Domain Survival
8. The Promise of Strategic Agentic Scambaiting
9. Visibility-Aware HTML Analysis through Renderer-Level Extraction
10. The “Allow” Reflex: Permission-Scope Misinterpretation as a Socio-Technical Exposure in Mobile Cybercrime
11. Suspected Foreign Influence Activity in Korean News Discussions on YouTube
12. Read This Paper to Get $50 Million:* An Analysis of Mobile Messaging Scams Using Reddit Data
13. PasteJacked: Detection and Characterization of Clipboard-Hijacking Attacks

## Holds and source policy

The queue deliberately keeps `year` and DOI empty. The APWG page identifies the
2026 conference year and announces future IEEE Xplore publication, but no exact
IEEE/Crossref deposit was verified for the 13 new titles at check time. An
announced future publisher record is not treated as an original publication
year or deposited DOI.

The official page contains explicit abstracts, but they were not copied into the
queue during the active shared OpenAlex provider cooldown. The user's existing
source preference is preserved: use a verified OpenAlex original abstract when
available, then an explicit APWG source as fallback. The queue records the
official abstract source and remains held for source reconciliation.

No PDF was downloaded or retained. No abstract was generated. Publisher and
venue remain separate from collection attribution
**APWG.org eCrimes Research**.

Every candidate is held for verified original publication year, DOI or explicit
no-DOI evidence, preferred-abstract reconciliation, human classification,
duplicate review, and the unchanged ALEX quality gate. The taxonomy, scoring
weights, thresholds, live corpus, `APWG_ENABLE_IMPORT`, and deployment state
are unchanged.
