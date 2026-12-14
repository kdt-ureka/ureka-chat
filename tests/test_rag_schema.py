"""Consumer boundaries: malformed producer output must never become saved recommendations."""

from copy import deepcopy
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.schemas.rag import RagResponse
from tests.rag_fixtures import condition_notice, rag_response


def validate_valid(payload):
    try:
        return RagResponse.model_validate(payload)
    except ValidationError:
        pytest.fail("RAG-VALID-BRANCH")


def rejected(payload):
    try:
        RagResponse.model_validate(payload)
    except ValidationError:
        return True
    return False


@pytest.mark.parametrize("count", [0, 1, 2, 3])
@pytest.mark.parametrize("legacy_evidence", [False, True])
def test_recommendation_counts_and_provenance(count, legacy_evidence):
    items = [{"contentId": str(uuid4()), "reason": "이유"} for _ in range(count)]
    if legacy_evidence:
        for item in items:
            item["evidence"] = ["overview"]
    payload = rag_response(items, generated=False)
    validated = validate_valid(payload)
    assert validated.shortage == (count < 3)
    assert validated.aiGenerated is False


@pytest.mark.parametrize("kind", ["CLARIFY", "OUT_OF_SCOPE"])
def test_nonsearch_branches(kind):
    validated = validate_valid(rag_response(kind=kind))
    assert validated.recommendations is None
    assert validated.metadata.embeddingProfile is None


def test_title_search_is_not_an_empty_search():
    payload = rag_response(kind="OUT_OF_SCOPE")
    payload["interpretation"]["intent"] = "title_search"
    payload["messageCode"] = "TITLE_SEARCH_UNAVAILABLE"
    assert validate_valid(payload).messageCode == "TITLE_SEARCH_UNAVAILABLE"


@pytest.mark.parametrize(
    "path,value",
    [
        (("recommendations",), None),
        (("aiGenerated",), 1),
        (("shortage",), "true"),
        (("notice",), "  "),
        (("messageCode",), "M3"),
        (("suggestedGenres",), None),
        (("interpretation", "filters", "runtimeMin"), True),
        (("interpretation", "filters", "runtimeMin"), None),
        (("interpretation", "filters", "genresAny"), [18, 18]),
        (("interpretation", "filters", "genresAny"), ["18"]),
        (("interpretation", "filters", "ratingMax"), 19),
        (("interpretation", "filters", "countries"), ["kr"]),
        (("interpretation", "filters", "languages"), ["KO"]),
        (("interpretation", "filters", "people"), ["  "]),
        (("interpretation", "semanticQuery"), ""),
        (("interpretation", "semanticQuery"), "a" * 2001),
        (("interpretation", "semanticQuery"), "\u1100\u1161"),
        (("interpretation", "effectiveConditions", "excludeWatched"), "false"),
        (("interpretation", "effectiveConditions", "genreIds"), ["not-uuid"]),
        (("interpretation", "conditionSources"), {"filters.unknown": "CURRENT_TEXT"}),
        (("metadata", "resultCount"), 2),
        (("metadata", "execution"), {"interpret": {"attempts": 5}}),
        (("metadata", "execution"), {"interpret": {"attempts": True}}),
        (("metadata", "execution"), {"interpret": {"attempts": 1, "latencyMs": float("inf")}}),
        (("metadata", "execution"), {"interpret": {"attempts": 1, "rawText": "private"}}),
        (("metadata", "promptVersions", "interpret"), " "),
    ],
)
def test_invalid_response_fields(path, value):
    payload = rag_response()
    parent = payload
    for key in path[:-1]:
        parent = parent[key]
    parent[path[-1]] = value
    assert rejected(payload), "RAG-REJECT-MALFORMED"


@pytest.mark.parametrize(
    "change",
    [
        {"contentId": str(uuid4()).upper()},
        {"contentId": uuid4().hex},
        {"reason": "  "},
        {"evidence": None},
        {"evidence": []},
        {"evidence": ["overview", "overview"]},
        {"evidence": ["private-raw-value"]},
        {"unknown": "private"},
    ],
)
def test_invalid_pick(change):
    pick = {"contentId": str(uuid4()), "reason": "근거", "evidence": ["overview"]}
    payload = rag_response([{**pick, **change}])
    assert rejected(payload), "RAG-REJECT-MALFORMED"


def test_duplicate_picks_and_oversized_interpretation():
    pick = {"contentId": str(uuid4()), "reason": "근거", "evidence": ["overview"]}
    payload = rag_response([pick, deepcopy(pick)])
    assert rejected(payload), "RAG-REJECT-MALFORMED"
    payload = rag_response()
    payload["interpretation"]["filters"] = {"people": [str(i) + "가" * 200 for i in range(100)]}
    assert rejected(payload), "RAG-REJECT-MALFORMED"


def test_tv_runtime_and_sources_must_be_removed_together():
    payload = rag_response()
    payload["interpretation"]["filters"] = {"media": "series", "runtimeMin": 60}
    assert rejected(payload), "RAG-REJECT-MALFORMED"
    del payload["interpretation"]["filters"]["runtimeMin"]
    payload["interpretation"]["conditionSources"] = {"filters.runtimeMin": "CURRENT_TEXT"}
    assert rejected(payload), "RAG-REJECT-MALFORMED"


@pytest.mark.parametrize("invalid_field", ["ignoredConditions", "execution"])
def test_change_notice_rejects_invalid_metadata(invalid_field):
    payload = condition_notice("CONDITION_LIMIT_EXCEEDED", filters={})
    metadata = payload["metadata"]
    if invalid_field == "ignoredConditions":
        metadata[invalid_field] = [{"field": "minRuntimeMinutes", "reason": "TV_RUNTIME_UNAVAILABLE"}]
    else:
        metadata[invalid_field]["search"] = {"attempts": 1}
    assert rejected(payload), "CHAT-CHANGE-NOTICE-METADATA"


@pytest.mark.parametrize(
    "filters",
    [
        {"countriesNone": []},
        {"languagesNone": None},
        {"countriesNone": ["jp"]},
        {"languagesNone": ["JA"]},
        {"countriesNone": ["JP", "JP"]},
        {"languagesNone": ["ja", "ja"]},
        {"countries": ["JP"], "countriesNone": ["JP"]},
        {"languages": ["ja"], "languagesNone": ["ja"]},
        {"countriesNone": [f"{a}{b}" for a in "ABCD" for b in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]},
    ],
)
def test_invalid_country_or_language_exclusions_are_rejected(filters):
    payload = rag_response()
    payload["interpretation"]["filters"] = filters
    assert rejected(payload)


@pytest.mark.parametrize(
    "refs",
    [
        None,
        [],
        [{"personId": "0123", "name": "Michael Paré"}],
        [{"personId": "123", "name": " Michael Paré"}],
        [{"personId": "123", "name": "Michael Pare\u0301"}],
        [{"personId": "123", "name": "Michael Paré"}, {"personId": "124", "name": "Michael Paré"}],
        [{"personId": "123", "name": "Michael Paré"}, {"personId": "123", "name": "Tom Hanks"}],
    ],
)
def test_person_refs_reject_invalid_pairs(refs):
    payload = rag_response([])
    payload["interpretation"]["filters"] = {"people": ["Michael Paré", "Tom Hanks"], "personRefs": refs}
    payload["interpretation"]["conditionSources"] = {"filters.personRefs": "CURRENT_TEXT"}
    assert rejected(payload)
