from uuid import uuid4

import jwt
import psycopg


def test_completed_cleanup_retry_is_noop_and_keeps_completion(api):
    client, headers, token, url = api
    assert client.get("/api/chat/v1/personas", headers=headers).status_code == 200
    claims = jwt.decode(token(), options={"verify_signature": False})
    identity = str(uuid4())
    path = f"/internal/v1/subject-cleanups/{identity}"
    body = {"subjectKind": "MEMBER", "subjectId": claims["sub"], "actorId": claims["actor_id"]}
    internal = {"X-Internal-Token": "local-test-token"}
    assert client.put(path, json=body, headers=internal).status_code == 204
    with psycopg.connect(url) as conn:
        first = conn.execute(
            "SELECT status, completed_at FROM chat.subject_cleanup_receipts WHERE cleanup_request_id=%s",
            (identity,),
        ).fetchone()
    assert first[0] == "COMPLETED"
    assert client.put(path, json=body, headers=internal).status_code == 204
    with psycopg.connect(url) as conn:
        second = conn.execute(
            "SELECT status, completed_at FROM chat.subject_cleanup_receipts WHERE cleanup_request_id=%s",
            (identity,),
        ).fetchone()
    assert second == first
    assert client.get("/api/chat/v1/personas", headers=headers).status_code == 401
    other = {**body, "subjectId": str(uuid4()), "actorId": str(uuid4())}
    assert client.put(path, json=other, headers=internal).status_code == 409
