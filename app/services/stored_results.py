"""Read adapter for snapshots produced before the documented nested card format.

New provider results always use Card directly; compatibility never bypasses ownership.
"""

from copy import deepcopy

from app.schemas.responses import Card, Content, Recommendation
from app.types import JsonObject


def stored_recommendation(value: JsonObject | None) -> JsonObject | None:
    if value is None:
        return None
    result = deepcopy(value)
    cards = []
    for item in result["items"]:
        if "content" not in item:
            item = {
                "content": {key: item[key] for key in Content.model_fields if key in item},
                "reason": item["reason"],
                "watchProviders": item.get("watchProviders", []),
                "externalRating": item.get("externalRating"),
            }
        cards.append(Card.model_validate(item).model_dump(mode="json"))
    result["items"] = cards
    return Recommendation.model_validate(result).model_dump(mode="json")


def stored_response(value: JsonObject) -> JsonObject:
    result = deepcopy(value)
    if "recommendation" in result:
        result["recommendation"] = stored_recommendation(result["recommendation"])
    return result
