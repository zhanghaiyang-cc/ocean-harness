"""Refresh the model price catalog from upstream sources.

Run manually or from cron:

    python -m app.scripts.refresh_model_prices
"""

import asyncio
import json

from app.core import model_prices


def main() -> None:
    result = asyncio.run(model_prices.refresh())
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()