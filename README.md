# Giusto

Giusto tests, monitors, and improves AI features, and gives each release a clear
verdict: **ship**, **don't ship**, or **not enough evidence**.

It's in early development: only the foundation of the API and the package for
the Python SDK exist so far. The [feature map](docs/feature-map.md) lists what's
planned and in what order.

| Path | Contents |
| --- | --- |
| `api/`, `main.py` | The API: FastAPI, async SQLAlchemy 2, PostgreSQL |
| `migrations/` | Alembic migrations |
| `sdk/python/` | The Python SDK, a separate package |
| `tests/` | The API's integration tests |

The web app lives in its own repository.

## Setup

You need [uv](https://docs.astral.sh/uv/) and a PostgreSQL server with two
databases: one for development and one for tests.

```bash
uv sync
cp .env.sample .env          # then set DATABASE_URL and TEST_DATABASE_URL
uv run alembic upgrade head
uv run python main.py
```

The API runs at `http://localhost:5001`, with docs at `/docs`, its OpenAPI file
at `/openapi.json`, and a health check at `/health`.

## Tests

```bash
uv run pytest
```

The tests run the real app against `TEST_DATABASE_URL` and **empty every table in
it**. They refuse to run unless the database's name contains `test`. The SDK has
its own tests: see [its README](sdk/python/README.md).

## License

[Apache 2.0](LICENSE)
