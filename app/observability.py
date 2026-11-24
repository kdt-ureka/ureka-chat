from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime
from time import monotonic

from fastapi import Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import text
from starlette.responses import Response

from app.ai_diagnostics import configure_ai_logging
from app.api.routes import internal_auth
from app.config import get_settings
from app.llm_metrics import render
from app.repositories.database import database
from app.services.usage import KST


def install_observability(app: FastAPI) -> None:
    configure_ai_logging()
    # Bounded labels; never put actor IDs, tokens, URLs or request bodies in metrics.
    requests = Counter()
    seconds = Counter()

    @app.middleware("http")
    async def measure(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        start = monotonic()
        response = await call_next(request)
        group = f"{response.status_code // 100}xx"
        requests[group] += 1
        seconds[group] += monotonic() - start
        return response

    @app.get("/internal/v1/metrics", dependencies=[Depends(internal_auth)], include_in_schema=False)
    async def metrics() -> PlainTextResponse:
        async with database() as conn:
            backlog = await conn.scalar(
                text("SELECT count(*) FROM chat.chat_requests WHERE status='PROCESSING'")
            )
            failures = await conn.scalar(
                text("SELECT count(*) FROM chat.chat_requests WHERE status='FAILED'")
            )
            guest_budget_used = (
                await conn.scalar(
                    text("SELECT used_count FROM chat.guest_genre_budget WHERE usage_date=:date"),
                    {"date": datetime.now(KST).date()},
                )
                or 0
            )
            rejections = (
                await conn.execute(text("SELECT reason,total FROM chat.paid_call_rejections"))
            ).all()
            llm_rows = (
                (await conn.execute(text("SELECT * FROM chat.llm_metrics ORDER BY stage, outcome")))
                .mappings()
                .all()
            )
        lines = ["# TYPE chat_requests_total counter"]
        for group, count in sorted(requests.items()):
            lines.append(f'chat_requests_total{{status="{group}"}} {count}')
            lines.append(f'chat_request_duration_seconds_sum{{status="{group}"}} {seconds[group]}')
        lines += [f"chat_worker_backlog {backlog}", f"chat_failed_jobs {failures}"]
        lines += [
            "# TYPE chat_guest_genre_daily_used gauge",
            f"chat_guest_genre_daily_used {guest_budget_used}",
            "# TYPE chat_guest_genre_daily_limit gauge",
            f"chat_guest_genre_daily_limit {get_settings().guest_genre_daily_limit}",
            "# TYPE chat_paid_call_rejections_total counter",
        ]
        lines += [
            f'chat_paid_call_rejections_total{{reason="{reason}"}} {total}' for reason, total in rejections
        ]
        lines += render(list(llm_rows))
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
