"""`python -m app`: validate config first (clear error, exit 1), then run a single uvicorn worker."""
import sys

import uvicorn

from .config import ConfigError, load_config

try:
    load_config()
except ConfigError as e:
    print(f"CONFIG ERROR: {e}", file=sys.stderr)
    sys.exit(1)

# One worker on purpose: sessions live in process memory (multi-worker would need Redis etc.).
uvicorn.run("app.main:app", host="0.0.0.0", port=8000, workers=1)
