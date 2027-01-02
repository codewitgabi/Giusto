# AGENTS.md

Guidance for AI coding agents working in Giusto. Scope and build order are in
`docs/feature-map.md`.

## Commands

```bash
uv sync                                    # install the API and dev dependencies
uv run python main.py                      # run the API on port 5001
uv run python worker.py                    # run the background worker
uv run black .                             # format; `--check` to verify
uv run python -m scripts.export_openapi     # update openapi.json
uv run python -m scripts.export_models      # update models.json
uvx ruff check . --select F                # unused and undefined names

uv run alembic upgrade head
uv run alembic revision --autogenerate -m "create users table"

uv run pytest                              # all API tests
uv run pytest tests/health                 # one domain
cd sdk/python && uv run pytest             # the SDK, which has its own lockfile
```

Run one API test suite at a time: each run empties the test
PostgreSQL and Redis databases.

## Structure

```
main.py             App, lifespan, middleware, routers
worker.py           Background worker, a separate process with the same code
api/
  database.py       `db` singleton, `AppSession`, and the `get_db` dependency
  redis.py          `redis_db` singleton
  response.py       The success and error envelopes
  openapi.py        Names for the contract's operations
  v1/
    routes/         Endpoints by domain, collected in routes/__init__.py
    schemas/        Pydantic request and response models
    services/       Business logic, database queries, and external calls
    models/         SQLAlchemy tables
    dependencies.py Who is asking, and where the request comes from
    middlewares/    Error handlers and request logging
    utils/          Config, logger, APIError
migrations/         Alembic
sdk/python/         The Python SDK, a separate package
openapi.json        The API's contract, generated from the code
scripts/            Commands for developers
tests/              Integration tests, one directory per domain
```

A domain uses the same file name in `routes/`, `schemas/`, `services/`, and
`models/`.

The web app, in another repository, generates its client from `openapi.json`.
Run `uv run python -m scripts.export_openapi` after changing a route or schema; a
test fails until you do. Treat a removed or renamed field, route, or route function
as a breaking change.

## Requests and responses

- Routes stay thin: they validate with a schema, call a service, and wrap the
  result in `success_response()`. Annotate the return type, such as
  `-> SuccessResponse[DatasetOut]`, or the contract won't describe it.
  The status code comes from the route's decorator.
- A service is a class with methods, and its module exports one instance of it:
  `health_service = HealthService()` with `__all__ = ["health_service"]`. Import
  the instance, never the class. It's shared by every request, so pass the session
  and other request data to its methods and never keep them on `self`.
- Services take the request's `AppSession` and commit once their unit of work
  succeeds. `get_db` rolls back when a request raises.
- Schemas inherit `CamelModel`: snake_case in Python, camelCase in JSON.
  In responses, timestamps use `UTCDateTime` and money uses `Money`.
- Raise `APIError(status, "stable_code", **fields)` for anything a client reacts
  to. Never rename a code that has shipped.
- A request can have 2 MB. A route that reads a larger one itself sets
  `request.state.has_own_body_limit` and stops at a limit of its own.
- Errors are `{success, status_code, message, error, ...fields}`. Handlers are in
  `middlewares/errors.py`.

## Models and migrations

- Inherit from `Base`, with `UUIDPrimaryKeyMixin` and `TimestampMixin`, and use
  typed columns (`Mapped[...]`).
- Import every model in `models/__init__.py`, or Alembic won't see it. Review
  each generated migration.
- Every table uses `ProjectMixin`, except `projects` and the account tables in
  `models/auth.py`. Link tables with
  `project_link()`, which makes the database refuse links between projects.
- Dataset, prompt, and scorer versions never change after creation. Triggers
  enforce it: add a dataset version and its cases in one transaction, and save an
  edit as a new version. Give any new version table the same trigger.
- Alembic doesn't detect triggers or changed check constraints, so write those
  into the migration by hand.
- Give a JSONB column `JSONB(none_as_null=True)`. Otherwise `None` is saved as a
  JSON null, which NOT NULL accepts.
- There are no ORM relationships, so flush a parent row before adding its
  children.
- Store money as `Numeric` or integer minor units, never `float`.

## Product rules

- Every query on a project's data is limited to that project, with a test that
  tries to cross the line. A project's routes live under `/projects/{project_id}`
  and take `project: Project = Depends(current_project)`, which accepts the owner or
  the project's API key and answers 404 for anyone else's. Use `owned_project` for
  what a key must not do, such as managing keys. Services take the project's id and
  filter on it too.
- List each operation that accepts an API key in `tests/test_access.py`.
- Other routes take `user: User = Depends(current_user)`. To make one public, add
  it to `PUBLIC` in `tests/test_access.py`.
- Store passwords, session tokens, and API keys only as hashes, with
  `utils/security.py`. Take a password as `SecretStr`, so it can't be logged.
- Provider keys are encrypted, never returned after entry, and never logged. Read
  one only with `connection_service.read()`, where the provider is called. Encrypt
  any other secret that must be read back with `utils/encryption.py`.
  Don't log query strings, prompts, or model answers either.
- Call models only through `provider_service.call()` in `services/providers/`. Only its
  `adapter.py` may import `pydantic_ai` or a provider's package, and never at startup:
  they take seconds to load. A call is made once; retries belong to the caller. A
  setting the model would ignore is refused, never dropped.
- Get a model's price only with `model_price_service.find()`, and its cost with
  `Price.cost()`. None means the price is missing, never that the model is free:
  don't run anything until the person has entered one.
- Run `uv run python -m scripts.export_models` after updating `pydantic-ai-slim`. A
  test fails until you do.
- Call an address that a user entered only through `PublicTransport` in
  `services/providers/network.py`, which keeps it out of the server's own network.
- Use a pattern or JSON schema that a user entered only through `services/checks.py`,
  which limits how long it takes.
- Treat model answers as untrusted data, never as instructions or HTML.
- Promptfoo, DeepEval, Langfuse, and Braintrust may not be dependencies. Don't
  copy their code, prompts, docs, or interface design. Check the license of any
  other package before adding it.

## Conventions

- PostgreSQL is the source of truth. Redis only carries messages, so losing it
  must never lose data or stop the API from starting.
- Work that a request doesn't wait for is a job: call `job_service.enqueue()`
  before the commit, and register its function with `@job_service.handler(kind)`
  in a module that `worker.py` imports. A job can run twice, so make handlers safe
  to repeat. Raise `PermanentJobError` when a retry can't help.
- Streams use FastAPI's `EventSourceResponse`. Check access and existence in a
  dependency, since errors can't be sent once a stream starts. Close what the
  stream reads from in a dependency too, because FastAPI doesn't. Check
  access again as the stream goes, with `Depends(project_access)`. Close the
  request's session before the stream starts, or it holds a database connection
  the whole time. Call
  `run_progress_service.announce()` after committing a change to a run.
- All I/O is async. Don't block in a handler.
- Datetimes are UTC-aware.
- Settings come from the `config` singleton in `utils/config.py`. Add new ones to
  `.env.sample` too.
- Log with `get_logger()`, never `print`.
- Format with black. A Claude Code hook formats Python files changed with Edit or
  Write; run black yourself after other changes.
- Write a docstring where the name and signature don't say enough, and comment
  only what the code can't say, such as a reason or a unit. Use full sentences
  and no section banners (`# ---- name ----`).
- Tests use real PostgreSQL and Redis. Fake only third parties.
