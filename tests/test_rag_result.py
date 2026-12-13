import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.config import get_settings
from app.errors import DomainError
from app.services.results import resolve_result
from tests.rag_fixtures import condition_notice, rag_response


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setattr("app.services.rag_result.check_paid_call_start", AsyncMock())
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "synthetic-token")
    monkeypatch.setenv("RECOMMEND_COMPLETION_RESERVE_SECONDS", "2")
    get_settings.cache_clear()
    app = FastAPI()
    calls = []
    snap = {
        "contextMessageIds": [],
        "providerInput": {
            "requestId": "synthetic-request",
            "text": "안녕",
            "preferences": {"genreIds": [], "ottProviderIds": [], "eraIds": []},
            "conditions": {},
            "excludedContentIds": [],
            "targetCount": 3,
            "personaInstructions": "private",
            "conversationMessages": [{"text": "private history"}],
            "personaType": "custom",
        },
        "screenConditions": {},
        "finalOverrides": {},
        "previousInterpretation": None,
    }
    response = rag_response(kind="OUT_OF_SCOPE")

    def transport(request):
        calls.append(request)
        if request.url.path == "/internal/v1/recommendations":
            return httpx.Response(200, json=response)
        return httpx.Response(500)

    app.state.provider_transport = httpx.MockTransport(transport)
    yield app, calls, snap, response
    get_settings.cache_clear()


def test_general_input_delegates_once_without_chat_ai(setup):
    app, calls, snap, _ = setup
    try:
        result, cards = asyncio.run(resolve_result(app, snap))
    except DomainError:
        result, cards = {}, None
    assert [x.url.path for x in calls] == ["/internal/v1/recommendations"], "RAG-NO-CHAT-AI"
    assert cards is None and "콘텐츠 추천" in result["replyText"], "RAG-FIXED-OUT-OF-SCOPE"
    body = json.loads(calls[0].content)
    assert set(body) == {
        "contractVersion",
        "requestId",
        "deadlineAt",
        "requestKind",
        "query",
        "preferences",
        "conditions",
        "finalOverrides",
        "previousInterpretation",
        "excludedContentIds",
        "targetCount",
    }, "RAG-NO-PRIVATE-CONTEXT"


def test_recommend_deadline_reserves_completion_time(setup):
    app, calls, snap, _ = setup
    deadline = datetime.now(timezone.utc) + timedelta(seconds=15)
    asyncio.run(resolve_result(app, snap, deadline))
    sent = datetime.fromisoformat(json.loads(calls[0].content)["deadlineAt"])
    assert (deadline - sent).total_seconds() == 2, "RAG-RESERVED-COMPLETION-BUDGET"


def test_missing_reserve_fails_before_upstream(setup, monkeypatch):
    app, calls, snap, _ = setup
    monkeypatch.delenv("RECOMMEND_COMPLETION_RESERVE_SECONDS")
    get_settings.cache_clear()
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap))
    assert exc.value.status == 503 and not calls, "RAG-REQUIRED-RESERVE-CONFIG"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r.update(contractVersion="recommend-search-v2"),
        lambda r: r.update(shortage=True),
        lambda r: r.update(recommendations=[]),
        lambda r: r["interpretation"].update(schemaVersion="other"),
        lambda r: r.update(unrecognized=True),
        lambda r: r["metadata"].update(resultCount=True),
    ],
)
def test_invalid_response_is_upstream_error(setup, mutate):
    app, _, snap, response = setup
    mutate(response)
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap))
    assert exc.value.status == 502, "RAG-STRICT-RESPONSE-CONTRACT"


def test_final_conditions_and_previous_state_are_separate(setup):
    app, calls, snap, _ = setup
    previous = rag_response()["interpretation"]
    previous["effectiveConditions"] = {"maxRuntimeMinutes": 30}
    snap.update(
        previousInterpretation=previous,
        screenConditions={"maxRuntimeMinutes": 90},
        finalOverrides={"maxRuntimeMinutes": 60},
    )
    asyncio.run(resolve_result(app, snap))
    body = json.loads(calls[0].content)
    assert body["conditions"] == {"maxRuntimeMinutes": 90}, "RAG-SCREEN-CONDITIONS-SEPARATE"
    assert body["finalOverrides"] == {"maxRuntimeMinutes": 60}
    assert body["previousInterpretation"] == previous


def test_genre_request_has_null_query(setup):
    app, calls, snap, _ = setup
    snap["requestKind"] = "GENRE"
    snap["screenConditions"] = {"genreIds": [str(uuid4()) for _ in range(3)]}
    asyncio.run(resolve_result(app, snap))
    body = json.loads(calls[0].content)
    assert body["requestKind"] == "GENRE" and body["query"] is None, "RAG-GENRE-SKIPS-INTERPRET"


def test_tv_runtime_ignored_requires_notice(setup):
    app, _, snap, response = setup
    response.clear()
    response.update(
        rag_response(
            [{"contentId": str(uuid4()), "reason": "근거", "evidence": ["overview"]} for _ in range(3)]
        )
    )
    response["interpretation"]["filters"] = {"media": "series"}
    response["metadata"]["ignoredConditions"] = [
        {"field": "filters.runtimeMin", "reason": "TV_RUNTIME_UNAVAILABLE"}
    ]
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap))
    assert exc.value.status == 502, "RAG-TV-RUNTIME-NOTICE"


def test_inflight_recommend_is_cancelled_at_reserved_deadline(setup, monkeypatch):
    import time

    import app.services.rag_result as service

    app, calls, snap, response = setup

    async def delayed(*args, **kwargs):
        calls.append("recommend")
        await asyncio.sleep(0.4)
        return response

    monkeypatch.setattr(service, "call_provider", delayed)
    started = time.monotonic()
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap, datetime.now(timezone.utc) + timedelta(seconds=2.05)))
    assert exc.value.code == "AI_TIMEOUT" and len(calls) == 1
    assert time.monotonic() - started < 0.25, "RAG-INFLIGHT-DEADLINE"


@pytest.fixture
def watched_db(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import app.services.rag_result as service

    queries, watched = [], []

    class Connection:
        async def execute(self, statement, params):
            queries.append((str(statement), params))
            return SimpleNamespace(scalars=lambda: iter(watched))

    @asynccontextmanager
    async def database():
        yield Connection()

    monkeypatch.setattr(service, "database", database)
    return queries, watched


def test_confirmed_watched_is_excluded_before_recommend(setup, watched_db):
    from app.adapters.auth import Actor

    app, calls, snap, _ = setup
    queries, watched = watched_db
    first, second = sorted([str(uuid4()), str(uuid4())])
    watched.extend([second, first])
    snap["providerInput"]["excludedContentIds"] = [first]
    snap["finalOverrides"] = {"excludeWatched": True}
    actor = Actor(str(uuid4()), "MEMBER", str(uuid4()), None)
    asyncio.run(resolve_result(app, snap, actor=actor))
    body = json.loads(calls[0].content)
    assert body["excludedContentIds"] == [first, second], "RAG-CONFIRMED-WATCHED-PREFILTER"
    assert queries[0][1]["actor"] == actor.actor_id
    assert "actor_id=:actor" in queries[0][0]
    assert actor.actor_id not in calls[0].content.decode()
    assert snap["providerInput"]["excludedContentIds"] == [first]


@pytest.mark.parametrize("override", [None, False])
def test_unconfirmed_watched_is_not_prematurely_excluded(setup, watched_db, override):
    from app.adapters.auth import Actor

    app, calls, snap, _ = setup
    queries, watched = watched_db
    watched.append(str(uuid4()))
    snap["screenConditions"] = {"excludeWatched": True}
    snap["previousInterpretation"] = rag_response(effective={"excludeWatched": True})["interpretation"]
    if override is not None:
        snap["finalOverrides"] = {"excludeWatched": override}
    asyncio.run(resolve_result(app, snap, actor=Actor(str(uuid4()), "MEMBER", str(uuid4()), None)))
    assert json.loads(calls[0].content)["excludedContentIds"] == [], "RAG-UNCONFIRMED-WATCHED-PRIORITY"
    assert not queries, "RAG-UNCONFIRMED-WATCHED-PRIORITY"


@pytest.mark.parametrize("count", [1000, 1001])
@pytest.mark.parametrize("split", [False, True])
def test_confirmed_exclusion_cap_never_truncates(setup, watched_db, count, split, monkeypatch):
    from app.adapters.auth import Actor

    app, calls, snap, _ = setup
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "recommend_watched_content_ids_enabled", split)
    _, watched = watched_db
    snap["requestKind"] = "GENRE"
    watched.extend(str(uuid4()) for _ in range(count - 1))
    snap["providerInput"]["excludedContentIds"] = [str(uuid4())]
    snap["finalOverrides"] = {"excludeWatched": True}
    actor = Actor(str(uuid4()), "MEMBER", str(uuid4()), None)
    if count == 1000:
        asyncio.run(resolve_result(app, snap, actor=actor))
        body = json.loads(calls[0].content)
        assert len(set(body["excludedContentIds"]) | set(body.get("watchedContentIds", []))) == 1000, (
            "RAG-EXCLUSION-CAP"
        )
    else:
        try:
            asyncio.run(resolve_result(app, snap, actor=actor))
        except DomainError as exc:
            assert exc.status == 400 and not calls, "RAG-EXCLUSION-CAP"
        else:
            pytest.fail("RAG-EXCLUSION-CAP")


@pytest.mark.parametrize("watched_count", [999, 1000, 1001])
def test_chat_exclusion_cap_preserves_watched_and_newest_recommendations(
    setup, watched_db, monkeypatch, watched_count
):
    from app.adapters.auth import Actor
    from app.config import get_settings

    app, calls, snap, _ = setup
    monkeypatch.setattr(get_settings(), "recommend_watched_content_ids_enabled", True)
    _, watched = watched_db
    watched.extend(str(uuid4()) for _ in range(watched_count))
    newest, older = str(uuid4()), str(uuid4())
    snap["providerInput"]["excludedContentIds"] = [newest, newest, older, watched[-1]]
    actor = Actor(str(uuid4()), "MEMBER", str(uuid4()), None)
    if watched_count > 1000:
        with pytest.raises(DomainError) as exc:
            asyncio.run(resolve_result(app, snap, actor=actor))
        assert exc.value.status == 400
        assert not calls
        return
    asyncio.run(resolve_result(app, snap, actor=actor))
    body = json.loads(calls[0].content)
    expected = {watched[-1], newest} if watched_count == 999 else {watched[-1]}
    assert set(body["excludedContentIds"]) == expected
    assert set(body["watchedContentIds"]) == set(watched)


@pytest.mark.parametrize("legacy_evidence", [False, True])
def test_m5_uses_fixed_fallback_headline(setup, legacy_evidence):
    app, _, snap, response = setup
    identity = str(uuid4())
    pick = {"contentId": identity, "reason": "안전 대체 이유"}
    if legacy_evidence:
        pick["evidence"] = ["overview"]
    response.clear()
    response.update(rag_response([pick], generated=False))

    def provider(request):
        return httpx.Response(
            200,
            json=response
            if request.method == "POST"
            else {"items": [{"content": {"contentId": identity, "title": "합성 작품"}}]},
        )

    app.state.provider_transport = httpx.MockTransport(provider)
    result, cards = asyncio.run(resolve_result(app, snap))
    assert cards and cards[0]["reason"] == pick["reason"]
    assert "evidence" not in cards[0]
    assert result["recommendations"] == [{"contentId": identity, "reason": pick["reason"]}]
    assert result["replyText"].startswith("요청 조건에 가까운 작품이에요."), "RAG-M5-HEADLINE"
    assert result["aiGenerated"] is False


@pytest.mark.parametrize("stage", ["interpret", "embedding", "search", "generate", "backfill", "rerank"])
def test_execution_stage_allowlist(setup, stage):
    app, _, snap, response = setup
    response["metadata"]["execution"] = {stage: {"attempts": 1}}
    try:
        asyncio.run(resolve_result(app, snap))
        accepted = True
    except DomainError as exc:
        assert exc.status == 502
        accepted = False
    assert accepted == (stage != "rerank"), "RAG-EXECUTION-STAGE-ALLOWLIST"


@pytest.mark.parametrize(
    ("code", "filters", "effective"),
    [
        ("REFERENCE_TITLE_UNSUPPORTED", {"referenceTitles": ["작품"], "excludeTitles": ["다른 작품"]}, {}),
        ("EXCLUDE_TITLE_UNSUPPORTED", {"excludeTitles": ["작품"]}, {}),
        ("EPISODE_TARGET_UNSUPPORTED", {"scopeNote": "episode", "referenceTitles": ["작품"]}, {}),
        ("REFERENCE_TITLE_UNSUPPORTED", {"referenceTitles": ["작품"], "media": "tv", "runtimeMin": 0}, {}),
        ("TV_RUNTIME_UNSUPPORTED", {"referenceTitles": ["작품"], "media": "tv", "runtimeMin": 0}, {}),
        ("TV_RUNTIME_UNSUPPORTED", {"excludeTitles": ["작품"], "media": "tv"}, {"maxRuntimeMinutes": 60}),
        ("TV_RUNTIME_UNSUPPORTED", {"media": "tv", "runtimeMin": 0}, {}),
        ("TV_RUNTIME_UNSUPPORTED", {"media": "tv", "runtimeMax": 90}, {}),
        ("TV_RUNTIME_UNSUPPORTED", {"media": "tv"}, {"minRuntimeMinutes": 30}),
        ("TV_RUNTIME_UNSUPPORTED", {"media": "tv"}, {"maxRuntimeMinutes": 90}),
    ],
)
def test_condition_notice_contract(setup, code, filters, effective):
    app, calls, snap, response = setup
    response.update(condition_notice(code, filters=filters))
    response["interpretation"]["effectiveConditions"] = effective
    result, cards = asyncio.run(resolve_result(app, snap))
    assert cards is None and result["executionVersions"]["messageCode"] == code, "AC-T1-NOTICE-CONTRACT"
    assert len(calls) == 1, "AC-T1-NOTICE-CONTRACT"

    wrong_code = "EXCLUDE_TITLE_UNSUPPORTED" if filters.get("scopeNote") else "EPISODE_TARGET_UNSUPPORTED"
    for mutation in [
        {"messageCode": wrong_code},
        {"messageCode": "M1"},
        {"messageCode": "M3"},
        {"messageCode": "M5"},
        {"shortage": True},
        {"recommendations": []},
        {"notice": "문구"},
        {"responseType": "OUT_OF_SCOPE"},
        {"metadata": {**response["metadata"], "policyVersion": "v2"}},
        {
            "metadata": {
                **response["metadata"],
                "execution": {"interpret": {"attempts": 1}, "search": {"attempts": 1}},
            }
        },
        {"interpretation": {**response["interpretation"], "intent": "clarify"}},
    ]:
        original = response.copy()
        response.update(mutation)
        with pytest.raises(DomainError, match="AI_UPSTREAM_ERROR"):
            try:
                asyncio.run(resolve_result(app, snap))
            except DomainError as exc:
                assert exc.status == 502, "AC-T1-NOTICE-CONTRACT"
                raise
            pytest.fail("AC-T1-NOTICE-CONTRACT")
        response.update(original)

    snap["requestKind"] = "GENRE"
    try:
        asyncio.run(resolve_result(app, snap))
    except DomainError as exc:
        assert exc.status == 502, "AC-T1-NOTICE-CONTRACT"
    else:
        pytest.fail("AC-T1-NOTICE-CONTRACT")


@pytest.mark.parametrize(
    ("filters", "code"),
    [
        (
            {"referenceTitles": ["기준 작품"], "excludeTitles": ["제외 작품"]},
            "EXCLUDE_TITLE_UNSUPPORTED",
        ),
        (
            {"scopeNote": "episode", "media": "tv", "runtimeMax": 40},
            "TV_RUNTIME_UNSUPPORTED",
        ),
        (
            {
                "referenceTitles": ["기준 작품"],
                "excludeTitles": ["제외 작품"],
                "media": "tv",
                "runtimeMax": 40,
            },
            "EXCLUDE_TITLE_UNSUPPORTED",
        ),
    ],
)
def test_condition_notice_rejects_matching_but_nonpriority_code(setup, filters, code):
    app, _, snap, response = setup
    response.update(condition_notice(code, filters=filters))

    with pytest.raises(DomainError, match="AI_UPSTREAM_ERROR") as exc:
        asyncio.run(resolve_result(app, snap))

    assert exc.value.status == 502


@pytest.mark.parametrize("field", tuple(condition_notice()))
def test_condition_notice_requires_every_response_field(setup, field):
    app, _, snap, response = setup
    response.update(condition_notice())
    del response[field]

    try:
        asyncio.run(resolve_result(app, snap))
    except DomainError as exc:
        assert (exc.status, exc.code) == (502, "AI_UPSTREAM_ERROR"), "AC-T6-REQUIRED-NOTICE"
    else:
        pytest.fail("AC-T6-REQUIRED-NOTICE")


@pytest.mark.parametrize("count", [0, 1])
def test_recommend_rejects_condition_notice_code(setup, count):
    app, calls, snap, response = setup
    items = [{"contentId": str(uuid4()), "reason": "추천 이유", "evidence": ["overview"]}] if count else []
    response.update(rag_response(items))
    response["messageCode"] = "EXCLUDE_TITLE_UNSUPPORTED"

    try:
        asyncio.run(resolve_result(app, snap))
    except DomainError as exc:
        assert (exc.status, exc.code) == (502, "AI_UPSTREAM_ERROR"), "AC-T7-RECOMMEND-CODE"
    else:
        pytest.fail("AC-T7-RECOMMEND-CODE")
    assert len(calls) == 1


def test_condition_notice_and_empty_result_text(setup):
    app, calls, snap, response = setup
    response.update(condition_notice(filters={"media": "series", "excludeTitles": ["작품"]}))
    policy = "드라마·예능은 러닝타임 조건을 적용하지 못했어요."
    response["metadata"]["ignoredConditions"] = [
        {"field": "filters.runtimeMin", "reason": "TV_RUNTIME_UNAVAILABLE"},
        {"field": "effectiveConditions.minRuntimeMinutes", "reason": "TV_RUNTIME_UNAVAILABLE"},
    ]
    result, cards = asyncio.run(resolve_result(app, snap))
    assert result["replyText"] == (
        "지금은 작품 제목으로 제외할 수 없어요. 제목으로 제외하는 조건을 빼고 다시 요청해 주세요. " + policy
    ), "AC-T2-NOTICE-TEXT"
    assert cards is None and len(calls) == 1, "AC-T2-NOTICE-TEXT"

    response.update(rag_response())
    response["interpretation"]["filters"] = {"people": ["배우"]}
    response["notice"] = "인물 이름이나 다른 조건을 바꿔 다시 요청해 보세요. " + policy
    result, cards = asyncio.run(resolve_result(app, snap))
    assert result["replyText"] == (
        "조건에 맞는 작품을 찾지 못했어요. 인물 이름이나 다른 조건을 바꿔 다시 요청해 보세요. " + policy
    ), "AC-T2-NOTICE-TEXT"
    assert cards == [], "AC-T2-NOTICE-TEXT"


@pytest.mark.parametrize(
    ("genre", "screen", "override", "expected"),
    [
        (False, False, None, True),
        (False, True, False, False),
        (True, True, None, True),
        (True, False, None, False),
    ],
)
def test_watched_ids_are_conditional_and_separate(
    setup, watched_db, monkeypatch, genre, screen, override, expected
):
    from app.adapters.auth import Actor
    from app.config import get_settings

    app, calls, snap, _ = setup
    queries, watched = watched_db
    watched.append(str(uuid4()))
    fixed = str(uuid4())
    snap["providerInput"]["excludedContentIds"] = [fixed]
    snap["screenConditions"] = {"excludeWatched": screen}
    if override is not None:
        snap["finalOverrides"] = {"excludeWatched": override}
    if genre:
        snap["requestKind"] = "GENRE"
    monkeypatch.setattr(get_settings(), "recommend_watched_content_ids_enabled", True)
    asyncio.run(resolve_result(app, snap, actor=Actor(str(uuid4()), "MEMBER", str(uuid4()), None)))
    body = json.loads(calls[0].content)
    assert body["excludedContentIds"] == [fixed]
    assert ("watchedContentIds" in body) == expected
    assert bool(queries) == expected
    if expected:
        assert body["watchedContentIds"] == watched


@pytest.mark.parametrize(("error", "status"), [(OSError, 503), (TimeoutError, 504)])
def test_split_watched_lookup_failure_never_calls_recommend(setup, monkeypatch, error, status):
    from app.adapters.auth import Actor
    from app.config import get_settings

    app, calls, snap, _ = setup

    async def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr("app.services.rag_result.watched_content_ids", fail)
    monkeypatch.setattr(get_settings(), "recommend_watched_content_ids_enabled", True)
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap, actor=Actor(str(uuid4()), "MEMBER", str(uuid4()), None)))
    assert exc.value.status == status
    assert not calls


def test_unapplied_notice_cannot_replace_the_sent_interpretation(setup):
    app, _, snap, response = setup
    snap["previousInterpretation"] = condition_notice()["interpretation"]
    response.update(condition_notice("CONDITION_LIMIT_EXCEEDED", filters={"excludeTitles": ["다른 작품"]}))
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap))
    assert exc.value.status == 502


@pytest.mark.parametrize("mismatch", ["state", "omitted", "target_without_flag"])
def test_change_notice_matches_sent_request(setup, mismatch):
    app, _, snap, response = setup
    code = "CONDITION_TARGET_UNSPECIFIED" if mismatch == "target_without_flag" else "CONDITION_LIMIT_EXCEEDED"
    response.update(condition_notice(code, filters={}))
    previous = json.loads(json.dumps(response["interpretation"]))
    snap["previousInterpretation"] = previous
    if mismatch == "state":
        previous["semanticQuery"] = "다른 조건"
    if mismatch == "omitted":
        previous["filters"]["genresAny"] = []
    try:
        asyncio.run(resolve_result(app, snap))
    except DomainError as exc:
        assert exc.status == 502, "CHAT-CHANGE-NOTICE-REQUEST-MISMATCH"
    else:
        pytest.fail("CHAT-CHANGE-NOTICE-REQUEST-MISMATCH")


@pytest.mark.parametrize(
    ("case", "forwarded"),
    [
        ("valid", True),
        ("ignored_only", True),
        ("empty", False),
        ("duplicate_click", False),
        ("duplicate_ignored", False),
        ("overlap", False),
        ("weight_low", False),
        ("weight_high", False),
        ("weight_string", False),
        ("weight_bool", False),
        ("weight_fraction", False),
        ("http_error", False),
        ("timeout", False),
        ("disabled", False),
        ("genre", False),
        ("guest", False),
    ],
)
def test_click_preference_is_optional_and_validated(setup, monkeypatch, case, forwarded):
    from app.adapters.auth import Actor

    app, calls, snap, _ = setup
    monkeypatch.setattr(get_settings(), "chat_click_preference_enabled", case != "disabled")
    actor = Actor(str(uuid4()), "GUEST" if case == "guest" else "MEMBER", str(uuid4()), None)
    if case == "genre":
        snap["requestKind"] = "GENRE"
    click_id, ignored_id = str(uuid4()), str(uuid4())
    weights = {
        "weight_low": 0,
        "weight_high": 101,
        "weight_string": "3",
        "weight_bool": True,
        "weight_fraction": 1.5,
    }
    click = {"contentId": click_id, "weight": weights.get(case, 3)}
    summary = {
        "version": "click-pref-v1",
        "computedAt": "2026-12-08T00:00:00Z",
        "clicks": [] if case in {"ignored_only", "empty"} else [click],
        "ignoredContentIds": [] if case == "empty" else [click_id if case == "overlap" else ignored_id],
    }
    if case == "duplicate_click":
        summary["clicks"].append({**click, "weight": 1})
    if case == "duplicate_ignored":
        summary["ignoredContentIds"].append(ignored_id)
    original = app.state.provider_transport
    lookups = []

    async def transport(request):
        if request.url.path.endswith("/click-preference"):
            lookups.append(request)
            if case == "timeout":
                await asyncio.sleep(2)
            if case == "http_error":
                return httpx.Response(503)
            return httpx.Response(200, json=summary)
        return await original.handle_async_request(request)

    app.state.provider_transport = httpx.MockTransport(transport)
    asyncio.run(resolve_result(app, snap, actor=actor))
    body = json.loads(calls[0].content)
    assert len(calls) == 1
    assert body["preferences"] == snap["providerInput"]["preferences"]
    assert len(lookups) == (0 if case in {"disabled", "genre", "guest"} else 1)
    if lookups:
        assert lookups[0].url.path == f"/internal/v1/users/{actor.user_id}/click-preference"
    if forwarded:
        assert body["clickPreference"] == summary
    else:
        assert "clickPreference" not in body
    assert "clickPreference" not in snap["providerInput"]


@pytest.mark.parametrize("case", ["empty_query", "genre", "watched_filter"])
def test_plot_search_rejects_invalid_response(setup, case):
    app, _, snap, response = setup
    response.update(rag_response())
    response["interpretation"].update(intent="title_search", semanticQuery="무전기로 사건을 풀어요")
    if case == "empty_query":
        response["interpretation"]["semanticQuery"] = " "
    elif case == "genre":
        snap["requestKind"] = "GENRE"
    else:
        response["interpretation"]["effectiveConditions"] = {"excludeWatched": True}
    with pytest.raises(DomainError) as exc:
        asyncio.run(resolve_result(app, snap))
    assert exc.value.status == 502


def test_title_only_unavailable_still_accepts_empty_semantic_query(setup):
    app, _, snap, response = setup
    response["interpretation"]["intent"] = "title_search"
    response["messageCode"] = "TITLE_SEARCH_UNAVAILABLE"
    result, cards = asyncio.run(resolve_result(app, snap))
    assert cards is None
    assert result["replyText"].startswith("제목으로 작품을 찾는 기능은 아직 준비 중이에요.")


def test_plot_search_keeps_watched_work_but_excludes_already_shown_work(setup, watched_db, monkeypatch):
    from app.adapters.auth import Actor

    app, calls, snap, response = setup
    _, watched = watched_db
    watched_work = str(uuid4())
    watched.append(watched_work)
    shown_work = str(uuid4())
    snap["screenConditions"] = {"excludeWatched": True}
    snap["finalOverrides"] = {"excludeWatched": True}
    snap["providerInput"]["excludedContentIds"] = [shown_work]
    monkeypatch.setattr(get_settings(), "recommend_watched_content_ids_enabled", True)

    picks = [{"contentId": work, "reason": "설명과 맞아요."} for work in [watched_work, shown_work]]
    response.update(rag_response(picks))
    response["interpretation"].update(intent="title_search", semanticQuery="무전기로 사건을 푸는 형사")
    original = app.state.provider_transport

    def transport(request):
        if request.url.path == "/internal/v1/contents":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"content": {"contentId": work, "title": "작품"}, "watchProviders": []}
                        for work in (watched_work, shown_work)
                    ]
                },
            )
        return original.handle_request(request)

    app.state.provider_transport = httpx.MockTransport(transport)
    actor = Actor(str(uuid4()), "MEMBER", str(uuid4()), None)
    result, cards = asyncio.run(resolve_result(app, snap, actor=actor))
    body = json.loads(calls[0].content)
    assert body["watchedContentIds"] == [watched_work]
    assert body["excludedContentIds"] == [shown_work]
    assert [card["content"]["contentId"] for card in cards] == [watched_work]
    assert result["replyText"].startswith("말씀하신 줄거리와 비슷한 작품을 찾았어요.")
