"""Both background workers in one process, which is cheaper to host:

    uv run python -m tomato.workers
"""

import asyncio

from tomato.shared.config import Settings
from tomato.shared.logs import configure_logging
from tomato.workers import evals, traces


async def main(settings: Settings) -> None:
    async with asyncio.TaskGroup() as group:  # if one crashes, both stop, so it gets noticed
        group.create_task(traces.run(settings))
        group.create_task(evals.run(settings))


settings = Settings()
configure_logging(settings.log_level)
try:
    asyncio.run(main(settings))
except KeyboardInterrupt:
    pass
