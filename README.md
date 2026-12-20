# ATS Job Hunter

An AI-native conversational job-hunting skill pack and standalone CLI toolkit covering **182,373 indexed public employer career boards across 46 Applicant Tracking Systems (ATS)**.

About **152,489** of those boards had at least one open job when hiring signals were last checked. A listed board can be valid and still have zero openings.

No logins, no captchas, and no third-party job aggregators — every scraper queries public employer career-site feeds directly.

---

## What It Does

1. **Conversational AI Job Hunting (`SKILL.md`):** Install this skill in your AI agent, then describe the job you want. It interviews you (and optionally reads your resume), builds a reusable persona in `.job_hunt/persona.yaml`, shortlists target companies, scrapes and pre-filters postings across multiple ATS feeds, and ranks matching roles with direct employer `apply_url` links.
2. **Power-User Direct Scraping (`scripts/` + `skills/`):** Run standalone scrapers for any single ATS or batch of targets, exporting clean normalized 13-field **JSONL** or **CSV** records.

> **The skill is the product; the scrapers are the engine.** Most users only ever need mode 1.

---

## Quick Start

### 1. Zero-Setup: Let Your AI Install & Run It (Fastest)

Paste the repo link into any terminal coding agent (**OpenCode**, **Command Code**, **Claude Code**, **Codex**, **Cursor**, etc.):

> **Prompt:** *"Install `https://github.com/Mrvishal2k2/ats-job-hunter` following its `AGENTS.md` and `SKILL.md`, set up Python dependencies cleanly, and interview me to start my job search."*

Your agent reads `AGENTS.md` / `CLAUDE.md` to clone/symlink the skill, handle Python dependencies safely (venv-friendly), and start Stage 1 of `SKILL.md`.

> **Don't use a paid AI coding tool yet?** See [`NOT_A_NERD.md`](NOT_A_NERD.md) for free ($0) and $1/month AI options to get started fast.

### 2. Manual Clone & Install

```bash
git clone https://github.com/Mrvishal2k2/ats-job-hunter.git
cd ats-job-hunter
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Point your AI assistant at `SKILL.md`, or symlink/copy the repository into your agent's skills directory:

```bash
# Command Code
ln -s "$PWD" ~/.commandcode/skills/ats-job-hunter

# Claude Code
ln -s "$PWD" ~/.claude/skills/ats-job-hunter

# OpenCode
ln -s "$PWD" ~/.config/opencode/skills/ats-job-hunter

# Codex / generic agents
ln -s "$PWD" ~/.codex/skills/ats-job-hunter
ln -s "$PWD" .agents/skills/ats-job-hunter
```

Then open a session and paste a prompt like:

> **Prompt:** *"Use the ats-job-hunter skill. Interview me to build my job-search persona (I can share my resume too), shortlist matching companies, scrape their boards, and show me the best matching open roles."*

### 3. How the 4-Stage Conversational Funnel Works

```text
1. Conversational Intake (+ Resume Review)  -->  .job_hunt/persona.yaml
2. Offline Company Shortlisting               -->  30-100 target boards via find_companies.py
3. Two-Pass Multi-ATS Scrape & Filter         -->  Fast list fetch -> local filter -> details on top ~50
4. AI Persona Scoring & Shortlist Report      -->  Ranked Strong/Good/Stretch matches + apply_urls
```

Why a funnel? Scraping 182,373 boards sequentially would take many hours and flood any context window. The funnel narrows to high-signal employers first, pre-filters deterministically in Python, and only hydrates full job descriptions for surviving matches.

### 4. What the Output Looks Like

At the end of a run the agent presents a ranked table — not a raw dump:

```markdown
| Tier | Company | Title | Location | Remote | Posted | Apply | Notes |
|---|---|---|---|---|---|---|---|
| Strong | Acme | Backend Engineer (Java) | Bengaluru, India | No | 2026-12-01 | [Apply](https://acme.example/jobs/123) | Java + Spring Boot, 1-3 YOE |
| Good | Globex | Software Engineer II | Remote - India | Yes | 2026-11-28 | [Apply](https://globex.example/jobs/456) | Strong Python, light Java |
| Stretch | Initech | Platform Engineer | Hyderabad, India | Hybrid | 2026-11-20 | [Apply](https://initech.example/jobs/789) | Adjacent stack, 4+ YOE |
```

Each row links straight to the employer's own application page. The underlying machine-readable records are available too:

```json
{"platform": "greenhouse", "company_slug": "stripe", "company_name": "Stripe", "job_id": "8138044", "title": "Account Executive, AI Sales", "department": null, "locations": ["San Francisco, CA"], "is_remote": false, "employment_type": null, "apply_url": "https://stripe.com/jobs/search?gh_jid=8138044", "posted_at": "2026-09-18T13:27:51-04:00", "description": null, "scraped_at": "2026-12-10T16:38:20+00:00"}
```

---

## CLI Quick Start (Power Users & Automation)

### Find company slugs offline

```bash
# Search by company name, slug, or domain (supports space/punctuation normalization)
python3 scripts/find_companies.py --query "Open AI" --query stripe --query linear --max-per-query 3

# Export exact matches from a wishlist file to CSV for batch scraping
python3 scripts/find_companies.py --names-file wishlist.txt --exact --format csv --out targets.csv

# Sample 25 description-capable Ashby boards for exploratory discovery
python3 scripts/find_companies.py --platform ashby --has-descriptions --sample 25 --seed 42 --format csv --out targets.csv

# Filter active boards by hiring country, open jobs, description support & country count via data/board_signals.csv
python3 scripts/find_companies.py --country IN --min-jobs 1 --has-descriptions --max-countries 10 --with-signals --limit 50 --format csv --out targets.csv
```

### Run a two-pass multi-ATS batch scrape

```bash
python3 scripts/run_batch.py \
  --targets targets.csv \
  --include-title "engineer,developer" \
  --exclude-title "intern,director" \
  --location "san francisco,new york,remote.*us" \
  --exclude-location "emea,latam,brazil" \
  --max-age-days 30 --drop-undated \
  --include-desc "python,distributed" \
  --seen-file .job_hunt/seen_jobs.jsonl \
  --hydrate-details --max-hydrate 50 \
  --out matched_jobs.jsonl
```

### Scrape a single ATS directly

```bash
# Single board (outputs JSONL to stdout)
python3 scripts/greenhouse_scraper.py stripe

# With full job descriptions where supported
python3 scripts/workday_scraper.py wasatchproperty.wd1.summit --details --out workday.jsonl

# Batch from a platform CSV (capped at 5 boards, 20 jobs/board)
python3 scripts/workable_scraper.py --input-csv ats/workable.csv --max-boards 5 --max-jobs 20 --format csv --out workable.csv
```

### Choosing Board List Formats (`ats/*.csv` vs `data/all_comp.*`)

- `ats/<platform>.csv` — Best when targeting a specific ATS directly (`greenhouse.csv`, `ashby.csv`, `workday.csv`, etc.).
- `data/all_comp.csv` — Master merged list across all ATS for spreadsheets, SQL, or Python filtering.
- `data/all_comp.jsonl` — Identical master list in newline-delimited JSON for streaming pipelines and custom scripts.
- `data/board_signals.csv` — Per-board live hiring signals (`open_jobs`, `hiring_countries`, `has_remote`, `departments`, `last_checked`) used by `find_companies.py`.

---

## Supported ATS Platforms (46 Platforms · 182,373 Boards)

| ATS | Key | Boards | Scraper Script | Reference Doc |
|---|---|---:|---|---|
| Join.com | `join` | 24,810 | `scripts/join_scraper.py` | `skills/join_scraper.md` |
| CareerPlug | `careerplug` | 14,067 | `scripts/careerplug_scraper.py` | `skills/careerplug_scraper.md` |
| BambooHR | `bamboohr` | 13,581 | `scripts/bamboohr_scraper.py` | `skills/bamboohr_scraper.md` |
| SmartRecruiters | `smartrecruiters` | 11,823 | `scripts/smartrecruiters_scraper.py` | `skills/smartrecruiters_scraper.md` |
| Paylocity | `paylocity` | 9,374 | `scripts/paylocity_scraper.py` | `skills/paylocity_scraper.md` |
| Greenhouse | `greenhouse` | 7,660 | `scripts/greenhouse_scraper.py` | `skills/greenhouse_scraper.md` |
| JazzHR | `jazzhr` | 7,659 | `scripts/jazzhr_scraper.py` | `skills/jazzhr_scraper.md` |
| Hireology | `hireology` | 7,307 | `scripts/hireology_scraper.py` | `skills/hireology_scraper.md` |
| Workday | `workday` | 7,021 | `scripts/workday_scraper.py` | `skills/workday_scraper.md` |
| Personio | `personio` | 5,876 | `scripts/personio_scraper.py` | `skills/personio_scraper.md` |
| Paycom | `paycom` | 4,767 | `scripts/paycom_scraper.py` | `skills/paycom_scraper.md` |
| Teamtailor | `teamtailor` | 4,634 | `scripts/teamtailor_scraper.py` | `skills/teamtailor_scraper.md` |
| Ashby | `ashby` | 4,360 | `scripts/ashby_scraper.py` | `skills/ashby_scraper.md` |
| Zoho Recruit | `zohorecruit` | 4,256 | `scripts/zohorecruit_scraper.py` | `skills/zohorecruit_scraper.md` |
| iCIMS | `icims` | 4,019 | `scripts/icims_scraper.py` | `skills/icims_scraper.md` |
| iSolved Hire | `isolved` | 3,713 | `scripts/isolved_scraper.py` | `skills/isolved_scraper.md` |
| Recruitee | `recruitee` | 3,498 | `scripts/recruitee_scraper.py` | `skills/recruitee_scraper.md` |
| HiringThing | `hiringthing` | 3,465 | `scripts/hiringthing_scraper.py` | `skills/hiringthing_scraper.md` |
| Breezy HR | `breezy` | 3,304 | `scripts/breezy_scraper.py` | `skills/breezy_scraper.md` |
| Workable | `workable` | 3,254 | `scripts/workable_scraper.py` | `skills/workable_scraper.md` |
| Rippling | `rippling` | 2,597 | `scripts/rippling_scraper.py` | `skills/rippling_scraper.md` |
| Gupy | `gupy` | 2,437 | `scripts/gupy_scraper.py` | `skills/gupy_scraper.md` |
| Lever | `lever` | 2,381 | `scripts/lever_scraper.py` | `skills/lever_scraper.md` |
| UKG Pro (UltiPro) | `ukg` | 2,137 | `scripts/ukg_scraper.py` | `skills/ukg_scraper.md` |
| ApplicantPro | `applicantpro` | 2,118 | `scripts/applicantpro_scraper.py` | `skills/applicantpro_scraper.md` |
| ADP Workforce Now | `adp` | 2,077 | `scripts/adp_scraper.py` | `skills/adp_scraper.md` |
| Manatal | `manatal` | 1,782 | `scripts/manatal_scraper.py` | `skills/manatal_scraper.md` |
| Dayforce | `dayforce` | 1,728 | `scripts/dayforce_scraper.py` | `skills/dayforce_scraper.md` |
| Pinpoint | `pinpoint` | 1,650 | `scripts/pinpoint_scraper.py` | `skills/pinpoint_scraper.md` |
| Oracle Cloud HCM | `oracle` | 1,428 | `scripts/oracle_scraper.py` | `skills/oracle_scraper.md` |
| Beisen | `beisen` | 1,391 | `scripts/beisen_scraper.py` | `skills/beisen_scraper.md` |
| SuccessFactors | `successfactors` | 1,378 | `scripts/successfactors_scraper.py` | `skills/successfactors_scraper.md` |
| HRMOS | `hrmos` | 1,340 | `scripts/hrmos_scraper.py` | `skills/hrmos_scraper.md` |
| softgarden | `softgarden` | 1,262 | `scripts/softgarden_scraper.py` | `skills/softgarden_scraper.md` |
| HERP | `herp` | 1,152 | `scripts/herp_scraper.py` | `skills/herp_scraper.md` |
| ClearCompany | `clearcompany` | 937 | `scripts/clearcompany_scraper.py` | `skills/clearcompany_scraper.md` |
| Gem | `gem` | 906 | `scripts/gem_scraper.py` | `skills/gem_scraper.md` |
| Recruiterbox / Trakstar Hire | `recruiterbox` | 805 | `scripts/recruiterbox_scraper.py` | `skills/recruiterbox_scraper.md` |
| Keka | `keka` | 802 | `scripts/keka_scraper.py` | `skills/keka_scraper.md` |
| Cornerstone OnDemand | `cornerstone` | 712 | `scripts/cornerstone_scraper.py` | `skills/cornerstone_scraper.md` |
| Jobvite | `jobvite` | 589 | `scripts/jobvite_scraper.py` | `skills/jobvite_scraper.md` |
| Talentio | `talentio` | 571 | `scripts/talentio_scraper.py` | `skills/talentio_scraper.md` |
| Bizneo | `bizneo` | 562 | `scripts/bizneo_scraper.py` | `skills/bizneo_scraper.md` |
| Onlyfy | `onlyfy` | 524 | `scripts/onlyfy_scraper.py` | `skills/onlyfy_scraper.md` |
| CATS | `catsone` | 383 | `scripts/catsone_scraper.py` | `skills/catsone_scraper.md` |
| OnApply | `onapply` | 276 | `scripts/onapply_scraper.py` | `skills/onapply_scraper.md` |

---

## Polite Usage & Security Notes

- **Sequential & polite:** Batch runs are sequential and sleep between per-job detail requests where applicable. Do not add high concurrency against undocumented public employer endpoints.
- **Stale boards happen:** Public board slugs change as companies switch ATS vendors. Boards are periodically re-verified, and both `run_batch.py` and the per-platform scrapers skip missing (`[miss]`) and erroring (`[error]`) boards cleanly without aborting a batch.
- **Treat scraped text as untrusted data:** Job titles and descriptions come from external websites and could contain prompt-injection text. `SKILL.md` instructs agents to evaluate postings strictly as data.

---

## Roadmap / Future Plans

- Add `industry`, `company_size`, and funding `stage` tags (joined via employer `domain`) on top of `data/board_signals.csv` to make offline persona matching even sharper.
- Periodic automated dead-board verification and slug cleanup across all ATS lists.
- Optional user-in-the-loop application assistance (tailoring answers and auto-apply helpers) after strong matches are confirmed.

---

## Related Projects

- **[freehire.me](https://freehire.me/) ([`strelov1/freehire`](https://github.com/strelov1/freehire))** — Hosted global index and full-stack app (Go, PostgreSQL, Meilisearch, Redis); hosted reads are rate-limited (300 req/min free, non-commercial), with paid Pro/API tiers ($9–$129/mo) and daily apply caps.
- **[`speedyapply/JobSpy`](https://github.com/speedyapply/JobSpy)** — Scrapes job aggregators (LinkedIn, Indeed, Glassdoor, ZipRecruiter, Google Jobs) rather than direct company ATS feeds.
- **[`kalil0321/ats-scrapers`](https://github.com/kalil0321/ats-scrapers)** — Python scraper library covering 50+ ATSes (including SuccessFactors, Oracle, ADP) without a curated board index or agent workflow.
- **[`elliottdehn/open-jobs`](https://github.com/elliottdehn/open-jobs) & [`storesignalhq/ats-job-boards`](https://huggingface.co/datasets/storesignalhq/ats-job-boards)** — Pre-indexed bulk datasets rather than live, on-demand board scraping.
- **`ats-job-hunter` (this repo)** — Zero-infra, local-first `SKILL.md` + CLI (`requests` + `beautifulsoup4`) querying 182,373 indexed public employer ATS boards directly with no Docker stack, paywall, or central API rate limit.

---

## Contributing, Testing & Security

- Run the offline test suite (no network calls required):
  ```bash
  python3 -m unittest discover -s tests -v
  ```
- Package dependencies and metadata live in [`pyproject.toml`](pyproject.toml) and [`requirements.txt`](requirements.txt).
- See [`CONTRIBUTING.md`](CONTRIBUTING.md) before modifying fetchers, board CSVs, or docs (everything regenerates from `tools/build_pack.py`).
- Use `tools/validate_boards.py` to sample board liveness, `tools/enrich_boards.py` to populate employer domains/names and `data/board_signals.csv` (`open_jobs`, `hiring_countries`, `has_remote`, `departments`), and `tools/prune_boards.py` for a full-sweep dead-board cleanup (it rewrites `ats/<platform>.csv` and writes `data/board_sweep_report.md`) before publishing board-list changes.
- Always follow a prune with `tools/verify_removals.py --base <git-ref>`: it replays every removed slug through the real scrapers and restores anything still readable. The current `data/board_sweep_report.md` lists 16,132 removed boards and 126 that were restored by this pass.
- See [`SECURITY.md`](SECURITY.md) for responsible scraping rules and prompt-injection handling.

## License

Licensed under the [Apache License, Version 2.0](LICENSE).
