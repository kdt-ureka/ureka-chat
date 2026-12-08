from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime
from secrets import compare_digest
from time import monotonic
from typing import Annotated

from fastapi import Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import text
from starlette.responses import Response

from app.adapters.auth import bearer_header
from app.ai_diagnostics import configure_ai_logging
from app.config import get_settings
from app.errors import DomainError
from app.llm_metrics import render
from app.repositories.database import database
from app.services.usage import KST


async def metrics_auth(authorization: Annotated[str | None, Depends(bearer_header)]) -> None:
    expected = get_settings().chat_metrics_token.get_secret_value()
    if (
        not expected
        or not authorization
        or not compare_digest(authorization.encode(), f"Bearer {expected}".encode())
    ):
        raise DomainError(401, "AUTH_UNAUTHORIZED", "인증 정보를 확인해 주세요")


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

    @app.get("/internal/v1/metrics", dependencies=[Depends(metrics_auth)], include_in_schema=False)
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
            if get_settings().chat_worker_mode == "sqs":
                pending, age = (
                    await conn.execute(
                        text(
                            "SELECT count(*), COALESCE(max(EXTRACT(EPOCH FROM clock_timestamp()-created_at)),0) "
                            "FROM chat.chat_outbox WHERE expired_at IS NULL"
                        )
                    )
                ).one()
                delivery = (
                    await conn.execute(
                        text(
                            "SELECT publish_failures, redeliveries, queue_wait_seconds, received FROM chat.sqs_metrics"
                        )
                    )
                ).one()
            else:
                delivery = None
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
        if delivery is not None:
            lines.extend(
                [
                    f"chat_outbox_unpublished {pending}",
                    f"chat_outbox_oldest_seconds {age}",
                    f"chat_sqs_publish_failures_total {delivery.publish_failures}",
                    f"chat_sqs_redeliveries_total {delivery.redeliveries}",
                    f"chat_sqs_queue_wait_seconds_sum {delivery.queue_wait_seconds}",
                    f"chat_sqs_queue_wait_seconds_count {delivery.received}",
                ]
            )
        lines += render(list(llm_rows))
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")
