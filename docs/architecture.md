# Architecture

GitFox has three parts: a React web app, a FastAPI backend that runs reviews as a
LangGraph workflow, and PostgreSQL. The backend is the only part that talks to
GitHub and to the model provider, and API keys never reach the browser.

## Components

Every port on this computer is published on `127.0.0.1` only.

```mermaid
flowchart TB
    browser(["Browser"])

    subgraph local["This computer"]
        direction LR
        web["Web app :8080<br/>React build, nginx"]
        routes["FastAPI routes :8001<br/>preview, reviews,<br/>LLM settings, health"]
        runner["Review runner<br/>background tasks"]
        workflow["LangGraph workflows<br/>preview and review"]
        settings[("LLM settings file<br/>model and API key")]
        db[("PostgreSQL :5433")]
    end

    subgraph internet["Internet"]
        direction LR
        github["GitHub REST API"]
        model["Model provider<br/>OpenAI, Anthropic, Gemini"]
    end

    browser -- "page" --> web
    browser -- "JSON" --> routes
    routes -- "preview" --> workflow
    routes -- "start review" --> runner --> workflow
    routes -- "history, reports" --> db
    routes -- "save, test" --> settings
    workflow -- "model and key" --> settings
    workflow -- "report and findings" --> db
    workflow -- "PR files" --> github
    workflow -- "selected patches" --> model
```

| Part | Code | Responsibility |
|---|---|---|
| Web app | [`frontend/src`](../frontend/src) | Preview form, review report with severity filter, history; validates every API response before showing it |
| API routes | [`backend/app/api`](../backend/app/api) | Request size and type limits, local-only access, hourly limit, safe error responses |
| Review runner | [`review_runner.py`](../backend/app/services/review_runner.py) | Runs reviews as background tasks, caps how many run at once, cancels them on shutdown |
| Workflows | [`backend/app/workflows`](../backend/app/workflows) | The preview and review graphs below |
| GitHub client | [`backend/app/integrations/github*.py`](../backend/app/integrations) | Public-PR checks, paginated file fetch, timeouts, rate-limit handling |
| Model adapter | [`llm_review.py`](../backend/app/integrations/llm_review.py) | One structured-output request per review for each provider, token budget, retries |
| Storage | [`review_store.py`](../backend/app/services/review_store.py) | Review status changes, report saved in one transaction, history queries |

## Review workflow

Both workflows share their first three steps. The **preview** graph stops after
`select_diffs` (preparing the model input only if patches were selected) and returns
the PR details and file selection without calling a model or saving anything. The
**review** graph continues:

```mermaid
flowchart TD
    start(["POST /api/v1/reviews"]) --> pending["Review saved as pending<br/>HTTP 202 with its ID"]
    pending --> running["run_review marks it running"]
    running --> fetch["fetch_pr<br/>PR metadata and changed files from GitHub"]
    fetch --> select["select_diffs<br/>bounded text patches; skip reasons for the rest"]
    select -- "no patch selected" --> persist
    select -- "patches selected" --> prepare["prepare_review_input<br/>instructions, diff as untrusted data, JSON schema"]
    prepare --> analyze["analyze_changes<br/>token budget, model call, one retry"]
    analyze --> validate["validate_findings<br/>check against the diff<br/>drop duplicates"]
    validate --> persist["persist_report<br/>coverage and findings in one transaction"]
    persist --> completed(["completed"])

    fetch -. "error" .-> failed(["failed, with an error code"])
    analyze -. "error" .-> failed
    persist -. "error" .-> failed
```

Any step that raises ends the review as `failed` with a stable error code such as
`github_rate_limited`, `llm_input_too_large`, or `llm_refused`; unexpected errors are
stored only as `internal_error`. Reviews still pending or running when the server
stops are marked failed on the next start.

The workflow state carries the PR metadata, the selection, the prepared model input,
the raw model output, and the validated review. The API key is looked up when
`analyze_changes` runs and never enters the state. Only the validated review leaves
the graph.

## A review from the browser

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant A as FastAPI
    participant W as Review workflow
    participant G as GitHub
    participant M as Model provider
    participant D as PostgreSQL

    B->>A: POST /api/v1/reviews (pr_url)
    Note over A: local-only check, hourly limit,<br/>running-review cap, model configured
    A->>D: insert review (pending)
    A-->>B: 202 (id, pending)
    A->>W: start in the background
    W->>D: mark running
    W->>G: pull request and changed files
    G-->>W: metadata and patches
    W->>M: selected patches and JSON schema
    M-->>W: summary and findings (JSON)
    W->>D: coverage and validated findings (completed)
    loop every 2 seconds while pending or running
        B->>A: GET /api/v1/reviews/{id}
        A->>D: load review
        A-->>B: status, coverage, findings
    end
```

## What is stored

| Table | Contents |
|---|---|
| `reviews` | PR URL, owner, repository, number, title, commit SHAs, status, summary, file counts, model, error code, timestamps |
| `review_files` | Each changed file's path, change counts, and whether it was reviewed or why it was skipped |
| `findings` | Severity, category, file, line, title, explanation, evidence quoted from the diff, suggestion, confidence |

Patches are not stored. Model settings, including API keys, are kept in the LLM
settings file on the backend, not in the database.

## Trust boundaries

- **Browser to backend.** Reviews and model settings accept only clients on this
  computer (loopback, or the Compose network that carries the host's requests) and
  only the app's own origins. Request bodies are limited to 4 KB of JSON.
- **Backend to GitHub and the model provider.** Only fixed HTTPS addresses are
  contacted; redirects are not followed, and responses are size-limited and validated.
- **Pull request content.** Titles, paths, and patches are untrusted. They are sent to
  the model as data with instructions not to follow them, nothing from a PR is
  executed, and model output is validated against the diff before it is saved or shown.
