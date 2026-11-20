"""Synthetic fixtures for the merged docs#48 contract; no production recommend implementation."""

from copy import deepcopy


def rag_response(items=None, *, kind="RECOMMEND", generated=True, effective=None):
    items = [] if items is None else deepcopy(items)
    intent = {"RECOMMEND": "recommend", "CLARIFY": "clarify", "OUT_OF_SCOPE": "out_of_scope"}[kind]
    return {
        "contractVersion": "recommend-rag-v1",
        "responseType": kind,
        "recommendations": items if kind == "RECOMMEND" else None,
        "notice": ("조건을 조금 넓혀 볼까요?" if len(items) < 3 else None)
        if kind == "RECOMMEND"
        else ("어떤 작품을 원하세요?" if kind == "CLARIFY" else None),
        "messageCode": ("M1" if not items else (None if generated else "M5"))
        if kind == "RECOMMEND"
        else ("M3" if kind == "OUT_OF_SCOPE" else None),
        "aiGenerated": generated if kind == "RECOMMEND" else kind == "CLARIFY",
        "shortage": len(items) < 3 if kind == "RECOMMEND" else False,
        "suggestedGenres": [],
        "interpretation": {
            "schemaVersion": "interpretation-v1",
            "intent": intent,
            "filters": {},
            "semanticQuery": "추천" if kind == "RECOMMEND" else "",
            "conditionSources": {},
            "effectiveConditions": effective or {},
        },
        "metadata": {
            "resultCount": len(items) if kind == "RECOMMEND" else 0,
            "promptVersions": {
                "interpret": "interp-v3.2.1",
                "generate": "gen-v4.1" if items else None,
                "backfill": None,
            },
            "modelVersion": "synthetic-model",
            "mappingVersion": "fixture" if kind == "RECOMMEND" else None,
            "policyVersion": "fixture" if kind == "RECOMMEND" else None,
            "embeddingProfile": {} if kind == "RECOMMEND" else None,
            "mock": True,
            "execution": {},
            "ignoredConditions": [],
        },
    }


def condition_notice(code="EXCLUDE_TITLE_UNSUPPORTED", *, filters=None):
    response = rag_response(kind="OUT_OF_SCOPE")
    response.update(responseType="CONDITION_NOTICE", messageCode=code)
    response["interpretation"].update(
        intent="refine",
        semanticQuery="추천",
        filters={"excludeTitles": ["작품"]} if filters is None else filters,
    )
    response["metadata"]["execution"] = {"interpret": {"attempts": 1}}
    return response
