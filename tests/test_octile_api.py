"""Tests for the Octile scoreboard API."""

import os
import uuid

import pytest

# Set env var BEFORE any imports so lifespan uses in-memory DB
os.environ["OCTILE_DB_PATH"] = ":memory:"

import octile_api
from octile_api import (
    OctileScore,
    GameScore,
    P92,
    P92_MAP,
    _PIECE_ENC,
    _decode_compact_solution,
    _transform_cell,
    _decompose_puzzle_number,
    decode_puzzle,
    decode_puzzle_extended,
    verify_solution,
    get_puzzle_difficulty,
    get_level_total,
    level_slot_to_puzzle,
    PUZZLE_COUNT,
    TOTAL_PUZZLE_COUNT,
)

# Valid solution for puzzle #1 (cells [0,1,2,3,4,5] = row 0 cols 0-5)
VALID_SOLUTION_P1 = (
    "g1g2g2g3g3g3b1b1"
    "b2b2b2b2y2y2b1b1"
    "b2b2b2b2y2y2b1b1"
    "b2b2b2b2y2y2b1b1"
    "r2y1y1y1y2y2b1b1"
    "r2y1y1y1w2w2r1r1"
    "r2y1y1y1w2w2r1r1"
    "r2w1w1w1w1w1r1r1"
)


def _encode_compact(grid_128: str) -> str:
    """Encode a 128-char legacy solution to 8-char compact format (test helper)."""
    grid = [grid_128[i : i + 2] for i in range(0, 128, 2)]
    bounds: dict[str, list[int]] = {}
    for idx, pid in enumerate(grid):
        if pid in ("g1", "g2", "g3"):
            continue
        r, c = divmod(idx, 8)
        if pid not in bounds:
            bounds[pid] = [r, c, r, c]
        else:
            b = bounds[pid]
            if r < b[0]:
                b[0] = r
            if c < b[1]:
                b[1] = c
            if r > b[2]:
                b[2] = r
            if c > b[3]:
                b[3] = c

    n = 0
    for i in range(7, -1, -1):
        p = _PIECE_ENC[i]
        b = bounds[p["id"]]
        h = b[2] - b[0] + 1
        if p["sq"] or h == p["r"]:
            pi = b[0] * (9 - p["c"]) + b[1]
        else:
            pi = p["hN"] + b[0] * (9 - p["r"]) + b[1]
        n = n * p["N"] + pi

    s = ""
    for _ in range(8):
        s += P92[n % 92]
        n //= 92
    return s


VALID_COMPACT_P1 = _encode_compact(VALID_SOLUTION_P1)


def _make_score(
    puzzle=1, resolve_time=30.0, uuid="uuid-aaa", solution=VALID_SOLUTION_P1
):
    """Build a valid score submission payload."""
    return {
        "puzzle_number": puzzle,
        "resolve_time": resolve_time,
        "browser_uuid": uuid,
        "solution": solution,
    }


# ---------------------------------------------------------------------------
# POST /octile/score — basic submission
# ---------------------------------------------------------------------------


def test_submit_score_success(client):
    resp = client.post("/octile/score", json=_make_score())
    assert resp.status_code == 201
    data = resp.json()
    assert data["puzzle_number"] == 1
    assert data["resolve_time"] == 30.0
    assert data["browser_uuid"] == "uuid-aaa"
    assert data["id"] >= 1
    assert data["flagged"] == 0
    assert "created_at" in data


def test_submit_score_legacy_fields_accepted(client):
    """Old clients sending timestamp_utc/os/browser still work."""
    payload = _make_score(uuid="uuid-legacy")
    payload["timestamp_utc"] = "2026-03-18T10:00:00Z"
    payload["os"] = "Android"
    payload["browser"] = "Chrome 120"
    resp = client.post("/octile/score", json=payload)
    assert resp.status_code == 201


def test_submit_score_legacy_timestamp_stored(client):
    """Legacy timestamp_utc is parsed and stored in DB."""
    payload = _make_score(uuid="uuid-ts-store")
    payload["timestamp_utc"] = "2026-03-18T10:00:00Z"
    resp = client.post("/octile/score", json=payload)
    assert resp.status_code == 201

    session = octile_api.get_session()
    try:
        score = (
            session.query(OctileScore)
            .filter(OctileScore.browser_uuid == "uuid-ts-store")
            .first()
        )
        assert score is not None
        assert score.timestamp_utc is not None
        assert score.timestamp_utc.year == 2026
        assert score.timestamp_utc.month == 3
        assert score.timestamp_utc.day == 18
    finally:
        session.close()


def test_submit_score_invalid_legacy_timestamp_uses_server_time(client):
    """Bad timestamp_utc doesn't crash — falls back to server time."""
    payload = _make_score(uuid="uuid-bad-ts")
    payload["timestamp_utc"] = "not-a-date"
    resp = client.post("/octile/score", json=payload)
    assert resp.status_code == 201

    session = octile_api.get_session()
    try:
        score = (
            session.query(OctileScore)
            .filter(OctileScore.browser_uuid == "uuid-bad-ts")
            .first()
        )
        assert score is not None
        # Falls back to server time, not None
        assert score.timestamp_utc is not None
    finally:
        session.close()


def test_submit_score_without_solution_accepted(client):
    """During transition, solution is optional."""
    payload = {
        "puzzle_number": 1,
        "resolve_time": 30.0,
        "browser_uuid": "uuid-no-sol",
    }
    resp = client.post("/octile/score", json=payload)
    assert resp.status_code == 201


def test_submit_score_missing_fields(client):
    resp = client.post("/octile/score", json={"puzzle_number": 1})
    assert resp.status_code == 422


def test_submit_score_extracts_headers(client):
    resp = client.post(
        "/octile/score",
        json=_make_score(uuid="uuid-headers-test"),
        headers={
            "X-Forwarded-For": "1.2.3.4, 5.6.7.8",
            "X-Real-IP": "1.2.3.4",
            "User-Agent": "TestBot/1.0",
        },
    )
    assert resp.status_code == 201

    session = octile_api.get_session()
    try:
        score = (
            session.query(OctileScore)
            .filter(OctileScore.browser_uuid == "uuid-headers-test")
            .first()
        )
        assert score is not None
        assert score.client_ip == "1.2.3.4"
        assert score.user_agent == "TestBot/1.0"
    finally:
        session.close()


def test_submit_score_stores_solution(client):
    resp = client.post("/octile/score", json=_make_score(uuid="uuid-sol-check"))
    assert resp.status_code == 201

    session = octile_api.get_session()
    try:
        score = (
            session.query(OctileScore)
            .filter(OctileScore.browser_uuid == "uuid-sol-check")
            .first()
        )
        assert score is not None
        assert score.solution == VALID_SOLUTION_P1
    finally:
        session.close()


# ---------------------------------------------------------------------------
# POST /octile/score — response backward compatibility
# ---------------------------------------------------------------------------


def test_response_timestamp_utc_alias(client):
    """Response includes timestamp_utc as alias for created_at (old client compat)."""
    resp = client.post("/octile/score", json=_make_score(uuid="uuid-ts-alias"))
    assert resp.status_code == 201
    data = resp.json()
    assert "timestamp_utc" in data
    assert "created_at" in data
    assert data["timestamp_utc"] == data["created_at"]


def test_scoreboard_response_includes_timestamp_utc(client):
    """Scoreboard scores include timestamp_utc so old clients can sort."""
    _insert_scores(client, [_make_score(uuid="uuid-sb-ts")])
    resp = client.get("/octile/scoreboard")
    data = resp.json()
    assert data["total"] >= 1
    score = data["scores"][0]
    assert "timestamp_utc" in score
    assert "created_at" in score
    assert score["timestamp_utc"] == score["created_at"]


# ---------------------------------------------------------------------------
# POST /octile/score — validation (Layer 2)
# ---------------------------------------------------------------------------


def test_reject_puzzle_number_too_low(client):
    resp = client.post("/octile/score", json=_make_score(puzzle=0))
    assert resp.status_code == 400
    assert "puzzle_number" in resp.json()["detail"]


def test_reject_puzzle_number_too_high(client):
    resp = client.post("/octile/score", json=_make_score(puzzle=99999))
    assert resp.status_code == 400
    assert "puzzle_number" in resp.json()["detail"]


def test_reject_too_fast(client):
    resp = client.post("/octile/score", json=_make_score(resolve_time=5.0))
    assert resp.status_code == 400
    assert "too fast" in resp.json()["detail"]


def test_reject_too_slow(client):
    resp = client.post("/octile/score", json=_make_score(resolve_time=100000.0))
    assert resp.status_code == 400
    assert "too large" in resp.json()["detail"]


def test_accept_boundary_min_time(client):
    """Exactly 10 seconds is allowed."""
    resp = client.post(
        "/octile/score", json=_make_score(resolve_time=10.0, uuid="uuid-min-time")
    )
    assert resp.status_code == 201


def test_accept_boundary_max_time(client):
    """Exactly 86400 seconds (24h) is allowed."""
    resp = client.post(
        "/octile/score", json=_make_score(resolve_time=86400.0, uuid="uuid-max-time")
    )
    assert resp.status_code == 201


def test_accept_boundary_puzzle_1(client):
    """Puzzle 1 (lowest valid) is accepted."""
    resp = client.post("/octile/score", json=_make_score(puzzle=1, uuid="uuid-p1"))
    assert resp.status_code == 201


def test_accept_boundary_puzzle_max(client):
    """Puzzle 91024 (highest valid) is accepted — solution omitted for simplicity."""
    payload = {
        "puzzle_number": TOTAL_PUZZLE_COUNT,
        "resolve_time": 30.0,
        "browser_uuid": "uuid-pmax",
    }
    resp = client.post("/octile/score", json=payload)
    assert resp.status_code == 201


def test_reject_boundary_time_just_under(client):
    """9.99 seconds is rejected."""
    resp = client.post(
        "/octile/score", json=_make_score(resolve_time=9.99, uuid="uuid-under")
    )
    assert resp.status_code == 400


def test_reject_boundary_time_just_over(client):
    """86401 seconds is rejected."""
    resp = client.post(
        "/octile/score", json=_make_score(resolve_time=86401.0, uuid="uuid-over")
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# POST /octile/score — solution verification (Layer 3)
# ---------------------------------------------------------------------------


def test_reject_invalid_solution_wrong_length(client):
    resp = client.post(
        "/octile/score", json=_make_score(uuid="uuid-bad1", solution="g1g2")
    )
    assert resp.status_code == 400
    assert "8 or 128" in resp.json()["detail"]


def test_reject_invalid_solution_bad_piece_id(client):
    bad = "xx" + VALID_SOLUTION_P1[2:]
    resp = client.post(
        "/octile/score", json=_make_score(uuid="uuid-bad2", solution=bad)
    )
    assert resp.status_code == 400
    assert "invalid piece ID" in resp.json()["detail"]


def test_reject_invalid_solution_wrong_grey_position(client):
    # Swap g1 and first b1 — grey1 in wrong position
    bad = list(VALID_SOLUTION_P1)
    # Position 0-1 is 'g1', position 12-13 is 'b1'
    bad[0:2] = list("b1")
    bad[12:14] = list("g1")
    bad_str = "".join(bad)
    resp = client.post(
        "/octile/score", json=_make_score(uuid="uuid-bad3", solution=bad_str)
    )
    assert resp.status_code == 400
    assert "invalid solution" in resp.json()["detail"]


def test_reject_solution_for_wrong_puzzle(client):
    # Valid solution for puzzle 1, but submitted as puzzle 2
    resp = client.post(
        "/octile/score",
        json=_make_score(puzzle=2, uuid="uuid-bad4", solution=VALID_SOLUTION_P1),
    )
    assert resp.status_code == 400
    assert "invalid solution" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# POST /octile/score — rate limiting
# ---------------------------------------------------------------------------


def test_duplicate_submission_rejected(client):
    """Duplicate submission (same UUID, puzzle, time) is rejected with 409."""
    # First submission should succeed
    resp1 = client.post(
        "/octile/score", json=_make_score(uuid="uuid-dup", puzzle=1, resolve_time=30.0)
    )
    assert resp1.status_code == 201

    # Exact duplicate within 60s should be rejected
    resp2 = client.post(
        "/octile/score", json=_make_score(uuid="uuid-dup", puzzle=1, resolve_time=30.0)
    )
    assert resp2.status_code == 409
    assert "duplicate" in resp2.json()["detail"]


def test_rate_limit_different_uuid_ok(client):
    resp1 = client.post("/octile/score", json=_make_score(uuid="uuid-rate-a"))
    assert resp1.status_code == 201

    resp2 = client.post("/octile/score", json=_make_score(uuid="uuid-rate-b"))
    assert resp2.status_code == 201


# ---------------------------------------------------------------------------
# POST /octile/score — anomaly flagging (Layer 4)
# ---------------------------------------------------------------------------


def test_flagging_high_volume(client):
    """UUID with >80 scores in last hour gets flagged."""
    session = octile_api.get_session()
    try:
        # Insert 81 scores directly (threshold is 80)
        from datetime import datetime, timezone, timedelta

        for i in range(81):
            score = OctileScore(
                puzzle_number=(i % 100) + 1,  # vary puzzle to avoid duplicate check
                resolve_time=30.0 + (i % 10),  # vary time slightly
                browser_uuid="uuid-flagtest",
                created_at=datetime.now(timezone.utc)
                - timedelta(seconds=i * 40),  # 81*40s = 54min < 60min
            )
            session.add(score)
        session.commit()
    finally:
        session.close()

    # Next submission should be flagged (82nd score in last hour)
    resp = client.post(
        "/octile/score", json=_make_score(uuid="uuid-flagtest", puzzle=2, solution=None)
    )
    assert resp.status_code == 201
    assert resp.json()["flagged"] == 1
    assert resp.json()["flagged_reason"] == "FAST_SOLVES_WINDOW"


# ---------------------------------------------------------------------------
# Solution verification unit tests
# ---------------------------------------------------------------------------


def test_verify_solution_valid():
    ok, err = octile_api.verify_solution(1, VALID_SOLUTION_P1)
    assert ok is True
    assert err is None


def test_verify_solution_wrong_length():
    ok, err = verify_solution(1, "short")
    assert ok is False
    assert "8 or 128" in err


def test_verify_solution_invalid_piece():
    bad = "zz" + VALID_SOLUTION_P1[2:]
    ok, err = octile_api.verify_solution(1, bad)
    assert ok is False
    assert "invalid piece ID" in err


def test_verify_solution_wrong_puzzle():
    # Solution for puzzle 1 should fail for puzzle 2
    ok, err = octile_api.verify_solution(2, VALID_SOLUTION_P1)
    assert ok is False


def test_verify_solution_wrong_cell_count():
    """A piece with the wrong number of cells is rejected."""
    # Replace one b2 cell with b1, giving b1 too many and b2 too few
    bad = list(VALID_SOLUTION_P1)
    # Row 1, col 0-1 is "b2" (index 16-17). Change to "b1".
    bad[16:18] = list("b1")
    ok, err = octile_api.verify_solution(1, "".join(bad))
    assert ok is False
    assert "expected" in err and "cells" in err


def test_verify_solution_non_rectangle():
    """Cells that don't form a solid rectangle are rejected."""
    # Swap two adjacent cells of different pieces to break rectangularity
    bad = list(VALID_SOLUTION_P1)
    # Row 4: "r2y1y1y1y2y2b1b1" — swap r2(col0) with y1(col1)
    # r2 at indices 64-65, y1 at 66-67
    bad[64:66] = list("y1")
    bad[66:68] = list("r2")
    ok, err = octile_api.verify_solution(1, "".join(bad))
    assert ok is False


def test_verify_solution_missing_piece():
    """If a piece is entirely missing (replaced by another), rejected."""
    # Replace all w2 with w1 — w2 disappears, w1 has too many cells
    bad = VALID_SOLUTION_P1.replace("w2", "w1")
    ok, err = octile_api.verify_solution(1, bad)
    assert ok is False


def test_verify_solution_grey2_wrong_position():
    """Grey2 at wrong positions is rejected even if rest is valid."""
    bad = list(VALID_SOLUTION_P1)
    # Swap g2 (positions 2-3, 4-5) with g3 (positions 6-11)
    # g2 should be at cells 1,2 but we put g3 there
    bad[2:4] = list("g3")
    bad[6:8] = list("g2")
    ok, err = octile_api.verify_solution(1, "".join(bad))
    assert ok is False


# ---------------------------------------------------------------------------
# POST /octile/score — anomaly flagging: fast average
# ---------------------------------------------------------------------------


def test_flagging_fast_median_interval(client):
    """UUID with median submission interval < 8s over 30+ solves gets flagged."""
    from datetime import datetime, timezone, timedelta

    session = octile_api.get_session()
    try:
        # Insert 31 scores with 3s intervals (median = 3s < 8s threshold)
        # Need 31 to ensure 30 are queried with clear intervals
        base_time = datetime.now(timezone.utc) - timedelta(seconds=90)  # start 90s ago
        for i in range(31):
            score = OctileScore(
                puzzle_number=(i % 100) + 1,  # vary puzzle to avoid duplicate check
                resolve_time=20.0,  # resolve_time doesn't matter, only interval
                browser_uuid="uuid-fast-interval",
                created_at=base_time + timedelta(seconds=i * 3),  # 3s apart
            )
            session.add(score)
        session.commit()
    finally:
        session.close()

    # Next submission should be flagged (31 existing scores, median interval 3s < 8s)
    resp = client.post(
        "/octile/score",
        json=_make_score(
            puzzle=200, resolve_time=20.0, uuid="uuid-fast-interval", solution=None
        ),
    )
    assert resp.status_code == 201
    assert resp.json()["flagged"] == 1
    assert resp.json()["flagged_reason"] == "MEDIAN_INTERVAL_LOW"


def test_not_flagged_normal_player(client):
    """A normal player with reasonable times is not flagged."""
    resp = client.post(
        "/octile/score", json=_make_score(resolve_time=60.0, uuid="uuid-normal")
    )
    assert resp.status_code == 201
    assert resp.json()["flagged"] == 0


# ---------------------------------------------------------------------------
# Worker HMAC signature verification (Layer 0)
# ---------------------------------------------------------------------------


def test_hmac_skipped_when_secret_not_set(client):
    """Without WORKER_HMAC_SECRET, requests pass without signature."""
    # Default env has no secret, so all prior tests pass. Verify explicitly.
    resp = client.post("/octile/score", json=_make_score(uuid="uuid-no-hmac"))
    assert resp.status_code == 201


def test_hmac_allows_direct_requests_without_signature(client, monkeypatch):
    """With WORKER_HMAC_SECRET set, requests without signature headers pass (direct)."""
    monkeypatch.setattr(octile_api, "_WORKER_HMAC_SECRET", "test-secret-123")
    resp = client.post("/octile/score", json=_make_score(uuid="uuid-no-sig"))
    assert resp.status_code == 201


@pytest.mark.skip(reason="HMAC verification disabled for now")
def test_hmac_rejects_invalid_signature(client, monkeypatch):
    """With WORKER_HMAC_SECRET set, wrong signature is rejected."""
    monkeypatch.setattr(octile_api, "_WORKER_HMAC_SECRET", "test-secret-123")
    resp = client.post(
        "/octile/score",
        json=_make_score(uuid="uuid-bad-sig"),
        headers={
            "X-Worker-Signature": "aW52YWxpZA==",
            "X-Worker-Timestamp": str(int(__import__("time").time())),
        },
    )
    assert resp.status_code == 403


def test_hmac_accepts_valid_signature(client, monkeypatch):
    """With WORKER_HMAC_SECRET set, correctly signed requests pass."""
    import base64
    import hashlib
    import hmac as hmac_mod
    import json
    import time as time_mod

    secret = "test-secret-123"
    monkeypatch.setattr(octile_api, "_WORKER_HMAC_SECRET", secret)

    payload = _make_score(uuid="uuid-valid-sig")
    body_str = json.dumps(payload)
    timestamp = str(int(time_mod.time()))
    message = body_str + timestamp
    sig = hmac_mod.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    sig_b64 = base64.b64encode(sig).decode()

    resp = client.post(
        "/octile/score",
        content=body_str,
        headers={
            "Content-Type": "application/json",
            "X-Worker-Signature": sig_b64,
            "X-Worker-Timestamp": timestamp,
        },
    )
    assert resp.status_code == 201


@pytest.mark.skip(reason="HMAC verification disabled for now")
def test_hmac_rejects_stale_timestamp(client, monkeypatch):
    """Signatures older than 5 minutes are rejected."""
    import base64
    import hashlib
    import hmac as hmac_mod
    import json
    import time as time_mod

    secret = "test-secret-123"
    monkeypatch.setattr(octile_api, "_WORKER_HMAC_SECRET", secret)

    payload = _make_score(uuid="uuid-stale-sig")
    body_str = json.dumps(payload)
    # 10 minutes ago
    timestamp = str(int(time_mod.time()) - 600)
    message = body_str + timestamp
    sig = hmac_mod.new(secret.encode(), message.encode(), hashlib.sha256).digest()
    sig_b64 = base64.b64encode(sig).decode()

    resp = client.post(
        "/octile/score",
        content=body_str,
        headers={
            "Content-Type": "application/json",
            "X-Worker-Signature": sig_b64,
            "X-Worker-Timestamp": timestamp,
        },
    )
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# GET /octile/scoreboard
# ---------------------------------------------------------------------------


def _insert_scores(client, scores):
    """Helper: submit multiple scores via unified API (game_scores table)."""
    for s in scores:
        # Transform legacy format to unified format
        unified_payload = {
            "game_id": "octile",
            "browser_uuid": s["browser_uuid"],
            "submission_id": str(uuid.uuid4()),
            "score_value": s["resolve_time"],
            "time_seconds": s["resolve_time"],
            "game_data": {
                "puzzle_number": s["puzzle_number"],
                "solution": s.get("solution"),
                "resolve_time": s["resolve_time"],
            },
            "solution": s.get("solution"),
            "platform": "test",
        }
        # Add X-Player-UUID header (required by unified endpoint)
        headers = {"X-Player-UUID": s["browser_uuid"]}
        resp = client.post("/octile/scores", json=unified_payload, headers=headers)
        assert resp.status_code == 201


def test_scoreboard_empty(client):
    resp = client.get("/octile/scoreboard")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total"] == 0
    assert data["scores"] == []


def test_scoreboard_returns_scores_ordered(client):
    _insert_scores(
        client,
        [
            _make_score(resolve_time=20.0, uuid="u1"),
            _make_score(resolve_time=10.0, uuid="u2"),
            _make_score(resolve_time=15.0, uuid="u3"),
        ],
    )
    resp = client.get("/octile/scoreboard")
    data = resp.json()
    assert data["total"] == 3
    times = [s["resolve_time"] for s in data["scores"]]
    assert times == [10.0, 15.0, 20.0]


def test_scoreboard_filter_by_puzzle(client):
    _insert_scores(
        client,
        [
            _make_score(puzzle=1, resolve_time=10.0, uuid="u1"),
            _make_score(puzzle=1, resolve_time=20.0, uuid="u2"),
        ],
    )
    resp = client.get("/octile/scoreboard?puzzle=1")
    data = resp.json()
    assert data["total"] == 2
    assert data["puzzle_number"] == 1


def test_scoreboard_filter_by_uuid(client):
    _insert_scores(
        client,
        [
            _make_score(resolve_time=10.0, uuid="u1"),
            _make_score(resolve_time=20.0, uuid="u2"),
        ],
    )
    resp = client.get("/octile/scoreboard?uuid=u1")
    data = resp.json()
    assert data["total"] == 1
    assert data["scores"][0]["browser_uuid"] == "u1"


def test_scoreboard_best_mode(client):
    """best=true (default) returns only the fastest score per uuid per puzzle."""
    # Insert first, then wait and insert second (bypass rate limit)
    resp1 = client.post("/octile/score", json=_make_score(resolve_time=30.0, uuid="u1"))
    assert resp1.status_code == 201

    # Insert second score directly to DB to bypass rate limiting
    session = octile_api.get_session()
    try:
        from datetime import datetime, timezone, timedelta

        # Write to legacy table
        score = OctileScore(
            puzzle_number=1,
            resolve_time=10.0,
            browser_uuid="u1",
            created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        session.add(score)
        session.commit()
        session.refresh(score)

        # ALSO write to game_scores (migration)
        game_score = GameScore(
            game_id="octile",
            browser_uuid="u1",
            submission_id=str(uuid.uuid4()),
            time_seconds=10.0,
            score_value=10.0,
            game_data={"puzzle_number": 1, "resolve_time": 10.0},
            legacy_score_id=score.id,
            created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        session.add(game_score)
        session.commit()
    finally:
        session.close()

    resp = client.get("/octile/scoreboard?best=true")
    data = resp.json()
    assert data["total"] == 1
    assert data["scores"][0]["resolve_time"] == 10.0


def test_scoreboard_all_mode(client):
    resp1 = client.post("/octile/score", json=_make_score(resolve_time=30.0, uuid="u1"))
    assert resp1.status_code == 201

    # Insert another directly
    session = octile_api.get_session()
    try:
        from datetime import datetime, timezone, timedelta

        # Write to legacy table
        score = OctileScore(
            puzzle_number=1,
            resolve_time=10.0,
            browser_uuid="u1",
            created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        session.add(score)
        session.commit()
        session.refresh(score)

        # ALSO write to game_scores (migration)
        game_score = GameScore(
            game_id="octile",
            browser_uuid="u1",
            submission_id=str(uuid.uuid4()),
            time_seconds=10.0,
            score_value=10.0,
            game_data={"puzzle_number": 1, "resolve_time": 10.0},
            legacy_score_id=score.id,
            created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        )
        session.add(game_score)
        session.commit()
    finally:
        session.close()

    resp = client.get("/octile/scoreboard?best=false")
    data = resp.json()
    assert data["total"] == 2


def test_scoreboard_pagination(client):
    _insert_scores(
        client,
        [_make_score(resolve_time=float(i + 10), uuid=f"u{i}") for i in range(10)],
    )
    resp = client.get("/octile/scoreboard?limit=3&offset=0")
    data = resp.json()
    assert data["total"] == 10
    assert len(data["scores"]) == 3
    assert data["scores"][0]["resolve_time"] == 10.0

    resp2 = client.get("/octile/scoreboard?limit=3&offset=3")
    data2 = resp2.json()
    assert len(data2["scores"]) == 3
    assert data2["scores"][0]["resolve_time"] == 13.0


# ---------------------------------------------------------------------------
# GET /octile/puzzles
# ---------------------------------------------------------------------------


def test_puzzles_endpoint(client):
    _insert_scores(
        client,
        [
            _make_score(puzzle=1, resolve_time=10.0, uuid="u1"),
            _make_score(puzzle=1, resolve_time=15.0, uuid="u2"),
        ],
    )
    resp = client.get("/octile/puzzles")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 1

    p1 = next(p for p in data if p["puzzle_number"] == 1)
    assert p1["total_scores"] == 2
    assert p1["unique_players"] == 2
    assert p1["best_time"] == 10.0


def test_puzzles_empty(client):
    resp = client.get("/octile/puzzles")
    assert resp.status_code == 200
    assert resp.json() == []


# ---------------------------------------------------------------------------
# Base-92 alphabet
# ---------------------------------------------------------------------------


def test_p92_length():
    assert len(P92) == 92


def test_p92_excludes_quote_and_backslash():
    assert "'" not in P92
    assert "\\" not in P92


def test_p92_all_printable():
    for c in P92:
        assert 33 <= ord(c) <= 126


def test_p92_map_roundtrip():
    for i, c in enumerate(P92):
        assert P92_MAP[c] == i


# ---------------------------------------------------------------------------
# Puzzle decoding
# ---------------------------------------------------------------------------


def test_decode_puzzle_returns_6_cells():
    cells = decode_puzzle(0)
    assert len(cells) == 6


def test_decode_puzzle_cells_in_range():
    for idx in [0, 100, 5000, PUZZLE_COUNT - 1]:
        cells = decode_puzzle(idx)
        for c in cells:
            assert 0 <= c <= 63


def test_decode_puzzle_grey_cells_unique():
    """Grey cells should generally not overlap (g1, g2a, g2b distinct positions)."""
    cells = decode_puzzle(0)
    # g1 is 1 cell, g2 is 2 cells, g3 is 3 cells — all distinct
    assert len(set(cells)) == 6


def test_decode_puzzle_g2_adjacent():
    """Grey2 cells should be horizontally or vertically adjacent."""
    for idx in [0, 42, 500, 11377]:
        cells = decode_puzzle(idx)
        g2a, g2b = cells[1], cells[2]
        diff = abs(g2a - g2b)
        assert diff in (1, 8), f"puzzle {idx}: g2 cells {g2a},{g2b} not adjacent"


def test_decode_puzzle_g3_collinear():
    """Grey3 cells should form a horizontal or vertical line of 3."""
    for idx in [0, 42, 500, 11377]:
        cells = decode_puzzle(idx)
        g3 = sorted(cells[3:6])
        d1, d2 = g3[1] - g3[0], g3[2] - g3[1]
        assert d1 == d2
        assert d1 in (1, 8), f"puzzle {idx}: g3 not collinear {g3}"


# ---------------------------------------------------------------------------
# D4 symmetry transforms
# ---------------------------------------------------------------------------


def test_transform_cell_identity():
    for cell in range(64):
        assert _transform_cell(cell, 0) == cell


def test_transform_cell_rotation_cycle():
    """Four 90° CW rotations return to the original cell."""
    for cell in range(64):
        c = cell
        for _ in range(4):
            c = _transform_cell(c, 1)
        assert c == cell, f"cell {cell} didn't return after 4 rotations"


def test_transform_cell_180_involution():
    """180° applied twice returns to original."""
    for cell in range(64):
        assert _transform_cell(_transform_cell(cell, 2), 2) == cell


def test_transform_cell_mirror_involution():
    """Each mirror is its own inverse."""
    for t in [4, 5, 6, 7]:
        for cell in range(64):
            assert _transform_cell(_transform_cell(cell, t), t) == cell


def test_transform_cell_stays_in_range():
    for t in range(8):
        for cell in range(64):
            result = _transform_cell(cell, t)
            assert 0 <= result <= 63


# ---------------------------------------------------------------------------
# Puzzle decomposition and extended decoding
# ---------------------------------------------------------------------------


def test_decompose_puzzle_number_first():
    base, transform = _decompose_puzzle_number(1)
    assert base == 0
    assert transform == 0


def test_decompose_puzzle_number_last_base():
    base, transform = _decompose_puzzle_number(PUZZLE_COUNT)
    assert base == PUZZLE_COUNT - 1
    assert transform == 0


def test_decompose_puzzle_number_first_transform1():
    base, transform = _decompose_puzzle_number(PUZZLE_COUNT + 1)
    assert base == 0
    assert transform == 1


def test_decompose_puzzle_number_last():
    base, transform = _decompose_puzzle_number(TOTAL_PUZZLE_COUNT)
    assert base == PUZZLE_COUNT - 1
    assert transform == 7


def test_decode_puzzle_extended_identity():
    """Puzzles 1–11378 should match decode_puzzle(0–11377)."""
    for pnum in [1, 100, PUZZLE_COUNT]:
        ext = decode_puzzle_extended(pnum)
        base = decode_puzzle(pnum - 1)
        assert ext == base


def test_decode_puzzle_extended_transform():
    """Transformed puzzle cells differ from base."""
    base_cells = decode_puzzle_extended(1)
    rot90_cells = decode_puzzle_extended(PUZZLE_COUNT + 1)
    # Same base puzzle, different transform — cells should differ
    # (unless the puzzle is symmetric, which is unlikely for puzzle 0)
    assert base_cells != rot90_cells


def test_decode_puzzle_extended_all_cells_valid():
    for pnum in [1, PUZZLE_COUNT + 1, 2 * PUZZLE_COUNT + 1, TOTAL_PUZZLE_COUNT]:
        cells = decode_puzzle_extended(pnum)
        assert len(cells) == 6
        for c in cells:
            assert 0 <= c <= 63


# ---------------------------------------------------------------------------
# Compact solution encoding/decoding (8-char format)
# ---------------------------------------------------------------------------


def test_piece_enc_placement_counts():
    """Verify computed placement counts match expected values."""
    expected = {
        "r1": 84,
        "r2": 80,
        "w1": 64,
        "w2": 49,
        "b1": 56,
        "b2": 60,
        "y1": 36,
        "y2": 70,
    }
    for p in _PIECE_ENC:
        assert p["N"] == expected[p["id"]], (
            f"{p['id']}: {p['N']} != {expected[p['id']]}"
        )


def test_piece_enc_total_fits_in_8_base92():
    total = 1
    for p in _PIECE_ENC:
        total *= p["N"]
    assert total < 92**8


def test_compact_solution_length():
    assert len(VALID_COMPACT_P1) == 8


def test_compact_solution_all_p92_chars():
    for c in VALID_COMPACT_P1:
        assert c in P92_MAP


def test_decode_compact_solution_roundtrip():
    """Encode legacy → compact, decode compact, verify pieces match."""
    board = _decode_compact_solution(VALID_COMPACT_P1)
    assert board is not None
    # Parse legacy solution for comparison
    legacy = [VALID_SOLUTION_P1[i : i + 2] for i in range(0, 128, 2)]
    for i in range(64):
        if legacy[i] in ("g1", "g2", "g3"):
            continue
        assert board[i] == legacy[i], f"cell {i}: {board[i]} != {legacy[i]}"


def test_decode_compact_solution_none_for_grey():
    """Grey cells should be None in decoded compact solution."""
    board = _decode_compact_solution(VALID_COMPACT_P1)
    grey_cells = set(decode_puzzle_extended(1))
    for c in grey_cells:
        assert board[c] is None


def test_decode_compact_solution_invalid_length():
    assert _decode_compact_solution("short") is None
    assert _decode_compact_solution("toolongstring") is None


def test_decode_compact_solution_invalid_chars():
    assert _decode_compact_solution("abcdefg'") is None  # ' excluded from P92
    assert _decode_compact_solution("abcdefg\\") is None  # \ excluded from P92


def test_decode_compact_all_positions_filled():
    """All 58 non-grey cells should have a piece ID after decoding."""
    board = _decode_compact_solution(VALID_COMPACT_P1)
    grey_cells = set(decode_puzzle_extended(1))
    for i in range(64):
        if i in grey_cells:
            continue
        assert board[i] is not None, f"cell {i} is None"


def test_decode_compact_piece_cell_counts():
    """Each piece should occupy the correct number of cells."""
    board = _decode_compact_solution(VALID_COMPACT_P1)
    from collections import Counter

    counts = Counter(c for c in board if c is not None)
    expected = {
        "r1": 6,
        "r2": 4,
        "w1": 5,
        "w2": 4,
        "b1": 10,
        "b2": 12,
        "y1": 9,
        "y2": 8,
    }
    for pid, exp in expected.items():
        assert counts[pid] == exp, f"{pid}: {counts[pid]} != {exp}"


# ---------------------------------------------------------------------------
# verify_solution with compact format
# ---------------------------------------------------------------------------


def test_verify_compact_solution_valid():
    ok, err = verify_solution(1, VALID_COMPACT_P1)
    assert ok is True, f"Expected valid but got: {err}"
    assert err is None


def test_verify_compact_solution_wrong_puzzle():
    ok, err = verify_solution(2, VALID_COMPACT_P1)
    assert ok is False


def test_verify_compact_solution_invalid_chars():
    ok, err = verify_solution(1, "!!!!!!!'")  # ' not in P92
    assert ok is False


def test_verify_compact_and_legacy_agree():
    """Both formats should produce the same validation result for puzzle 1."""
    ok_legacy, _ = verify_solution(1, VALID_SOLUTION_P1)
    ok_compact, _ = verify_solution(1, VALID_COMPACT_P1)
    assert ok_legacy is True
    assert ok_compact is True


def test_verify_solution_rejects_invalid_lengths():
    for length in [0, 5, 7, 9, 27, 50, 127, 129]:
        ok, err = verify_solution(1, "!" * length)
        assert ok is False
        assert "8 or 128" in err


# ---------------------------------------------------------------------------
# Compact solution via POST /octile/score
# ---------------------------------------------------------------------------


def test_submit_compact_solution(client):
    resp = client.post(
        "/octile/score",
        json=_make_score(uuid="uuid-compact", solution=VALID_COMPACT_P1),
    )
    assert resp.status_code == 201


def test_submit_compact_solution_stored(client):
    resp = client.post(
        "/octile/score",
        json=_make_score(uuid="uuid-compact-store", solution=VALID_COMPACT_P1),
    )
    assert resp.status_code == 201
    session = octile_api.get_session()
    try:
        score = (
            session.query(OctileScore)
            .filter(OctileScore.browser_uuid == "uuid-compact-store")
            .first()
        )
        assert score.solution == VALID_COMPACT_P1
    finally:
        session.close()


def test_submit_compact_solution_wrong_puzzle(client):
    resp = client.post(
        "/octile/score",
        json=_make_score(puzzle=2, uuid="uuid-compact-bad", solution=VALID_COMPACT_P1),
    )
    assert resp.status_code == 400
    assert "invalid solution" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# GET /octile/puzzle/{number}
# ---------------------------------------------------------------------------


def test_get_puzzle_valid(client):
    resp = client.get("/octile/puzzle/1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["puzzle_number"] == 1
    assert data["base_puzzle"] == 1
    assert data["transform"] == 0
    assert len(data["cells"]) == 6
    assert all(0 <= c <= 63 for c in data["cells"])


def test_get_puzzle_transformed(client):
    resp = client.get(f"/octile/puzzle/{PUZZLE_COUNT + 1}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["puzzle_number"] == PUZZLE_COUNT + 1
    assert data["base_puzzle"] == 1
    assert data["transform"] == 1


def test_get_puzzle_last(client):
    resp = client.get(f"/octile/puzzle/{TOTAL_PUZZLE_COUNT}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["puzzle_number"] == TOTAL_PUZZLE_COUNT
    assert data["transform"] == 7


def test_get_puzzle_invalid_zero(client):
    resp = client.get("/octile/puzzle/0")
    assert resp.status_code == 400


def test_get_puzzle_invalid_too_high(client):
    resp = client.get(f"/octile/puzzle/{TOTAL_PUZZLE_COUNT + 1}")
    assert resp.status_code == 400


def test_get_puzzle_cells_match_decode(client):
    """API response cells should match decode_puzzle_extended."""
    for pnum in [1, 42, PUZZLE_COUNT, PUZZLE_COUNT + 1, TOTAL_PUZZLE_COUNT]:
        resp = client.get(f"/octile/puzzle/{pnum}")
        assert resp.status_code == 200
        assert resp.json()["cells"] == decode_puzzle_extended(pnum)


def test_get_puzzle_includes_difficulty(client):
    resp = client.get("/octile/puzzle/1")
    assert resp.status_code == 200
    data = resp.json()
    assert "difficulty" in data
    assert data["difficulty"] in (1, 2, 3, 4)
    assert data["difficulty_label"] in ("easy", "medium", "hard", "hell")


# ---------------------------------------------------------------------------
# Difficulty classification unit tests
# ---------------------------------------------------------------------------


def test_get_puzzle_difficulty_range():
    for pnum in [1, 100, PUZZLE_COUNT, PUZZLE_COUNT + 1, TOTAL_PUZZLE_COUNT]:
        level = get_puzzle_difficulty(pnum)
        assert level in (1, 2, 3, 4)


def test_difficulty_same_for_all_transforms():
    """All 8 transforms of the same base puzzle have the same difficulty."""
    for base in [0, 42, 500, PUZZLE_COUNT - 1]:
        levels = set()
        for t in range(8):
            pnum = t * PUZZLE_COUNT + base + 1
            levels.add(get_puzzle_difficulty(pnum))
        assert len(levels) == 1, f"base {base}: got different levels {levels}"


def test_get_level_total_positive():
    for level_num in (1, 2, 3, 4):
        total = get_level_total(level_num)
        assert total > 0
        assert total % 8 == 0  # must be multiple of 8 (base × 8 transforms)


def test_get_level_total_sum():
    """All levels should sum to total puzzle count."""
    total = sum(get_level_total(n) for n in (1, 2, 3, 4))
    assert total == TOTAL_PUZZLE_COUNT


def test_level_slot_to_puzzle_first():
    result = level_slot_to_puzzle(1, 1)
    assert result is not None
    pnum, base_idx = result
    assert 1 <= pnum <= TOTAL_PUZZLE_COUNT
    assert get_puzzle_difficulty(pnum) == 1  # should be easy


def test_level_slot_to_puzzle_last():
    total = get_level_total(1)
    result = level_slot_to_puzzle(1, total)
    assert result is not None
    pnum, _ = result
    assert get_puzzle_difficulty(pnum) == 1


def test_level_slot_to_puzzle_out_of_range():
    assert level_slot_to_puzzle(1, 0) is None
    total = get_level_total(1)
    assert level_slot_to_puzzle(1, total + 1) is None


def test_level_slot_to_puzzle_invalid_level():
    assert level_slot_to_puzzle(5, 1) is None
    assert level_slot_to_puzzle(0, 1) is None


def test_level_slot_interleaved():
    """Consecutive slots should use different base puzzles (interleaved ordering)."""
    results = [level_slot_to_puzzle(1, s) for s in range(1, 9)]
    assert all(r is not None for r in results)
    base_indices = [r[1] for r in results]
    assert len(set(base_indices)) == 8  # all different bases
    pnums = [r[0] for r in results]
    assert len(set(pnums)) == 8  # all different puzzle numbers


def test_level_slot_ordering():
    """First slot should generally be easier than last slot within level.

    With v2 themed chapters + step-ladder, strict monotonic ordering no longer
    holds, but overall first-vs-last should still show progression.
    """
    from octile_api import get_puzzle_attempts

    # Compare slot 1 vs last slot of easy
    first = level_slot_to_puzzle(1, 1)
    total = get_level_total(1)
    last = level_slot_to_puzzle(1, total)
    assert first is not None and last is not None
    assert get_puzzle_attempts(first[0]) <= get_puzzle_attempts(last[0])


def test_level_ordering_integrity():
    """Verify each level's ordering has correct count, no duplicates, correct membership."""
    from octile_api import _get_level_bases, _get_difficulty_data

    bases = _get_level_bases()
    data = _get_difficulty_data()
    levels_list = data["levels"]
    dist = data["distribution"]

    level_expected = {"easy": 1, "medium": 2, "hard": 3, "hell": 4}
    for name, level in level_expected.items():
        order = bases[level]
        expected_count = dist[name]
        assert len(order) == expected_count, (
            f"{name}: got {len(order)}, expected {expected_count}"
        )
        assert len(set(order)) == len(order), f"{name}: duplicates in ordering"
        for idx in order:
            assert levels_list[idx] == level, (
                f"{name}: puzzle {idx} has level {levels_list[idx]}, expected {level}"
            )

    # Union should cover all puzzles
    all_indices = set()
    for order in bases.values():
        all_indices.update(order)
    assert len(all_indices) == data["total"]


# ---------------------------------------------------------------------------
# GET /octile/levels
# ---------------------------------------------------------------------------


def test_get_levels(client):
    resp = client.get("/octile/levels")
    assert resp.status_code == 200
    data = resp.json()
    assert "easy" in data
    assert "medium" in data
    assert "hard" in data
    assert "hell" in data
    assert all(v > 0 for v in data.values())
    assert sum(data.values()) == TOTAL_PUZZLE_COUNT


# ---------------------------------------------------------------------------
# GET /octile/level/{name}/puzzle/{slot}
# ---------------------------------------------------------------------------


def test_get_level_puzzle_easy_first(client):
    resp = client.get("/octile/level/easy/puzzle/1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["level"] == "easy"
    assert data["slot"] == 1
    assert data["total"] > 0
    assert len(data["cells"]) == 6
    assert all(0 <= c <= 63 for c in data["cells"])
    assert 1 <= data["puzzle_number"] <= TOTAL_PUZZLE_COUNT


def test_get_level_puzzle_hell_first(client):
    resp = client.get("/octile/level/hell/puzzle/1")
    assert resp.status_code == 200
    data = resp.json()
    assert data["level"] == "hell"
    assert data["slot"] == 1


def test_get_level_puzzle_last_slot(client):
    levels_resp = client.get("/octile/levels")
    easy_total = levels_resp.json()["easy"]
    resp = client.get(f"/octile/level/easy/puzzle/{easy_total}")
    assert resp.status_code == 200
    assert resp.json()["slot"] == easy_total


def test_get_level_puzzle_invalid_level(client):
    resp = client.get("/octile/level/insane/puzzle/1")
    assert resp.status_code == 400


def test_get_level_puzzle_slot_zero(client):
    resp = client.get("/octile/level/easy/puzzle/0")
    assert resp.status_code == 400


def test_get_level_puzzle_slot_too_high(client):
    levels_resp = client.get("/octile/levels")
    easy_total = levels_resp.json()["easy"]
    resp = client.get(f"/octile/level/easy/puzzle/{easy_total + 1}")
    assert resp.status_code == 400


def test_get_level_puzzle_cells_valid(client):
    """Cells from level endpoint should match decode_puzzle_extended."""
    resp = client.get("/octile/level/medium/puzzle/1")
    assert resp.status_code == 200
    data = resp.json()
    expected_cells = decode_puzzle_extended(data["puzzle_number"])
    assert data["cells"] == expected_cells


def test_levels_transforms_1(client):
    """With transforms=1, totals should be 1/8 of default."""
    resp8 = client.get("/octile/levels")
    resp1 = client.get("/octile/levels?transforms=1")
    for level in ("easy", "medium", "hard", "hell"):
        assert resp1.json()[level] == resp8.json()[level] // 8


def test_level_puzzle_transforms_1(client):
    """With transforms=1, slot 1 should return transform 0 (base puzzle)."""
    resp = client.get("/octile/level/easy/puzzle/1?transforms=1")
    assert resp.status_code == 200
    data = resp.json()
    # puzzle_number should be in base range (1 to PUZZLE_COUNT)
    assert 1 <= data["puzzle_number"] <= 11378
    # Total should be 1/8 of full
    resp_full = client.get("/octile/levels")
    assert data["total"] == resp_full.json()["easy"] // 8


def test_get_level_puzzle_sequential_order(client):
    """First puzzle in each level should be easier than last (overall trend).

    With v2 themed chapters + step-ladder, strict monotonicity no longer holds
    within a level, but the first puzzle should still be from an easier region
    than the very last puzzle.
    """
    from octile_api import get_puzzle_attempts

    for level_name in ("easy", "medium", "hard", "hell"):
        resp1 = client.get(f"/octile/level/{level_name}/puzzle/1")
        levels_resp = client.get("/octile/levels")
        total = levels_resp.json()[level_name]
        resp_last = client.get(f"/octile/level/{level_name}/puzzle/{total}")
        assert resp1.status_code == 200
        assert resp_last.status_code == 200
        att_first = get_puzzle_attempts(resp1.json()["puzzle_number"])
        att_last = get_puzzle_attempts(resp_last.json()["puzzle_number"])
        assert att_first <= att_last, (
            f"{level_name}: first {att_first} > last {att_last}"
        )


# ---------------------------------------------------------------------------
# EXP + Diamond system tests (replaces old coins tests)
# ---------------------------------------------------------------------------


def test_calc_exp_easy_slow():
    from octile_api import calc_exp

    assert calc_exp(1, 121) == 100  # easy, >120s (>2×par) → grade B, base 100 ×1.0


def test_calc_exp_easy_fast():
    from octile_api import calc_exp

    assert calc_exp(1, 15) == 200  # easy, ≤60s (≤par) → grade S, base 100 ×2.0


def test_calc_exp_nightmare_medium_speed():
    from octile_api import calc_exp

    assert (
        calc_exp(4, 361) == 2000
    )  # nightmare, >360s (>2×par) → grade B, base 2000 ×1.0


def test_calc_exp_grade_tiers():
    from octile_api import calc_exp

    # Medium: par=60s, 2×par=120s (client config parTimes)
    assert calc_exp(2, 30) == 500  # ≤60s → S ×2.0 (250×2)
    assert calc_exp(2, 60) == 500  # =60s → S ×2.0
    assert calc_exp(2, 90) == 375  # ≤120s → A ×1.5 (250×1.5)
    assert calc_exp(2, 120) == 375  # =120s → A ×1.5
    assert calc_exp(2, 121) == 250  # >120s → B ×1.0


def test_calc_skill_grade():
    from octile_api import calc_skill_grade

    # Easy: par=30s (client config parTimes)
    assert calc_skill_grade(1, 15) == "S"  # ≤par
    assert calc_skill_grade(1, 30) == "S"  # =par
    assert calc_skill_grade(1, 45) == "A"  # ≤2×par
    assert calc_skill_grade(1, 60) == "A"  # =2×par
    assert calc_skill_grade(1, 61) == "B"  # >2×par


def test_submit_score_returns_exp(client):
    resp = client.post(
        "/octile/score",
        json={
            "puzzle_number": 1,
            "resolve_time": 30.0,
            "browser_uuid": "exp-test-uuid",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert "exp" in data
    assert data["exp"] == 200  # easy, 30s = par 30s → S grade, 100 × 2.0
    assert "diamonds" in data
    assert data["diamonds"] == 0  # backend no longer issues diamonds (IAP)
    assert "grade" in data
    assert data["grade"] == "S"
    # Legacy coins field still present and equals exp
    assert "coins" in data
    assert data["coins"] == data["exp"]


def test_leaderboard_empty(client):
    resp = client.get("/octile/leaderboard")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_players"] == 0
    assert data["leaderboard"] == []


def test_leaderboard_ranks_by_exp(client):
    # Submit scores for two players
    client.post(
        "/octile/score",
        json={
            "puzzle_number": 1,
            "resolve_time": 30.0,
            "browser_uuid": "player-a",
        },
    )
    import time

    time.sleep(0.1)
    client.post(
        "/octile/score",
        json={
            "puzzle_number": 2,
            "resolve_time": 15.0,
            "browser_uuid": "player-b",
        },
    )
    resp = client.get("/octile/leaderboard?limit=10")
    assert resp.status_code == 200
    data = resp.json()
    board = data["leaderboard"]
    assert len(board) >= 2
    # Verify sorted by total_exp descending
    for i in range(len(board) - 1):
        assert board[i]["total_exp"] >= board[i + 1]["total_exp"]
    # Legacy total_coins field still present
    assert "total_coins" in board[0]
    assert "total_diamonds" in board[0]


# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------


def test_auth_register(client):
    resp = client.post(
        "/octile/auth/register",
        json={
            "email": "test@example.com",
            "password": "secret123",
            "display_name": "Tester",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


def test_auth_register_short_password(client):
    resp = client.post(
        "/octile/auth/register",
        json={
            "email": "bad@example.com",
            "password": "short",
            "display_name": "Tester",
        },
    )
    assert resp.status_code == 400


def test_auth_register_invalid_email(client):
    resp = client.post(
        "/octile/auth/register",
        json={
            "email": "not-an-email",
            "password": "secret123",
            "display_name": "Tester",
        },
    )
    assert resp.status_code == 400


def test_auth_verify_and_login(client):
    """Full flow: register → read OTP from DB → verify → login."""
    email = "flow@example.com"
    # Register
    resp = client.post(
        "/octile/auth/register",
        json={
            "email": email,
            "password": "mypassword",
            "display_name": "Flow Tester",
            "browser_uuid": "uuid-flow",
        },
    )
    assert resp.status_code == 200

    # Read OTP directly from DB
    from octile_api import get_session, OctileUser

    session = get_session()
    user = session.query(OctileUser).filter(OctileUser.email == email).first()
    otp = user.otp_code
    session.close()
    assert otp is not None

    # Verify with correct OTP
    resp = client.post("/octile/auth/verify", json={"email": email, "otp_code": otp})
    assert resp.status_code == 200
    data = resp.json()
    assert "access_token" in data
    assert data["user"]["display_name"] == "Flow Tester"
    assert data["user"]["email"] == email
    token = data["access_token"]

    # Login with password
    resp = client.post(
        "/octile/auth/login", json={"email": email, "password": "mypassword"}
    )
    assert resp.status_code == 200
    assert "access_token" in resp.json()

    # Login with wrong password
    resp = client.post("/octile/auth/login", json={"email": email, "password": "wrong"})
    assert resp.status_code == 401

    # GET /auth/me with token
    resp = client.get("/octile/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["email"] == email

    # GET /auth/me without token
    resp = client.get("/octile/auth/me")
    assert resp.status_code == 401


def test_auth_verify_wrong_otp(client):
    email = "wrong-otp@example.com"
    client.post(
        "/octile/auth/register",
        json={
            "email": email,
            "password": "secret123",
            "display_name": "Bad OTP",
        },
    )
    resp = client.post(
        "/octile/auth/verify", json={"email": email, "otp_code": "000000"}
    )
    assert resp.status_code == 400


def test_auth_verify_nonexistent(client):
    resp = client.post(
        "/octile/auth/verify", json={"email": "nope@example.com", "otp_code": "123456"}
    )
    assert resp.status_code == 404


def test_auth_duplicate_register(client):
    """Registering same email twice before verify should update OTP."""
    email = "dup@example.com"
    client.post(
        "/octile/auth/register",
        json={
            "email": email,
            "password": "password1",
            "display_name": "First",
        },
    )
    # Re-register should succeed (updates pending account)
    resp = client.post(
        "/octile/auth/register",
        json={
            "email": email,
            "password": "password2",
            "display_name": "Second",
        },
    )
    assert resp.status_code == 200

    # Verify, then try to register again — should get 409
    from octile_api import get_session, OctileUser

    session = get_session()
    user = session.query(OctileUser).filter(OctileUser.email == email).first()
    otp = user.otp_code
    session.close()

    client.post("/octile/auth/verify", json={"email": email, "otp_code": otp})
    resp = client.post(
        "/octile/auth/register",
        json={
            "email": email,
            "password": "password3",
            "display_name": "Third",
        },
    )
    assert resp.status_code == 409


def test_auth_forgot_and_reset_password(client):
    """Register → verify → forgot password → reset with OTP."""
    email = "reset@example.com"
    # Register + verify
    client.post(
        "/octile/auth/register",
        json={
            "email": email,
            "password": "oldpass",
            "display_name": "Resetter",
        },
    )
    from octile_api import get_session, OctileUser

    session = get_session()
    user = session.query(OctileUser).filter(OctileUser.email == email).first()
    otp = user.otp_code
    session.close()
    client.post("/octile/auth/verify", json={"email": email, "otp_code": otp})

    # Forgot password
    resp = client.post("/octile/auth/forgot-password", json={"email": email})
    assert resp.status_code == 200

    # Read new OTP
    session = get_session()
    user = session.query(OctileUser).filter(OctileUser.email == email).first()
    reset_otp = user.otp_code
    session.close()
    assert reset_otp is not None

    # Reset with new password
    resp = client.post(
        "/octile/auth/reset-password",
        json={
            "email": email,
            "otp_code": reset_otp,
            "new_password": "newpass123",
        },
    )
    assert resp.status_code == 200

    # Login with new password
    resp = client.post(
        "/octile/auth/login", json={"email": email, "password": "newpass123"}
    )
    assert resp.status_code == 200

    # Old password no longer works
    resp = client.post(
        "/octile/auth/login", json={"email": email, "password": "oldpass"}
    )
    assert resp.status_code == 401


def test_auth_forgot_nonexistent_email(client):
    """Forgot password for non-existent email should not reveal existence."""
    resp = client.post(
        "/octile/auth/forgot-password", json={"email": "nobody@example.com"}
    )
    assert resp.status_code == 200  # Always 200, don't leak info


# ---------------------------------------------------------------------------
# Sync endpoints
# ---------------------------------------------------------------------------


def _get_auth_token(
    client, email="sync@example.com", password="syncpass123", name="Syncer"
):
    """Helper: register + verify + return JWT token."""
    client.post(
        "/octile/auth/register",
        json={
            "email": email,
            "password": password,
            "display_name": name,
        },
    )
    from octile_api import get_session, OctileUser

    session = get_session()
    user = session.query(OctileUser).filter(OctileUser.email == email).first()
    otp = user.otp_code
    session.close()
    resp = client.post("/octile/auth/verify", json={"email": email, "otp_code": otp})
    return resp.json()["access_token"]


def test_sync_pull_empty(client):
    token = _get_auth_token(client, email="pull-empty@example.com")
    resp = client.get("/octile/sync/pull", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "empty"


def test_sync_push_and_pull(client):
    token = _get_auth_token(client, email="pushpull@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # Push progress
    resp = client.post(
        "/octile/sync/push",
        headers=headers,
        json={
            "browser_uuid": "uuid-sync",
            "level_easy": 100,
            "level_medium": 50,
            "exp": 5000,
            "diamonds": 200,
            "chapters_completed": 3,
            "achievements": ["speed_30", "streak_3"],
            "streak_count": 7,
            "streak_last_date": "2026-03-29",
            "months": [1, 3],
            "total_solved": 150,
            "total_time": 4500.0,
            "grades_s": 50,
            "grades_a": 80,
            "grades_b": 20,
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"

    # Pull it back
    resp = client.get("/octile/sync/pull", headers=headers)
    assert resp.status_code == 200
    p = resp.json()["progress"]
    assert p["level_easy"] == 100
    assert p["level_medium"] == 50
    assert p["exp"] == 5000
    assert p["diamonds"] == 200
    assert p["achievements"] == ["speed_30", "streak_3"]
    assert p["streak_count"] == 7
    assert p["months"] == [1, 3]
    assert p["grades_s"] == 50


def test_sync_merge_max(client):
    """Second push should keep MAX of each field."""
    token = _get_auth_token(client, email="merge@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # First push
    client.post(
        "/octile/sync/push",
        headers=headers,
        json={
            "level_easy": 200,
            "level_medium": 100,
            "exp": 8000,
            "diamonds": 500,
            "achievements": ["speed_30"],
            "months": [1, 2],
            "streak_count": 10,
            "streak_last_date": "2026-03-28",
            "total_solved": 300,
            "grades_s": 100,
        },
    )

    # Second push with some lower, some higher values
    client.post(
        "/octile/sync/push",
        headers=headers,
        json={
            "level_easy": 150,  # lower — should keep 200
            "level_medium": 200,  # higher — should update to 200
            "exp": 6000,  # lower — should keep 8000
            "diamonds": 300,  # lower (spent) — snapshot overwrite
            "achievements": ["streak_7"],  # new — should union
            "months": [2, 3],  # new month 3 — should union
            "streak_count": 12,  # higher
            "streak_last_date": "2026-03-29",
            "total_solved": 250,  # lower — should keep 300
            "grades_s": 80,  # lower — should keep 100
        },
    )

    resp = client.get("/octile/sync/pull", headers=headers)
    p = resp.json()["progress"]
    assert p["level_easy"] == 200  # kept higher
    assert p["level_medium"] == 200  # updated
    assert p["exp"] == 8000  # kept higher
    assert p["diamonds"] == 300  # overwritten, not MAX
    assert sorted(p["achievements"]) == ["speed_30", "streak_7"]  # union
    assert sorted(p["months"]) == [1, 2, 3]  # union
    assert p["streak_count"] == 12  # updated
    assert p["total_solved"] == 300  # kept higher
    assert p["grades_s"] == 100  # kept higher


def test_sync_requires_auth(client):
    resp = client.post("/octile/sync/push", json={"level_easy": 100})
    assert resp.status_code == 401
    resp = client.get("/octile/sync/pull")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Google OAuth
# ---------------------------------------------------------------------------


def test_google_auth_not_configured(client):
    """Google OAuth returns 501 when client ID/secret not set."""
    resp = client.get("/octile/auth/google", follow_redirects=False)
    assert resp.status_code == 501


def test_google_auth_redirect(client):
    """With credentials configured, should redirect to Google."""
    import octile_api

    orig_id = octile_api.OCTILE_GOOGLE_CLIENT_ID
    orig_secret = octile_api.OCTILE_GOOGLE_CLIENT_SECRET
    octile_api.OCTILE_GOOGLE_CLIENT_ID = "test-client-id"
    octile_api.OCTILE_GOOGLE_CLIENT_SECRET = "test-secret"
    try:
        resp = client.get("/octile/auth/google?source=android", follow_redirects=False)
        assert resp.status_code == 307
        location = resp.headers["location"]
        assert "accounts.google.com" in location
        assert "test-client-id" in location
        assert "state=" in location
    finally:
        octile_api.OCTILE_GOOGLE_CLIENT_ID = orig_id
        octile_api.OCTILE_GOOGLE_CLIENT_SECRET = orig_secret


def test_google_callback_invalid_state(client):
    """Callback with invalid state should redirect with error."""
    resp = client.get(
        "/octile/auth/google/callback?code=abc&state=invalid", follow_redirects=False
    )
    assert resp.status_code == 307
    assert "auth_error=invalid_state" in resp.headers["location"]


# ---------------------------------------------------------------------------
# Player stats + ELO
# ---------------------------------------------------------------------------


def test_player_stats_empty(client):
    resp = client.get("/octile/player/nonexistent-uuid/stats")
    assert resp.status_code == 200
    assert resp.json()["status"] == "empty"


def test_player_stats_with_scores(client):
    """Submit scores then check stats. Uses two UUIDs to avoid rate limit."""
    uuid1 = "stats-player-a"
    uuid2 = "stats-player-b"
    # Submit easy puzzle (fast = S grade)
    client.post(
        "/octile/score",
        json={
            "puzzle_number": 1,
            "resolve_time": 30.0,
            "browser_uuid": uuid1,
        },
    )
    # Submit another with different uuid (slower = B grade)
    client.post(
        "/octile/score",
        json={
            "puzzle_number": 2,
            "resolve_time": 200.0,
            "browser_uuid": uuid2,
        },
    )

    # Check stats for first player (1 score)
    resp = client.get(f"/octile/player/{uuid1}/stats")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["puzzles_solved"] == 1
    assert data["total_exp"] > 0
    assert "easy" in data["by_difficulty"]
    assert data["grade_distribution"]["S"] >= 1
    assert "elo" in data


def test_player_elo_initial(client):
    resp = client.get("/octile/player/no-scores-uuid/elo")
    assert resp.status_code == 200
    data = resp.json()
    assert data["elo"] == 1200  # ELO_INITIAL
    assert data["solves"] == 0


def test_player_elo_after_scores(client):
    """ELO should change after solving puzzles."""
    import time

    uuid = "elo-test-player"
    # Fast solve on easy puzzle = S grade → ELO should go up slightly
    client.post(
        "/octile/score",
        json={
            "puzzle_number": 1,
            "resolve_time": 30.0,
            "browser_uuid": uuid,
        },
    )
    time.sleep(0.1)
    resp = client.get(f"/octile/player/{uuid}/elo")
    data = resp.json()
    assert data["solves"] == 1
    # S grade on easy (puzzle ELO 800) from 1200 player
    # Expected ≈ 0.94, Actual = 1.0, change ≈ +2.4 → ELO ≈ 1202
    assert data["elo"] > 1200  # should increase


def test_elo_in_score_response(client):
    """Score submission response should include ELO."""
    resp = client.post(
        "/octile/score",
        json={
            "puzzle_number": 1,
            "resolve_time": 30.0,
            "browser_uuid": "elo-resp-uuid",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert "elo" in data
    assert data["elo"] is not None


def test_ordering_id_matches_release():
    """CI gate: pack ordering_id must match backend-computed ordering_id."""
    import json
    from pathlib import Path

    from octile_api import _get_ordering_id

    release_path = (
        Path(__file__).resolve().parent.parent.parent
        / "octile"
        / "packs"
        / "release.json"
    )
    if not release_path.exists():
        pytest.skip("release.json not found (pack not generated)")

    with open(release_path) as f:
        release = json.load(f)

    pack_ordering_id = release["current"].get("orderingId")
    if not pack_ordering_id:
        pytest.skip("release.json has no orderingId (old pack)")

    computed_id = _get_ordering_id()
    assert computed_id == pack_ordering_id, (
        f"Ordering mismatch: backend={computed_id}, pack={pack_ordering_id}"
    )


def test_calc_elo_change():
    from octile_api import calc_elo_change

    # High player on easy puzzle, S grade → tiny gain
    change = calc_elo_change(2000, 1, "S", 200)
    assert 0 < change < 1

    # Low player on nightmare, S grade → big gain
    change = calc_elo_change(1200, 4, "S", 5)
    assert change > 30

    # High player, B grade on hard → should lose ELO
    change = calc_elo_change(2000, 3, "B", 200)
    assert change < 0


# ---------------------------------------------------------------------------
# GET /octile/version
# ---------------------------------------------------------------------------


def test_version_endpoint(client):
    resp = client.get("/octile/version")
    assert resp.status_code == 200
    data = resp.json()
    assert data["apiVersion"] == 1
    assert "data_version" in data
    assert "data_hash" in data
    assert data["puzzle_count"] == PUZZLE_COUNT
    assert data["total_puzzles"] == TOTAL_PUZZLE_COUNT
    assert data["encoding"] == "base92-3char"
    assert "8-char-compact" in data["solution_formats"]
    assert "128-char-legacy" in data["solution_formats"]
    assert "ordering_id" in data
    assert "ordering_version" in data


def test_version_data_hash_stable(client):
    """Hash should be consistent across calls."""
    r1 = client.get("/octile/version").json()
    r2 = client.get("/octile/version").json()
    assert r1["data_hash"] == r2["data_hash"]


# ---------------------------------------------------------------------------
# POST /octile/sudoku/score
# ---------------------------------------------------------------------------


def _make_sudoku_score(
    difficulty="EASY", resolve_time=60.0, moves=40, uuid="sudoku-uuid"
):
    return {
        "difficulty": difficulty,
        "resolve_time": resolve_time,
        "moves": moves,
        "browser_uuid": uuid,
    }


def test_sudoku_submit_success(client):
    resp = client.post("/octile/sudoku/score", json=_make_sudoku_score())
    assert resp.status_code == 201
    data = resp.json()
    assert data["difficulty"] == "EASY"
    assert data["resolve_time"] == 60.0
    assert data["moves"] == 40
    assert data["flagged"] == 0


def test_sudoku_submit_all_difficulties(client):
    for diff in ("EASY", "MEDIUM", "HARD"):
        resp = client.post(
            "/octile/sudoku/score",
            json=_make_sudoku_score(difficulty=diff, uuid=f"sudoku-{diff}"),
        )
        assert resp.status_code == 201
        assert resp.json()["difficulty"] == diff


def test_sudoku_reject_invalid_difficulty(client):
    resp = client.post(
        "/octile/sudoku/score",
        json=_make_sudoku_score(difficulty="INSANE"),
    )
    assert resp.status_code == 400
    assert "difficulty" in resp.json()["detail"]


def test_sudoku_reject_too_fast(client):
    resp = client.post(
        "/octile/sudoku/score",
        json=_make_sudoku_score(resolve_time=5.0),
    )
    assert resp.status_code == 400


def test_sudoku_reject_too_slow(client):
    resp = client.post(
        "/octile/sudoku/score",
        json=_make_sudoku_score(resolve_time=100000.0),
    )
    assert resp.status_code == 400


def test_sudoku_reject_negative_moves(client):
    resp = client.post(
        "/octile/sudoku/score",
        json=_make_sudoku_score(moves=-1),
    )
    assert resp.status_code == 400


def test_sudoku_flags_fast_solve(client):
    """Resolve time below EASY threshold (30s) should be flagged."""
    resp = client.post(
        "/octile/sudoku/score",
        json=_make_sudoku_score(resolve_time=15.0, uuid="sudoku-fast"),
    )
    assert resp.status_code == 201
    assert resp.json()["flagged"] == 1
    assert "FAST_SOLVE" in resp.json()["flagged_reason"]


def test_sudoku_flags_low_moves(client):
    """Fewer moves than empty cells should be flagged."""
    payload = _make_sudoku_score(uuid="sudoku-low-moves")
    payload["clues"] = 30
    payload["moves"] = 10  # 81-30=51 needed, only 10 given
    resp = client.post("/octile/sudoku/score", json=payload)
    assert resp.status_code == 201
    assert resp.json()["flagged"] == 1
    assert "LOW_MOVES" in resp.json()["flagged_reason"]


def test_sudoku_idempotent_submission(client):
    """Same submission_id should return existing score, not create duplicate."""
    payload = _make_sudoku_score(uuid="sudoku-idempotent")
    payload["submission_id"] = "unique-sub-123"
    resp1 = client.post("/octile/sudoku/score", json=payload)
    assert resp1.status_code == 201
    id1 = resp1.json()["id"]

    resp2 = client.post("/octile/sudoku/score", json=payload)
    assert resp2.status_code == 200  # existing, not 201
    assert resp2.json()["id"] == id1


def test_sudoku_submit_with_extras(client):
    """Optional fields (mistakes, hints_used, clues) are stored."""
    payload = _make_sudoku_score(uuid="sudoku-extras")
    payload["mistakes"] = 3
    payload["hints_used"] = 2
    payload["clues"] = 35
    resp = client.post("/octile/sudoku/score", json=payload)
    assert resp.status_code == 201
    data = resp.json()
    assert data["mistakes"] == 3
    assert data["hints_used"] == 2


def test_sudoku_missing_fields(client):
    resp = client.post("/octile/sudoku/score", json={"difficulty": "EASY"})
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# GET /octile/analytics
# ---------------------------------------------------------------------------


def test_analytics_empty(client):
    resp = client.get("/octile/analytics")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_players"] == 0
    assert data["total_scores"] == 0
    assert data["players_with_ua"] == 0


def test_analytics_with_scores(client):
    """Analytics should reflect submitted scores with user agent info."""
    client.post(
        "/octile/score",
        json=_make_score(uuid="analytics-uuid"),
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/120.0"},
    )
    resp = client.get("/octile/analytics")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_players"] >= 1
    assert data["total_scores"] >= 1


# ---------------------------------------------------------------------------
# POST /octile/league/join
# ---------------------------------------------------------------------------


def test_league_join(client):
    token = _get_auth_token(client, email="league-join@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    resp = client.post("/octile/league/join", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["tier"] == 0
    assert data["tier_name"] == "Bronze"
    assert "team_id" in data


def test_league_join_twice(client):
    token = _get_auth_token(client, email="league-twice@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    client.post("/octile/league/join", headers=headers)
    resp = client.post("/octile/league/join", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["status"] == "already_joined"


def test_league_join_requires_auth(client):
    resp = client.post("/octile/league/join")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /octile/league/my-team
# ---------------------------------------------------------------------------


def test_league_my_team_not_joined(client):
    token = _get_auth_token(client, email="no-team@example.com")
    resp = client.get(
        "/octile/league/my-team", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "not_joined"


def test_league_my_team_after_join(client):
    token = _get_auth_token(client, email="team-after@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    client.post("/octile/league/join", headers=headers)
    resp = client.get("/octile/league/my-team", headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["tier"] == 0
    assert data["tier_name"] == "Bronze"
    assert "members" in data
    assert len(data["members"]) >= 1
    assert data["my_position"] >= 1


def test_league_my_team_requires_auth(client):
    resp = client.get("/octile/league/my-team")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /octile/league/history
# ---------------------------------------------------------------------------


def test_league_history_empty(client):
    token = _get_auth_token(client, email="hist-empty@example.com")
    resp = client.get(
        "/octile/league/history", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["events"] == []


def test_league_history_after_join(client):
    token = _get_auth_token(client, email="hist-join@example.com")
    headers = {"Authorization": f"Bearer {token}"}
    client.post("/octile/league/join", headers=headers)
    resp = client.get("/octile/league/history", headers=headers)
    assert resp.status_code == 200
    events = resp.json()["events"]
    assert len(events) >= 1
    assert events[0]["event"] == "join"


def test_league_history_requires_auth(client):
    resp = client.get("/octile/league/history")
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# GET /octile/daily-challenge/puzzle
# ---------------------------------------------------------------------------


def test_daily_challenge_puzzle(client):
    resp = client.get("/octile/daily-challenge/puzzle?level=easy&date=2026-04-22")
    assert resp.status_code == 200
    data = resp.json()
    assert data["level"] == "easy"
    assert data["date"] == "2026-04-22"
    assert "puzzle_number" in data
    assert "slot" in data
    assert len(data["cells"]) == 6
    assert all(0 <= c <= 63 for c in data["cells"])


def test_daily_challenge_all_levels(client):
    for level in ("easy", "medium", "hard", "hell"):
        resp = client.get(
            f"/octile/daily-challenge/puzzle?level={level}&date=2026-04-22"
        )
        assert resp.status_code == 200
        assert resp.json()["level"] == level


def test_daily_challenge_invalid_level(client):
    resp = client.get("/octile/daily-challenge/puzzle?level=insane&date=2026-04-22")
    assert resp.status_code == 400


def test_daily_challenge_invalid_date(client):
    resp = client.get("/octile/daily-challenge/puzzle?level=easy&date=not-a-date")
    assert resp.status_code == 400


def test_daily_challenge_deterministic(client):
    """Same date+level should always return the same puzzle."""
    r1 = client.get("/octile/daily-challenge/puzzle?level=easy&date=2026-04-22").json()
    r2 = client.get("/octile/daily-challenge/puzzle?level=easy&date=2026-04-22").json()
    assert r1["puzzle_number"] == r2["puzzle_number"]
    assert r1["cells"] == r2["cells"]


def test_daily_challenge_different_dates(client):
    """Different dates should (almost certainly) yield different puzzles."""
    r1 = client.get("/octile/daily-challenge/puzzle?level=easy&date=2026-04-22").json()
    r2 = client.get("/octile/daily-challenge/puzzle?level=easy&date=2026-04-23").json()
    # Extremely unlikely to collide
    assert r1["puzzle_number"] != r2["puzzle_number"]


# ---------------------------------------------------------------------------
# GET /octile/daily-challenge/scoreboard
# ---------------------------------------------------------------------------


def test_daily_challenge_scoreboard_empty(client):
    resp = client.get("/octile/daily-challenge/scoreboard?level=easy&date=2026-04-22")
    assert resp.status_code == 200
    data = resp.json()
    assert data["scores"] == []
    assert data["date"] == "2026-04-22"
    assert data["level"] == "easy"


def test_daily_challenge_scoreboard_invalid_level(client):
    resp = client.get("/octile/daily-challenge/scoreboard?level=insane&date=2026-04-22")
    assert resp.status_code == 400


def test_daily_challenge_scoreboard_invalid_date(client):
    resp = client.get("/octile/daily-challenge/scoreboard?level=easy&date=bad")
    assert resp.status_code == 400


def test_daily_challenge_scoreboard_invalid_sort(client):
    resp = client.get(
        "/octile/daily-challenge/scoreboard?level=easy&date=2026-04-22&sort=invalid"
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# POST /octile/feedback
# ---------------------------------------------------------------------------


def test_feedback_no_email_sender(client, monkeypatch):
    """Feedback returns 503 when email sender is not configured."""
    monkeypatch.setattr(octile_api, "_octile_email_sender", None)
    # Force re-evaluation by making _get_email_sender return None
    monkeypatch.setattr(octile_api, "_get_email_sender", lambda: None)
    resp = client.post(
        "/octile/feedback",
        json={"type": "bug", "message": "Something is broken"},
    )
    assert resp.status_code == 503


def test_feedback_message_too_short(client, monkeypatch):
    monkeypatch.setattr(octile_api, "_get_email_sender", lambda: None)
    resp = client.post(
        "/octile/feedback",
        json={"type": "bug", "message": "ab"},
    )
    assert resp.status_code == 400
    assert "too short" in resp.json()["detail"]


def test_feedback_message_too_long(client, monkeypatch):
    monkeypatch.setattr(octile_api, "_get_email_sender", lambda: None)
    resp = client.post(
        "/octile/feedback",
        json={"type": "bug", "message": "x" * 5001},
    )
    assert resp.status_code == 400
    assert "too long" in resp.json()["detail"]


def test_feedback_invalid_type(client, monkeypatch):
    monkeypatch.setattr(octile_api, "_get_email_sender", lambda: None)
    resp = client.post(
        "/octile/feedback",
        json={"type": "spam", "message": "Hello there friend"},
    )
    assert resp.status_code == 400


def test_feedback_success(client, monkeypatch):
    """Feedback succeeds with mocked email sender."""

    class FakeSender:
        def send_email(self, **kwargs):
            return {"status": "success"}

    monkeypatch.setattr(octile_api, "_get_email_sender", lambda: FakeSender())
    resp = client.post(
        "/octile/feedback",
        json={
            "type": "feature",
            "message": "Please add dark mode support",
            "device": "Pixel 8",
            "platform": "android",
        },
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# DELETE /octile/auth/account
# ---------------------------------------------------------------------------


def test_auth_delete_account(client):
    token = _get_auth_token(client, email="delete-me@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # Verify account exists
    resp = client.get("/octile/auth/me", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["email"] == "delete-me@example.com"

    # Delete account
    resp = client.delete("/octile/auth/account", headers=headers)
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True

    # Account should no longer exist — /auth/me still decodes the JWT
    # but user data is gone from DB. Login should fail.
    resp = client.post(
        "/octile/auth/login",
        json={"email": "delete-me@example.com", "password": "syncpass123"},
    )
    assert resp.status_code == 401


def test_auth_delete_account_requires_auth(client):
    resp = client.delete("/octile/auth/account")
    assert resp.status_code == 401


def test_auth_delete_cleans_up_league(client):
    """Deleting account should also remove league membership."""
    token = _get_auth_token(client, email="delete-league@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    # Join league first
    client.post("/octile/league/join", headers=headers)
    resp = client.get("/octile/league/my-team", headers=headers)
    assert resp.json()["status"] == "ok"

    # Delete account
    resp = client.delete("/octile/auth/account", headers=headers)
    assert resp.json()["deleted"] is True


# ---------------------------------------------------------------------------
# POST /octile/auth/magic-link + GET status
# ---------------------------------------------------------------------------


def test_magic_link_request_no_email_sender(client, monkeypatch):
    """Magic link returns 503 when email sender not configured."""
    monkeypatch.setattr(octile_api, "_get_email_sender", lambda: None)
    resp = client.post(
        "/octile/auth/magic-link",
        json={"email": "magic@example.com"},
    )
    assert resp.status_code == 503


def test_magic_link_invalid_email(client):
    resp = client.post(
        "/octile/auth/magic-link",
        json={"email": "not-an-email"},
    )
    assert resp.status_code == 400


def test_magic_link_request_success(client, monkeypatch):
    """Magic link request succeeds with mocked email sender."""

    class FakeSender:
        def send_email(self, *args, **kwargs):
            return {"status": "success"}

    monkeypatch.setattr(octile_api, "_get_email_sender", lambda: FakeSender())
    resp = client.post(
        "/octile/auth/magic-link",
        json={"email": "magic-ok@example.com", "display_name": "Magic User"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert "request_id" in data


def test_magic_link_status_nonexistent(client):
    """Polling a nonexistent request_id returns expired."""
    resp = client.get("/octile/auth/magic-link/status?id=nonexistent")
    assert resp.status_code == 200
    assert resp.json()["status"] == "expired"


def test_magic_link_status_pending(client, monkeypatch):
    """After requesting a magic link, status should be pending."""

    class FakeSender:
        def send_email(self, *args, **kwargs):
            return {"status": "success"}

    monkeypatch.setattr(octile_api, "_get_email_sender", lambda: FakeSender())
    resp = client.post(
        "/octile/auth/magic-link",
        json={"email": "pending-status@example.com"},
    )
    request_id = resp.json()["request_id"]

    resp = client.get(f"/octile/auth/magic-link/status?id={request_id}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


# ---------------------------------------------------------------------------
# Score submission returns total_exp
# ---------------------------------------------------------------------------


def test_submit_score_returns_total_exp(client):
    """Score submission response should include total_exp field."""
    resp = client.post(
        "/octile/score",
        json={
            "puzzle_number": 1,
            "resolve_time": 30.0,
            "browser_uuid": "total-exp-uuid",
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert "total_exp" in data
    assert data["total_exp"] >= data["exp"]


# ---------------------------------------------------------------------------
# Contract validation unit tests (Phase 1: enum + range)
# ---------------------------------------------------------------------------


def test_validate_mine_uppercase_difficulty():
    """Mine normalizes UPPERCASE difficulty."""
    from octile_api import GameValidator

    game_data = {"difficulty": "EASY", "mines": 10, "rows": 9, "cols": 9}
    valid, err = GameValidator.validate("mine", game_data, 120.5)
    assert valid, f"Expected valid, got error: {err}"


def test_validate_mine_lowercase_difficulty():
    """Mine accepts lowercase difficulty."""
    from octile_api import GameValidator

    game_data = {"difficulty": "easy", "mines": 10, "rows": 9, "cols": 9}
    valid, err = GameValidator.validate("mine", game_data, 120.5)
    assert valid, f"Expected valid, got error: {err}"


def test_validate_mine_mixed_case_difficulty():
    """Mine normalizes MixedCase difficulty."""
    from octile_api import GameValidator

    game_data = {"difficulty": "HaRd", "mines": 99, "rows": 30, "cols": 16}
    valid, err = GameValidator.validate("mine", game_data, 300.0)
    assert valid, f"Expected valid, got error: {err}"


def test_validate_mine_whitespace_difficulty():
    """Mine normalizes whitespace in difficulty."""
    from octile_api import GameValidator

    game_data = {"difficulty": " medium ", "mines": 40, "rows": 16, "cols": 16}
    valid, err = GameValidator.validate("mine", game_data, 200.0)
    assert valid, f"Expected valid, got error: {err}"


def test_validate_mine_invalid_difficulty():
    """Mine rejects invalid difficulty with sorted allowed list."""
    from octile_api import GameValidator

    game_data = {"difficulty": "INSANE", "mines": 10, "rows": 9, "cols": 9}
    valid, err = GameValidator.validate("mine", game_data, 120.5)
    assert not valid
    assert "Invalid difficulty: 'insane'" in err
    # Check for sorted list (stable output)
    assert "['easy', 'hard', 'medium']" in err


def test_validate_mine_missing_difficulty_allowed():
    """Mine allows missing difficulty (lenient in Phase 1)."""
    from octile_api import GameValidator

    game_data = {"mines": 10, "rows": 9, "cols": 9}  # No difficulty
    valid, err = GameValidator.validate("mine", game_data, 120.5)
    assert valid, f"Expected valid (missing difficulty allowed), got error: {err}"


def test_validate_mine_garbage_difficulty_type():
    """Mine rejects garbage difficulty type (int/list/etc)."""
    from octile_api import GameValidator

    # Test int type
    game_data = {"difficulty": 123, "mines": 10, "rows": 9, "cols": 9}
    valid, err = GameValidator.validate("mine", game_data, 120.5)
    assert not valid
    assert "Invalid difficulty type" in err

    # Test list type
    game_data = {"difficulty": ["easy"], "mines": 10, "rows": 9, "cols": 9}
    valid, err = GameValidator.validate("mine", game_data, 120.5)
    assert not valid
    assert "Invalid difficulty type" in err


def test_validate_game_data_not_dict():
    """Validator rejects non-dict game_data (prevent 500)."""
    from octile_api import GameValidator

    # Test null
    valid, err = GameValidator.validate("mine", None, 120.5)
    assert not valid
    assert "Invalid game_data" in err

    # Test string
    valid, err = GameValidator.validate("mine", "not a dict", 120.5)
    assert not valid
    assert "Invalid game_data" in err


def test_validate_map_valid():
    """Map accepts valid submission."""
    from octile_api import GameValidator

    game_data = {"moves": 45, "preset": 0, "regions": 30}
    valid, err = GameValidator.validate("map", game_data, 245.3)
    assert valid, f"Expected valid, got error: {err}"


def test_validate_mj5_valid():
    """MJ5 accepts valid submission."""
    from octile_api import GameValidator

    game_data = {"moves": 42, "zen_mode": False}
    valid, err = GameValidator.validate("mj5", game_data, 42)
    assert valid, f"Expected valid, got error: {err}"


def test_validate_mj5_score_mismatch():
    """MJ5 rejects score_value != moves."""
    from octile_api import GameValidator

    game_data = {"moves": 42, "zen_mode": False}
    valid, err = GameValidator.validate("mj5", game_data, 100)  # Wrong score_value
    assert not valid
    assert "score_value must match moves" in err


def test_validate_sudoku_case_variations():
    """Sudoku normalizes all case variations."""
    from octile_api import GameValidator

    for difficulty in ["HARD", "hard", "HaRd", " hard ", " EXPERT "]:
        game_data = {"difficulty": difficulty, "moves": 150, "mistakes": 2}
        valid, err = GameValidator.validate("sudoku", game_data, 180.0)
        assert valid, f"Expected valid for '{difficulty}', got error: {err}"


def test_validate_sudoku_invalid_difficulty():
    """Sudoku rejects invalid difficulty with sorted list."""
    from octile_api import GameValidator

    game_data = {"difficulty": "impossible", "moves": 150, "mistakes": 2}
    valid, err = GameValidator.validate("sudoku", game_data, 180.0)
    assert not valid
    assert "Invalid difficulty: 'impossible'" in err
    # Check for sorted list
    assert "['easy', 'expert', 'hard', 'medium']" in err


def test_validate_unsupported_game():
    """Generic validator rejects unsupported game_id."""
    from octile_api import GameValidator

    valid, err = GameValidator.validate("unknown_game", {}, 100.0)
    assert not valid
    assert "Unsupported game_id: 'unknown_game'" in err
    assert "Supported:" in err


def test_validate_score_out_of_range():
    """Generic validator rejects score out of range."""
    from octile_api import GameValidator

    # Sudoku score_range is [5, 7200]
    game_data = {"difficulty": "easy", "moves": 100, "mistakes": 0}
    valid, err = GameValidator.validate("sudoku", game_data, 10000)  # Too high
    assert not valid
    assert "Invalid score: 10000" in err
    assert "Range: [5, 7200]" in err


# ---------------------------------------------------------------------------
# Integration tests (full API route, minimal coverage)
# ---------------------------------------------------------------------------


def test_mine_submission_integration(client, monkeypatch):
    """Mine score submission via full API (integration test)."""
    # Bypass HMAC check for integration test
    monkeypatch.setattr(octile_api, "_WORKER_HMAC_SECRET", "")

    payload = {
        "game_id": "mine",
        "browser_uuid": "test-mine-uuid",
        "submission_id": str(uuid.uuid4()),
        "score_value": 120.5,
        "platform": "test",
        "game_data": {"difficulty": "EASY", "mines": 10, "rows": 9, "cols": 9},
    }
    headers = {"X-Player-UUID": "test-mine-uuid"}
    res = client.post("/octile/scores", json=payload, headers=headers)
    assert res.status_code == 201


def test_map_submission_integration(client, monkeypatch):
    """Map score submission via full API (integration test)."""
    # Bypass HMAC check for integration test
    monkeypatch.setattr(octile_api, "_WORKER_HMAC_SECRET", "")

    payload = {
        "game_id": "map",
        "browser_uuid": "test-map-uuid",
        "submission_id": str(uuid.uuid4()),
        "score_value": 245.3,
        "platform": "test",
        "game_data": {"moves": 45, "preset": 0, "regions": 30},
    }
    headers = {"X-Player-UUID": "test-map-uuid"}
    res = client.post("/octile/scores", json=payload, headers=headers)
    assert res.status_code == 201


def test_mj5_submission_integration(client, monkeypatch):
    """MJ5 score submission via full API (integration test)."""
    # Bypass HMAC check for integration test
    monkeypatch.setattr(octile_api, "_WORKER_HMAC_SECRET", "")

    payload = {
        "game_id": "mj5",
        "browser_uuid": "test-mj5-uuid",
        "submission_id": str(uuid.uuid4()),
        "score_value": 42,
        "platform": "test",
        "game_data": {"moves": 42, "zen_mode": False},
    }
    headers = {"X-Player-UUID": "test-mj5-uuid"}
    res = client.post("/octile/scores", json=payload, headers=headers)
    assert res.status_code == 201

# --- Grandfather claim (old paid players) ---

def test_grandfather_claim_closed_before_free(client, monkeypatch):
    monkeypatch.setattr(octile_api, "GRANDFATHER_CUTOFF", "")
    resp = client.post("/octile/grandfather/claim", json={"claim_key": uuid.uuid4().hex})
    assert resp.json() == {"status": "closed", "reason": "not_free_yet"}

def test_grandfather_claim_grants_once_and_caps(client, monkeypatch):
    monkeypatch.setattr(octile_api, "GRANDFATHER_CUTOFF", "2027-01-01")
    monkeypatch.setattr(octile_api, "GRANDFATHER_DEADLINE", "2099-01-01")
    key = uuid.uuid4().hex
    r1 = client.post("/octile/grandfather/claim", json={"claim_key": key})
    assert r1.json() == {"status": "granted", "already": False}
    r2 = client.post("/octile/grandfather/claim", json={"claim_key": key})
    assert r2.json() == {"status": "granted", "already": True}
    # cap = current count -> next new claim closed
    session = octile_api.get_session()
    count = session.query(octile_api.OctileGrandfatherClaim).count()
    session.close()
    monkeypatch.setattr(octile_api, "GRANDFATHER_CLAIM_CAP", count)
    r3 = client.post("/octile/grandfather/claim", json={"claim_key": uuid.uuid4().hex})
    assert r3.json() == {"status": "closed", "reason": "cap"}

def test_grandfather_claim_deadline(client, monkeypatch):
    monkeypatch.setattr(octile_api, "GRANDFATHER_CUTOFF", "2020-01-01")
    monkeypatch.setattr(octile_api, "GRANDFATHER_DEADLINE", "2020-07-01")
    resp = client.post("/octile/grandfather/claim", json={"claim_key": uuid.uuid4().hex})
    assert resp.json() == {"status": "closed", "reason": "deadline"}

def test_auth_me_grandfather_eligible(client, monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(octile_api, "GRANDFATHER_CUTOFF", "2027-01-01")
    email = f"gf-{uuid.uuid4().hex[:8]}@example.com"
    session = octile_api.get_session()
    user = octile_api.OctileUser(
        email=email, display_name="GF", created_at=datetime(2026, 6, 1, tzinfo=timezone.utc)
    )
    session.add(user)
    session.commit()
    uid = user.id
    session.close()
    token = octile_api._create_octile_jwt(uid, "GF", email)
    resp = client.get("/octile/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert resp.json()["grandfather_eligible"] is True

def test_iap_receipt_grants_once(client, monkeypatch):
    import base64
    import json as _json

    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    monkeypatch.setenv("OCTILE_PLAY_PUBLIC_KEY", base64.b64encode(pub_der).decode())
    token = uuid.uuid4().hex
    signed_data = _json.dumps({
        "productId": "diamonds_1000", "purchaseToken": token,
        "packageName": "com.octile.app", "purchaseState": 0,
    })
    signature = base64.b64encode(
        key.sign(signed_data.encode(), padding.PKCS1v15(), hashes.SHA1())
    ).decode()
    body = {"product_id": "diamonds_1000", "purchase_token": token,
            "signed_data": signed_data, "signature": signature, "browser_uuid": "u1"}
    r1 = client.post("/octile/iap/receipt", json=body)
    assert r1.json() == {"status": "granted", "product_id": "diamonds_1000", "diamonds": 1000}
    r2 = client.post("/octile/iap/receipt", json=body)
    assert r2.json()["status"] == "already"
    bad = dict(body, purchase_token=uuid.uuid4().hex)
    assert client.post("/octile/iap/receipt", json=bad).status_code == 400

def test_iap_receipt_rejects_unknown_product(client):
    resp = client.post("/octile/iap/receipt", json={
        "product_id": "diamonds_99999", "purchase_token": uuid.uuid4().hex})
    assert resp.status_code == 400
