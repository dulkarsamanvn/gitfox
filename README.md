# GitFox

[![CI](https://github.com/dulkarsamanvn/gitfox/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/dulkarsamanvn/gitfox/actions/workflows/ci.yml)

GitFox reviews public GitHub pull requests with an AI model and shows findings that
are checked against the actual diff. Paste a PR link, preview which files will be
reviewed, run the review, and read the findings by severity, each with evidence, a
suggested fix, and a link to the exact line on GitHub.

> **Findings need human verification.** The model can be wrong or miss issues.
> GitFox removes findings it cannot tie to the diff, but a finding that passes
> those checks is still a suggestion, not a verdict.

## What it does

1. **Fetch** the PR's metadata and changed files from the GitHub API (public repositories only).
2. **Select** text patches within size limits. Generated files, lockfiles, binaries,
   and oversized patches are skipped, and every skip is shown with its reason.
3. **Analyze** the selected patches with OpenAI, Anthropic Claude, or Google Gemini,
   asking for structured JSON findings.
4. **Validate** each finding: its file must be one of the selected files and its
   evidence must appear in that file's patch. A line that is not an added line is
   cleared. Duplicates are dropped.
5. **Save** the report, coverage, and findings in PostgreSQL, and show them in the
   browser along with the review history.

The steps run as a [LangGraph](https://langchain-ai.github.io/langgraph/) workflow
in the FastAPI backend. Reviews run in the background; the page updates while they run.

```mermaid
flowchart LR
    browser(["Browser"]) --> web["Web app<br/>React, nginx :8080"]
    browser -- "JSON requests" --> api["FastAPI :8001<br/>LangGraph review workflow"]
    api -- "PR metadata and patches" --> github["GitHub API"]
    api -- "selected patches" --> model["OpenAI, Anthropic,<br/>or Gemini"]
    api -- "reviews and findings" --> db[("PostgreSQL")]
```

The [architecture guide](docs/architecture.md) shows each workflow step, a review's
path from the browser through the backend, what is stored, and the trust boundaries.

| Part | Technology |
|---|---|
| API and workflow | Python 3.13, FastAPI, LangGraph, Pydantic, HTTPX |
| Storage | PostgreSQL 17, SQLAlchemy, Alembic |
| Web app | React, TypeScript, Vite, TanStack Query |
| Tests | pytest, Playwright |

## Quick start with Docker

Requires [Docker Desktop](https://www.docker.com/products/docker-desktop/) (or
Docker Engine with Compose v2.24+).

```powershell
git clone https://github.com/dulkarsamanvn/gitfox.git
cd gitfox
Copy-Item backend/.env.example backend/.env
```

Edit `backend/.env`:

- Set `POSTGRES_PASSWORD` to a new password using letters and digits.
- Optional: set `GITHUB_TOKEN` (a token with no scopes is enough) to raise GitHub's
  rate limit from 60 to 5,000 requests per hour.
- Optional: set a model key here, or add it later in the app.

Start everything:

```powershell
docker compose --env-file backend/.env up -d --build --wait
```

Open <http://127.0.0.1:8080>. Under **LLM configuration**, choose a provider, enter a
model ID and API key, click **Test connection**, then **Save configuration**. Paste a public PR URL,
click **Preview PR**, then **Run AI review**.

| Address | Service |
|---|---|
| <http://127.0.0.1:8080> | Web app |
| <http://127.0.0.1:8001/docs> | API documentation |
| `127.0.0.1:5433` | PostgreSQL |

Pass `--env-file backend/.env` to every `docker compose` command (for example
`docker compose --env-file backend/.env logs api` or `... down`). The API applies
database migrations each time it starts. Saved model settings are kept in the
`llm_settings` volume and the database in `postgres_data`; `down -v` deletes both.

## Local development

For hot reload, run only PostgreSQL in Docker and the API and web app on your machine.
Stop the `api` and `web` containers first if they are running, since they use the same
ports: `docker compose --env-file backend/.env stop api web`.

```powershell
docker compose --env-file backend/.env up -d --wait db
cd backend
.\env\Scripts\python.exe -m alembic upgrade head
.\env\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8001
```

In a second terminal:

```powershell
cd frontend
npm run dev
```

Open <http://127.0.0.1:5173>. First-time setup of the Python environment and Node
dependencies is described in [backend/README.md](backend/README.md) and
[frontend/README.md](frontend/README.md).

## Configuration

Settings come from environment variables or `backend/.env`. See
[backend/.env.example](backend/.env.example) for every option.

| Setting | Default | Purpose |
|---|---|---|
| `POSTGRES_PASSWORD`, `DATABASE_URL` | none | Database credentials (Compose builds the URL itself) |
| `GITHUB_TOKEN` | none | Optional; raises GitHub's rate limit |
| `LLM_PROVIDER`, `OPENAI_*`, `ANTHROPIC_*`, `GEMINI_*` | `openai` | Initial model settings; the app's LLM settings take precedence once saved |
| `MAX_REVIEW_FILES`, `MAX_PATCH_CHARS`, `MAX_FILE_PATCH_CHARS` | 10, 20,000, 10,000 | How much of a PR is selected for review |
| `LLM_MAX_INPUT_TOKENS`, `LLM_MAX_OUTPUT_TOKENS` | 16,000, 16,000 | Token budget per model call; larger reviews are refused before the call |
| `LLM_TIMEOUT_SECONDS` | 180 | Time limit per model call |
| `LLM_MAX_RETRIES`, `LLM_RETRY_MAX_WAIT_SECONDS` | 1, 30 | Retries after rate limits, 5xx errors, and connection failures |
| `MAX_CONCURRENT_REVIEWS` | 2 | Reviews running at once; more get HTTP 429 |
| `REVIEW_RATE_LIMIT_PER_HOUR` | 20 | Reviews each client may start per hour |
| `ALLOW_REMOTE_REVIEWS` | `false` | Let other machines use the review endpoints |
| `TRUSTED_LOCAL_NETWORKS` | none | Private networks treated as this computer (set by Compose) |
| `LLM_SETTINGS_FILE` | `backend/.llm-settings.json` | Where saved model settings and keys are stored |

## Security defaults

- **Local only.** Reviews and model settings can be used only from this computer and
  from the app's own origins. Docker publishes every port on `127.0.0.1`.
  GitFox has no user accounts; do not expose it to a network without adding your own
  authentication in front of it.
- **Keys stay on the server.** Model keys are stored in the backend's settings file
  and are never returned by the API. Errors never include provider responses or keys.
- **Spending limits.** Each review has an input and output token budget, a per-client
  hourly limit, and a cap on reviews running at once.
- **Untrusted input.** Only `https://github.com/<owner>/<repo>/pull/<n>` links are
  accepted, and the backend only contacts fixed GitHub and model-provider addresses.
  Repository content is sent to the model as data, and nothing from the PR is run.
- **No source retention.** Patches are not stored; the database keeps file names,
  coverage, and findings (whose evidence quotes the diff).

## Evaluate review quality

Three labelled example PRs measure how many planted issues a model finds and how many
of its findings are useful, without GitHub. See
[Evaluate review quality](backend/README.md#evaluate-review-quality).

```powershell
cd backend
.\env\Scripts\python.exe -m evals.run --run
```

## API

| Endpoint | Purpose |
|---|---|
| `GET /health`, `GET /ready` | API is running; API can reach PostgreSQL |
| `POST /api/v1/pull-requests/preview` | Fetch a PR and show which files would be reviewed |
| `POST /api/v1/reviews` | Start a review (returns 202 and an ID) |
| `GET /api/v1/reviews`, `GET /api/v1/reviews/{id}` | Review history; one report with findings |
| `GET`/`POST /api/v1/llm/configuration`, `POST /api/v1/llm/test-connection` | Model settings |

Request and response details are in the interactive docs at <http://127.0.0.1:8001/docs>.

## Checks

Backend tests, lint, and database integration tests are described in
[backend/README.md](backend/README.md#verify); frontend type checking, build, and
browser tests in [frontend/README.md](frontend/README.md).

[CI](https://github.com/dulkarsamanvn/gitfox/actions/workflows/ci.yml) runs three jobs
on every push and pull request:

- **Backend:** lint, migrations on an empty PostgreSQL 17 database, all backend tests,
  and a dry run of the evaluation that checks the example PRs without calling a model.
- **Frontend:** type checking, production build, and Playwright tests with mocked API
  responses.
- **Docker:** builds both images, starts the full stack with Compose, and checks that
  migrations ran, the local-only endpoints answer from the host, other origins are
  refused, and the web app is served with its security policy.

CI uses its own throwaway database and needs no API keys.

## Limitations

- Public repositories only, and up to 300 changed files per PR.
- Only the selected patches are reviewed, without the rest of the repository, so
  issues that depend on unchanged code can be missed.
- One API process: rate limits and the running-review cap are kept in memory, and
  reviews running during a restart are marked failed.
- Behind a reverse proxy all clients appear as the proxy, so the local-only check and
  per-client limit no longer distinguish them.
