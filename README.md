# Giusto

Giusto tests, monitors, and improves AI features, and gives each release a clear
verdict: **ship**, **don't ship**, or **not enough evidence**.

It's in early development: only the foundation of the API and the package for
the Python SDK exist so far. The [feature map](docs/feature-map.md) lists what's
planned and in what order.

| Path | Contents |
| --- | --- |
| `api/`, `main.py` | The API: FastAPI, async SQLAlchemy 2, PostgreSQL |
| `worker.py` | The background worker, which shares the API's code |
| `migrations/` | Alembic migrations |
| `openapi.json` | The API's contract, for generating clients |
| `sdk/python/` | The Python SDK, a separate package |
| `tests/` | The API's integration tests |

The web app lives in its own repository.

## Setup

You need [uv](https://docs.astral.sh/uv/), Redis 6.2 or newer, and a PostgreSQL
server with two databases: one for development and one for tests.

```bash
uv sync
cp .env.sample .env          # then set the database and Redis URLs
uv run alembic upgrade head
uv run python main.py        # the API
uv run python worker.py      # the background worker, in another terminal
```

The API runs at `http://localhost:5001`, with docs at `/docs`, its OpenAPI file
at `/openapi.json`, and a health check at `/health`. Without a worker or Redis,
health is `degraded` and the API still serves requests.

To run the API with `uvicorn` directly, add `--timeout-graceful-shutdown 10`, or an
open progress stream will keep it from stopping.

## Tests

```bash
uv run pytest
```

The tests run the real app against `TEST_DATABASE_URL` and `TEST_REDIS_URL`, and
**empty both**. They refuse to run unless the database's name contains `test` and the
Redis URL differs from `REDIS_URL`. The SDK has its own tests: see [its README](sdk/python/README.md).

## License

[Apache 2.0](LICENSE)
