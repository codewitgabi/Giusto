# Giusto Python SDK

Will send traces to Giusto and load released prompts. Nothing is implemented
yet beyond the package itself; see section S1 of the
[feature map](../../docs/feature-map.md).

It has its own dependencies and lockfile, so nothing the API needs is installed
in users' apps.

```bash
cd sdk/python
uv sync
uv run pytest
```
