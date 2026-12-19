# AI Candidate Sourcing & Job Matching

**Python + n8n + DeepSeek.** Monitors selected public Telegram groups for people looking for work, turns relevant posts into structured candidate profiles, matches them against open roles and sends recruiters a Telegram report when a match is worth reviewing.

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![n8n](https://img.shields.io/badge/n8n-2%20workflows-EA4B71?logo=n8n&logoColor=white)
![DeepSeek](https://img.shields.io/badge/LLM-DeepSeek%20API-4D6BFE)
![SQLite](https://img.shields.io/badge/SQLite-WAL-003B57?logo=sqlite&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![Tests](https://img.shields.io/badge/tests-1012%20passed-success)
![Status](https://img.shields.io/badge/status-in%20production-success)

![Cover](docs/screenshots/01_Cover.png)

> **Deployed and in active use · Synthetic data in this repository.** Example vacancies, chats, candidates and messages are fictional. Real sources, vacancies and credentials are configured outside the repository and are never committed.

---

This system is in daily use, and the design rule behind it is simple: do not let the model do arithmetic or make decisions. Here the AI returns facts with quotes from the post, and Python computes every score, so I can always explain why a candidate was or was not sent. The trade-off is more code and 16 written decisions to maintain, which is worth it when a wrong alert wastes a recruiter's time.

## At a glance

| | |
|---|---|
| **Business outcome** | Recruiters review only qualified, explained candidate matches instead of scrolling busy chats; the same person never triggers duplicate alerts. |
| **Core business rules** | Local prefilter before any paid AI call · AI extracts facts with evidence quotes, Python computes every score · unknown ≠ mismatch: unassessable criteria are excluded, not penalised · a report needs both a qualifying match score and at least 40/100 information coverage · per-candidate, per-role alert cooldown. |
| **Security by design** | HMAC-signed, replay-protected webhooks in both directions · strict secrets boundary (the parser never holds the bot token or AI key) · read-only Telegram access to an allow-list of public groups · non-root, hardened Docker image · secrets and personal data are git-ignored and checked in CI. |
| **Quality evidence** | 1,012 automated tests · strict `mypy` · `ruff` · JSON-schema drift check · CI with security and Docker-hardening jobs · 16 ADRs · pre-build gap analysis that validated the spec on a 35-message corpus. |
| **Start reading here** | [`PROJECT_LOGIC.md`](PROJECT_LOGIC.md) (business rules) → [`ARCHITECTURE.md`](ARCHITECTURE.md) → [`SECURITY.md`](SECURITY.md) → [`src/candidate_parser/matching/`](src/candidate_parser/matching) → [`docs/adr/`](docs/adr) |

---

## The problem

Recruiters searching public groups sift through job ads, promotions and chat noise to find the few people who actually say they are looking for work. For each one they assemble a profile by hand, compare it with vacancy requirements, and try to remember whether the same person already posted last week.

## The solution

The system does the first pass and leaves the decision to the recruiter:

1. **Read** new posts from an allow-list of public Telegram groups (live listener + catch-up from the last saved position).
2. **Prefilter locally** to remove obvious noise for free, before any AI call.
3. **Analyse with DeepSeek** through an n8n workflow: classify the post and extract role, skills, experience and location **with evidence quotes**.
4. **Validate and score in Python, deterministically.** The model returns enums and evidence, never numbers. Code computes two separate measures per vacancy:
   - **Match score:** how well the candidate fits the criteria that *can* be assessed.
   - **Information coverage:** how much of the vacancy's weighted criteria the post lets us assess at all.
5. **Gate the report:** sufficient coverage + qualifying match, no explicit conflicts or disqualifiers, no recent alert for the same candidate and role.
6. **Deliver** a concise report to the recruiters' Telegram chat via a second n8n workflow: profile summary, best match, criteria breakdown, what is still unknown, link to the original post.

## Screenshots

| Message filtering | Candidate profile |
|---|---|
| ![](docs/screenshots/02_Message_Filtering.png) | ![](docs/screenshots/03_Candidate_Profile.png) |
| **Job matching** | **Recruiter notification** |
| ![](docs/screenshots/04_Job_Matching.png) | ![](docs/screenshots/05_Recruiter_Notification.png) |
| **Information coverage** | **Technical architecture** |
| ![](docs/screenshots/06_Information_Coverage.png) | ![](docs/screenshots/07_Technical_Architecture.png) |

## Architecture

```mermaid
flowchart LR
    TG[Allow-listed public<br/>Telegram groups] -->|Telethon · read-only| IN[Ingestion<br/>live + catch-up]
    IN --> PF[Local prefilter]
    PF --> DB[(SQLite · WAL)]
    DB --> AW[Analysis worker<br/>rate limit · retries]
    AW -->|HMAC-signed request| N1[n8n · analysis workflow]
    N1 -->|JSON schema| DS[DeepSeek API]
    N1 -->|validated JSON| AW
    AW --> SC[Pydantic validation<br/>dedup · scoring · gate]
    SC --> DB
    DB --> RW[Report worker<br/>commit before send]
    RW -->|HMAC-signed request| N2[n8n · report workflow]
    N2 --> BOT[Telegram Bot API<br/>recruiter chat]
    N1 & N2 <--> R[(Redis nonce store)]
```

**Python makes every decision; n8n is a thin adapter.** The parser never holds the bot token or the DeepSeek key, and n8n never touches the database.

### Decisions and trade-offs (16 ADRs in [`docs/adr`](docs/adr))

| Decision | Why I chose it |
|---|---|
| **Model returns enums + evidence, code computes scores** (ADR-0005, 0006) | Scores are reproducible and explainable; unknown criteria are excluded from the denominator instead of silently counting as "no". |
| **Separate match score and information coverage** | A title-only post can score 100% on known criteria and still be held back for low coverage (35/100 vs the 40/100 minimum). |
| **Commit before send** (ADR-0008) | The delivery attempt is recorded before the irreversible send. An ambiguous result is held for manual review instead of risking a duplicate alert. |
| **HMAC-signed webhooks with replay protection** in both directions (ADR-0011, 0012) | Neither webhook can be used as an open relay; nonces are checked atomically in a Redis sidecar. |
| **SQLite single writer, own migration runner** (ADR-0004) | Simple operations with WAL, backups and tested restore procedures; 15 forward-only migrations. |
| **Fair round-robin analysis selection** (ADR-0014) | A backlog in one noisy group cannot starve the others. |
| **Secrets boundary enforced by tests** | Security tests fail if the parser process can see secrets it must not know, or if forbidden files are tracked. |

## Repository structure

```
src/candidate_parser/
  telegram/         Read-only Telethon adapter, allow-list, normalisation
  filtering/        Local prefilter and signals
  integrations/     Signed n8n clients, transport, HMAC signing
  matching/         Scoring, quality gate, report decision, formatter
  services/         Ingestion, analysis and report workers, candidate index
  storage/          SQLite repositories, migrations, backup
  domain/           Pydantic models, enums, results
n8n/workflows/      Analysis and report workflows (credential IDs are placeholders), mocks
schemas/            JSON Schemas generated from the Pydantic models (drift-checked in CI)
migrations/         SQL migrations
prompts/            System and user prompts for candidate analysis
config/             Example sources, filters and vacancy (real ones are git-ignored)
tests/              Unit, integration and security tests
docs/               ADRs, cost model, calibration, vacancy format, deployment runbook (reference procedure)
```

> Inline comments and internal engineering docs are written in Russian (the working language of the original team); the code, schemas and this overview are in English.

## Quality

- **1,012 automated tests** (unit, integration, security) · `ruff` · `mypy` (strict, 55 source files) · JSON-schema drift check · CI on every push.
- Reliability: bounded retries, recovery of missed posts, backup and restore scripts, dry-run recovery, sanitised error details in logs.

```bash
pip install -e ".[dev]"
pytest              # 1012 passed
ruff check . && mypy src/
```

## Security & privacy

| Threat or failure | Control in this build |
|---|---|
| Someone calling the n8n webhooks directly | Every request is HMAC-signed with a timestamp and nonce; n8n rejects stale or reused nonces atomically in Redis (ADR-0011, ADR-0012). |
| One compromised component exposing every secret | Secrets are split by component: the parser cannot see the bot token or the DeepSeek key, n8n cannot access the database. Security tests enforce the boundary. |
| AI output steering decisions | The model returns enums and evidence quotes validated by Pydantic and JSON Schema; thresholds and scores are computed in code. |
| Duplicate or lost recruiter alerts | Delivery is committed before the send; ambiguous results go to manual review instead of a retry that could duplicate. |
| Personal data leaking via the repository | Database, backups, Telethon sessions and real configs are git-ignored; CI fails if such files are tracked. Logs carry sanitised error details. |
| Container compromise | Non-root user (UID 10001), read-only filesystem, all capabilities dropped, `no-new-privileges`, pinned base image digest, no published ports. |

Details: [`SECURITY.md`](SECURITY.md).

## Operations & scale

- **Cost is bounded by design:** a local prefilter removes obvious noise before any paid AI call, and a per-day request budget is documented in [`docs/COST_MODEL.md`](docs/COST_MODEL.md).
- **More sources and roles are configuration:** groups come from an allow-list and vacancies from YAML files (see `config/*.example.yaml`); no code change is needed to add either.
- **Recovery:** missed posts are caught up from the last saved position; ambiguous deliveries go to manual review instead of being retried blindly.
- **Next step at higher volume (not built):** the single-writer SQLite store is the right fit for one recruiting team; a larger multi-team deployment would move storage to Postgres and the workers to a queue.

## Tech stack

Python 3.12 · Telethon · Pydantic · SQLite (WAL) · n8n · DeepSeek API · Telegram Bot API · Redis · Docker Compose · GitHub Actions

## My role

I designed and built the pipeline end to end: Telegram intake, filtering and matching logic, the DeepSeek integration and Telegram delivery through n8n, the security model (signed webhooks, secrets boundary), deployment, and validation with synthetic scenarios.

I built it with Claude Code as my pair programmer. The requirements, business rules, design decisions and testing are mine.

## Can be adapted for

Other approved sources and screening criteria, sending qualified matches to a CRM, ATS or Google Sheets, or monitoring tasks such as inbound leads and business opportunities.

---

*This repository is a portfolio showcase. See [LICENSE](LICENSE).*
