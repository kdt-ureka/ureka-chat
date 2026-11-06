"""Explicit synthetic HTTP provider for local Docker development, not a production service."""

import threading

from fastapi import Depends, FastAPI, Header, HTTPException

from tests.local_fixtures import CONTENT, GENRES, OTT

app = FastAPI()
entered = threading.Event()
released = threading.Event()


def auth(x_internal_token: str = Header()):
    if x_internal_token != "local-fixture-internal-only":
        raise HTTPException(status_code=401)


@app.get("/healthz")
def health():
    return {"status": "ok"}


@app.get("/api/content/v1/catalogs")
def catalogs():
    return {
        "data": {
            "contentTypes": [{"contentTypeId": "movie", "name": "영화", "available": True}],
            "genres": [
                {"id": g, "label": f"합성 장르 {i}", "contentTypeId": "movie"} for i, g in enumerate(GENRES)
            ],
            "otts": [{"ottProviderId": OTT, "label": "넷플릭스"}],
            "eras": [],
            "situations": [],
            "moods": [],
        },
        "meta": {},
    }


@app.post("/internal/v1/persona-profiles", dependencies=[Depends(auth)])
def persona(body: dict):
    return {"name": "로컬 가이드", "description": "모의 응답입니다", "personaInstructions": "local fixture"}


@app.post("/internal/v1/recommendations", dependencies=[Depends(auth)])
def recommendations(body: dict):
    if body.get("text") == "disconnect-fixture":
        entered.clear()
        released.clear()
        entered.set()
        if not released.wait(5):
            raise HTTPException(status_code=503)
    excluded = body.get("excludedContentIds", [])
    picks = [] if CONTENT in excluded else [{"contentId": CONTENT, "reason": "합성 데이터 추천"}]
    return {
        "responseType": "RECOMMEND",
        "replyText": "로컬 모의 추천입니다",
        "recommendations": picks,
        "promptVersion": "fixture-v1",
        "modelVersion": "mock",
    }


@app.get("/internal/v1/contents", dependencies=[Depends(auth)])
def contents():
    return {
        "items": [
            {
                "content": {
                    "contentId": CONTENT,
                    "title": "합성 작품",
                    "runtimeMinutes": 90,
                    "genreIds": GENRES,
                    "description": "실제 작품이 아닙니다",
                    "isAdult": True,
                },
                "watchProviders": [{"ottProviderId": OTT, "available": True}],
                "externalRating": None,
            }
        ]
    }


@app.get("/internal/v1/contents/{content}/watch-links/{ott}", dependencies=[Depends(auth)])
def watch(content: str, ott: str):
    if content != CONTENT or ott != OTT:
        raise HTTPException(status_code=404)
    return {
        "contentId": CONTENT,
        "ottProviderId": OTT,
        "targetUrl": "https://example.com/local-watch-fixture",
    }


@app.get("/fixture/entered", dependencies=[Depends(auth)])
def fixture_entered():
    return {"entered": entered.is_set()}


@app.post("/fixture/release", dependencies=[Depends(auth)])
def fixture_release():
    released.set()
    return {"released": True}
