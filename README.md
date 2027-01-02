# Giusto

Giusto tests, monitors, and improves AI features, and gives each release a clear
verdict: **ship**, **don't ship**, or **not enough evidence**.

It's in early development: so far the API has accounts, private projects, model
connections, datasets, prompts, scorers, and runs, and the Python SDK is an empty package. The
[feature map](docs/feature-map.md) lists what's planned and in what order.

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
open progress stream will keep it from stopping. It doesn't read
`FORWARDED_ALLOW_IPS` from `.env`, so pass `--forwarded-allow-ips` too.

## Accounts

People sign in with an email and a password. Sign-up is closed unless
`ALLOW_SIGN_UP=true`, so create accounts yourself. Both commands ask for the password:

```bash
uv run python -m scripts.create_user ada@example.com
uv run python -m scripts.reset_password ada@example.com   # also signs them out
```

Host the web app and the API under one domain, such as `app.example.com` and
`api.example.com`, and put the web app's address in `ALLOWED_ORIGINS`. Otherwise the
browser won't send the session cookie.

Behind a proxy, set `FORWARDED_ALLOW_IPS` to the proxy's address. Without it, every
visitor seems to share one address, and sign-ins and sign-ups are limited by address.

## API keys

Programs use a project with its API key. Create one with
`POST /api/v1/projects/{project_id}/api-keys` while signed in, and save it: it's shown
only once. Then send it with each request:

```
Authorization: Bearer giusto_...
```

A key works for its own project until it's revoked, and can't manage keys or rename the
project. Resetting your password doesn't revoke it.

## Connections to models

A project calls models through its connections, saved with
`PUT /api/v1/projects/{project_id}/connections/{name}`. Each is for OpenAI, Gemini, or
Anthropic, or for any service with an OpenAI-compatible API, by its address:

```json
{ "provider": "custom", "baseUrl": "https://openrouter.ai/api/v1", "key": "..." }
```

To use a model on your own machine or network, such as with Ollama or vLLM, set
`ALLOW_PRIVATE_ADDRESSES=true`. Leave it off if people you don't trust have accounts,
since they could use it to explore your network. Custom addresses are called directly,
without the proxy in `HTTPS_PROXY`.

Giusto encrypts the keys with `ENCRYPTION_KEYS`, and never shows them again. Make an
encryption key, and use the same one for the API and the worker:

```bash
uv run python -c "import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())"
```

Keep a copy somewhere safe, apart from your database backups. If it's lost, the saved
provider keys can't be read and people have to enter them again.

To replace it, put the new key first and keep the old one (`new,old`), then restart the
API and the worker. Run `uv run python -m scripts.reencrypt_provider_keys`, remove the
old key, and restart them again.

If the script finds keys it can't read, it lists them and changes nothing. When the
key that encrypted them is gone for good, add `--remove-unreadable` to delete them and
re-encrypt the rest. Their projects then have to enter those keys again.

### Prices

Giusto knows the prices of common models, and uses them to work out what a run costs.
`GET /api/v1/projects/{project_id}/models` lists them, with the settings each model
accepts. For any other model, or if you pay another price, enter your own with
`PUT /api/v1/projects/{project_id}/model-prices`, in US dollars for a million tokens:

```json
{ "connection": "my-server", "model": "llama4", "inputUsdPerMillion": 0, "outputUsdPerMillion": 0 }
```

A model with no price isn't taken to be free: Giusto asks for its price first. The known
prices come with the `genai-prices` package. To update them, run
`uv lock --upgrade-package genai-prices`, then `uv sync`.

## Datasets

A dataset holds the test cases that prompts are compared on. Upload one as a CSV or
JSONL file, in the body of the request:

```bash
curl "http://localhost:5001/api/v1/projects/$PROJECT/datasets?name=support&format=csv" \
  -H "Authorization: Bearer $GIUSTO_KEY" --data-binary @cases.csv
```

In a CSV file, the first row names the columns. `expected` holds the right answer, if
there is one, and every other column is an input for the prompt:

```
question,tone,expected
Where is my order?,friendly,Ask for the order number
```

In a JSONL file, each line is a case, and its values can be any JSON:

```json
{"input": {"question": "Where is my order?"}, "expected": "Ask for the order number"}
```

If some rows are invalid, nothing is saved, and the answer lists them with their lines
and reasons. Add `&skipInvalid=true` to save the others. A file can have 10 MB and 10,000
rows. Only its cases are kept, not the file. CSV cells can be separated by commas,
semicolons, or tabs; if Giusto can't tell which, add `&delimiter=semicolon`, for example.

A saved version of a dataset never changes, so a run can always be repeated on the same
cases. Each of these saves the next version:

- `POST .../datasets/{dataset_id}/versions` replaces all the cases with another file's.
- `POST .../datasets/{dataset_id}/edits` adds, changes, or removes a few. It names the
  version it's based on, and is refused if there's a newer one.

A dataset can't be deleted once a run has used it, because the run's results need its
cases.

## Prompts

A prompt is saved with its connection, model, and settings, in versions that never
change. Create one with `POST /api/v1/projects/{project_id}/prompts`:

```json
{
  "name": "Support reply",
  "messages": [
    { "role": "system", "content": "You answer customers of a shoe shop." },
    { "role": "user", "content": "Reply in a {{tone}} tone: {{question}}" }
  ],
  "connection": "openai",
  "model": "gpt-6-luna",
  "settings": { "maxOutputTokens": 500 }
}
```

`{{question}}` is filled in with each test case's input of that name, and `\{{` writes
the braces themselves. After a real backslash, as in a Windows path, write two:
`C:\docs\\{{file}}`. An input is never read as a template. Models follow system
messages more closely, so keep inputs you don't trust, such as what customers write, out
of them.

## Scorers

A scorer decides whether an answer passes. Create one with
`POST /api/v1/projects/{project_id}/scorers`, and try one on an example first with
`POST .../scorers/try`, which saves nothing. Like prompts, scorers have versions that
never change.

```json
{
  "name": "Valid order",
  "config": {
    "kind": "json_schema",
    "schema": { "type": "object", "required": ["orderId"] }
  }
}
```

| Kind | Passes if the answer | Options |
| --- | --- | --- |
| `exact` | is the text | `text`, `ignoreCase` |
| `contains` | has the text in it | `text`, `ignoreCase` |
| `regex` | matches the pattern, anywhere | `pattern`, `ignoreCase` |
| `json_schema` | is JSON that fits the schema | `schema`, `allowCodeBlock` |

Without `text`, the first two use each test case's expected value. A check that takes
longer than a second is stopped, and gives an error and not a fail.

## Runs

A run compares two prompt versions on a dataset version. Setting one up with
`POST /api/v1/projects/{project_id}/runs` calls no model, and answers with what the run
is expected to cost:

```json
{
  "datasetVersionId": "...",
  "currentVersionId": "...",
  "newVersionId": "...",
  "repeats": 3,
  "spendingCapUsd": "2.50"
}
```

The length of the answers comes from the prompt version's past ones, or is a guess of
1,000 tokens each if it has none, so a first estimate can be well off. If something would
keep the run from working, such as a test case without one of the prompt's variables or
a model without a price, the answer lists all of it and nothing is saved.

`POST .../runs/{run_id}/start` starts it, with the cost that you confirm:

```json
{ "confirmedCostUsd": "1.204500000" }
```

If the run is now expected to cost more, or a connection leads to another provider or
address, it's refused once, so that you can look at the run again.

From then on it costs money. A worker has to be running (`uv run python worker.py`). It
makes up to 20 calls at a time, and tries temporary errors again up to three times.
Follow the run at `.../progress`, and read the answers at `.../answers`.

A run ends early if its `stopReason` says so, such as at the spending cap. No call starts
that is expected to pass the cap, but the last few can cost a little more than expected.
`unreportedCostUsd` estimates what was probably paid without a bill to go by, such as for
calls that timed out. It counts towards the cap too.

If the project already has an answer to the same call, from the last 7 days, the run uses
it instead of buying it again, and the expected cost says so. Changing only the new prompt
then costs about half. A call is the same if the provider, address, model, settings, messages,
and the values of their variables are. Each answer is used once in a run, so repeats stay independent.
Send `"reuseAnswers": false` when setting up a run to get only new ones.

`POST .../cancel` starts no more calls, and still saves the ones underway. A run that was
cancelled, failed, or has failed answers can be resumed. `GET .../remaining` says what
the rest is expected to cost, and `POST .../resume` asks only for the answers that are
missing or failed:

```json
{ "confirmedCostUsd": "0.750000000", "spendingCapUsd": "5" }
```

The cap is for the whole run, and only needed to change it.

`POST .../repeat` sets up a past run again, with the same test cases, prompt versions, and
limits. It gets new answers, unless you send `{ "reuseAnswers": true }`. The warning
`connection_changed` means that a connection leads to another provider or address than it
did in the past run.

## Trying a model

This makes one real call, which costs a little. It asks for your key, and neither shows
nor saves it:

```bash
uv run python -m scripts.try_model openai gpt-6-luna
```

Add `--help` for the other providers, a custom address, and settings.

## Tests

```bash
uv run pytest
```

The tests run the real app against `TEST_DATABASE_URL` and `TEST_REDIS_URL`, and
**empty both**. They refuse to run unless the database's name contains `test` and the
Redis URL differs from `REDIS_URL`. The SDK has its own tests: see [its README](sdk/python/README.md).

## License

[Apache 2.0](LICENSE)
