# pji-agent

The LLM agent code from the experiment documented in
[Part 2 of the SHORA trilogy](https://shora.ai/blog/crospector-part-2/) and its
[technical companion post](https://shora.ai/blog/part-2-technical-companion/).

## What this is

A two-machine extraction-and-journey pipeline that probes live retailer websites,
extracts structured product data via a state-of-the-art language model
(Bedrock Claude Opus 4.6), and reconstructs the full purchase journey from product
detail page (PDP) to cart with full evidence capture.

The experiment this codebase produced ran against 10.5 million product pages
across 1,056 French retailers from 480 locations. It is published here under MIT
license for educational and reproducibility purposes.

## Scope and disclaimer

This repository contains **everything required to reproduce the experiment**
documented in the companion post — the extraction agent, the journey agent, the
prompt scaffolding, the evidence-capture layout, the DynamoDB schema references,
and the Docker runtime. A reader who configures the required AWS resources and
provides their own credentials can run the pipeline against their own retailer
set and reproduce the failure modes the post describes.

This repository **does not contain the production wiring** that ran SHORA's full
experiment. To protect proprietary assets unrelated to the LLM agent itself, the
following classes of code and documentation are deliberately omitted: the
operations dashboard and its DynamoDB aggregation logic, the swarm orchestration
layer that coordinated multiple agent fleets, the guardian preflight and
auto-fix system, the validator API and its service mesh, the infrastructure-as-code
that provisioned the AWS resources, the operational state files and audit logs
that accumulated during the experiment, the internal architecture specs and
roadmap documents, and the unrelated codebases (deterministic engine, dashboard
frontend, internal tools) that share SHORA's monorepo but have nothing to do with
the agent. What is published here is the agent itself and the minimum
infrastructure files needed to run it, nothing more.

This is also not a production-ready commerce-monitoring system. The experiment
achieved a 9% end-to-end journey-navigation rate. The structural reasons behind
that result are documented in the
[companion blog post](https://shora.ai/blog/part-2-technical-companion/). A
reader considering a similar LLM-agent architecture is encouraged to read the
companion post before investing time or AWS credits in this approach. The
deterministic engine SHORA built after this experiment is a separate product,
sold at [shora.ai](https://shora.ai), and is not in this repository.

## Architecture

Two Docker services:

- **`orchestrator/`** — Catalog extraction. Discovers retailer category pages,
  crawls them, and sends rendered HTML to Bedrock Claude Opus 4.6 for product
  extraction. Records are written to DynamoDB.
- **`journey_orchestrator/`** — Per-product purchase journey. For each extracted
  product, navigates to the PDP, captures the price, clicks add-to-cart, navigates
  to the cart, captures the cart price, classifies the outcome, and uploads
  evidence to S3.

Both services use [Camoufox](https://github.com/daijro/camoufox) (an anti-detect
Firefox fork) driven by [Playwright](https://playwright.dev/) for browser
automation.

## Prerequisites

- AWS account with access to Bedrock (Claude Opus 4.6 in `eu-west-3`), DynamoDB,
  and S3.
- A DynamoDB table with the schema documented in
  [the technical companion post](https://shora.ai/blog/part-2-technical-companion/).
- An S3 bucket for evidence archival.
- Docker and Docker Compose.
- A machine with adequate CPU/RAM/disk for concurrent Camoufox browsers. The
  experiment used `c6i.8xlarge` (32 vCPU, 64 GB RAM) per service.

## Setup

```bash
git clone https://github.com/crospector/pji-agent.git
cd pji-agent
cp .env.example .env
# edit .env with your AWS credentials and resource names
```

Required environment variables (full list in `.env.example`):

| Variable | Purpose |
|---|---|
| `AWS_REGION` | AWS region for Bedrock, DynamoDB, S3 (default: `eu-west-3`) |
| `AWS_ACCESS_KEY_ID` | AWS access key |
| `AWS_SECRET_ACCESS_KEY` | AWS secret |
| `DYNAMODB_TABLE_NAME` | Your DynamoDB table |
| `S3_BUCKET` | Your evidence-archive bucket |
| `BROWSER_POOL_SIZE` | Concurrent browsers (default: 40 for extraction, 20 for journey) |

## Running

### Extraction (catalog discovery and product extraction)

```bash
docker compose up -d orchestrator
docker compose logs -f orchestrator
```

### Journey testing (per-product purchase journey)

```bash
docker compose -f docker-compose.journey.yml up -d
docker compose -f docker-compose.journey.yml logs -f
```

## Costs

The full experiment (10.5M product pages, 1,056 retailers, 480 locations) consumed
$32,341 of AWS spend over seven months. The line-by-line breakdown is in the
[financial companion post](https://shora.ai/blog/part-2-financial-companion/). For
partial reproduction on a small workload (a few retailers, a few thousand products,
a few hundred dollars of AWS spend), the pipeline is runnable on a single
`c6i.8xlarge` instance with the journey-orchestrator in light mode.

## What the agent could not do

Six of seven attempts to navigate a purchase journey ended in `JOURNEY_BLOCKED`,
not because of bot defenses (Camoufox bypassed ~92% of WAFs encountered), but
because of structural limitations of stateless next-token prediction applied to
multi-step web tasks across heterogeneous DOMs. The reasoning is the subject of
[Part 2's section "Why the architecture hit a ceiling"](https://shora.ai/blog/crospector-part-2/#why-the-architecture-hit-a-ceiling).

Independent third-party benchmarks predict the same ceiling:

- WebArena: best single-agent SOTA 74.3% on curated tasks (live leaderboard,
  Feb 2026), human baseline 78.24%.
- Online-Mind2Web: 2025 frontier 61% on realistic open-web tasks.
- OSWorld: best-model 12.24% vs human 72.36% (NeurIPS 2024).

References to all three benchmarks are in the companion post.

## License

MIT — see [LICENSE](LICENSE).

## Citation

If you reference this codebase in academic work, please cite:

```
SHORA (2026). pji-agent: An LLM-based purchase-journey instrumentation agent.
https://github.com/crospector/pji-agent
```

## Contact

Issues and pull requests welcome on this repository. For commercial questions about
the deterministic engine that succeeded this experiment, see
[shora.ai](https://shora.ai).
