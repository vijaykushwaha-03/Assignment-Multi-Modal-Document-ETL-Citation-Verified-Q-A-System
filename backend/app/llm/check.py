"""Shows which AI services were found in .env and asks each one a tiny question.

    python -m app.llm.check
"""

import logging
import sys
import uuid

from .. import db
from ..config import get_settings
from .client import LLM, LLMError, Schema
from .limiter import RateLimited


class Hello(Schema):
    word: str


def explain(exc: Exception) -> str:
    if isinstance(exc, RateLimited):
        if not exc.daily:
            return f"BUSY    try again in {exc.retry_after:.0f} seconds"
        return "LIMIT   today's limit or credit is used up" + (f", it resets in {exc.resets_in / 3600:.1f} hours" if exc.resets_in else "")
    return f"FAILED  {exc.__cause__ or exc}"


def main() -> int:
    logging.disable(logging.WARNING)
    settings = get_settings()
    db.migrate(settings.database_url)
    working = 0
    with db.create_pool(settings.database_url, max_size=2) as pool:
        llm = LLM(settings, pool)
        for n, target in enumerate(list(llm.targets), 1):
            llm.targets = [target]
            question = f"Reply with the word ok. Check {uuid.uuid4().hex}"  # different every time, so the cache is not used
            try:
                llm.complete(Hello, "You answer with one word.", question, stage="check", max_wait=2)
                result, working = "OK", working + 1
            except (LLMError, RateLimited) as exc:
                result = explain(exc)
            print(f"{n}. {target.provider.name:9} {target.provider.model:24} {result}")
    return 0 if working else 1


if __name__ == "__main__":
    sys.exit(main())