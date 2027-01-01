"""
Writes the API's contract to ``openapi.json``, which clients generate their code
from. Run it after changing a route or schema::

    uv run python -m scripts.export_openapi
"""

import json
import os
from pathlib import Path

CONTRACT_PATH = Path(__file__).resolve().parent.parent / "openapi.json"


def render_contract() -> str:
    # The app needs this setting to load, but nothing here connects to it.
    os.environ.setdefault("DATABASE_URL", "postgresql://unused")
    from main import app

    return json.dumps(app.openapi(), indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    CONTRACT_PATH.write_text(render_contract(), encoding="utf-8", newline="\n")
    print(f"Wrote {CONTRACT_PATH.name}")
