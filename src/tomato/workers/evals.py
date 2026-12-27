"""Runs evals: every case, with every prompt version, on every model, through the gateway.

    uv run python -m tomato.workers.evals

It is an ordinary client of the gateway, using a key of the team that asked, so a run is
traced and paid for like any other request. Runs wait in Postgres. If this worker stops in
the middle of one, the run continues later with the cases that are left.
"""

import asyncio
import logging
import re

import asyncpg
import httpx

from tomato.shared import db, teams
from tomato.shared.config import Settings
from tomato.shared.logs import configure_logging

logger = logging.getLogger("tomato.workers.evals")  # __name__ is "__main__" when run

KEY_LABEL = "eval runner"
IDLE_S = 2
AT_ONCE = 3  # runs, so that a short one need not wait for a long one
RETRY_WAITS_S = (5, 20, 40)  # free tiers often allow only some 10 requests a minute
RETRY = {429, 502, 503}

# One run per team at a time, because a team's runs share one key.
CLAIM = """
    UPDATE eval_runs SET status = 'running', heartbeat_at = now()
    WHERE id = (
        SELECT id FROM eval_runs r
        WHERE (status = 'queued'
               OR status = 'running' AND heartbeat_at < now() - interval '3 minutes')
          AND NOT EXISTS (SELECT FROM eval_runs other
                          WHERE other.team_id = r.team_id AND other.id <> r.id
                            AND other.status = 'running'
                            AND other.heartbeat_at >= now() - interval '3 minutes')
        ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
    RETURNING *"""


class RunFailed(Exception):
    """Nothing more can come of this run, e.g. the team's budget is used up."""


async def run(settings: Settings) -> None:
    pool = await db.connect(settings.database_url, settings.db_pool_size)
    logger.info("eval worker started")
    try:
        async with (httpx.AsyncClient(base_url=settings.gateway_url, timeout=120) as client,
                    asyncio.TaskGroup() as group):
            claiming = asyncio.Lock()  # two claims at once could pick two runs of one team
            for _ in range(AT_ONCE):
                group.create_task(_work(pool, client, claiming, settings.eval_interval_s))
    finally:
        await pool.close()


async def _work(
    pool: asyncpg.Pool, client: httpx.AsyncClient, claiming: asyncio.Lock, interval_s: float
) -> None:
    while True:
        try:
            async with claiming:
                job = await pool.fetchrow(CLAIM)
            if job:
                await _run(pool, client, job, interval_s)
            else:
                await asyncio.sleep(IDLE_S)
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError) as exc:
            logger.error("eval worker retrying error=%s", type(exc).__name__)
            await asyncio.sleep(IDLE_S)


async def _run(
    pool: asyncpg.Pool, client: httpx.AsyncClient, job: asyncpg.Record, interval_s: float
) -> None:
    logger.info("eval run started run=%s", job["id"])
    key = await teams.renew_key(pool, job["team_id"], KEY_LABEL)
    done = {tuple(row) for row in await pool.fetch(
        "SELECT version, model, case_no FROM eval_results WHERE run_id = $1", job["id"])}
    error = None
    try:
        # One request at a time per model, to stay within the providers' limits.
        async with asyncio.TaskGroup() as group:
            for model in job["models"]:
                group.create_task(_run_model(pool, client, job, key, model, done, interval_s))
    except* RunFailed as failures:
        error = str(failures.exceptions[0])
    await teams.revoke_label(pool, job["team_id"], KEY_LABEL)
    await _wait_for_traces(pool, job["id"])
    await pool.execute(
        "UPDATE eval_runs SET status = $2, error = $3, finished_at = now() WHERE id = $1",
        job["id"], "failed" if error else "done", error)
    logger.info("eval run finished run=%s failed=%s", job["id"], bool(error))


async def _run_model(
    pool, client, job, key: str, model: str, done: set[tuple], interval_s: float
) -> None:
    for number, case in enumerate(job["cases"]):
        for version in job["versions"]:
            if (version, model, number) in done:
                continue
            pause = asyncio.create_task(asyncio.sleep(interval_s))
            result = await _ask(pool, client, job, key, model, version, case)
            await pool.execute(
                """INSERT INTO eval_results
                       (run_id, version, model, case_no, answer, correct, error, request_id)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8) ON CONFLICT DO NOTHING""",
                job["id"], version, model, number, *result)
            await pause


async def _ask(pool, client, job, key: str, model: str, version: int, case: dict) -> tuple:
    """Returns the answer, whether it is correct, the error, and the request's id."""
    body = {
        "model": model, "temperature": 0,
        "prompt": {"name": job["prompt"], "version": version, "variables": case["variables"]},
        "messages": [{"role": "user", "content": case["input"]}],
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Cache-Control": "no-cache",  # a cached answer has no latency or cost to compare
        "X-Tomato-Fallback": "off",  # another model's answer would count for this one
        "X-Tomato-Run-Id": str(job["id"]),
    }
    for wait in (*RETRY_WAITS_S, None):
        await pool.execute("UPDATE eval_runs SET heartbeat_at = now() WHERE id = $1", job["id"])
        try:
            reply = await client.post("/v1/chat/completions", json=body, headers=headers)
        except httpx.HTTPError as exc:
            error, request_id = f"gateway not reached: {type(exc).__name__}", None
        else:
            request_id = reply.headers.get("x-request-id")
            if reply.status_code == 200:
                answer = reply.json()["choices"][0]["message"].get("content") or ""
                return answer, same_answer(answer, case["expected"]), None, request_id
            details = reply.json().get("error", {})
            if details.get("code") in ("budget_exceeded", "invalid_api_key"):
                raise RunFailed(details["message"])
            error = f"{details.get('code')}: {details.get('message')}"[:500]
            if reply.status_code not in RETRY:
                break
        if wait is not None:
            await asyncio.sleep(wait)
    return None, None, error, request_id


def same_answer(answer: str, expected: str) -> bool:
    """The same text, not counting case, spaces and punctuation around it."""
    def plain(text: str) -> str:
        return re.sub(r"^[\W_]+|[\W_]+$", "", " ".join(text.split())).casefold()

    return plain(answer) == plain(expected)


async def _wait_for_traces(pool: asyncpg.Pool, run_id) -> None:
    """Costs and latencies come from traces, which arrive a moment after the answers."""
    for _ in range(20):
        missing = await pool.fetchval(
            """SELECT count(*) FROM eval_results e WHERE run_id = $1 AND request_id IS NOT NULL
               AND NOT EXISTS (SELECT FROM traces r WHERE r.request_id = e.request_id)""", run_id)
        if not missing:
            return
        await asyncio.sleep(0.5)


if __name__ == "__main__":
    settings = Settings()
    configure_logging(settings.log_level)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        pass
