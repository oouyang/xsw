"""
Octile puzzle game scoreboard API with anti-cheat verification.

Uses a **separate SQLite database** (octile.db) to store puzzle solve scores,
isolated from the main XSW cache and analytics databases.

Encoding Reference
==================

Base-92 Alphabet (P92)
----------------------
Printable ASCII 33–126 excluding ' (39) and \\ (92) → 92 characters:
  !"#$%&()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[]^_`abcdefghijklmnopqrstuvwxyz{|}~

Puzzle Data Encoding (3 chars per puzzle)
-----------------------------------------
Each puzzle defines 6 grey cells: 1×grey1 + 2×grey2 + 3×grey3 on an 8×8 board.

Encoding:
  combined = g1_pos × 10752 + g2_placement × 96 + g3_placement
  → 3 base-92 chars (little-endian): c0 + c1×92 + c2×92²

Where:
  - g1_pos: cell index 0–63
  - g2_placement (0–111): grey2 is a 1×2 domino
      0–55:  horizontal — row = idx÷7, col = idx%7, cells = (row×8+col, +1)
      56–111: vertical  — row = (idx-56)÷8, col = (idx-56)%8, cells = (row×8+col, +8)
  - g3_placement (0–95): grey3 is a 1×3 tromino
      0–47:  horizontal — row = idx÷6, col = idx%6, cells = (row×8+col, +1, +2)
      48–95: vertical  — row = (idx-48)÷8, col = (idx-48)%8, cells = (row×8+col, +8, +16)

Max combined = 63 × 10752 + 111 × 96 + 95 = 688,031 < 92³ = 778,688 ✓

Solution Encoding (8 chars, compact format)
--------------------------------------------
Encodes the position and orientation of 8 non-grey pieces using mixed-radix
base-92. Grey piece positions are known from puzzle data.

Each piece has a placement index combining top-left position and orientation:
  - Non-square pieces: H placements first (row × cols_avail + col), then V
  - Square pieces: single orientation (row × cols_avail + col)

Piece order and placement counts:
  0: red1   (2×3) — H:42 + V:42 = 84 placements
  1: red2   (1×4) — H:40 + V:40 = 80
  2: white1 (1×5) — H:32 + V:32 = 64
  3: white2 (2×2) — square:      49
  4: blue1  (2×5) — H:28 + V:28 = 56
  5: blue2  (3×4) — H:30 + V:30 = 60
  6: yel1   (3×3) — square:      36
  7: yel2   (2×4) — H:35 + V:35 = 70

H placements: cols_avail = 9 - piece_cols, index = row × cols_avail + col
V placements: offset by hCount, cols_avail = 9 - piece_rows,
              index = hCount + row × cols_avail + col

Combined as mixed-radix big integer (little-endian by piece order):
  n = p0 + N0×(p1 + N1×(p2 + ... ))
  → 8 base-92 chars (little-endian): n%92, (n÷92)%92, ...

Total: 84×80×64×49×56×60×36×70 = 178,437,095,424,000 < 92⁸ = 5.13×10¹⁵ ✓
All intermediate values < 2⁵³ (Number.MAX_SAFE_INTEGER) ✓

Legacy Format (128 chars)
-------------------------
64 × 2-char piece IDs: g1/g2/g3/r1/r2/w1/w2/b1/b2/y1/y2
Still accepted for backward compatibility.
"""

import logging

logger = logging.getLogger(__name__)
import hashlib
import struct
import hmac
import json
import os
import re as _re
import secrets
import time as _time
import uuid
from collections import defaultdict
from functools import lru_cache
from datetime import datetime, timezone, timedelta
from typing import Optional

import jwt
from passlib.hash import pbkdf2_sha256 as _pw_hasher

from sqlalchemy import (
    create_engine,
    Boolean,
    Column,
    Integer,
    Float,
    String,
    Text,
    DateTime,
    Index,
    JSON,
    and_,
    func,
    cast,
    select,
)
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql import text as sql_text
from sqlalchemy.exc import IntegrityError

from fastapi import APIRouter, Request, Depends
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Puzzle data and verification constants
# ---------------------------------------------------------------------------
# Base-92 alphabet: printable ASCII 33-126, excluding ' (39) and \ (92)
P92 = '!"#$%&()*+,-./0123456789:;<=>?@ABCDEFGHIJKLMNOPQRSTUVWXYZ[]^_`abcdefghijklmnopqrstuvwxyz{|}~'
P92_MAP = {c: i for i, c in enumerate(P92)}

# Loaded lazily from puzzle_data.py to keep this file readable
_PUZZLE_DATA: str | None = None
_PUZZLE_DATA_HASH: str | None = None
PUZZLE_COUNT = 11378  # base puzzles stored in puzzle data
TOTAL_PUZZLE_COUNT = PUZZLE_COUNT * 8  # 91024 — with D4 symmetry transforms
OCTILE_DATA_VERSION = "2026-04-02"  # bump when puzzle data or encoding changes
OCTILE_API_VERSION = 1  # bump when OTA frontend requires new backend endpoints


def _get_puzzle_data() -> str:
    global _PUZZLE_DATA
    if _PUZZLE_DATA is None:
        from octile_puzzle_data import PUZZLE_DATA

        _PUZZLE_DATA = PUZZLE_DATA
    return _PUZZLE_DATA


def _get_puzzle_data_hash() -> str:
    """SHA-256 hash (first 16 hex chars) of puzzle data for version matching."""
    global _PUZZLE_DATA_HASH
    if _PUZZLE_DATA_HASH is None:
        _PUZZLE_DATA_HASH = hashlib.sha256(_get_puzzle_data().encode()).hexdigest()[:16]
    return _PUZZLE_DATA_HASH


# Difficulty levels: 1=easy, 2=medium, 3=hard, 4=hell (nightmare in UI)
_DIFFICULTY_DATA: dict | None = None
DIFFICULTY_LABELS = {1: "easy", 2: "medium", 3: "hard", 4: "hell"}

# EXP rewards per difficulty level (aligned with client EXP_BASE)
EXP_BASE = {1: 100, 2: 250, 3: 750, 4: 2000}
# Par times per difficulty (seconds) — aligned with client PAR_TIMES
PAR_TIMES = {1: 30, 2: 60, 3: 90, 4: 150}  # client config parTimes (09437cd)


def calc_skill_grade(difficulty: int, resolve_time: float) -> str:
    """Calculate skill grade: S (<=par), A (<=2x par), B (normal).

    Note: server cannot know hint usage, so hint-based A grade
    is only applied client-side. Server grades purely on time.
    """
    par = PAR_TIMES.get(difficulty, 90)
    if resolve_time <= par:
        return "S"
    if resolve_time <= par * 2:
        return "A"
    return "B"


def grade_multiplier(grade: str) -> float:
    if grade == "S":
        return 2.0
    if grade == "A":
        return 1.5
    return 1.0


# ---------------------------------------------------------------------------
# ELO Rating System
# ---------------------------------------------------------------------------
ELO_INITIAL = 1200
# Puzzle ELO based on difficulty (midpoint of designed ranges)
PUZZLE_ELO = {1: 800, 2: 1250, 3: 1850, 4: 2600}
# Grade to performance score
GRADE_SCORE = {"S": 1.0, "A": 0.7, "B": 0.4}


def calc_elo_change(
    player_elo: float, puzzle_difficulty: int, grade: str, solves_count: int
) -> float:
    """Calculate ELO change for a single solve.

    K-factor decays with experience:
      - First 30 solves: K=40 (volatile, fast calibration)
      - 30-100 solves: K=20
      - 100+ solves: K=10 (stable)
    """
    puzzle_elo = PUZZLE_ELO.get(puzzle_difficulty, 1250)
    actual = GRADE_SCORE.get(grade, 0.4)

    # Expected performance based on ELO gap
    expected = 1.0 / (1.0 + 10.0 ** ((puzzle_elo - player_elo) / 400.0))

    # K-factor
    if solves_count < 30:
        k = 40
    elif solves_count < 100:
        k = 20
    else:
        k = 10

    return k * (actual - expected)


def calc_elo_for_player(session, browser_uuid: str) -> float:
    """Recalculate ELO from scratch by replaying all scores in order."""
    scores = (
        session.query(GameScore)
        .filter(
            GameScore.game_id == "octile",
            GameScore.browser_uuid == browser_uuid,
            GameScore.flagged == 0,
        )
        .order_by(GameScore.created_at.asc())
        .all()
    )

    elo = float(ELO_INITIAL)
    for i, gs in enumerate(scores):
        # Extract puzzle_number from game_data
        game_data = (
            json.loads(gs.game_data)
            if isinstance(gs.game_data, str)
            else (gs.game_data or {})
        )
        puzzle_num = game_data.get("puzzle_number", 0)

        try:
            difficulty = get_puzzle_difficulty(puzzle_num)
        except Exception:
            continue
        grade = calc_skill_grade(difficulty, gs.time_seconds or 0)
        elo += calc_elo_change(elo, difficulty, grade, i)
    return round(elo, 1)


def calc_exp(difficulty: int, resolve_time: float) -> int:
    """Calculate EXP earned for a puzzle solve (server-authoritative).

    EXP_BASE: easy=100, medium=250, hard=750, nightmare=2000
    Grade multiplier: S=×2.0, A=×1.5, B=×1.0
    """
    base = EXP_BASE.get(difficulty, 100)
    grade = calc_skill_grade(difficulty, resolve_time)
    return round(base * grade_multiplier(grade))


# Legacy alias for backward compatibility with old backfill data
def calc_puzzle_coins(difficulty: int, resolve_time: float) -> int:
    """Deprecated — use calc_exp(). Kept for backfill compatibility."""
    return calc_exp(difficulty, resolve_time)


def _get_difficulty_data() -> dict:
    global _DIFFICULTY_DATA
    if _DIFFICULTY_DATA is None:
        import json

        path = os.path.join(os.path.dirname(__file__), "difficulty_levels.json")
        with open(path) as f:
            _DIFFICULTY_DATA = json.load(f)
    return _DIFFICULTY_DATA


# Load game contracts (fail-open: empty dict if file missing)
GAME_CONTRACTS = {}
try:
    contract_path = os.path.join(os.path.dirname(__file__), "game_contracts.json")
    with open(contract_path) as f:
        GAME_CONTRACTS = json.load(f)["games"]
        logger.info(f"Loaded game contracts for {len(GAME_CONTRACTS)} games")
except Exception as e:
    logger.warning(
        f"Failed to load game_contracts.json: {e} (fallback to hardcoded validators)"
    )
    # FAIL-OPEN: Continue with hardcoded validators if contract missing


def get_puzzle_difficulty(puzzle_number: int) -> int:
    """Get difficulty level (1-4) for a 1-based puzzle number."""
    base, _ = _decompose_puzzle_number(puzzle_number)
    return _get_difficulty_data()["levels"][base]


def get_puzzle_attempts(puzzle_number: int) -> int:
    """Get solver attempt count for a 1-based puzzle number."""
    base, _ = _decompose_puzzle_number(puzzle_number)
    return _get_difficulty_data()["attempts"][base]


# Puzzle ordering version — set via OCTILE_ORDERING env var.
#   "v0" = original puzzle index order (no sorting)
#   "v1" = sort by solver attempts ascending (previous default)
#   "v2" = themed chapters with step-ladder curves (current default)
ORDERING_VERSION = os.environ.get("OCTILE_ORDERING", "v2")

# Grandfathering old paid players after free conversion.
# CUTOFF: free-conversion date (ISO). Accounts/installs before it are old paid.
# DEADLINE: self-claim closes then (default cutoff + 180 days). Cap 100 claims.
GRANDFATHER_CUTOFF = os.environ.get("OCTILE_GRANDFATHER_CUTOFF", "")
GRANDFATHER_DEADLINE = os.environ.get("OCTILE_GRANDFATHER_DEADLINE", "")
GRANDFATHER_CLAIM_CAP = 100

def _grandfather_dates():
    from datetime import timedelta

    if not GRANDFATHER_CUTOFF:
        return None, None
    cutoff = datetime.fromisoformat(GRANDFATHER_CUTOFF)
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=timezone.utc)
    if GRANDFATHER_DEADLINE:
        deadline = datetime.fromisoformat(GRANDFATHER_DEADLINE)
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=timezone.utc)
    else:
        deadline = cutoff + timedelta(days=180)
    return cutoff, deadline

_LEVEL_BASES: dict[int, list[int]] | None = None


def _get_level_bases() -> dict[int, list[int]]:
    """Return {level: [base_indices in display order]}.

    Ordering version controlled by OCTILE_ORDERING env var:
      v0 — raw puzzle index order (no reordering)
      v1 — sort by attempts ascending
      v2 — themed chapters from "ordering" field in difficulty_levels.json
    """
    global _LEVEL_BASES
    if _LEVEL_BASES is not None:
        return _LEVEL_BASES

    data = _get_difficulty_data()
    levels_list = data["levels"]

    if ORDERING_VERSION == "v2" and "ordering" in data:
        _LEVEL_BASES = {int(k): v for k, v in data["ordering"].items()}
        return _LEVEL_BASES

    by_level: dict[int, list[tuple[int, int]]] = {1: [], 2: [], 3: [], 4: []}
    for base_idx, level in enumerate(levels_list):
        by_level[level].append((data["attempts"][base_idx], base_idx))

    _LEVEL_BASES = {}
    if ORDERING_VERSION == "v0":
        # v0: raw index order within each level
        for level, items in by_level.items():
            _LEVEL_BASES[level] = [base_idx for _, base_idx in items]
    else:
        # v1 (default fallback): sort by attempts ascending
        for level, items in by_level.items():
            items.sort()
            _LEVEL_BASES[level] = [base_idx for _, base_idx in items]

    return _LEVEL_BASES


_ORDERING_ID: str | None = None


def _get_ordering_id() -> str:
    """Compute ordering_id: first 8 hex chars of SHA-256 of canonical ordering bytes."""
    global _ORDERING_ID
    if _ORDERING_ID is not None:
        return _ORDERING_ID
    bases = _get_level_bases()
    buf = bytearray()
    counts = [len(bases.get(lv, [])) for lv in (1, 2, 3, 4)]
    buf.extend(struct.pack("<4H", *counts))
    for lv in (1, 2, 3, 4):
        for idx in bases.get(lv, []):
            buf.extend(struct.pack("<H", idx))
    _ORDERING_ID = hashlib.sha256(bytes(buf)).hexdigest()[:8]
    return _ORDERING_ID


def level_slot_to_puzzle(level: int, slot: int) -> tuple[int, int] | None:
    """Map (level 1-4, slot 1-based) to (puzzle_number, base_index).

    Interleaved ordering — consecutive slots use different base puzzles:
      slot 1:   base1_transform0
      slot 2:   base2_transform0
      ...
      slot N:   baseN_transform0
      slot N+1: base1_transform1
      ...

    Returns (puzzle_number_1based, base_0index) or None if slot out of range.
    """
    bases = _get_level_bases().get(level)
    if bases is None:
        return None

    num_bases = len(bases)
    total = num_bases * 8
    if slot < 1 or slot > total:
        return None

    slot_0 = slot - 1
    base_pos = slot_0 % num_bases
    transform = slot_0 // num_bases
    base_idx = bases[base_pos]
    puzzle_number = transform * PUZZLE_COUNT + base_idx + 1
    return puzzle_number, base_idx


def get_level_total(level: int) -> int:
    """Total puzzles in a level (bases × 8 transforms)."""
    bases = _get_level_bases().get(level)
    return len(bases) * 8 if bases else 0


# Piece definitions: short_id -> (cell_count, valid_orientations as (rows, cols))
PIECE_DEFS: dict[str, tuple[int, list[tuple[int, int]]]] = {
    "g1": (1, [(1, 1)]),
    "g2": (2, [(1, 2), (2, 1)]),
    "g3": (3, [(1, 3), (3, 1)]),
    "r1": (6, [(2, 3), (3, 2)]),
    "r2": (4, [(1, 4), (4, 1)]),
    "w1": (5, [(1, 5), (5, 1)]),
    "w2": (4, [(2, 2)]),
    "b1": (10, [(2, 5), (5, 2)]),
    "b2": (12, [(3, 4), (4, 3)]),
    "y1": (9, [(3, 3)]),
    "y2": (8, [(2, 4), (4, 2)]),
}

ALL_PIECE_IDS = set(PIECE_DEFS.keys())
GREY_IDS = {"g1", "g2", "g3"}
PLAYER_IDS = ALL_PIECE_IDS - GREY_IDS


def decode_puzzle(index: int) -> list[int]:
    """Decode puzzle at 0-based index from base-92 encoded data.

    Each puzzle is 3 base-92 chars encoding a combined index:
        combined = g1_pos * 10752 + g2_placement * 96 + g3_placement

    Grey2 placements (0-111):
        0-55: horizontal (row*7 + col, cell at row*8+col and +1)
        56-111: vertical ((idx-56)//8 = row, (idx-56)%8 = col, cell at row*8+col and +8)

    Grey3 placements (0-95):
        0-47: horizontal (row*6 + col, cells at row*8+col, +1, +2)
        48-95: vertical ((idx-48)//8 = row, (idx-48)%8 = col, cells at row*8+col, +8, +16)

    Returns [g1, g2a, g2b, g3a, g3b, g3c] as cell indices (0-63).
    """
    data = _get_puzzle_data()
    o = index * 3
    n = P92_MAP[data[o]] + P92_MAP[data[o + 1]] * 92 + P92_MAP[data[o + 2]] * 92 * 92

    g3_idx = n % 96
    g2_idx = (n // 96) % 112
    g1 = n // 10752

    # Decode grey2
    if g2_idx < 56:
        r, c = divmod(g2_idx, 7)
        g2a = r * 8 + c
        g2b = g2a + 1
    else:
        i = g2_idx - 56
        r, c = divmod(i, 8)
        g2a = r * 8 + c
        g2b = g2a + 8

    # Decode grey3
    if g3_idx < 48:
        r, c = divmod(g3_idx, 6)
        g3a = r * 8 + c
        g3b = g3a + 1
        g3c = g3a + 2
    else:
        i = g3_idx - 48
        r, c = divmod(i, 8)
        g3a = r * 8 + c
        g3b = g3a + 8
        g3c = g3a + 16

    return [g1, g2a, g2b, g3a, g3b, g3c]


# ---------------------------------------------------------------------------
# D4 symmetry: 8 transforms (4 rotations × 2 mirrors) on 8×8 board
# ---------------------------------------------------------------------------
# Block layout (backward compatible):
#   1..11378     → transform 0 (identity, original puzzles)
#   11379..22756 → transform 1 (rotate 90° CW)
#   22757..34134 → transform 2 (rotate 180°)
#   34135..45512 → transform 3 (rotate 270° CW)
#   45513..56890 → transform 4 (mirror horizontal)
#   56891..68268 → transform 5 (mirror + rotate 90°)
#   68269..79646 → transform 6 (mirror + rotate 180°)
#   79647..91024 → transform 7 (mirror + rotate 270°)


def _transform_cell(cell: int, transform: int) -> int:
    """Apply D4 symmetry transform to a cell index on 8×8 board."""
    r, c = divmod(cell, 8)
    if transform == 1:
        r, c = c, 7 - r
    elif transform == 2:
        r, c = 7 - r, 7 - c
    elif transform == 3:
        r, c = 7 - c, r
    elif transform == 4:
        r, c = r, 7 - c
    elif transform == 5:
        r, c = 7 - c, 7 - r
    elif transform == 6:
        r, c = 7 - r, c
    elif transform == 7:
        r, c = c, r
    return r * 8 + c


def _decompose_puzzle_number(puzzle_number: int) -> tuple[int, int]:
    """Decompose extended puzzle number (1-based) into (base_0_index, transform).

    Returns (base_index, transform) where base_index is 0-based and transform is 0-7.
    """
    idx = puzzle_number - 1
    transform = idx // PUZZLE_COUNT  # 0-7
    base = idx % PUZZLE_COUNT  # 0-based
    return base, transform


def decode_puzzle_extended(puzzle_number: int) -> list[int]:
    """Decode puzzle by 1-based extended number, applying D4 transform.

    For puzzle_number 1–11378, returns the original (identity) puzzle.
    For 11379–91024, returns the base puzzle with rotation/mirror applied.
    """
    base, transform = _decompose_puzzle_number(puzzle_number)
    cells = decode_puzzle(base)
    if transform == 0:
        return cells
    return [_transform_cell(c, transform) for c in cells]


def _cells_form_rectangle(
    cells: list[tuple[int, int]], valid_sizes: list[tuple[int, int]]
) -> bool:
    """Check if cells form a solid rectangle matching one of valid_sizes."""
    rows = [r for r, c in cells]
    cols = [c for r, c in cells]
    min_r, max_r = min(rows), max(rows)
    min_c, max_c = min(cols), max(cols)
    h = max_r - min_r + 1
    w = max_c - min_c + 1
    if (h, w) not in valid_sizes:
        return False
    if len(cells) != h * w:
        return False
    expected = {(min_r + dr, min_c + dc) for dr in range(h) for dc in range(w)}
    return set(cells) == expected


# Piece encoding: 8-char base-92 mixed-radix (position+direction per piece)
_PIECE_ENC = [
    {"id": "r1", "r": 2, "c": 3, "sq": False},
    {"id": "r2", "r": 1, "c": 4, "sq": False},
    {"id": "w1", "r": 1, "c": 5, "sq": False},
    {"id": "w2", "r": 2, "c": 2, "sq": True},
    {"id": "b1", "r": 2, "c": 5, "sq": False},
    {"id": "b2", "r": 3, "c": 4, "sq": False},
    {"id": "y1", "r": 3, "c": 3, "sq": True},
    {"id": "y2", "r": 2, "c": 4, "sq": False},
]
for _p in _PIECE_ENC:
    _p["hN"] = (9 - _p["r"]) * (9 - _p["c"])
    _p["N"] = _p["hN"] if _p["sq"] else _p["hN"] * 2


def _decode_compact_solution(solution_str: str) -> list[str] | None:
    """Decode an 8-char base-92 compact solution into a 64-cell board.

    Each of 8 non-grey pieces is encoded as a mixed-radix placement index
    combining position (top-left cell) and orientation (H/V).
    Returns list of 64 piece short-IDs, or None on decode error.
    Non-piece cells are left as None.
    """
    if len(solution_str) != 8:
        return None
    for c in solution_str:
        if c not in P92_MAP:
            return None

    # Decode base-92 → big integer
    n = 0
    for i in range(7, -1, -1):
        n = n * 92 + P92_MAP[solution_str[i]]

    board: list[str | None] = [None] * 64

    for p in _PIECE_ENC:
        pi = n % p["N"]
        n //= p["N"]

        if p["sq"]:
            cols_avail = 9 - p["c"]
            row, col = divmod(pi, cols_avail)
            h, w = p["r"], p["c"]
        elif pi < p["hN"]:
            cols_avail = 9 - p["c"]
            row, col = divmod(pi, cols_avail)
            h, w = p["r"], p["c"]
        else:
            adj = pi - p["hN"]
            cols_avail = 9 - p["r"]
            row, col = divmod(adj, cols_avail)
            h, w = p["c"], p["r"]

        if row + h > 8 or col + w > 8:
            return None

        pid = p["id"]
        for dr in range(h):
            for dc in range(w):
                board[(row + dr) * 8 + (col + dc)] = pid

    return board  # type: ignore[return-value]


def verify_solution(puzzle_number: int, solution_str: str) -> tuple[bool, str | None]:
    """Verify a solution string against a puzzle. Returns (ok, error_msg).

    Accepts two formats:
    - 128-char legacy: 64 × 2-char piece IDs (g1/g2/g3/r1/r2/w1/w2/b1/b2/y1/y2)
    - 8-char compact: base-92 mixed-radix placement encoding
    """
    if not isinstance(solution_str, str) or len(solution_str) not in (8, 128):
        return False, "solution must be 8 or 128 characters"

    puzzle_cells = decode_puzzle_extended(puzzle_number)

    if len(solution_str) == 8:
        # --- Compact format (8-char placement-based) ---
        board = _decode_compact_solution(solution_str)
        if board is None:
            return False, "failed to decode compact solution"

        # Fill in grey cells
        board[puzzle_cells[0]] = "g1"
        board[puzzle_cells[1]] = "g2"
        board[puzzle_cells[2]] = "g2"
        board[puzzle_cells[3]] = "g3"
        board[puzzle_cells[4]] = "g3"
        board[puzzle_cells[5]] = "g3"

        grid = board
    else:
        # --- Legacy 128-char format ---
        grid = [solution_str[i : i + 2] for i in range(0, 128, 2)]

    # Check all IDs are valid
    for pid in grid:
        if pid not in ALL_PIECE_IDS:
            return False, f"invalid piece ID: {pid}"

    # Group cells by piece ID
    piece_cells: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for idx, pid in enumerate(grid):
        r, c = divmod(idx, 8)
        piece_cells[pid].append((r, c))

    # Check all 11 pieces present
    if set(piece_cells.keys()) != ALL_PIECE_IDS:
        missing = ALL_PIECE_IDS - set(piece_cells.keys())
        return False, f"missing pieces: {missing}"

    # Check cell counts and shapes
    for pid, cells in piece_cells.items():
        expected_count, valid_sizes = PIECE_DEFS[pid]
        if len(cells) != expected_count:
            return False, f"{pid}: expected {expected_count} cells, got {len(cells)}"
        if not _cells_form_rectangle(cells, valid_sizes):
            return False, f"{pid}: cells don't form valid rectangle"

    # Check grey pieces at correct positions
    g1_r, g1_c = divmod(puzzle_cells[0], 8)
    if piece_cells["g1"] != [(g1_r, g1_c)]:
        return False, "grey1 not at correct position"

    g2_expected = {divmod(ci, 8) for ci in puzzle_cells[1:3]}
    if set(piece_cells["g2"]) != g2_expected:
        return False, "grey2 not at correct positions"

    g3_expected = {divmod(ci, 8) for ci in puzzle_cells[3:6]}
    if set(piece_cells["g3"]) != g3_expected:
        return False, "grey3 not at correct positions"

    return True, None


# ---------------------------------------------------------------------------
# Separate declarative base — octile tables live in their own DB
# ---------------------------------------------------------------------------
OctileBase = declarative_base()


class OctileScore(OctileBase):
    """A single puzzle solve score entry."""

    __tablename__ = "octile_scores"

    id = Column(Integer, primary_key=True, autoincrement=True)
    puzzle_number = Column(Integer, nullable=False, index=True)
    resolve_time = Column(Float, nullable=False)  # seconds
    browser_uuid = Column(String, nullable=False, index=True)
    timestamp_utc = Column(DateTime, nullable=True)  # legacy, nullable for new clients

    # Server-extracted client info (Worker resolves real IP via CF-Connecting-IP)
    client_ip = Column(String, nullable=True)
    user_agent = Column(String, nullable=True)  # full UA kept for /analytics parsing

    # Anti-cheat fields
    solution = Column(String, nullable=True)  # 27-char compact or 128-char legacy
    moves = Column(
        String, nullable=True
    )  # base-92 encoded move log (2 chars per placement)
    flagged = Column(Integer, default=0)  # 0=normal, 1=flagged for review
    flagged_reason = Column(
        String, nullable=True
    )  # e.g., "FAST_SOLVES_WINDOW", "MEDIAN_INTERVAL_LOW"

    # Server-calculated rewards (authoritative, not client-provided)
    coins = Column(Integer, default=0)  # legacy, kept for backward compat
    exp = Column(Integer, default=0)
    diamonds = Column(Integer, default=0)

    # Authenticated user link (nullable for anonymous scores)
    user_id = Column(Integer, nullable=True, index=True)

    created_at = Column(
        DateTime, default=lambda: datetime.now(timezone.utc), index=True
    )

    __table_args__ = (
        Index("idx_octile_puzzle_time", "puzzle_number", "resolve_time"),
        Index("idx_octile_uuid_puzzle", "browser_uuid", "puzzle_number"),
        Index("idx_octile_uuid_created", "browser_uuid", "created_at"),
        Index("idx_octile_uuid_userid", "browser_uuid", "user_id"),
        Index("idx_octile_userid_created", "user_id", "created_at"),
    )

    def __repr__(self):
        return (
            f"<OctileScore(puzzle={self.puzzle_number}, "
            f"time={self.resolve_time}, uuid='{self.browser_uuid}')>"
        )


class OctileUser(OctileBase):
    """Octile player account for auth and progress sync."""

    __tablename__ = "octile_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String, unique=True, nullable=False, index=True)
    password_hash = Column(
        String, nullable=True
    )  # NULL for magic link users (passwordless)
    display_name = Column(String, nullable=False)
    picture = Column(String, nullable=True)
    browser_uuid = Column(String, nullable=True, index=True)
    # Verification: NULL = unverified, timestamp = when verified
    verified_at = Column(DateTime, nullable=True)
    # OTP for email verification and password reset (shared, one active at a time)
    otp_code = Column(String, nullable=True)
    otp_expires_at = Column(DateTime, nullable=True)
    # Legacy columns kept for migration (new magic links use octile_magic_links table)
    magic_request_id = Column(String, nullable=True, index=True)
    magic_jwt = Column(String, nullable=True)
    # Legacy is_verified column (kept for SQLite backward compat, not used in code)
    is_verified = Column(Boolean, default=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    last_login_at = Column(DateTime, nullable=True)

    @property
    def is_verified_bool(self) -> bool:
        """Check if user is verified (supports both old is_verified and new verified_at)."""
        return self.verified_at is not None or bool(self.is_verified)

    def set_verified(self):
        """Mark user as verified (sets both columns for compat)."""
        self.verified_at = datetime.now(timezone.utc)
        self.is_verified = True

    def __repr__(self):
        return f"<OctileUser(id={self.id}, email='{self.email}')>"


class OctileMagicLink(OctileBase):
    """Magic link login request (one per sign-in attempt)."""

    __tablename__ = "octile_magic_links"

    id = Column(String, primary_key=True)  # request_id (token_urlsafe)
    user_id = Column(Integer, nullable=False, index=True)
    token_hash = Column(String, nullable=False)  # SHA-256 of the magic link token
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime, nullable=True)  # NULL = pending, set = used
    jwt_token = Column(String, nullable=True)  # stored for poll-based flow
    lang = Column(String, nullable=True)  # user language at request time
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class OctileGrandfatherClaim(OctileBase):
    """Self-claimed grandfather grant (old paid player, reinstall, no proof)."""

    __tablename__ = "octile_grandfather_claims"

    id = Column(Integer, primary_key=True, autoincrement=True)
    claim_key = Column(String, unique=True, nullable=False, index=True)
    source = Column(String, nullable=True)  # self / email / install
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

class OctilePurchase(OctileBase):
    """IAP receipt record. purchase_token unique = replay protection.
    verified=0 until Google Play Developer API check is wired."""

    __tablename__ = "octile_purchases"

    id = Column(Integer, primary_key=True, autoincrement=True)
    purchase_token = Column(String, unique=True, nullable=False, index=True)
    product_id = Column(String, nullable=False, index=True)
    order_id = Column(String, nullable=True)
    browser_uuid = Column(String, nullable=True, index=True)
    user_id = Column(Integer, nullable=True, index=True)
    diamonds = Column(Integer, default=0)  # granted amount for diamond packs
    verified = Column(Integer, default=0)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

IAP_PRODUCTS = {
    "world_medium": 0, "world_hard": 0, "world_hell": 0, "world_all": 0,
    "diamonds_300": 300, "diamonds_1000": 1000, "diamonds_3600": 3600,
}

class OctileProgress(OctileBase):
    """Server-side progress for authenticated players."""

    __tablename__ = "octile_progress"

    user_id = Column(Integer, primary_key=True)
    browser_uuid = Column(String, nullable=True, index=True)
    level_easy = Column(Integer, default=0)
    level_medium = Column(Integer, default=0)
    level_hard = Column(Integer, default=0)
    level_hell = Column(Integer, default=0)
    exp = Column(Integer, default=0)
    diamonds = Column(Integer, default=0)
    chapters_completed = Column(Integer, default=0)
    achievements = Column(Text, default="[]")
    streak_count = Column(Integer, default=0)
    streak_last_date = Column(String, nullable=True)
    months = Column(Text, default="[]")
    total_solved = Column(Integer, default=0)
    total_time = Column(Float, default=0)
    grades_s = Column(Integer, default=0)
    grades_a = Column(Integer, default=0)
    grades_b = Column(Integer, default=0)
    daily_tasks_date = Column(String, nullable=True)
    daily_tasks_claimed = Column(Text, default="[]")
    daily_tasks_bonus_claimed = Column(Integer, default=0)
    unlocked_themes = Column(Text, default="[]")
    solved_set = Column(Text, default="[]")
    best_times = Column(Text, default="{}")
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class GameScore(OctileBase):
    """Unified score table for all Octile Universe games."""

    __tablename__ = "game_scores"

    # Primary key
    id = Column(Integer, primary_key=True, autoincrement=True)

    # Game identifier
    game_id = Column(
        String, nullable=False, index=True
    )  # 'octile', 'sudoku', '2048', etc.

    # Player identity (shared across games)
    browser_uuid = Column(String, nullable=False, index=True)
    user_id = Column(Integer, nullable=True, index=True)  # FK to OctileUser

    # Common metrics (all games track these)
    score_value = Column(Float, nullable=False)  # Primary metric (time/points/etc)
    time_seconds = Column(
        Float, nullable=True
    )  # Duration (nullable for score-based games)

    # Game-specific data (JSONB for flexibility)
    game_data = Column(JSON, nullable=False)  # Stores game-specific fields

    # Metadata
    platform = Column(String, nullable=True)  # 'web', 'android', 'ios'
    ota_version = Column(Integer, nullable=True)
    submission_id = Column(String, unique=True, index=True)  # Client-generated UUID

    # Anti-cheat & verification
    solution = Column(String, nullable=True)  # Game-specific solution encoding
    moves_data = Column(String, nullable=True)  # Game-specific move log
    flagged = Column(Integer, default=0)
    flagged_reason = Column(String, nullable=True)

    # Rewards (server-authoritative)
    exp = Column(Integer, default=0)
    diamonds = Column(Integer, default=0)
    coins = Column(Integer, default=0)  # legacy

    # Client info (extracted by worker)
    client_ip = Column(String, nullable=True)
    user_agent = Column(String, nullable=True)

    # Geo data (extracted from Cloudflare request.cf via Worker)
    # Note: Indexes created via migration, not ORM (avoids duplication)
    country = Column(String, nullable=True)  # ISO 3166-1 alpha-2
    region = Column(String, nullable=True)  # State/province
    city = Column(String, nullable=True)  # City name
    colo = Column(String, nullable=True)  # Cloudflare colo code
    timezone = Column(String, nullable=True)  # IANA timezone

    # Timestamps
    client_timestamp = Column(DateTime, nullable=True)
    created_at = Column(
        DateTime, default=lambda: datetime.now(timezone.utc), index=True
    )

    # Migration tracking (for data migrated from legacy tables)
    legacy_score_id = Column(Integer, nullable=True, index=True)

    __table_args__ = (
        Index("idx_game_scores_game_id", "game_id"),
        Index("idx_game_scores_uuid", "browser_uuid"),
        Index("idx_game_scores_game_uuid", "game_id", "browser_uuid"),
        Index("idx_game_scores_game_score", "game_id", "score_value"),
        Index("idx_game_scores_userid", "user_id"),
        Index("idx_game_scores_created", "created_at"),
    )

    def __repr__(self):
        return (
            f"<GameScore(game={self.game_id}, score={self.score_value}, "
            f"uuid='{self.browser_uuid}')>"
        )


# ---------------------------------------------------------------------------
# Team League models
# ---------------------------------------------------------------------------

LEAGUE_TIERS = {
    0: {"name_en": "Bronze", "name_zh": "青銅", "team_size": 10, "color": "#cd7f32"},
    1: {"name_en": "Silver", "name_zh": "白銀", "team_size": 8, "color": "#c0c0c0"},
    2: {"name_en": "Gold", "name_zh": "黃金", "team_size": 7, "color": "#ffd700"},
    3: {"name_en": "Sapphire", "name_zh": "藍寶石", "team_size": 5, "color": "#0f52ba"},
    4: {"name_en": "Ruby", "name_zh": "紅寶石", "team_size": 5, "color": "#e0115f"},
    5: {"name_en": "Emerald", "name_zh": "祖母綠", "team_size": 5, "color": "#50c878"},
    6: {"name_en": "Amethyst", "name_zh": "紫水晶", "team_size": 5, "color": "#9966cc"},
    7: {"name_en": "Obsidian", "name_zh": "黑曜石", "team_size": 5, "color": "#1c1c1c"},
}
LEAGUE_PROMO_DAYS = 3
LEAGUE_DEMOTE_DAYS = 3
LEAGUE_PROMO_TOP_N = 2  # safety zone: top 2 for promotion
LEAGUE_MIN_ACTIVE_FOR_EVAL = 3  # need >= 3 active members to evaluate
LEAGUE_MIN_EXP_FOR_PROMO = 500  # must earn >= 500 EXP/day to count for promotion
LEAGUE_DAILY_EXP_CAP = 20000  # anti-cheat: max daily EXP before flagging


class LeagueMember(OctileBase):
    __tablename__ = "league_members"
    user_id = Column(Integer, primary_key=True)
    tier = Column(Integer, default=0, nullable=False)
    team_id = Column(Integer, nullable=True, index=True)
    today_exp = Column(Integer, default=0)
    promo_streak = Column(Integer, default=0)
    demote_streak = Column(Integer, default=0)
    inactive_days = Column(Integer, default=0)
    last_eval_date = Column(String, nullable=True)
    joined_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    __table_args__ = (
        Index("idx_league_member_team_exp", "team_id", "today_exp"),
        Index("idx_league_member_tier", "tier"),
    )


class LeagueTeam(OctileBase):
    __tablename__ = "league_teams"
    id = Column(Integer, primary_key=True, autoincrement=True)
    tier = Column(Integer, nullable=False, index=True)
    month = Column(String, nullable=False, index=True)
    team_name = Column(String, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class LeagueDailyExp(OctileBase):
    __tablename__ = "league_daily_exp"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=False, index=True)
    team_id = Column(Integer, nullable=False, index=True)
    date = Column(String, nullable=False)
    exp = Column(Integer, default=0)
    __table_args__ = (
        Index("idx_league_daily_user_date", "user_id", "date", unique=True),
        Index("idx_league_daily_team_date", "team_id", "date"),
    )


class LeagueHistory(OctileBase):
    __tablename__ = "league_history"
    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=False, index=True)
    event = Column(String, nullable=False)
    from_tier = Column(Integer, nullable=True)
    to_tier = Column(Integer, nullable=True)
    date = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


# ---------------------------------------------------------------------------
# Auth configuration
# ---------------------------------------------------------------------------
OCTILE_JWT_SECRET = os.getenv("OCTILE_JWT_SECRET", "octile-change-me-in-production")
if OCTILE_JWT_SECRET == "octile-change-me-in-production":
    import warnings

    warnings.warn(
        "OCTILE_JWT_SECRET is using default value! Set a strong secret via env var.",
        stacklevel=1,
    )
OCTILE_JWT_EXPIRY_DAYS = 30

# Google OAuth (server-side redirect flow)
OCTILE_GOOGLE_CLIENT_ID = os.getenv(
    "OCTILE_GOOGLE_CLIENT_ID", os.getenv("GOOGLE_CLIENT_ID", "")
)
OCTILE_GOOGLE_CLIENT_SECRET = os.getenv("OCTILE_GOOGLE_CLIENT_SECRET", "")
OCTILE_GOOGLE_REDIRECT_URI = os.getenv("OCTILE_GOOGLE_REDIRECT_URI", "")
OCTILE_WORKER_URL = os.getenv("OCTILE_WORKER_URL", "https://api.octile.eu.cc")
# Where to send the user after successful Google login
# Android: octile://auth?token=...&name=...
# Web: https://app.octile.eu.cc/?auth_token=...&auth_name=...
OCTILE_SITE_URL = os.getenv("OCTILE_SITE_URL", "https://app.octile.eu.cc/")

_octile_email_sender = None


def _get_email_sender():
    """Lazy-init email sender for Octile OTP emails."""
    global _octile_email_sender
    if _octile_email_sender is not None:
        return _octile_email_sender
    smtp_host = os.getenv("OCTILE_SMTP_HOST", os.getenv("SMTP_HOST", ""))
    smtp_user = os.getenv("OCTILE_SMTP_USER", "")
    if not smtp_host or not smtp_user:
        return None
    from email_sender import EmailSender

    _octile_email_sender = EmailSender(
        smtp_host=smtp_host,
        smtp_port=int(os.getenv("OCTILE_SMTP_PORT", os.getenv("SMTP_PORT", "587"))),
        smtp_user=smtp_user,
        smtp_password=os.getenv("OCTILE_SMTP_PASSWORD", os.getenv("SMTP_PASSWORD", "")),
        from_email=os.getenv("OCTILE_FROM_EMAIL", smtp_user),
        from_name="Octile",
    )
    return _octile_email_sender


def _create_octile_jwt(user_id: int, display_name: str, email: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "name": display_name,
        "email": email,
        "iat": now,
        "exp": now + timedelta(days=OCTILE_JWT_EXPIRY_DAYS),
    }
    return jwt.encode(payload, OCTILE_JWT_SECRET, algorithm="HS256")


def _decode_octile_jwt(token: str) -> dict:
    return jwt.decode(token, OCTILE_JWT_SECRET, algorithms=["HS256"])


def _get_optional_user_id(request: Request) -> Optional[int]:
    """Extract user_id from Authorization header if present. Returns None if anonymous."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    try:
        payload = _decode_octile_jwt(auth[7:])
        return int(payload["sub"])
    except Exception:
        return None


_octile_bearer = HTTPBearer(auto_error=False)


async def require_octile_auth(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_octile_bearer),
) -> dict:
    if not credentials:
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing token"
        )
    try:
        return _decode_octile_jwt(credentials.credentials)
    except jwt.ExpiredSignatureError:
        from fastapi import HTTPException, status

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Token expired"
        )
    except jwt.InvalidTokenError as e:
        from fastapi import HTTPException, status

        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(e))


def _normalize_email(email: str) -> str:
    """Normalize email to prevent duplicates from aliases/variants.
    - Lowercase
    - Gmail: remove dots, strip +suffix, googlemail.com → gmail.com
    """
    email = email.strip().lower()
    local, _, domain = email.partition("@")
    if not domain:
        return email
    if domain in ("gmail.com", "googlemail.com"):
        local = local.split("+")[0]  # strip +suffix
        local = local.replace(".", "")  # remove dots
        domain = "gmail.com"  # normalize googlemail
    return local + "@" + domain


def _backfill_scores_for_user(session, user_id: int, browser_uuid: str):
    """Link anonymous scores (user_id=NULL) to the authenticated user by browser_uuid.

    Device takeover protection: skip if another user already claimed scores
    on this browser_uuid (shared device scenario).
    """
    if not browser_uuid:
        return
    # Check if any other user already has scores on this browser_uuid (check game_scores)
    other_user = (
        session.query(GameScore.user_id)
        .filter(
            GameScore.game_id == "octile",
            GameScore.browser_uuid == browser_uuid,
            GameScore.user_id.isnot(None),
            GameScore.user_id != user_id,
        )
        .first()
    )
    if other_user:
        # Another user claimed this device — don't steal their scores
        return

    # Update game_scores (unified table)
    updated_game = (
        session.query(GameScore)
        .filter(
            GameScore.game_id == "octile",
            GameScore.browser_uuid == browser_uuid,
            GameScore.user_id.is_(None),
        )
        .update({"user_id": user_id})
    )

    # Also update legacy table (for consistency during migration)
    updated_legacy = (
        session.query(OctileScore)
        .filter(
            OctileScore.browser_uuid == browser_uuid,
            OctileScore.user_id.is_(None),
        )
        .update({"user_id": user_id})
    )

    session.commit()
    logger.info(
        f"[Backfill] Linked {updated_game} game_scores + {updated_legacy} octile_scores to user {user_id}"
    )


# OTP rate limiting: track attempts per email
_otp_attempts: dict[str, list[float]] = defaultdict(list)
OTP_MAX_ATTEMPTS = 5
OTP_WINDOW_SECONDS = 900  # 15 minutes


def _check_otp_rate_limit(email: str) -> bool:
    """Return True if rate-limited."""
    now = _time.time()
    attempts = _otp_attempts[email]
    # Prune old attempts
    _otp_attempts[email] = [t for t in attempts if now - t < OTP_WINDOW_SECONDS]
    if len(_otp_attempts[email]) >= OTP_MAX_ATTEMPTS:
        return True
    _otp_attempts[email].append(now)
    return False


# OTP verification attempt limiting (brute-force protection)
_otp_verify_attempts: dict[str, list[float]] = defaultdict(list)
OTP_VERIFY_MAX = 5
OTP_VERIFY_WINDOW = 900  # 15 minutes


def _check_otp_verify_limit(email: str) -> bool:
    """Return True if too many failed verification attempts."""
    now = _time.time()
    attempts = _otp_verify_attempts[email]
    _otp_verify_attempts[email] = [t for t in attempts if now - t < OTP_VERIFY_WINDOW]
    return len(_otp_verify_attempts[email]) >= OTP_VERIFY_MAX


def _record_otp_verify_fail(email: str):
    _otp_verify_attempts[email].append(_time.time())


# ---------------------------------------------------------------------------
# Database management (separate from main db_models and analytics)
# ---------------------------------------------------------------------------
_engine = None
_SessionLocal = None


def get_db_path() -> str:
    """Get the path to the Octile database file."""
    return os.getenv("OCTILE_DB_PATH", "data/octile.db")


def init_db(db_url: str = None):
    """Initialize the Octile scoreboard database (separate SQLite file)."""
    global _engine, _SessionLocal

    if db_url is None:
        db_path = get_db_path()
        db_url = f"sqlite:///{db_path}"

    if ":memory:" in db_url:
        _engine = create_engine(
            db_url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    else:
        _engine = create_engine(
            db_url,
            connect_args={"check_same_thread": False, "timeout": 30},
            pool_pre_ping=True,
        )

    _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)

    OctileBase.metadata.create_all(bind=_engine)

    # Migrate existing tables: add new columns if missing
    _migrate_db()

    # Enable WAL mode for file-based SQLite
    if db_url.startswith("sqlite") and ":memory:" not in db_url:
        with _engine.connect() as conn:
            conn.execute(sql_text("PRAGMA journal_mode=WAL"))
            conn.execute(sql_text("PRAGMA synchronous=NORMAL"))

    print(f"[Octile] Database initialized: {db_url}")


def _migrate_db():
    """Add new columns to existing tables (idempotent, safe to run multiple times)."""
    global _engine
    engine = _engine

    if engine is None:
        print("[Octile Migration] ERROR: Engine is None, cannot run migrations")
        return

    # Get existing columns in game_scores table
    try:
        with engine.connect() as conn:
            result = conn.execute(sql_text("PRAGMA table_info(game_scores)"))
            existing_columns = {row[1] for row in result}  # row[1] is column name
    except Exception as e:
        print(f"[Octile Migration] ERROR: Failed to read table schema: {e}")
        return

    # Define column migrations: (column_name, DDL_statement)
    # These need PRAGMA check before execution
    column_migrations = [
        ("country", "ALTER TABLE game_scores ADD COLUMN country TEXT"),
        ("region", "ALTER TABLE game_scores ADD COLUMN region TEXT"),
        ("city", "ALTER TABLE game_scores ADD COLUMN city TEXT"),
        ("colo", "ALTER TABLE game_scores ADD COLUMN colo TEXT"),
        ("timezone", "ALTER TABLE game_scores ADD COLUMN timezone TEXT"),
    ]

    # Execute only if column doesn't exist
    migrations_to_run = []
    for col_name, ddl in column_migrations:
        if col_name not in existing_columns:
            migrations_to_run.append(ddl)

    # Define index migrations (can use IF NOT EXISTS, no PRAGMA check needed)
    index_migrations = [
        "CREATE INDEX IF NOT EXISTS idx_game_scores_country ON game_scores(country)",
        "CREATE INDEX IF NOT EXISTS idx_game_scores_city ON game_scores(city)",
        # Daily challenge scoreboard optimization (prevents full scan on game_data JSON)
        # SQLite: expression index on json_extract
        "CREATE INDEX IF NOT EXISTS idx_game_scores_daily_challenge ON game_scores(json_extract(game_data, '$.daily_challenge'))",
        "CREATE INDEX IF NOT EXISTS idx_game_scores_daily_date ON game_scores(json_extract(game_data, '$.daily_date'))",
    ]

    # Always try to create indexes
    migrations_to_run.extend(index_migrations)

    # Run migrations with one transaction per statement (avoid global rollback)
    if migrations_to_run:
        print(f"[Octile Migration] Running {len(migrations_to_run)} migrations...")
        for stmt in migrations_to_run:
            try:
                with engine.begin() as conn:
                    conn.execute(sql_text(stmt))
                    print(f"[Octile Migration] ✓ {stmt[:60]}...")
                    # Auto-commit on exit (per statement)
            except Exception as e:
                print(f"[Octile Migration] ✗ {stmt[:60]}... failed: {e}")
                # Continue with other migrations even if one fails
                # (duplicate column errors are expected on re-run, but other errors
                # may indicate real problems - check logs carefully)
    else:
        print("[Octile Migration] No migrations needed, all columns exist")


def _backfill_rewards():
    """Calculate EXP and diamonds for historical scores that have exp=0.

    Runs once at startup. Safe to re-run — only touches rows where exp=0.
    Also backfills coins=0 rows for legacy compatibility.
    Uses batch processing to avoid loading all rows into memory.
    """
    session = _SessionLocal()
    try:
        # Only backfill non-flagged scores (flagged scores correctly have exp=0)
        count = (
            session.query(func.count(OctileScore.id))
            .filter(OctileScore.exp == 0, OctileScore.flagged == 0)
            .scalar()
        )
        if count == 0:
            return

        print(f"[Octile] Backfilling EXP/diamonds for {count} historical scores...")
        batch_size = 500
        updated = 0
        while True:
            rows = (
                session.query(OctileScore)
                .filter(OctileScore.exp == 0, OctileScore.flagged == 0)
                .limit(batch_size)
                .all()
            )
            if not rows:
                break
            for score in rows:
                try:
                    difficulty = get_puzzle_difficulty(score.puzzle_number)
                    exp = calc_exp(difficulty, score.resolve_time)
                    score.exp = max(exp, 1)  # at least 1 to mark as processed
                    score.diamonds = 1
                    if not score.coins:
                        score.coins = score.exp
                except Exception:
                    score.exp = 1  # mark as processed to avoid infinite re-query
                    score.diamonds = 0
                    if not score.coins:
                        score.coins = 0
            session.commit()
            updated += len(rows)

        print(f"[Octile] Backfill complete: {updated} scores updated with EXP/diamonds")
    except Exception as e:
        session.rollback()
        print(f"[Octile] Backfill failed: {e}")
    finally:
        session.close()


def get_session() -> Session:
    """Get a new Octile database session."""
    if _SessionLocal is None:
        raise RuntimeError(
            "Octile DB not initialized. Call octile_api.init_db() first."
        )
    return _SessionLocal()


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------
class ScoreSubmitRequest(BaseModel):
    puzzle_number: int
    resolve_time: float
    browser_uuid: str
    solution: Optional[str] = None  # 27-char compact or 128-char legacy
    moves: Optional[str] = None  # base-92 encoded move log (2 chars per placement)
    data_version: Optional[str] = None  # client puzzle data version for compat check
    timestamp_utc: Optional[str] = None  # legacy, default to server time
    daily_challenge: Optional[bool] = (
        None  # true if this is a daily challenge submission
    )
    daily_date: Optional[str] = None  # YYYY-MM-DD date of daily challenge


class ScoreResponse(BaseModel):
    id: int
    puzzle_number: int
    resolve_time: float
    browser_uuid: str
    created_at: str
    timestamp_utc: str = ""  # legacy alias for created_at (old clients read this)
    flagged: int = 0
    flagged_reason: Optional[str] = None
    coins: int = 0  # legacy, kept for backward compat
    exp: int = 0
    diamonds: int = 0
    grade: str = "B"
    elo: Optional[float] = None
    display_name: Optional[str] = None
    picture: Optional[str] = None
    total_exp: Optional[int] = None  # player's cumulative EXP (for leaderboard ranking)


class ScoreboardResponse(BaseModel):
    puzzle_number: Optional[int] = None
    total: int
    scores: list[ScoreResponse]


# Unified score submission schemas
class GameScoreSubmitRequest(BaseModel):
    game_id: str  # 'octile', 'sudoku', '2048', etc.
    browser_uuid: str
    submission_id: str  # Client-generated UUID for idempotency
    score_value: float  # Primary metric (time/points)
    time_seconds: Optional[float] = None  # Duration (nullable for score-based games)
    platform: Optional[str] = None  # 'web', 'android', 'ios'
    ota_version: Optional[int] = None
    game_data: dict  # Game-specific fields (flexible JSONB)
    solution: Optional[str] = None  # Anti-cheat solution encoding
    moves_data: Optional[str] = None  # Anti-cheat move log
    client_timestamp: Optional[str] = None  # ISO format


class GameScoreResponse(BaseModel):
    id: int
    game_id: str
    score_value: float
    time_seconds: Optional[float] = None
    exp: int = 0
    diamonds: int = 0
    coins: int = 0  # legacy
    flagged: int = 0
    flagged_reason: Optional[str] = None
    created_at: str


class PuzzleStats(BaseModel):
    puzzle_number: int
    total_scores: int
    unique_players: int
    best_time: float


class SudokuScoreRequest(BaseModel):
    difficulty: str
    resolve_time: float
    moves: int
    browser_uuid: str
    submission_id: Optional[str] = None
    mistakes: Optional[int] = None
    hints_used: Optional[int] = None
    clues: Optional[int] = None


class SudokuScoreResponse(BaseModel):
    id: int
    difficulty: str
    resolve_time: float
    moves: int
    flagged: int = 0
    flagged_reason: Optional[str] = None
    mistakes: Optional[int] = None
    hints_used: Optional[int] = None
    created_at: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _score_to_response(score: OctileScore) -> ScoreResponse:
    created = score.created_at.isoformat() if score.created_at else ""
    try:
        difficulty = get_puzzle_difficulty(score.puzzle_number)
        grade = calc_skill_grade(difficulty, score.resolve_time)
    except Exception:
        grade = "B"
    return ScoreResponse(
        id=score.id,
        puzzle_number=score.puzzle_number,
        resolve_time=score.resolve_time,
        browser_uuid=score.browser_uuid,
        created_at=created,
        timestamp_utc=created,  # legacy alias so old clients can sort by this
        flagged=score.flagged or 0,
        flagged_reason=score.flagged_reason,
        coins=score.coins or 0,
        exp=score.exp or 0,
        diamonds=score.diamonds or 0,
        grade=grade,
    )


def _game_score_to_score_response(gs: GameScore) -> ScoreResponse:
    """Convert GameScore (unified table) to ScoreResponse for Octile."""
    # Defensive JSON parsing (SQLite may store game_data as TEXT)
    if isinstance(gs.game_data, str):
        try:
            game_data = json.loads(gs.game_data)
        except (json.JSONDecodeError, TypeError):
            game_data = {}
    else:
        game_data = gs.game_data or {}

    puzzle_number = game_data.get("puzzle_number", 0)
    time_seconds = gs.time_seconds or 0  # Defensive: treat NULL as 0

    try:
        difficulty = get_puzzle_difficulty(puzzle_number)
        grade = calc_skill_grade(difficulty, time_seconds)
    except Exception:
        grade = "B"

    created = gs.created_at.isoformat() if gs.created_at else ""

    return ScoreResponse(
        id=gs.id,
        puzzle_number=puzzle_number,
        resolve_time=time_seconds,
        browser_uuid=gs.browser_uuid,
        created_at=created,
        timestamp_utc=gs.client_timestamp.isoformat()
        if gs.client_timestamp
        else created,
        flagged=gs.flagged or 0,
        flagged_reason=gs.flagged_reason,
        coins=gs.coins or 0,
        exp=gs.exp or 0,
        diamonds=gs.diamonds or 0,
        grade=grade,
        display_name=None,
        picture=None,
        total_exp=None,
        elo=None,
    )


def _parse_timestamp(ts_str: str) -> datetime:
    """Parse ISO 8601 timestamp, handling Z suffix."""
    if ts_str.endswith("Z"):
        ts_str = ts_str[:-1] + "+00:00"
    return datetime.fromisoformat(ts_str)


def _extract_client_and_geo_info(request: Request) -> dict:
    """Extract client IP, User-Agent, and geo data from request headers.

    NOTE: X-Geo-* headers should only be trusted after HMAC signature verification
    (handled by submit_game_score() before calling this function).

    Worker sends the real client IP via X-Real-IP (from CF-Connecting-IP).
    Falls back to X-Forwarded-For first hop, then direct connection IP.
    """
    client_ip = request.headers.get("X-Real-IP", "")
    if not client_ip:
        forwarded_for = request.headers.get("X-Forwarded-For", "")
        client_ip = forwarded_for.split(",")[0].strip() if forwarded_for else ""
    if not client_ip:
        client_ip = request.client.host if request.client else "unknown"

    # Geo extraction (NEW - only set if from verified worker)
    # These headers are only added by the Cloudflare Worker after HMAC signing
    country = request.headers.get("X-Geo-Country")
    region = request.headers.get("X-Geo-Region")
    city = request.headers.get("X-Geo-City")
    colo = request.headers.get("X-Geo-Colo")
    timezone = request.headers.get("X-Geo-Timezone")

    return {
        "client_ip": client_ip,
        "user_agent": request.headers.get("User-Agent"),
        "country": country,
        "region": region,
        "city": city,
        "colo": colo,
        "timezone": timezone,
    }


def _log_score_submission(
    request: Request,
    body,  # GameScoreSubmitRequest
    client_info: dict,
    status: int,
    user_id: Optional[int] = None,
):
    """Structured logging for score submissions (debugging & monitoring).

    Privacy considerations:
    - client_ip is masked to /24 (IPv4) or /48 (IPv6)
    - player_uuid truncated to first 8 chars
    - city logged only for debugging (can be disabled in production)
    """
    import json

    # UUID source directly from worker (no guessing)
    uuid_source = request.headers.get("X-UUID-Source", "unknown")

    # Privacy: mask IP to /24 (IPv4) or /48 (IPv6)
    # Note: This is a simple string-based approach. For production with
    # compressed IPv6 (::), consider using Python's ipaddress module

    # Normalize: remove commas (from X-Forwarded-For), strip whitespace, remove port
    client_ip = client_info["client_ip"]
    client_ip = client_ip.split(",")[0].strip()  # Take first if comma-separated

    # Remove port suffix (e.g., "1.2.3.4:8080" -> "1.2.3.4")
    if ":" in client_ip and "." in client_ip:
        # IPv4 with port (contains both : and .)
        client_ip = client_ip.rsplit(":", 1)[0]
    elif "[" in client_ip:
        # IPv6 with port: [2001:db8::1]:8080
        client_ip = client_ip.split("]")[0].lstrip("[")

    # Mask IP
    if ":" in client_ip:
        # IPv6: mask to /48 (first 3 hextets)
        # Warning: May not handle :: compression correctly
        parts = client_ip.split(":")
        client_ip_masked = ":".join(parts[:3]) + "::/48"
    elif "." in client_ip:
        # IPv4: mask to /24 (first 3 octets)
        parts = client_ip.split(".")
        client_ip_masked = ".".join(parts[:3]) + ".0/24"
    else:
        client_ip_masked = "unknown"

    # Privacy: truncate UUID (same pattern as analytics display)
    player_uuid = request.headers.get("X-Player-UUID") or body.browser_uuid
    player_uuid_short = player_uuid[:8] + "…" if player_uuid else "none"

    log_data = {
        "event": "score_submit",
        "request_id": request.headers.get("X-Request-ID", ""),
        "submission_id": body.submission_id,
        "game_id": body.game_id,
        "player_uuid": player_uuid_short,  # Truncated
        "uuid_source": uuid_source,  # From worker header
        "user_id": user_id,
        "client_ip": client_ip_masked,  # Masked to /24 or /48
        "country": client_info.get("country", ""),
        "region": client_info.get("region", ""),
        # city: only log in debug mode or with sampling (comment out for production)
        # "city": client_info.get("city", ""),
        "colo": client_info.get("colo", ""),
        "timezone": client_info.get("timezone", ""),
        "platform": body.platform,
        "score_value": body.score_value,
        "time_seconds": body.time_seconds,
        "status": status,
    }

    # Format as compact JSON line (easy to grep/parse)
    print(f"[SCORE] {json.dumps(log_data, ensure_ascii=False)}", flush=True)


# HMAC secret shared with Cloudflare Worker (optional — skip if not set)
_WORKER_HMAC_SECRET = os.getenv("WORKER_HMAC_SECRET", "")
_WORKER_HMAC_MAX_AGE = 300  # reject signatures older than 5 minutes


def _verify_worker_signature(request: Request, body_bytes: bytes) -> bool:
    """Verify HMAC signature from Cloudflare Worker. Returns True if valid.

    Security: When WORKER_HMAC_SECRET is configured, REJECTS unsigned requests.
    This prevents direct backend bypass attacks.
    """
    if not _WORKER_HMAC_SECRET:
        return True  # not configured, skip verification (dev/test mode)

    signature = request.headers.get("X-Worker-Signature")
    timestamp = request.headers.get("X-Worker-Timestamp")
    if not signature or not timestamp:
        # SECURITY FIX: Reject unsigned requests when secret is configured
        # Prevents attackers from bypassing worker by hitting backend directly
        logger.warning("Unsigned request rejected (missing worker signature)")
        return False

    # Reject stale signatures
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(_time.time() - ts) > _WORKER_HMAC_MAX_AGE:
        return False

    # Verify HMAC(body + timestamp, secret)
    message = body_bytes.decode("utf-8", errors="replace") + timestamp
    expected = hmac.new(
        _WORKER_HMAC_SECRET.encode(),
        message.encode(),
        hashlib.sha256,
    ).digest()

    import base64

    try:
        received = base64.b64decode(signature)
    except Exception:
        return False

    return hmac.compare_digest(expected, received)


def _get_player_uuid(request: Request, fallback: Optional[str] = None) -> str:
    """Get player UUID: prefer Worker-issued X-Player-UUID header, fall back to body value."""
    header_uuid = request.headers.get("X-Player-UUID")
    return header_uuid or fallback or ""


def _check_rate_limit(session: Session, browser_uuid: str) -> bool:
    """Return True if the UUID has submitted within the last 10 seconds."""
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=10)
    recent = (
        session.query(OctileScore)
        .filter(
            OctileScore.browser_uuid == browser_uuid,
            OctileScore.created_at >= cutoff,
        )
        .first()
    )
    return recent is not None


def _check_anomalies(session: Session, browser_uuid: str) -> tuple[bool, Optional[str]]:
    """Return (flagged, reason) if this UUID shows suspicious patterns.

    Design principle: Flag data, don't reject requests. Let leaderboard layer decide visibility.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=1)

    # Check 1: More than 80 scores in the last hour (likely automated)
    hour_count = (
        session.query(func.count(OctileScore.id))
        .filter(
            OctileScore.browser_uuid == browser_uuid,
            OctileScore.created_at >= cutoff,
        )
        .scalar()
    )
    if hour_count > 80:
        return (True, "FAST_SOLVES_WINDOW")

    # Check 2: Median submission interval < 8s over 30+ solves (likely script)
    # Human players need time to read puzzle, think, and tap - realistic minimum ~15s/puzzle
    recent_scores = (
        session.query(OctileScore.created_at)
        .filter(OctileScore.browser_uuid == browser_uuid)
        .order_by(OctileScore.created_at.desc())
        .limit(30)
        .all()
    )
    if len(recent_scores) >= 30:
        timestamps = [s.created_at for s in recent_scores]
        intervals = [
            (timestamps[i] - timestamps[i + 1]).total_seconds()
            for i in range(len(timestamps) - 1)
        ]
        intervals_sorted = sorted(intervals)
        median_interval = intervals_sorted[len(intervals_sorted) // 2]
        if median_interval < 8:
            return (True, "MEDIAN_INTERVAL_LOW")

    return (False, None)


_SUDOKU_FAST_THRESHOLDS = {"EASY": 30, "MEDIUM": 60, "HARD": 90}


def _check_sudoku_anomalies(
    difficulty: str, resolve_time: float, moves: int, clues: Optional[int]
) -> tuple[int, Optional[str]]:
    threshold = _SUDOKU_FAST_THRESHOLDS.get(difficulty, 30)
    if resolve_time < threshold:
        return 1, "FAST_SOLVE"
    if clues is not None and moves < (81 - clues):
        return 1, "LOW_MOVES"
    return 0, None


def _norm_enum(v: object) -> tuple[str, bool]:
    """Normalize enum value: strip whitespace, lowercase.

    Returns (normalized_value, is_valid_type).
    - is_valid_type=False means value exists but is not a string (garbage).
    - normalized_value="" with is_valid_type=True means value is missing (OK).
    """
    if v is None:
        return "", True  # Missing is OK
    if not isinstance(v, str):
        return "", False  # Exists but wrong type (garbage)
    return v.strip().lower(), True


def _validate_generic_contract(
    game_id: str, game_data: dict, score_value: float
) -> tuple[bool, str]:
    """Generic validator using contract schema (Phase 1: enum + range only).

    Validates:
    - game_data is dict (prevent 500)
    - score_range (if applicable to this game)
    - difficulty enum (if game uses difficulty AND client sent difficulty)
    - difficulty type (reject garbage types like int/list)

    Does NOT validate:
    - required_fields (Phase 2)
    - field_types for other fields (Phase 2)

    Returns (True, "") if valid, (False, error_msg) otherwise.
    """
    # Prevent 500: ensure game_data is dict
    if not isinstance(game_data, dict):
        return False, "Invalid game_data (must be object)"

    contract = GAME_CONTRACTS.get(game_id)
    if not contract:
        # No contract: allow (fail-open for games without contract)
        return True, ""

    # Validate score_range (skip for games with uncertain semantics)
    score_range = contract.get("score_range")
    if score_range:
        # Conservative: only validate if range is meaningful
        # Skip validation for games where score_value semantics are uncertain
        if game_id not in ["mj5"]:  # mj5 uses moves, not time - uncertain
            if not (score_range[0] <= score_value <= score_range[1]):
                return False, f"Invalid score: {score_value}. Range: {score_range}"

    # Validate difficulty enum (if game uses difficulty)
    difficulties = contract.get("difficulties", [])
    if difficulties:
        difficulty_raw = game_data.get("difficulty")

        # Check if difficulty exists and is garbage type
        if "difficulty" in game_data and difficulty_raw is not None:
            difficulty_norm, is_valid_type = _norm_enum(difficulty_raw)

            if not is_valid_type:
                # Exists but wrong type (e.g., difficulty: 123)
                return (
                    False,
                    f"Invalid difficulty type: {type(difficulty_raw).__name__} (expected string)",
                )

            # Valid type, check enum
            if difficulty_norm and difficulty_norm not in difficulties:
                # Use sorted list for stable error message (not set)
                allowed_list = sorted(difficulties)
                return (
                    False,
                    f"Invalid difficulty: '{difficulty_norm}'. Allowed: {allowed_list}",
                )
        # else: difficulty missing or null → allow (lenient for Phase 1)

    return True, ""


# ---------------------------------------------------------------------------
# Game-specific validators
# ---------------------------------------------------------------------------
class GameValidator:
    """Factory for game-specific validation logic."""

    @staticmethod
    def validate_octile(game_data: dict, score_value: float) -> tuple[bool, str]:
        """Validate Octile puzzle submission."""
        puzzle_num = game_data.get("puzzle_number")
        if not puzzle_num or not (1 <= puzzle_num <= TOTAL_PUZZLE_COUNT):
            return False, "Invalid puzzle_number"

        if not (10 <= score_value <= 86400):
            return False, "Invalid resolve_time (10s-24h range)"

        # data_version check: Log warning but ACCEPT older versions (backwards compatibility)
        # Only reject if critical breaking change is introduced
        data_version = game_data.get("data_version")
        if data_version and data_version != OCTILE_DATA_VERSION:
            # Log version mismatch but allow submission
            logger.info(
                f"Score submitted with older data_version: {data_version} (current: {OCTILE_DATA_VERSION})",
                extra={"puzzle_number": puzzle_num, "data_version": data_version},
            )
            # ACCEPT for now - only reject if breaking change required
            # return False, f"Outdated data_version (current: {OCTILE_DATA_VERSION})"

        return True, ""

    @staticmethod
    def validate_sudoku(game_data: dict, score_value: float) -> tuple[bool, str]:
        """Validate Sudoku submission (game-specific checks only).

        Note: Generic contract validation (enum, range) is done in GameValidator.validate().
        This validator only does game-specific checks beyond the contract.
        """
        # Game-specific validation (beyond contract)
        moves = game_data.get("moves")
        if moves is not None and (not isinstance(moves, int) or moves < 0):
            return False, "Invalid moves count"

        mistakes = game_data.get("mistakes")
        if mistakes is not None and (not isinstance(mistakes, int) or mistakes < 0):
            return False, "Invalid mistakes count"

        return True, ""

    @staticmethod
    def validate_2048(game_data: dict, score_value: float) -> tuple[bool, str]:
        """Validate 2048 submission."""
        max_tile = game_data.get("max_tile")
        if not max_tile or max_tile < 2:
            return False, "Invalid max_tile"

        # Validate max_tile is power of 2
        if (max_tile & (max_tile - 1)) != 0:
            return False, "max_tile must be power of 2"

        final_score = game_data.get("final_score")
        if not final_score or final_score < 0:
            return False, "Invalid final_score"

        if score_value != final_score:
            return False, "score_value must match final_score"

        moves = game_data.get("moves")
        if moves is not None and (not isinstance(moves, int) or moves < 0):
            return False, "Invalid moves count"

        return True, ""

    @staticmethod
    def validate_mine(game_data: dict, score_value: float) -> tuple[bool, str]:
        """Validate Minesweeper submission (game-specific checks only)."""
        # Game-specific: validate grid dimensions (lenient, allow missing)
        rows = game_data.get("rows")
        cols = game_data.get("cols")
        if rows is not None and cols is not None:
            if (
                not isinstance(rows, int)
                or not isinstance(cols, int)
                or rows < 1
                or cols < 1
            ):
                return False, "Invalid grid dimensions"

            # Sanity check: mines < total cells (if mines provided)
            mines = game_data.get("mines")
            if mines is not None and isinstance(mines, int) and mines >= rows * cols:
                return False, "Mines count exceeds grid size"

        return True, ""

    @staticmethod
    def validate_map(game_data: dict, score_value: float) -> tuple[bool, str]:
        """Validate Map Coloring submission (game-specific checks only)."""
        # Game-specific: validate moves are non-negative (if provided)
        moves = game_data.get("moves")
        if moves is not None and (not isinstance(moves, int) or moves < 0):
            return False, "Invalid moves count"

        # Validate regions count (if provided)
        regions = game_data.get("regions")
        if regions is not None and (not isinstance(regions, int) or regions < 1):
            return False, "Invalid regions count"

        return True, ""

    @staticmethod
    def validate_mj5(game_data: dict, score_value: float) -> tuple[bool, str]:
        """Validate Mahjong 5 submission (game-specific checks only)."""
        # Game-specific: zen_mode type check (if provided)
        zen_mode = game_data.get("zen_mode")
        if zen_mode is not None and not isinstance(zen_mode, bool):
            return False, "Invalid zen_mode (must be boolean)"

        # score_value should match moves (if moves provided)
        moves = game_data.get("moves")
        if moves is not None and score_value != moves:
            return False, "score_value must match moves"

        return True, ""

    @staticmethod
    def validate_tpwa(game_data: dict, score_value: float) -> tuple[bool, str]:
        """Validate TPWA transport PWA metric event.

        These are informational events (bus/etf/rail/thsr/mrt/oil/earthquake)
        forwarded from transport PWA apps via the Cloudflare Worker. Score is
        always 0 (metric event, not a game). Contract-level range [0,0] in
        game_contracts.json handles the actual score validation.
        """
        # All substantive validation is done at contract level (score_range)
        # and by the Worker before forwarding. No game-specific checks needed.
        return True, ""

    @staticmethod
    def validate(game_id: str, game_data: dict, score_value: float) -> tuple[bool, str]:
        """Validate game submission (single validation entry point).

        Flow:
        1. Check game_id is supported (hardcoded validators map)
        2. Run generic contract validation (enum + range)
        3. Run game-specific validator (if exists)
        """
        # Step 1: Check game_id is supported by hardcoded validators
        validators = {
            "octile": GameValidator.validate_octile,
            "sudoku": GameValidator.validate_sudoku,
            "2048": GameValidator.validate_2048,
            "mine": GameValidator.validate_mine,
            "map": GameValidator.validate_map,
            "mj5": GameValidator.validate_mj5,
            # TPWA transport PWA metric events — all use the same generic validator
            "tpwa_bus": GameValidator.validate_tpwa,
            "tpwa_etf": GameValidator.validate_tpwa,
            "tpwa_rail": GameValidator.validate_tpwa,
            "tpwa_thsr": GameValidator.validate_tpwa,
            "tpwa_mrt": GameValidator.validate_tpwa,
            "tpwa_oil": GameValidator.validate_tpwa,
            "tpwa_earthquake": GameValidator.validate_tpwa,
            "tpwa_youbike": GameValidator.validate_tpwa,
            "tpwa_weather": GameValidator.validate_tpwa,
            "tpwa_stock": GameValidator.validate_tpwa,
            "game_octile": GameValidator.validate_tpwa,
        }

        validator = validators.get(game_id)
        if not validator:
            supported = sorted(validators.keys())
            return False, f"Unsupported game_id: '{game_id}'. Supported: {supported}"

        # Step 2: Run generic contract validation (enum + range)
        # Note: This is the ONLY place we call _validate_generic_contract
        valid, err = _validate_generic_contract(game_id, game_data, score_value)
        if not valid:
            return False, err

        # Step 3: Run game-specific validator
        return validator(game_data, score_value)


def calc_game_rewards(game_id: str, game_data: dict, score_value: float) -> dict:
    """Calculate rewards (EXP, diamonds) for a game submission."""
    if game_id == "octile":
        puzzle_num = game_data.get("puzzle_number")
        try:
            difficulty = get_puzzle_difficulty(puzzle_num)
            exp = calc_exp(difficulty, score_value)
            return {"exp": exp, "diamonds": 0, "coins": exp}
        except Exception:
            return {"exp": 0, "diamonds": 0, "coins": 0}

    elif game_id == "sudoku":
        # Simple EXP formula: base 50 + time bonus
        difficulty_mult = {"easy": 1.0, "medium": 1.5, "hard": 2.5, "expert": 4.0}
        mult = difficulty_mult.get(game_data.get("difficulty"), 1.0)
        base_exp = int(50 * mult)

        # Bonus for fast solve (under 3 min = 180s)
        if score_value < 180:
            base_exp = int(base_exp * 1.5)

        return {"exp": base_exp, "diamonds": 0, "coins": base_exp}

    elif game_id.startswith("tpwa_"):
        # TPWA events are informational metrics (not games), no rewards
        return {"exp": 0, "diamonds": 0, "coins": 0}

    elif game_id == "2048":
        # EXP based on max tile achieved
        max_tile = game_data.get("max_tile", 0)
        tile_to_exp = {
            128: 10,
            256: 25,
            512: 50,
            1024: 100,
            2048: 250,
            4096: 500,
            8192: 1000,
            16384: 2000,
        }
        exp = tile_to_exp.get(max_tile, 5)
        return {"exp": exp, "diamonds": 0, "coins": exp}

    # Unknown game: no rewards
    return {"exp": 0, "diamonds": 0, "coins": 0}


# ---------------------------------------------------------------------------
# Router and endpoints
# ---------------------------------------------------------------------------
octile_router = APIRouter(prefix="/octile")


@octile_router.get("/version")
def get_octile_version():
    """Return puzzle data version info for client compatibility checks.

    Clients should call this on startup and compare data_hash with their
    locally cached value. If mismatched, the client should update its
    puzzle data before submitting scores.
    """
    return {
        "apiVersion": OCTILE_API_VERSION,
        "data_version": OCTILE_DATA_VERSION,
        "data_hash": _get_puzzle_data_hash(),
        "puzzle_count": PUZZLE_COUNT,
        "total_puzzles": TOTAL_PUZZLE_COUNT,
        "encoding": "base92-3char",
        "solution_formats": ["8-char-compact", "27-char-compact", "128-char-legacy"],
        "ordering_id": _get_ordering_id(),
        "ordering_version": ORDERING_VERSION,
    }


@octile_router.post("/scores")
async def submit_game_score(request: Request):
    """Unified score submission endpoint for all Octile Universe games."""

    # Extract correlation ID for request tracing
    request_id = request.headers.get("X-Request-ID", "unknown")

    # Payload size limit: 100KB (prevent oversized solution/moves_data)
    MAX_BODY_SIZE = 100 * 1024  # 100KB
    raw_body = await request.body()

    if len(raw_body) > MAX_BODY_SIZE:
        return JSONResponse(
            status_code=413,
            content={
                "detail": f"Payload too large (max {MAX_BODY_SIZE // 1024}KB)",
                "error_code": "payload_too_large",
            },
        )

    # CRITICAL SECURITY: Verify worker signature (prevents direct backend bypass)
    if not _verify_worker_signature(request, raw_body):
        logger.warning(
            "Rejected unsigned/invalid request",
            extra={"request_id": request_id, "path": "/scores"},
        )
        return JSONResponse(
            status_code=403,
            content={
                "detail": "Invalid or missing worker signature. Requests must go through worker.",
                "error_code": "missing_worker_signature",
            },
        )

    try:
        body = GameScoreSubmitRequest.model_validate_json(raw_body)
    except Exception as e:
        return JSONResponse(
            status_code=422,
            content={
                "detail": f"Invalid request body: {str(e)}",
                "error_code": "invalid_request_body",
            },
        )

    # Validate solution/moves_data length (additional safety layer)
    if body.solution and len(body.solution) > 10000:
        logger.warning(
            f"Score rejected: solution too long ({len(body.solution)} chars)",
            extra={"request_id": request_id, "game_id": body.game_id},
        )
        return JSONResponse(
            status_code=400,
            content={
                "detail": "solution field too long (max 10000 chars)",
                "error_code": "solution_too_long",
            },
        )

    if body.moves_data and len(body.moves_data) > 50000:
        logger.warning(
            f"Score rejected: moves_data too long ({len(body.moves_data)} chars)",
            extra={"request_id": request_id, "game_id": body.game_id},
        )
        return JSONResponse(
            status_code=400,
            content={
                "detail": "moves_data field too long (max 50000 chars)",
                "error_code": "moves_data_too_long",
            },
        )

    # Security: NEVER trust client-provided browser_uuid
    # Only accept server-issued UUID from X-Player-UUID header (set by worker)
    player_uuid = request.headers.get("X-Player-UUID")
    if not player_uuid:
        logger.warning(
            "Score rejected: missing X-Player-UUID header",
            extra={
                "request_id": request_id,
                "game_id": body.game_id,
                "client_uuid": body.browser_uuid[:8] if body.browser_uuid else None,
                "has_worker_sig": bool(request.headers.get("X-Worker-Signature")),
            },
        )
        return JSONResponse(
            status_code=400,
            content={
                "detail": "Missing X-Player-UUID header. Requests must go through worker.",
                "error_code": "missing_player_uuid",
            },
        )

    # Override client body UUID with server-issued UUID (prevent impersonation)
    body.browser_uuid = player_uuid

    # Validate game-specific data
    valid, error_msg = GameValidator.validate(
        body.game_id, body.game_data, body.score_value
    )
    if not valid:
        # Structured validation failure logging (for observability)
        # Safe access: game_data might not be dict (already handled by validator)
        difficulty_raw = (
            body.game_data.get("difficulty")
            if isinstance(body.game_data, dict)
            else None
        )
        if difficulty_raw is not None:
            difficulty_norm, _ = _norm_enum(difficulty_raw)
        else:
            difficulty_norm = None

        # Safe access: submission_id from request body
        submission_id = getattr(body, "submission_id", None)

        logger.warning(
            f"[VALIDATION_FAIL] game_id={body.game_id} "
            f"difficulty_raw={difficulty_raw} difficulty_norm={difficulty_norm} "
            f"score={body.score_value} error={error_msg} "
            f"submission_id={submission_id}"
        )
        return JSONResponse(
            status_code=400,
            content={
                "detail": error_msg,
                "error_code": "invalid_game_data",
            },
        )

    # Get authenticated user if JWT present
    user_id = None
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
        try:
            payload = jwt.decode(token, OCTILE_JWT_SECRET, algorithms=["HS256"])
            user_id = payload.get("user_id")
        except Exception:
            pass

    # Check for duplicate submission (idempotency via submission_id)
    session = get_session()
    try:
        # Rate limiting: prevent abuse/exp farming
        # Max 1 submission per (game_id + principal_id) every 3 seconds
        # Principal = user_id (if authenticated) OR browser_uuid (if anonymous)
        # This prevents cross-device abuse for authenticated users
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=3)

        if user_id:
            # Authenticated: rate limit by user_id (prevents cross-device abuse)
            recent_count = (
                session.query(func.count(GameScore.id))
                .filter(
                    GameScore.user_id == user_id,
                    GameScore.game_id == body.game_id,
                    GameScore.created_at > cutoff,
                )
                .scalar()
            )
        else:
            # Anonymous: rate limit by browser_uuid (device-level)
            recent_count = (
                session.query(func.count(GameScore.id))
                .filter(
                    GameScore.browser_uuid == body.browser_uuid,
                    GameScore.game_id == body.game_id,
                    GameScore.created_at > cutoff,
                )
                .scalar()
            )

        if recent_count > 0:
            return JSONResponse(
                status_code=429,
                content={
                    "detail": "Rate limit: max 1 submission per 3 seconds per game",
                    "error_code": "rate_limited",
                },
            )

        # Check for existing submission (idempotency)
        existing = (
            session.query(GameScore)
            .filter(GameScore.submission_id == body.submission_id)
            .first()
        )
        if existing:
            # Return existing score (idempotent)
            return JSONResponse(
                status_code=200,
                content=GameScoreResponse(
                    id=existing.id,
                    game_id=existing.game_id,
                    score_value=existing.score_value,
                    time_seconds=existing.time_seconds,
                    exp=existing.exp or 0,
                    diamonds=existing.diamonds or 0,
                    coins=existing.coins or 0,
                    flagged=existing.flagged or 0,
                    flagged_reason=existing.flagged_reason,
                    created_at=existing.created_at.isoformat()
                    if existing.created_at
                    else "",
                ).model_dump(),
            )

        # Calculate rewards
        rewards = calc_game_rewards(body.game_id, body.game_data, body.score_value)

        # Extract client info
        client_info = _extract_client_and_geo_info(request)

        # Parse client timestamp
        client_ts = None
        if body.client_timestamp:
            try:
                client_ts = _parse_timestamp(body.client_timestamp)
            except Exception:
                pass

        # user_id already extracted earlier for rate limiting
        # Create score record
        score = GameScore(
            game_id=body.game_id,
            browser_uuid=body.browser_uuid,
            user_id=user_id,
            score_value=body.score_value,
            time_seconds=body.time_seconds,
            game_data=body.game_data,
            platform=body.platform,
            ota_version=body.ota_version,
            submission_id=body.submission_id,
            solution=body.solution,
            moves_data=body.moves_data,
            client_timestamp=client_ts,
            client_ip=client_info["client_ip"],
            user_agent=client_info["user_agent"],
            # Geo data from worker
            country=client_info["country"],
            region=client_info["region"],
            city=client_info["city"],
            colo=client_info["colo"],
            timezone=client_info["timezone"],
            exp=rewards["exp"],
            diamonds=rewards["diamonds"],
            coins=rewards["coins"],
            flagged=0,
        )

        session.add(score)
        try:
            session.commit()
            session.refresh(score)
        except IntegrityError:
            # Concurrent insert with same submission_id - return existing record
            session.rollback()
            logger.warning(
                "Duplicate submission_id detected",
                extra={
                    "request_id": request_id,
                    "submission_id": body.submission_id,
                    "game_id": body.game_id,
                    "browser_uuid": body.browser_uuid,
                },
            )
            existing = (
                session.query(GameScore)
                .filter(GameScore.submission_id == body.submission_id)
                .first()
            )
            if existing:
                return JSONResponse(
                    status_code=200,
                    content=GameScoreResponse(
                        id=existing.id,
                        game_id=existing.game_id,
                        score_value=existing.score_value,
                        time_seconds=existing.time_seconds,
                        exp=existing.exp or 0,
                        diamonds=existing.diamonds or 0,
                        coins=existing.coins or 0,
                        flagged=existing.flagged or 0,
                        flagged_reason=existing.flagged_reason,
                        created_at=existing.created_at.isoformat()
                        if existing.created_at
                        else "",
                    ).model_dump(),
                )
            # If still not found, re-raise
            logger.error(
                "IntegrityError but no existing record found",
                extra={
                    "request_id": request_id,
                    "submission_id": body.submission_id,
                },
            )
            raise

        # Log submission for debugging
        _log_score_submission(request, body, client_info, 201, user_id)

        # Return response
        return JSONResponse(
            status_code=201,
            content=GameScoreResponse(
                id=score.id,
                game_id=score.game_id,
                score_value=score.score_value,
                time_seconds=score.time_seconds,
                exp=score.exp or 0,
                diamonds=score.diamonds or 0,
                coins=score.coins or 0,
                flagged=score.flagged or 0,
                flagged_reason=score.flagged_reason,
                created_at=score.created_at.isoformat() if score.created_at else "",
            ).model_dump(),
        )

    except Exception as e:
        session.rollback()
        logger.error(
            "Score submission failed",
            exc_info=True,
            extra={
                "request_id": request_id,
                "game_id": body.game_id if "body" in locals() else None,
                "browser_uuid": body.browser_uuid if "body" in locals() else None,
                "error": str(e),
            },
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal server error"},
        )
    finally:
        session.close()


@octile_router.post("/score")
async def submit_score(request: Request):
    """Submit a puzzle solve score."""

    # --- Worker HMAC verification (Layer 0) --- disabled for now
    # raw_body = await request.body()
    # if not _verify_worker_signature(request, raw_body):
    #     return JSONResponse(
    #         status_code=403,
    #         content={"detail": "invalid or missing worker signature"},
    #     )

    raw_body = await request.body()
    try:
        body = ScoreSubmitRequest.model_validate_json(raw_body)
    except Exception:
        return JSONResponse(
            status_code=422,
            content={"detail": "invalid request body"},
        )

    # --- Cookie UUID override: prefer Worker-issued cookie UUID over client body ---
    player_uuid = request.headers.get("X-Player-UUID")
    if player_uuid:
        body.browser_uuid = player_uuid

    # --- Version compatibility check ---
    if body.data_version and body.data_version != OCTILE_DATA_VERSION:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "puzzle data outdated, please refresh",
                "current_version": OCTILE_DATA_VERSION,
                "data_hash": _get_puzzle_data_hash(),
            },
        )

    # --- Validation (Layer 2) ---
    if not (1 <= body.puzzle_number <= TOTAL_PUZZLE_COUNT):
        return JSONResponse(
            status_code=400,
            content={"detail": f"puzzle_number must be 1–{TOTAL_PUZZLE_COUNT}"},
        )

    if body.resolve_time < 10:
        return JSONResponse(
            status_code=400,
            content={"detail": "resolve_time too fast (minimum 10s)"},
        )

    if body.resolve_time > 86400:
        return JSONResponse(
            status_code=400,
            content={"detail": "resolve_time too large (maximum 24h)"},
        )

    # --- Solution verification (Layer 3) ---
    if body.solution is not None:
        ok, err = verify_solution(body.puzzle_number, body.solution)
        if not ok:
            return JSONResponse(
                status_code=400,
                content={"detail": f"invalid solution: {err}"},
            )

    client_info = _extract_client_and_geo_info(request)

    session = get_session()
    try:
        # --- Duplicate submission check (HTTP layer) ---
        one_min_ago = datetime.now(timezone.utc) - timedelta(seconds=60)
        dupe = (
            session.query(OctileScore)
            .filter(
                OctileScore.browser_uuid == body.browser_uuid,
                OctileScore.puzzle_number == body.puzzle_number,
                OctileScore.resolve_time == body.resolve_time,
                OctileScore.created_at >= one_min_ago,
            )
            .first()
        )
        if dupe:
            return JSONResponse(
                status_code=409,
                content={"detail": "duplicate submission", "id": dupe.id},
            )

        # --- Anomaly detection (Game Integrity layer) ---
        # Flag data, don't reject. Always accept submission (200 OK).
        is_flagged, flagged_reason = _check_anomalies(session, body.browser_uuid)
        flagged = 1 if is_flagged else 0

        # Parse legacy timestamp if provided, default to server time
        timestamp = datetime.now(timezone.utc)
        if body.timestamp_utc:
            try:
                timestamp = _parse_timestamp(body.timestamp_utc)
            except (ValueError, TypeError):
                pass

        # Server-authoritative reward calculation
        difficulty = get_puzzle_difficulty(body.puzzle_number)
        exp = calc_exp(difficulty, body.resolve_time)
        diamonds = 0  # backend no longer issues diamonds (IAP, client ledger)
        if flagged:
            exp = 0
            diamonds = 0

        # Link to authenticated user if JWT present
        auth_user_id = _get_optional_user_id(request)

        # Write to legacy table (for rollback safety)
        # Note: OctileScore only has client_ip and user_agent, not geo fields
        score = OctileScore(
            puzzle_number=body.puzzle_number,
            resolve_time=body.resolve_time,
            browser_uuid=body.browser_uuid,
            timestamp_utc=timestamp,
            solution=body.solution,
            moves=body.moves,
            flagged=flagged,
            flagged_reason=flagged_reason,
            coins=exp,  # legacy coins = exp for backward compat
            exp=exp,
            diamonds=diamonds,
            user_id=auth_user_id,
            client_ip=client_info["client_ip"],
            user_agent=client_info["user_agent"],
        )
        session.add(score)
        session.commit()
        session.refresh(score)

        # ALSO write to unified game_scores table (migration)
        game_data_dict = {
            "puzzle_number": body.puzzle_number,
            "solution": body.solution,
            "moves": body.moves,
            "resolve_time": body.resolve_time,
        }
        # Preserve daily challenge metadata if present
        if body.daily_challenge:
            game_data_dict["daily_challenge"] = True
        if body.daily_date:
            game_data_dict["daily_date"] = body.daily_date

        game_score = GameScore(
            game_id="octile",
            browser_uuid=body.browser_uuid,
            submission_id=str(uuid.uuid4()),
            time_seconds=body.resolve_time,
            score_value=body.resolve_time,
            game_data=game_data_dict,
            solution=body.solution,
            exp=exp,
            coins=exp,
            diamonds=diamonds,
            flagged=flagged,
            flagged_reason=flagged_reason,
            client_timestamp=timestamp,
            user_id=auth_user_id,
            legacy_score_id=score.id,
            **client_info,
        )
        session.add(game_score)
        session.commit()

        # Atomic league EXP update (with speed-hack protection)
        if auth_user_id and not flagged and exp > 0:
            # League rate limit: skip league EXP if 3+ scores under 15s in last 5 min
            recent_fast = (
                session.query(func.count(GameScore.id))
                .filter(
                    GameScore.game_id == "octile",
                    GameScore.user_id == auth_user_id,
                    GameScore.time_seconds < 15,
                    GameScore.created_at
                    >= datetime.now(timezone.utc) - timedelta(minutes=5),
                )
                .scalar()
            )
            if recent_fast < 3:
                session.query(LeagueMember).filter(
                    LeagueMember.user_id == auth_user_id
                ).update({LeagueMember.today_exp: LeagueMember.today_exp + exp})
                session.commit()

        # Calculate updated ELO and total_exp for this player
        resp = _score_to_response(score)
        if not flagged:
            resp.elo = calc_elo_for_player(session, body.browser_uuid)

        # Calculate total_exp for leaderboard (sum of all non-flagged scores)
        total_exp_val = (
            session.query(func.sum(GameScore.exp))
            .filter(
                GameScore.game_id == "octile",
                GameScore.browser_uuid == body.browser_uuid,
                GameScore.flagged == 0,
            )
            .scalar()
        ) or 0
        resp.total_exp = total_exp_val

        return JSONResponse(
            status_code=201,
            content=resp.model_dump(),
        )
    finally:
        session.close()


@octile_router.post("/sudoku/score")
async def submit_sudoku_score(request: Request):
    """Submit a Sudoku puzzle solve score."""
    raw_body = await request.body()
    try:
        body = SudokuScoreRequest.model_validate_json(raw_body)
    except Exception:
        return JSONResponse(
            status_code=422,
            content={"detail": "invalid request body"},
        )

    if body.difficulty not in ("EASY", "MEDIUM", "HARD"):
        return JSONResponse(
            status_code=400,
            content={"detail": f"invalid difficulty: {body.difficulty}"},
        )

    if body.resolve_time < 10:
        return JSONResponse(
            status_code=400,
            content={"detail": "resolve_time too fast (minimum 10s)"},
        )

    if body.resolve_time > 7200:
        return JSONResponse(
            status_code=400,
            content={"detail": "resolve_time too large (maximum 2h)"},
        )

    if body.moves < 0:
        return JSONResponse(
            status_code=400,
            content={"detail": "moves must be >= 0"},
        )

    client_info = _extract_client_and_geo_info(request)
    session = get_session()
    try:
        if body.submission_id:
            existing = (
                session.query(GameScore)
                .filter(GameScore.submission_id == body.submission_id)
                .first()
            )
            if existing:
                gd = existing.game_data or {}
                return JSONResponse(
                    status_code=200,
                    content=SudokuScoreResponse(
                        id=existing.id,
                        difficulty=gd.get("difficulty", ""),
                        resolve_time=existing.score_value,
                        moves=gd.get("moves", 0),
                        flagged=existing.flagged or 0,
                        flagged_reason=existing.flagged_reason,
                        mistakes=gd.get("mistakes"),
                        hints_used=gd.get("hints_used"),
                        created_at=existing.created_at.isoformat()
                        if existing.created_at
                        else "",
                    ).model_dump(),
                )

        flagged, flagged_reason = _check_sudoku_anomalies(
            body.difficulty, body.resolve_time, body.moves, body.clues
        )

        game_data = {
            "difficulty": body.difficulty,
            "moves": body.moves,
        }
        if body.mistakes is not None:
            game_data["mistakes"] = body.mistakes
        if body.hints_used is not None:
            game_data["hints_used"] = body.hints_used
        if body.clues is not None:
            game_data["clues"] = body.clues

        score = GameScore(
            game_id="sudoku",
            browser_uuid=body.browser_uuid,
            score_value=body.resolve_time,
            time_seconds=body.resolve_time,
            game_data=game_data,
            submission_id=body.submission_id,
            flagged=flagged,
            flagged_reason=flagged_reason,
            client_ip=client_info["client_ip"],
            user_agent=client_info["user_agent"],
        )
        session.add(score)
        session.commit()
        session.refresh(score)

        return JSONResponse(
            status_code=201,
            content=SudokuScoreResponse(
                id=score.id,
                difficulty=body.difficulty,
                resolve_time=body.resolve_time,
                moves=body.moves,
                flagged=flagged,
                flagged_reason=flagged_reason,
                mistakes=body.mistakes,
                hints_used=body.hints_used,
                created_at=score.created_at.isoformat() if score.created_at else "",
            ).model_dump(),
        )
    finally:
        session.close()


@octile_router.get("/scoreboard")
def get_scoreboard(
    puzzle: Optional[int] = None,
    uuid: Optional[str] = None,
    best: bool = True,
    limit: int = 50,
    offset: int = 0,
):
    """Get the scoreboard. Defaults to best score per player per puzzle."""
    limit = min(max(limit, 1), 200)
    offset = max(offset, 0)

    session = get_session()
    try:
        # Define puzzle_number extraction once (type-consistent casting)
        puzzle_expr = cast(
            func.json_extract(GameScore.game_data, "$.puzzle_number"), Integer
        )

        if best:
            # Subquery: best time per (browser_uuid, puzzle_number) from game_scores
            subq = session.query(
                GameScore.browser_uuid.label("browser_uuid"),
                puzzle_expr.label("puzzle_number"),
                func.min(GameScore.time_seconds).label("best_time"),
            ).filter(GameScore.game_id == "octile")

            if puzzle is not None:
                subq = subq.filter(puzzle_expr == puzzle)
            if uuid is not None:
                subq = subq.filter(GameScore.browser_uuid == uuid)

            subq = subq.group_by(GameScore.browser_uuid, puzzle_expr).subquery()

            # Join back to get all records with best_time (may have ties)
            query = (
                session.query(GameScore)
                .join(
                    subq,
                    and_(
                        GameScore.browser_uuid == subq.c.browser_uuid,
                        puzzle_expr == subq.c.puzzle_number,
                        GameScore.time_seconds == subq.c.best_time,
                    ),
                )
                .filter(GameScore.game_id == "octile")
            )

            # Total = subquery count (before tie-break pagination)
            total = session.query(subq).count()

            # Pull all candidates for deduplication
            scores_raw = query.order_by(
                GameScore.time_seconds.asc(), GameScore.id.asc()
            ).all()

            # Python-side dedup: keep MIN(id) per (browser_uuid, puzzle_number)
            best_map = {}
            for s in scores_raw:
                # Defensive JSON parsing (same as adapter)
                if isinstance(s.game_data, str):
                    try:
                        game_data = json.loads(s.game_data)
                    except Exception:
                        game_data = {}
                else:
                    game_data = s.game_data or {}

                pn = game_data.get("puzzle_number", 0)
                key = (s.browser_uuid, pn)
                if key not in best_map or s.id < best_map[key].id:
                    best_map[key] = s

            scores = list(best_map.values())
            scores.sort(
                key=lambda x: (x.time_seconds or 0, x.id)
            )  # Defensive NULL handling
            scores = scores[offset : offset + limit]
        else:
            # Non-best query: all scores from game_scores
            query = session.query(GameScore).filter(GameScore.game_id == "octile")
            if puzzle is not None:
                query = query.filter(puzzle_expr == puzzle)
            if uuid is not None:
                query = query.filter(GameScore.browser_uuid == uuid)

            total = query.count()
            scores = (
                query.order_by(GameScore.time_seconds.asc(), GameScore.id.asc())
                .offset(offset)
                .limit(limit)
                .all()
            )

        # Convert GameScore → ScoreResponse
        resp_scores = [_game_score_to_score_response(s) for s in scores]
        # Collect user_ids and browser_uuids from scores
        score_user_ids = list({s.user_id for s in scores if s.user_id})
        score_uuids = list({s.browser_uuid for s in scores})
        user_by_id = {}
        user_by_uuid = {}
        if score_user_ids:
            users = (
                session.query(OctileUser)
                .filter(OctileUser.id.in_(score_user_ids))
                .all()
            )
            user_by_id = {u.id: u for u in users}
        if score_uuids:
            users = (
                session.query(OctileUser)
                .filter(OctileUser.browser_uuid.in_(score_uuids))
                .all()
            )
            user_by_uuid = {u.browser_uuid: u for u in users}
        for s, raw_score in zip(resp_scores, scores):
            u = (
                user_by_id.get(raw_score.user_id)
                if raw_score.user_id
                else user_by_uuid.get(s.browser_uuid)
            )
            if u:
                s.display_name = u.display_name
                s.picture = u.picture

        # Temporary debug logging to verify migration
        migrated_count = sum(
            1 for s in scores if hasattr(s, "legacy_score_id") and s.legacy_score_id
        )
        logger.info(
            "[DEBUG] scoreboard query from game_scores",
            extra={
                "count": len(resp_scores),
                "migrated_rows": migrated_count,
                "uuid": uuid,
            },
        )

        return ScoreboardResponse(
            puzzle_number=puzzle,
            total=total,
            scores=resp_scores,
        )
    finally:
        session.close()


@octile_router.get("/leaderboard")
def get_leaderboard(limit: int = 50):
    """EXP-based leaderboard. Returns players ranked by total server-verified EXP.

    Only counts non-flagged scores. This is the authoritative ranking
    since EXP is calculated server-side from difficulty + solve time.
    """
    limit = min(max(limit, 1), 200)
    session = get_session()
    try:
        # Build a mapping from registered user -> all their browser_uuids
        # so we can attribute ALL scores (including un-backfilled ones) to the user
        all_users = session.query(OctileUser).all()
        user_by_id = {u.id: u for u in all_users}

        # Map: browser_uuid -> user_id (from user table + scores with user_id)
        uuid_to_user_id: dict = {}
        for u in all_users:
            if u.browser_uuid:
                uuid_to_user_id[u.browser_uuid] = u.id

        # Also map from scores that have user_id set (now from GameScore)
        linked_scores = (
            session.query(GameScore.browser_uuid, GameScore.user_id)
            .filter(GameScore.game_id == "octile", GameScore.user_id.isnot(None))
            .distinct()
            .all()
        )
        for row in linked_scores:
            if row.browser_uuid:
                uuid_to_user_id[row.browser_uuid] = row.user_id

        # Define puzzle_expr once for consistent type casting
        puzzle_expr = cast(
            func.json_extract(GameScore.game_data, "$.puzzle_number"), Integer
        )

        # Query basic stats (without puzzle count in SQL - avoid SQLite version issues)
        stats_rows = (
            session.query(
                GameScore.browser_uuid,
                func.sum(GameScore.exp).label("total_exp"),
                func.sum(GameScore.diamonds).label("total_diamonds"),
                func.sum(GameScore.time_seconds).label("time_sum"),
                func.count(GameScore.id).label("score_count"),
            )
            .filter(GameScore.game_id == "octile", GameScore.flagged == 0)
            .group_by(GameScore.browser_uuid)
            .all()
        )

        # Batch query for distinct puzzles (all UUIDs in one query)
        all_uuids = [r.browser_uuid for r in stats_rows]
        puzzle_data = (
            session.query(
                GameScore.browser_uuid,
                puzzle_expr.label("puzzle_number"),
            )
            .filter(
                GameScore.game_id == "octile",
                GameScore.browser_uuid.in_(all_uuids),
                GameScore.flagged == 0,
            )
            .distinct()
            .all()
        )

        # Count distinct puzzles per UUID in Python (SQLite-safe)
        from collections import defaultdict

        puzzle_counts = defaultdict(set)
        for row in puzzle_data:
            puzzle_counts[row.browser_uuid].add(row.puzzle_number)

        # Build all_rows with Python-computed puzzle count
        all_rows = []
        for r in stats_rows:
            all_rows.append(
                type(
                    "Row",
                    (),
                    {
                        "browser_uuid": r.browser_uuid,
                        "total_exp": r.total_exp,
                        "total_diamonds": r.total_diamonds,
                        "puzzles": len(puzzle_counts.get(r.browser_uuid, set())),
                        "avg_time": r.time_sum / r.score_count
                        if r.score_count > 0
                        else 0,
                    },
                )()
            )

        # Merge rows: authenticated users may have multiple browser_uuids
        user_agg: dict = {}  # user_id -> aggregated stats
        anon_entries = []

        for r in all_rows:
            uid = uuid_to_user_id.get(r.browser_uuid)
            if uid:
                if uid not in user_agg:
                    user_agg[uid] = {
                        "total_exp": 0,
                        "total_diamonds": 0,
                        "puzzles": 0,
                        "avg_time_sum": 0,
                        "avg_time_cnt": 0,
                        "browser_uuid": r.browser_uuid,
                    }
                agg = user_agg[uid]
                agg["total_exp"] += r.total_exp or 0
                agg["total_diamonds"] += r.total_diamonds or 0
                agg["puzzles"] += r.puzzles or 0
                agg["avg_time_sum"] += (r.avg_time or 0) * (r.puzzles or 0)
                agg["avg_time_cnt"] += r.puzzles or 0
            else:
                anon_entries.append(
                    {
                        "browser_uuid": r.browser_uuid,
                        "total_exp": r.total_exp or 0,
                        "total_diamonds": r.total_diamonds or 0,
                        "total_coins": r.total_exp or 0,
                        "puzzles": r.puzzles,
                        "avg_time": round(r.avg_time, 1) if r.avg_time else 0,
                        "display_name": None,
                        "picture": None,
                    }
                )

        # Build authenticated entries
        entries = []
        for uid, agg in user_agg.items():
            u = user_by_id.get(uid)
            avg_t = (
                round(agg["avg_time_sum"] / agg["avg_time_cnt"], 1)
                if agg["avg_time_cnt"]
                else 0
            )
            entries.append(
                {
                    "browser_uuid": agg["browser_uuid"],
                    "total_exp": agg["total_exp"],
                    "total_diamonds": agg["total_diamonds"],
                    "total_coins": agg["total_exp"],
                    "puzzles": agg["puzzles"],
                    "avg_time": avg_t,
                    "display_name": u.display_name if u else None,
                    "picture": u.picture if u else None,
                }
            )

        entries.extend(anon_entries)

        # Sort by total_exp descending, limit
        entries.sort(key=lambda e: e["total_exp"], reverse=True)
        entries = entries[:limit]

        return {
            "total_players": len(entries),
            "leaderboard": entries,
        }
    finally:
        session.close()


@octile_router.get("/puzzles")
def get_puzzles():
    """List puzzles that have scores, with stats."""
    session = get_session()
    try:
        puzzle_expr = cast(
            func.json_extract(GameScore.game_data, "$.puzzle_number"), Integer
        )
        rows = (
            session.query(
                puzzle_expr.label("puzzle_number"),
                func.count(GameScore.id).label("total_scores"),
                func.count(func.distinct(GameScore.browser_uuid)).label(
                    "unique_players"
                ),
                func.min(GameScore.time_seconds).label("best_time"),
            )
            .filter(GameScore.game_id == "octile")
            .group_by(puzzle_expr)
            .order_by(puzzle_expr.asc())
            .all()
        )
        return [
            PuzzleStats(
                puzzle_number=r.puzzle_number,
                total_scores=r.total_scores,
                unique_players=r.unique_players,
                best_time=r.best_time,
            )
            for r in rows
        ]
    finally:
        session.close()


@lru_cache(maxsize=4096)
def _cached_puzzle(number: int) -> dict:
    base, transform = _decompose_puzzle_number(number)
    cells = decode_puzzle_extended(number)
    level = get_puzzle_difficulty(number)
    return {
        "puzzle_number": number,
        "base_puzzle": base + 1,
        "transform": transform,
        "cells": cells,
        "difficulty": level,
        "difficulty_label": DIFFICULTY_LABELS[level],
    }


@octile_router.get("/puzzle/{number}")
def get_puzzle(number: int):
    """Get decoded puzzle cells by extended puzzle number (1-based, up to 91024)."""
    if not (1 <= number <= TOTAL_PUZZLE_COUNT):
        return JSONResponse(
            status_code=400,
            content={"detail": f"puzzle_number must be 1–{TOTAL_PUZZLE_COUNT}"},
        )
    return _cached_puzzle(number)


@lru_cache(maxsize=8)
def _cached_levels(t: int) -> dict:
    return {
        level_name: len(_get_level_bases().get(level_num, [])) * t
        for level_num, level_name in DIFFICULTY_LABELS.items()
    }


@octile_router.get("/levels")
def get_levels(transforms: int = 8):
    """Return puzzle counts per difficulty level.

    transforms: number of D4 transforms per base puzzle (1=base only, 8=full set).
    """
    t = max(1, min(8, transforms))
    return _cached_levels(t)


@lru_cache(maxsize=4096)
def _cached_level_puzzle(level: str, slot: int, t: int) -> dict:
    level_num = next(k for k, v in DIFFICULTY_LABELS.items() if v == level)
    bases = _get_level_bases().get(level_num, [])
    num_bases = len(bases)
    slot_0 = slot - 1
    base_pos = slot_0 % num_bases
    transform = slot_0 // num_bases
    base_idx = bases[base_pos]
    puzzle_number = transform * PUZZLE_COUNT + base_idx + 1
    cells = decode_puzzle_extended(puzzle_number)
    return {
        "puzzle_number": puzzle_number,
        "level": level,
        "slot": slot,
        "total": num_bases * t,
        "cells": cells,
    }


@octile_router.get("/level/{level}/puzzle/{slot}")
def get_level_puzzle(level: str, slot: int, transforms: int = 8):
    """Get puzzle by difficulty level and slot (1-based, sequential by difficulty).

    Level: easy, medium, hard, hell
    Slot: 1 to level_total
    transforms: 1=base puzzles only, 8=full set with D4 transforms (default)
    """
    level_num = next((k for k, v in DIFFICULTY_LABELS.items() if v == level), None)
    if level_num is None:
        return JSONResponse(
            status_code=400,
            content={"detail": "level must be easy, medium, hard, or hell (nightmare)"},
        )

    t = max(1, min(8, transforms))
    bases = _get_level_bases().get(level_num, [])
    num_bases = len(bases)
    total = num_bases * t

    if slot < 1 or slot > total:
        return JSONResponse(
            status_code=400,
            content={"detail": f"slot must be 1–{total}"},
        )

    return _cached_level_puzzle(level, slot, t)


# ---------------------------------------------------------------------------
# Auth endpoints
# ---------------------------------------------------------------------------


class RegisterRequest(BaseModel):
    email: str
    password: str
    display_name: str
    browser_uuid: Optional[str] = None
    lang: Optional[str] = "en"


class VerifyRequest(BaseModel):
    email: str
    otp_code: str


class LoginRequest(BaseModel):
    email: str
    password: str
    browser_uuid: Optional[str] = None


class ForgotPasswordRequest(BaseModel):
    email: str
    lang: Optional[str] = "en"


class ResetPasswordRequest(BaseModel):
    email: str
    otp_code: str
    new_password: str


def _send_otp_email(
    email: str, otp: str, purpose: str = "verify", lang: str = "en"
) -> bool:
    sender = _get_email_sender()
    if not sender:
        print(f"[Octile Auth] Email not configured, OTP for {email}: {otp}")
        return True  # Don't block registration in dev
    lang = (lang or "en").lower()
    if lang == "zh":
        subject = "Octile 驗證碼" if purpose == "verify" else "Octile 密碼重設"
        prompt = "你的驗證碼是："
        expire = "此驗證碼將在 10 分鐘後過期。"
    else:
        subject = (
            "Octile verification code"
            if purpose == "verify"
            else "Octile password reset"
        )
        prompt = "Your verification code is:"
        expire = "This code expires in 10 minutes."
    body = (
        f"<div style='font-family:sans-serif;max-width:400px;margin:0 auto;padding:20px'>"
        f"<h2 style='color:#1a1a2e'>Octile</h2>"
        f"<p>{prompt}</p>"
        f"<div style='font-size:32px;font-weight:bold;letter-spacing:8px;"
        f"color:#2ecc71;padding:16px;text-align:center'>{otp}</div>"
        f"<p style='color:#888;font-size:13px'>{expire}</p>"
        f"</div>"
    )
    result = sender.send_email(email, subject, body, is_html=True)
    return result.get("status") == "success"


class MagicLinkRequest(BaseModel):
    email: str
    display_name: Optional[str] = None
    browser_uuid: Optional[str] = None
    lang: Optional[str] = "en"


MAGIC_LINK_RATE_LIMIT = {}  # {email: (count, window_start, last_send)}
MAGIC_LINK_MAX_PER_EMAIL = 5  # max 5 requests per 15 min per email
MAGIC_LINK_WINDOW_SEC = 900  # 15 min window
MAGIC_LINK_RESEND_COOLDOWN = 60  # min 60s between sends per email


def _check_magic_link_rate(email: str) -> str | None:
    """Return error message if rate limited, None if OK."""
    now = _time.time()
    entry = MAGIC_LINK_RATE_LIMIT.get(email)
    if entry:
        count, window_start, last_send = entry
        # Resend cooldown
        if now - last_send < MAGIC_LINK_RESEND_COOLDOWN:
            wait = int(MAGIC_LINK_RESEND_COOLDOWN - (now - last_send))
            return f"Please wait {wait} seconds before requesting again."
        # Window rate limit
        if now - window_start > MAGIC_LINK_WINDOW_SEC:
            MAGIC_LINK_RATE_LIMIT[email] = (1, now, now)
            return None
        if count >= MAGIC_LINK_MAX_PER_EMAIL:
            return "Too many requests. Please wait a few minutes."
        MAGIC_LINK_RATE_LIMIT[email] = (count + 1, window_start, now)
    else:
        MAGIC_LINK_RATE_LIMIT[email] = (1, now, now)
    return None


@octile_router.post("/auth/magic-link")
def auth_magic_link(req: MagicLinkRequest, request: Request):
    """Send a magic sign-in link to the given email."""
    req.browser_uuid = _get_player_uuid(request, req.browser_uuid)
    email = _normalize_email(req.email.strip().lower())
    if not email or "@" not in email:
        return JSONResponse({"detail": "Invalid email"}, status_code=400)

    # Rate limit: max 5 requests per 15 min per email
    rate_err = _check_magic_link_rate(email)
    if rate_err:
        return JSONResponse(
            {"detail": rate_err},
            status_code=429,
        )

    session = get_session()
    try:
        # Find or create user
        user = session.query(OctileUser).filter(OctileUser.email == email).first()
        if not user:
            # Auto-create account
            user = OctileUser(
                email=email,
                display_name=(req.display_name.strip() if req.display_name else None)
                or email.split("@")[0],
                browser_uuid=req.browser_uuid,
            )
            session.add(user)
            session.flush()

        lang = (req.lang or "en").lower()

        # Generate a short-lived token (15 min) and poll request_id
        token = secrets.token_urlsafe(32)
        tok_hash = hashlib.sha256(token.encode()).hexdigest()
        request_id = secrets.token_urlsafe(16)
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)

        # Create magic link record in dedicated table
        magic_link = OctileMagicLink(
            id=request_id,
            user_id=user.id,
            token_hash=tok_hash,
            expires_at=expires,
            lang=lang,
        )
        session.add(magic_link)

        if req.browser_uuid and not user.browser_uuid:
            user.browser_uuid = req.browser_uuid
        session.commit()

        # Build magic link URL
        verify_url = (
            OCTILE_WORKER_URL.rstrip("/")
            + "/auth/magic-link/verify?token="
            + token
            + "&uid="
            + str(user.id)
        )

        # Send email
        sender = _get_email_sender()
        if not sender:
            return JSONResponse(
                {"detail": "Email service unavailable"}, status_code=503
            )
        if lang == "zh":
            subject = "Octile 登入連結"
            greeting = "你好，"
            body_text = "你已要求登入 Octile，請點擊下方按鈕繼續："
            cta_text = "登入 Octile"
            alt_text = "或複製以下網址到瀏覽器開啟："
            expire_text = "此連結有效期為 15 分鐘，僅限使用一次。如果這不是你的操作，請忽略此郵件。"
            tagline = "Octile &mdash; 8&times;8 拼圖遊戲"
        else:
            subject = "Your Octile sign-in link"
            greeting = "Hi,"
            body_text = (
                "You requested to sign in to Octile. Use the link below to continue:"
            )
            cta_text = "Sign in to Octile"
            alt_text = "Or copy and paste this URL into your browser:"
            expire_text = "This link is valid for 15 minutes and can only be used once. If you did not request this, you can safely ignore this email."
            tagline = "Octile &mdash; The 8&times;8 Puzzle Game"
        body = f"""
        <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:480px;margin:0 auto;padding:24px;color:#333">
          <div style="text-align:center;margin-bottom:20px">
            <span style="font-size:24px;font-weight:800;color:#1a1a2e;letter-spacing:2px">Octile</span>
          </div>
          <p>{greeting}</p>
          <p>{body_text}</p>
          <div style="text-align:center;margin:24px 0">
            <a href="{verify_url}" style="display:inline-block;padding:14px 32px;background:#2ecc71;color:#fff;text-decoration:none;border-radius:8px;font-weight:700;font-size:16px">{cta_text}</a>
          </div>
          <p style="font-size:13px;color:#666">{alt_text}</p>
          <p style="font-size:12px;color:#888;word-break:break-all">{verify_url}</p>
          <hr style="border:none;border-top:1px solid #eee;margin:20px 0">
          <p style="font-size:12px;color:#999">{expire_text}</p>
          <p style="font-size:11px;color:#bbb;margin-top:16px">{tagline}<br>octileapp@googlegroups.com</p>
        </div>
        """
        result = sender.send_email(email, subject, body, is_html=True)
        if result.get("status") != "success":
            return JSONResponse({"detail": "Failed to send email"}, status_code=500)

        return {"status": "ok", "request_id": request_id}
    finally:
        session.close()


@octile_router.get("/auth/magic-link/verify")
def auth_magic_link_verify(token: str, uid: int):
    """Verify magic link token and return JWT. Redirects to app with token."""
    session = get_session()
    try:
        _err_style = 'style="background:#1a1a2e;color:#eee;font-family:sans-serif;text-align:center;padding:60px"'
        user = session.query(OctileUser).filter(OctileUser.id == uid).first()
        tok_hash = hashlib.sha256(token.encode()).hexdigest()

        # Look up magic link (include consumed ones for lang detection)
        magic_link_any = (
            session.query(OctileMagicLink)
            .filter(
                OctileMagicLink.user_id == uid,
                OctileMagicLink.token_hash == tok_hash,
            )
            .first()
        )

        # Determine language from magic link record (even if consumed/expired)
        _lang = (
            magic_link_any.lang if magic_link_any and magic_link_any.lang else "en"
        ).lower()
        _zh = _lang == "zh"

        _err_btn_text = "開啟 Octile" if _zh else "Open Octile"
        _err_btn = f'<a href="{OCTILE_SITE_URL}" style="display:inline-block;margin-top:20px;padding:12px 28px;background:#2ecc71;color:#fff;text-decoration:none;border-radius:8px;font-weight:700">{_err_btn_text}</a>'

        # Only unconsumed links are valid
        magic_link = (
            magic_link_any
            if (magic_link_any and magic_link_any.consumed_at is None)
            else None
        )

        if not user or not magic_link:
            _title = "連結無效" if _zh else "Link Invalid"
            _body = (
                "此登入連結已失效。<br>可能已被使用過。"
                if _zh
                else "This sign-in link is no longer valid.<br>It may have already been used."
            )
            _hint = (
                "請開啟 Octile 重新取得登入連結。"
                if _zh
                else "Please open Octile and request a new sign-in link."
            )
            return HTMLResponse(
                f'<body {_err_style}><h2 style="color:#e74c3c">{_title}</h2>'
                f"<p>{_body}</p><p>{_hint}</p>{_err_btn}</body>",
                status_code=400,
            )
        if magic_link.expires_at.replace(tzinfo=None) < datetime.now(
            timezone.utc
        ).replace(tzinfo=None):
            _title = "連結已過期" if _zh else "Link Expired"
            _body = (
                "此登入連結已過期（15 分鐘）。"
                if _zh
                else "This sign-in link has expired (15 minutes)."
            )
            _hint = (
                "請開啟 Octile 重新取得登入連結。"
                if _zh
                else "Please open Octile and request a new sign-in link."
            )
            return HTMLResponse(
                f'<body {_err_style}><h2 style="color:#f39c12">{_title}</h2>'
                f"<p>{_body}</p><p>{_hint}</p>{_err_btn}</body>",
                status_code=400,
            )

        # Mark verified and consume the magic link
        user.set_verified()
        user.last_login_at = datetime.now(timezone.utc)
        magic_link.consumed_at = datetime.now(timezone.utc)
        session.commit()

        # Backfill scores: link anonymous scores to this user
        _backfill_scores_for_user(session, user.id, user.browser_uuid or "")

        # Generate JWT and store on magic link for poll-based flow
        jwt_token = _create_octile_jwt(user.id, user.display_name or "", user.email)
        magic_link.jwt_token = jwt_token
        session.commit()

        # Redirect to app with token (works for both web and Android deep link)
        safe_name = (user.display_name or "").replace("'", "\\'")
        web_url = f"{OCTILE_SITE_URL}?auth_token={jwt_token}"

        # Localized strings for redirect page
        _t_title = "登入中…" if _zh else "Signing in..."
        _t_signed = "&#10003; 登入成功！" if _zh else "&#10003; Signed in!"
        _t_close = (
            "登入成功！你可以關閉此分頁。"
            if _zh
            else "Signed in! You can close this tab."
        )
        _t_redirect = "正在跳轉至 Octile…" if _zh else "Redirecting to Octile..."
        _t_manual = "手動開啟 Octile" if _zh else "Open Octile manually"
        _t_back = (
            "登入成功！請回到 Octile 繼續遊戲。"
            if _zh
            else "Signed in! Please return to Octile to continue."
        )

        html = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>{_t_title}</title>
        <script>
        (function() {{
          var webUrl = '{web_url}';
          // postMessage to opener (same-browser tab that opened this)
          try {{
            if (window.opener) {{
              window.opener.postMessage({{type:'octile-auth',token:'{jwt_token}',name:'{safe_name}'}}, '{OCTILE_SITE_URL.rstrip("/")}');
              document.getElementById('msg').textContent = '{_t_close}';
              setTimeout(function() {{ window.close(); }}, 1500);
              return;
            }}
          }} catch(e) {{}}
          // No opener: user clicked magic link from email client.
          // Show success message — they should return to the app/tab where they requested login.
          // The poll-based flow in the original tab will pick up the JWT automatically.
        }})();
        </script>
        </head><body style="background:#1a1a2e;color:#eee;font-family:sans-serif;text-align:center;padding:60px">
        <h2 style="color:#2ecc71">{_t_signed}</h2>
        <p id="msg">{_t_back}</p>
        <p style="margin-top:20px"><a href="{web_url}" style="color:#3498db">{_t_manual}</a></p>
        </body></html>"""
        return HTMLResponse(html)
    finally:
        session.close()


@octile_router.get("/auth/magic-link/status")
def auth_magic_link_status(id: str):
    """Poll magic link verification status (for PWA cross-browser flow)."""
    if not id:
        return JSONResponse({"detail": "Missing id"}, status_code=400)
    session = get_session()
    try:
        magic_link = (
            session.query(OctileMagicLink).filter(OctileMagicLink.id == id).first()
        )
        if not magic_link:
            return {"status": "expired"}

        # Check if consumed and JWT is ready
        if magic_link.consumed_at and magic_link.jwt_token:
            user = (
                session.query(OctileUser)
                .filter(OctileUser.id == magic_link.user_id)
                .first()
            )
            jwt_token = magic_link.jwt_token
            # Clear JWT after one read (one-time)
            magic_link.jwt_token = None
            session.commit()
            return {
                "status": "verified",
                "access_token": jwt_token,
                "display_name": (user.display_name or "") if user else "",
                "email": (user.email or "") if user else "",
            }

        # Check if expired
        if magic_link.expires_at.replace(tzinfo=None) < datetime.now(
            timezone.utc
        ).replace(tzinfo=None):
            return {"status": "expired"}

        return {"status": "pending"}
    finally:
        session.close()


@octile_router.post("/auth/register")
def auth_register(req: RegisterRequest, request: Request):
    """Register a new account. Sends OTP to email for verification."""
    req.browser_uuid = _get_player_uuid(request, req.browser_uuid)
    email = _normalize_email(req.email)
    if not email or "@" not in email or len(req.password) < 6:
        return JSONResponse(
            status_code=400,
            content={"detail": "Invalid email or password (min 6 chars)"},
        )

    if _check_otp_rate_limit(email):
        return JSONResponse(
            status_code=429, content={"detail": "Too many attempts, try again later"}
        )

    session = get_session()
    try:
        existing = session.query(OctileUser).filter(OctileUser.email == email).first()
        if existing and existing.is_verified_bool:
            # Check if this was a Google-created account (has picture or random password)
            if existing.picture:
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": "This email is linked to a Google account. Please use Google Sign-In, or login with Google first then set a password."
                    },
                )
            return JSONResponse(
                status_code=409, content={"detail": "Email already registered"}
            )

        otp = f"{secrets.randbelow(1000000):06d}"
        otp_expires = datetime.now(timezone.utc) + timedelta(minutes=10)
        pw_hash = _pw_hasher.hash(req.password)

        if existing and not existing.is_verified_bool:
            # Re-register: update pending account
            existing.password_hash = pw_hash
            existing.display_name = req.display_name.strip() or email.split("@")[0]
            existing.browser_uuid = req.browser_uuid
            existing.otp_code = otp
            existing.otp_expires_at = otp_expires
        else:
            user = OctileUser(
                email=email,
                password_hash=pw_hash,
                display_name=req.display_name.strip() or email.split("@")[0],
                browser_uuid=req.browser_uuid,
                otp_code=otp,
                otp_expires_at=otp_expires,
            )
            session.add(user)

        session.commit()
        _send_otp_email(email, otp, purpose="verify", lang=req.lang)
        return {"status": "pending", "message": "Verification code sent to your email"}
    finally:
        session.close()


@octile_router.post("/auth/verify")
def auth_verify(req: VerifyRequest):
    """Verify email with OTP code. Returns JWT on success."""
    email = _normalize_email(req.email)
    session = get_session()
    try:
        user = session.query(OctileUser).filter(OctileUser.email == email).first()
        if not user:
            return JSONResponse(
                status_code=404, content={"detail": "Account not found"}
            )
        if user.is_verified_bool:
            return JSONResponse(
                status_code=400, content={"detail": "Already verified, please login"}
            )
        if _check_otp_verify_limit(email):
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many attempts, try again later"},
            )
        if not user.otp_code or user.otp_code != req.otp_code.strip():
            _record_otp_verify_fail(email)
            return JSONResponse(
                status_code=400, content={"detail": "Invalid verification code"}
            )
        if user.otp_expires_at and user.otp_expires_at.replace(
            tzinfo=None
        ) < datetime.now(timezone.utc).replace(tzinfo=None):
            return JSONResponse(
                status_code=400,
                content={"detail": "Code expired, please register again"},
            )

        user.set_verified()
        user.otp_code = None
        user.otp_expires_at = None
        user.last_login_at = datetime.now(timezone.utc)
        session.commit()

        _backfill_scores_for_user(session, user.id, user.browser_uuid)

        token = _create_octile_jwt(user.id, user.display_name, user.email)
        return {
            "access_token": token,
            "user": {
                "id": user.id,
                "display_name": user.display_name,
                "email": user.email,
            },
        }
    finally:
        session.close()


@octile_router.post("/auth/login")
def auth_login(req: LoginRequest, request: Request):
    """Login with email and password. Returns JWT."""
    req.browser_uuid = _get_player_uuid(request, req.browser_uuid)
    email = _normalize_email(req.email)
    session = get_session()
    try:
        user = session.query(OctileUser).filter(OctileUser.email == email).first()
        if not user or not user.is_verified_bool:
            return JSONResponse(
                status_code=401, content={"detail": "Invalid email or password"}
            )
        if not _pw_hasher.verify(req.password, user.password_hash):
            return JSONResponse(
                status_code=401, content={"detail": "Invalid email or password"}
            )

        # Link browser_uuid if not already set
        browser_uuid = (req.browser_uuid or "").strip()
        if browser_uuid and not user.browser_uuid:
            user.browser_uuid = browser_uuid

        user.last_login_at = datetime.now(timezone.utc)
        session.commit()

        # Backfill anonymous scores from this device AND the stored device
        _backfill_scores_for_user(session, user.id, browser_uuid)
        if user.browser_uuid and user.browser_uuid != browser_uuid:
            _backfill_scores_for_user(session, user.id, user.browser_uuid)

        token = _create_octile_jwt(user.id, user.display_name, user.email)
        return {
            "access_token": token,
            "user": {
                "id": user.id,
                "display_name": user.display_name,
                "email": user.email,
            },
        }
    finally:
        session.close()


@octile_router.post("/auth/forgot-password")
def auth_forgot_password(req: ForgotPasswordRequest):
    """Send a password reset OTP to the email."""
    email = _normalize_email(req.email)

    if _check_otp_rate_limit(email):
        return JSONResponse(
            status_code=429, content={"detail": "Too many attempts, try again later"}
        )

    session = get_session()
    try:
        user = session.query(OctileUser).filter(OctileUser.email == email).first()
        if not user or not user.is_verified_bool:
            # Don't reveal whether email exists
            return {
                "status": "sent",
                "message": "If the email is registered, a reset code was sent",
            }

        otp = f"{secrets.randbelow(1000000):06d}"
        user.otp_code = otp
        user.otp_expires_at = datetime.now(timezone.utc) + timedelta(minutes=10)
        session.commit()

        _send_otp_email(email, otp, purpose="reset", lang=req.lang)
        return {
            "status": "sent",
            "message": "If the email is registered, a reset code was sent",
        }
    finally:
        session.close()


@octile_router.post("/auth/reset-password")
def auth_reset_password(req: ResetPasswordRequest):
    """Reset password with OTP code."""
    email = _normalize_email(req.email)
    if len(req.new_password) < 6:
        return JSONResponse(
            status_code=400,
            content={"detail": "Password must be at least 6 characters"},
        )

    session = get_session()
    try:
        user = session.query(OctileUser).filter(OctileUser.email == email).first()
        if not user or not user.is_verified_bool:
            return JSONResponse(
                status_code=404, content={"detail": "Account not found"}
            )
        if _check_otp_verify_limit(email):
            return JSONResponse(
                status_code=429,
                content={"detail": "Too many attempts, try again later"},
            )
        if not user.otp_code or user.otp_code != req.otp_code.strip():
            _record_otp_verify_fail(email)
            return JSONResponse(
                status_code=400, content={"detail": "Invalid reset code"}
            )
        if user.otp_expires_at and user.otp_expires_at.replace(
            tzinfo=None
        ) < datetime.now(timezone.utc).replace(tzinfo=None):
            return JSONResponse(
                status_code=400, content={"detail": "Code expired, request a new one"}
            )

        user.password_hash = _pw_hasher.hash(req.new_password)
        user.otp_code = None
        user.otp_expires_at = None
        session.commit()

        return {"status": "ok", "message": "Password reset successfully"}
    finally:
        session.close()


@octile_router.get("/auth/me")
def auth_me(user: dict = Depends(require_octile_auth)):
    """Get current authenticated user info. Auto-refreshes JWT if past halfway."""
    session = get_session()
    try:
        db_user = (
            session.query(OctileUser).filter(OctileUser.id == int(user["sub"])).first()
        )
        result = {
            "id": int(user["sub"]),
            "display_name": db_user.display_name if db_user else user["name"],
            "email": user["email"],
            "picture": db_user.picture if db_user else None,
        }
        cutoff, _ = _grandfather_dates()
        result["grandfather_eligible"] = bool(
            cutoff and db_user and db_user.created_at
            and db_user.created_at.replace(tzinfo=timezone.utc) < cutoff
        )
        # Auto-refresh: if token is past halfway (>182 days old), issue new one
        iat = user.get("iat")
        if iat:
            issued = (
                datetime.fromtimestamp(iat, tz=timezone.utc)
                if isinstance(iat, (int, float))
                else iat
            )
            age_days = (datetime.now(timezone.utc) - issued).days
            if age_days > OCTILE_JWT_EXPIRY_DAYS // 2:
                result["refreshed_token"] = _create_octile_jwt(
                    int(user["sub"]),
                    db_user.display_name if db_user else user.get("name", ""),
                    user.get("email", ""),
                )
        return result
    finally:
        session.close()


class GrandfatherClaimRequest(BaseModel):
    claim_key: str  # browser_uuid or email
    source: str = "self"

@octile_router.post("/grandfather/claim")
def grandfather_claim(req: GrandfatherClaimRequest):
    """Self-claim old-paid-player grant. No proof (honor system),
    capped at GRANDFATHER_CLAIM_CAP and closed after deadline."""
    cutoff, deadline = _grandfather_dates()
    if not cutoff:
        return {"status": "closed", "reason": "not_free_yet"}
    if datetime.now(timezone.utc) > deadline:
        return {"status": "closed", "reason": "deadline"}
    key = (req.claim_key or "").strip()[:200]
    if not key:
        return JSONResponse(status_code=400, content={"detail": "claim_key required"})
    session = get_session()
    try:
        existing = (
            session.query(OctileGrandfatherClaim)
            .filter(OctileGrandfatherClaim.claim_key == key)
            .first()
        )
        if existing:
            return {"status": "granted", "already": True}
        count = session.query(OctileGrandfatherClaim).count()
        if count >= GRANDFATHER_CLAIM_CAP:
            return {"status": "closed", "reason": "cap"}
        session.add(OctileGrandfatherClaim(claim_key=key, source=req.source[:20]))
        session.commit()
        return {"status": "granted", "already": False}
    finally:
        session.close()

class IapReceiptRequest(BaseModel):
    product_id: str
    purchase_token: str
    order_id: str = ""
    signed_data: str = ""
    signature: str = ""
    browser_uuid: str = ""

def _verify_play_signature(signed_data, signature_b64):
    # RSA PKCS#1 v1.5 + SHA1 verify against Play app public key.
    # Pure python, no extra deps. Returns parsed dict or None.
    import base64 as _b64
    pub = os.environ.get("OCTILE_PLAY_PUBLIC_KEY", "").strip()
    if not pub or not signed_data or not signature_b64:
        return None
    try:
        der = _b64.b64decode(pub)
        # Parse SubjectPublicKeyInfo: find BIT STRING, then RSAPublicKey SEQ of n, e
        def read_len(b, i):
            n = b[i]
            i += 1
            if n & 0x80:
                k = n & 0x7f
                n = int.from_bytes(b[i:i+k], 'big')
                i += k
            return n, i
        def read_tlv(b, i):
            tag = b[i]
            i += 1
            ln, i = read_len(b, i)
            return tag, b[i:i+ln], i + ln
        _, spki, _ = read_tlv(der, 0)
        _, _alg, pos = read_tlv(spki, 0)
        _, bitstr, _ = read_tlv(spki, pos)
        _, rsaseq, _ = read_tlv(bitstr[1:], 0)
        _, n_bytes, pos = read_tlv(rsaseq, 0)
        _, e_bytes, _ = read_tlv(rsaseq, pos)
        n = int.from_bytes(n_bytes, 'big')
        e = int.from_bytes(e_bytes, 'big')
        sig = int.from_bytes(_b64.b64decode(signature_b64), 'big')
        if sig >= n:
            return None
        em = pow(sig, e, n).to_bytes((n.bit_length() + 7) // 8, 'big')
        # Expected: 00 01 FF..FF 00 || DigestInfo(SHA1) || sha1(data)
        digest = hashlib.sha1(signed_data.encode()).digest()
        prefix = bytes.fromhex('3021300906052b0e03021a05000414')
        tail = prefix + digest
        if not em.startswith(b'\x00\x01') or not em.endswith(tail):
            return None
        pad = em[2:len(em)-len(tail)]
        if pad[-1:] != b'\x00' or set(pad[:-1]) != {0xff}:
            return None
        return json.loads(signed_data)
    except Exception:
        return None

@octile_router.post("/iap/receipt")
def iap_receipt(req: IapReceiptRequest):
    """Record an IAP purchase. Same token twice = already granted, no double diamonds."""
    if req.product_id not in IAP_PRODUCTS:
        return JSONResponse(status_code=400, content={"detail": "unknown product"})
    token = (req.purchase_token or "").strip()
    if not token:
        return JSONResponse(status_code=400, content={"detail": "purchase_token required"})
    data = _verify_play_signature(req.signed_data, req.signature)
    if (not data or data.get("productId") != req.product_id
            or data.get("purchaseToken") != token
            or data.get("packageName") != "com.octile.app"
            or data.get("purchaseState") != 0):
        logger.warning(
            "iap invalid receipt: verified=%s product=%s signed_product=%s "
            "token_match=%s package=%s state=%s",
            bool(data), req.product_id,
            data.get("productId") if data else None,
            bool(data) and data.get("purchaseToken") == token,
            data.get("packageName") if data else None,
            data.get("purchaseState") if data else None,
        )
        return JSONResponse(status_code=400, content={"detail": "invalid receipt"})
    session = get_session()
    try:
        existing = (
            session.query(OctilePurchase)
            .filter(OctilePurchase.purchase_token == token)
            .first()
        )
        if existing:
            return {"status": "already", "product_id": existing.product_id,
                    "diamonds": existing.diamonds}
        diamonds = IAP_PRODUCTS[req.product_id]
        session.add(OctilePurchase(
            purchase_token=token, product_id=req.product_id,
            order_id=req.order_id[:100], browser_uuid=req.browser_uuid[:100],
            diamonds=diamonds,
        ))
        session.commit()
        return {"status": "granted", "product_id": req.product_id, "diamonds": diamonds}
    finally:
        session.close()

# --- Account Deletion ---


@octile_router.delete("/auth/account")
def auth_delete_account(user: dict = Depends(require_octile_auth)):
    """Permanently delete the authenticated user's account and all associated data."""
    user_id = int(user["sub"])
    session = get_session()
    try:
        db_user = session.query(OctileUser).filter(OctileUser.id == user_id).first()
        if not db_user:
            return JSONResponse(
                status_code=404, content={"detail": "Account not found"}
            )

        # Delete all associated data in dependency order (single transaction)
        session.query(LeagueDailyExp).filter(LeagueDailyExp.user_id == user_id).delete()
        session.query(LeagueHistory).filter(LeagueHistory.user_id == user_id).delete()
        session.query(LeagueMember).filter(LeagueMember.user_id == user_id).delete()
        # Delete from both score tables (migration period)
        session.query(OctileScore).filter(OctileScore.user_id == user_id).delete()
        session.query(GameScore).filter(
            GameScore.game_id == "octile", GameScore.user_id == user_id
        ).delete()
        session.query(OctileProgress).filter(OctileProgress.user_id == user_id).delete()
        session.query(OctileMagicLink).filter(
            OctileMagicLink.user_id == user_id
        ).delete()
        session.delete(db_user)
        session.commit()
        return {"deleted": True}
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# --- Google OAuth: ID token verification (Android Credential Manager) ---


class GoogleVerifyRequest(BaseModel):
    id_token: str
    browser_uuid: Optional[str] = None


@octile_router.post("/auth/google/verify")
def auth_google_verify(req: GoogleVerifyRequest, request: Request):
    """Verify a Google ID token (from Android Credential Manager) and return a JWT."""
    req.browser_uuid = _get_player_uuid(request, req.browser_uuid)
    if not OCTILE_GOOGLE_CLIENT_ID:
        return JSONResponse(
            status_code=501, content={"detail": "Google OAuth not configured"}
        )

    try:
        from google.oauth2 import id_token as google_id_token
        from google.auth.transport import requests as google_requests

        idinfo = google_id_token.verify_oauth2_token(
            req.id_token, google_requests.Request(), OCTILE_GOOGLE_CLIENT_ID
        )
    except Exception as e:
        logging.getLogger("octile").warning(f"Google ID token verification failed: {e}")
        return JSONResponse(status_code=401, content={"detail": "Invalid ID token"})

    google_email = _normalize_email(idinfo.get("email", ""))
    google_name = idinfo.get("name", google_email.split("@")[0])
    google_picture = idinfo.get("picture", "")

    if not google_email:
        return JSONResponse(status_code=400, content={"detail": "No email in token"})

    browser_uuid = req.browser_uuid or ""
    session = get_session()
    try:
        user = (
            session.query(OctileUser).filter(OctileUser.email == google_email).first()
        )
        if not user:
            user = OctileUser(
                email=google_email,
                password_hash=_pw_hasher.hash(secrets.token_urlsafe(32)),
                display_name=google_name,
                picture=google_picture,
                browser_uuid=browser_uuid or None,
                verified_at=datetime.now(timezone.utc),
                is_verified=True,
            )
            session.add(user)
            session.commit()
            session.refresh(user)
        else:
            if not user.is_verified_bool:
                # Pre-verification attack prevention: reset password so
                # attacker who pre-registered can't use their password
                user.set_verified()
                user.password_hash = _pw_hasher.hash(secrets.token_urlsafe(32))
                user.display_name = google_name
            if browser_uuid and not user.browser_uuid:
                user.browser_uuid = browser_uuid
            if google_picture:
                user.picture = google_picture
            user.last_login_at = datetime.now(timezone.utc)
            session.commit()

        # Backfill anonymous scores from this device AND the stored device
        _backfill_scores_for_user(session, user.id, browser_uuid)
        if user.browser_uuid and user.browser_uuid != browser_uuid:
            _backfill_scores_for_user(session, user.id, user.browser_uuid)

        jwt_token = _create_octile_jwt(user.id, user.display_name, user.email)
    finally:
        session.close()

    return {
        "access_token": jwt_token,
        "display_name": user.display_name,
        "email": google_email,
        "picture": google_picture,
    }


# --- Google OAuth (server-side redirect flow) ---

# In-memory state tokens (short-lived, prevent CSRF)
_google_states: dict[str, float] = {}


@octile_router.get("/auth/google")
def auth_google_redirect(request: Request):
    """Redirect user to Google OAuth consent screen."""
    if not OCTILE_GOOGLE_CLIENT_ID or not OCTILE_GOOGLE_CLIENT_SECRET:
        return JSONResponse(
            status_code=501, content={"detail": "Google OAuth not configured"}
        )

    # Determine redirect URI: prefer env var, then worker URL, then auto-detect
    redirect_uri = OCTILE_GOOGLE_REDIRECT_URI
    if not redirect_uri:
        redirect_uri = OCTILE_WORKER_URL.rstrip("/") + "/auth/google/callback"
    if not redirect_uri or redirect_uri.endswith("/auth/google/callback") is False:
        redirect_uri = (
            str(request.base_url).rstrip("/") + "/octile/auth/google/callback"
        )

    # Detect source platform from query param (android or web)
    source = request.query_params.get("source", "web")
    return_url = request.query_params.get("return_url", "")
    browser_uuid = _get_player_uuid(
        request, request.query_params.get("browser_uuid", "")
    )

    # Generate state token
    state = secrets.token_urlsafe(32)
    _google_states[state] = _time.time()
    # Encode source, return_url, and browser_uuid in state
    state_with_source = state + "|" + source + "|" + return_url + "|" + browser_uuid

    # Clean old states (> 10 min)
    now = _time.time()
    expired = [k for k, v in _google_states.items() if now - v > 600]
    for k in expired:
        del _google_states[k]

    params = {
        "client_id": OCTILE_GOOGLE_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "offline",
        "state": state_with_source,
        "prompt": "select_account",
    }
    import urllib.parse

    google_url = (
        "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode(params)
    )
    return RedirectResponse(url=google_url)


@octile_router.get("/auth/google/callback")
def auth_google_callback(
    request: Request, code: str = "", state: str = "", error: str = ""
):
    """Handle Google OAuth callback: exchange code, create/find user, redirect with JWT."""
    import urllib.parse

    if error:
        return RedirectResponse(
            url=OCTILE_SITE_URL + "?auth_error=" + urllib.parse.quote(error)
        )

    if not code or not state:
        return RedirectResponse(url=OCTILE_SITE_URL + "?auth_error=missing_params")

    # Parse state (state_token:source:return_url:browser_uuid)
    parts = state.split("|", 3)
    state_token = parts[0]
    source = parts[1] if len(parts) > 1 else "web"
    return_url = parts[2] if len(parts) > 2 else ""
    browser_uuid = parts[3] if len(parts) > 3 else ""

    # Verify state token
    if state_token not in _google_states:
        err_url = return_url if return_url else OCTILE_SITE_URL
        return RedirectResponse(url=err_url + "?auth_error=invalid_state")
    del _google_states[state_token]

    # Determine redirect URI (must match the one used in /auth/google)
    redirect_uri = OCTILE_GOOGLE_REDIRECT_URI
    if not redirect_uri:
        redirect_uri = OCTILE_WORKER_URL.rstrip("/") + "/auth/google/callback"

    # Exchange authorization code for tokens
    import requests as http_requests

    try:
        token_resp = http_requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": OCTILE_GOOGLE_CLIENT_ID,
                "client_secret": OCTILE_GOOGLE_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=10,
        )
        if token_resp.status_code != 200:
            return RedirectResponse(
                url=OCTILE_SITE_URL + "?auth_error=token_exchange_failed"
            )
        tokens = token_resp.json()
    except Exception:
        return RedirectResponse(
            url=OCTILE_SITE_URL + "?auth_error=token_exchange_failed"
        )

    # Verify the ID token
    id_token_str = tokens.get("id_token", "")
    if not id_token_str:
        return RedirectResponse(url=OCTILE_SITE_URL + "?auth_error=no_id_token")

    try:
        from google.oauth2 import id_token as google_id_token
        from google.auth.transport import requests as google_requests

        idinfo = google_id_token.verify_oauth2_token(
            id_token_str, google_requests.Request(), OCTILE_GOOGLE_CLIENT_ID
        )
    except Exception:
        return RedirectResponse(url=OCTILE_SITE_URL + "?auth_error=invalid_id_token")

    google_email = _normalize_email(idinfo.get("email", ""))
    google_name = idinfo.get("name", google_email.split("@")[0])
    google_picture = idinfo.get("picture", "")

    if not google_email:
        return RedirectResponse(url=OCTILE_SITE_URL + "?auth_error=no_email")

    # Find or create OctileUser by email
    session = get_session()
    try:
        user = (
            session.query(OctileUser).filter(OctileUser.email == google_email).first()
        )
        if not user:
            # Auto-create verified account (Google already verified email)
            user = OctileUser(
                email=google_email,
                password_hash=_pw_hasher.hash(
                    secrets.token_urlsafe(32)
                ),  # random password
                display_name=google_name,
                picture=google_picture,
                browser_uuid=browser_uuid or None,
                verified_at=datetime.now(timezone.utc),
                is_verified=True,
            )
            session.add(user)
            session.commit()
            session.refresh(user)
        else:
            if not user.is_verified_bool:
                # Pre-verification attack prevention: reset password
                user.set_verified()
                user.password_hash = _pw_hasher.hash(secrets.token_urlsafe(32))
                user.display_name = google_name
            # Link browser_uuid if not already set
            if browser_uuid and not user.browser_uuid:
                user.browser_uuid = browser_uuid

        # Always update picture from Google (may change)
        if google_picture:
            user.picture = google_picture
        user.last_login_at = datetime.now(timezone.utc)
        session.commit()

        # Backfill anonymous scores from this device AND the stored device
        _backfill_scores_for_user(session, user.id, browser_uuid)
        if user.browser_uuid and user.browser_uuid != browser_uuid:
            _backfill_scores_for_user(session, user.id, user.browser_uuid)

        jwt_token = _create_octile_jwt(user.id, user.display_name, user.email)
    finally:
        session.close()

    # Redirect based on source
    encoded_name = urllib.parse.quote(google_name)
    if source == "android":
        # HTML+JS redirect: Chrome blocks server-side 307 to custom schemes
        deep_link = f"octile://auth?token={jwt_token}&name={encoded_name}"
        html = f"""<!DOCTYPE html><html><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Signing in…</title>
<style>body{{font-family:system-ui;display:flex;justify-content:center;align-items:center;height:100vh;margin:0;background:#1a1a2e;color:#fff;text-align:center}}
a{{color:#3498db;font-size:18px}}</style></head><body>
<div><p>Signing you in…</p><p><a href="{deep_link}">Tap here if the app doesn't open</a></p></div>
<script>location.replace("{deep_link}");</script></body></html>"""
        return HTMLResponse(content=html)
    else:
        # Web: redirect to return_url if provided, otherwise default site URL
        site_url = return_url if return_url else OCTILE_SITE_URL
        return RedirectResponse(
            url=f"{site_url}?auth_token={jwt_token}&auth_name={encoded_name}"
        )


# ---------------------------------------------------------------------------
# Progress sync endpoints
# ---------------------------------------------------------------------------


class SyncPushRequest(BaseModel):
    browser_uuid: Optional[str] = None
    level_easy: int = 0
    level_medium: int = 0
    level_hard: int = 0
    level_hell: int = 0
    exp: int = 0
    diamonds: int = 0
    chapters_completed: int = 0
    achievements: list = []
    streak_count: int = 0
    streak_last_date: Optional[str] = None
    months: list = []
    total_solved: int = 0
    total_time: float = 0
    grades_s: int = 0
    grades_a: int = 0
    grades_b: int = 0
    daily_tasks_date: Optional[str] = None
    daily_tasks_claimed: list = []
    daily_tasks_bonus_claimed: bool = False
    unlocked_themes: list = []
    solved_set: list = []
    best_times: dict = {}


def _merge_json_lists(server_json: str, client_list: list) -> str:
    """Union two JSON-encoded lists, return as JSON string."""
    import json

    try:
        server_list = json.loads(server_json or "[]")
    except (json.JSONDecodeError, TypeError):
        server_list = []
    merged = sorted(
        (x for x in set(server_list) | set(client_list) if x is not None),
        key=lambda x: str(x),
    )
    return json.dumps(merged)


@octile_router.post("/sync/push")
def sync_push(
    req: SyncPushRequest, request: Request, user: dict = Depends(require_octile_auth)
):
    """Push local progress to server. Merges with MAX strategy."""
    req.browser_uuid = _get_player_uuid(request, req.browser_uuid)
    user_id = int(user["sub"])
    session = get_session()
    try:
        prog = (
            session.query(OctileProgress)
            .filter(OctileProgress.user_id == user_id)
            .first()
        )
        if not prog:
            prog = OctileProgress(user_id=user_id)
            session.add(prog)

        # Link browser_uuid if provided
        if req.browser_uuid:
            prog.browser_uuid = req.browser_uuid

        # MAX for numeric fields
        prog.level_easy = max(prog.level_easy or 0, req.level_easy)
        prog.level_medium = max(prog.level_medium or 0, req.level_medium)
        prog.level_hard = max(prog.level_hard or 0, req.level_hard)
        prog.level_hell = max(prog.level_hell or 0, req.level_hell)
        prog.exp = max(prog.exp or 0, req.exp)
        prog.diamonds = req.diamonds
        prog.chapters_completed = max(
            prog.chapters_completed or 0, req.chapters_completed
        )
        prog.total_solved = max(prog.total_solved or 0, req.total_solved)
        prog.total_time = max(prog.total_time or 0, req.total_time)
        prog.grades_s = max(prog.grades_s or 0, req.grades_s)
        prog.grades_a = max(prog.grades_a or 0, req.grades_a)
        prog.grades_b = max(prog.grades_b or 0, req.grades_b)

        # Union for list fields
        prog.achievements = _merge_json_lists(prog.achievements, req.achievements)
        prog.months = _merge_json_lists(prog.months, req.months)

        # Streak: keep higher count or more recent date
        if req.streak_count > (prog.streak_count or 0) or (
            req.streak_count == (prog.streak_count or 0)
            and (req.streak_last_date or "") >= (prog.streak_last_date or "")
        ):
            prog.streak_count = req.streak_count
            prog.streak_last_date = req.streak_last_date

        # Daily tasks: if client date is newer or same, merge claimed lists
        if req.daily_tasks_date and (
            req.daily_tasks_date >= (prog.daily_tasks_date or "")
        ):
            prog.daily_tasks_date = req.daily_tasks_date
            prog.daily_tasks_claimed = _merge_json_lists(
                prog.daily_tasks_claimed or "[]", req.daily_tasks_claimed
            )
            prog.daily_tasks_bonus_claimed = max(
                prog.daily_tasks_bonus_claimed or 0,
                1 if req.daily_tasks_bonus_claimed else 0,
            )

        # Unlocked themes: union
        prog.unlocked_themes = _merge_json_lists(
            prog.unlocked_themes or "[]", req.unlocked_themes
        )
        # Solved set: union
        prog.solved_set = _merge_json_lists(prog.solved_set or "[]", req.solved_set)
        # Best times: per-puzzle MIN (keep faster time)
        try:
            server_best = json.loads(prog.best_times or "{}")
        except Exception:
            server_best = {}
        for k, v in (req.best_times or {}).items():
            sk = str(k)
            if sk not in server_best or v < server_best[sk]:
                server_best[sk] = v
        prog.best_times = json.dumps(server_best)

        prog.updated_at = datetime.now(timezone.utc)
        session.commit()

        # Backfill anonymous scores from this device
        if req.browser_uuid:
            _backfill_scores_for_user(session, user_id, req.browser_uuid)

        return {"status": "ok"}
    finally:
        session.close()


@octile_router.get("/sync/pull")
def sync_pull(user: dict = Depends(require_octile_auth)):
    """Pull server progress to client."""
    import json

    user_id = int(user["sub"])
    session = get_session()
    try:
        prog = (
            session.query(OctileProgress)
            .filter(OctileProgress.user_id == user_id)
            .first()
        )
        if not prog:
            return {"status": "empty"}

        # Compute authoritative EXP from score records
        # (diamonds: client ledger snapshot in progress, score rows no longer issue)
        score_totals = (
            session.query(
                func.sum(GameScore.exp).label("total_exp"),
            )
            .filter(
                GameScore.game_id == "octile",
                GameScore.user_id == user_id,
                GameScore.flagged == 0,
            )
            .first()
        )
        score_exp = (score_totals.total_exp or 0) if score_totals else 0

        return {
            "status": "ok",
            "score_exp": score_exp,
            "progress": {
                "level_easy": prog.level_easy or 0,
                "level_medium": prog.level_medium or 0,
                "level_hard": prog.level_hard or 0,
                "level_hell": prog.level_hell or 0,
                "exp": prog.exp or 0,
                "diamonds": prog.diamonds or 0,
                "chapters_completed": prog.chapters_completed or 0,
                "achievements": json.loads(prog.achievements or "[]"),
                "streak_count": prog.streak_count or 0,
                "streak_last_date": prog.streak_last_date,
                "months": json.loads(prog.months or "[]"),
                "total_solved": prog.total_solved or 0,
                "total_time": prog.total_time or 0,
                "grades_s": prog.grades_s or 0,
                "grades_a": prog.grades_a or 0,
                "grades_b": prog.grades_b or 0,
                "daily_tasks_date": prog.daily_tasks_date,
                "daily_tasks_claimed": json.loads(prog.daily_tasks_claimed or "[]"),
                "daily_tasks_bonus_claimed": bool(prog.daily_tasks_bonus_claimed),
                "unlocked_themes": json.loads(prog.unlocked_themes or "[]"),
                "solved_set": json.loads(prog.solved_set or "[]"),
                "best_times": json.loads(prog.best_times or "{}"),
            },
        }
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Player stats + ELO endpoints
# ---------------------------------------------------------------------------


@octile_router.get("/player/{uuid}/stats")
def get_player_stats(uuid: str):
    """Get aggregated stats for a player from server-side score data."""
    session = get_session()
    try:
        # Define puzzle_number extraction
        puzzle_expr = cast(
            func.json_extract(GameScore.game_data, "$.puzzle_number"), Integer
        )

        # Overall stats from game_scores
        overall = (
            session.query(
                func.sum(GameScore.exp).label("total_exp"),
                func.sum(GameScore.diamonds).label("total_diamonds"),
                func.count(func.distinct(puzzle_expr)).label("puzzles_solved"),
                func.avg(GameScore.time_seconds).label("avg_time"),
                func.count(GameScore.id).label("total_solves"),
            )
            .filter(
                GameScore.game_id == "octile",
                GameScore.browser_uuid == uuid,
                GameScore.flagged == 0,
            )
            .first()
        )

        if not overall or not overall.total_solves:
            return {"status": "empty"}

        # Per-difficulty breakdown
        by_diff_rows = (
            session.query(GameScore)
            .filter(
                GameScore.game_id == "octile",
                GameScore.browser_uuid == uuid,
                GameScore.flagged == 0,
            )
            .all()
        )

        by_difficulty = {}
        for gs in by_diff_rows:
            # Extract puzzle_number from game_data (defensive parsing)
            game_data = (
                json.loads(gs.game_data)
                if isinstance(gs.game_data, str)
                else (gs.game_data or {})
            )
            pn = game_data.get("puzzle_number", 0)
            rt = gs.time_seconds or 0
            xp = gs.exp or 0

            try:
                d = get_puzzle_difficulty(pn)
            except Exception:
                continue
            label = DIFFICULTY_LABELS.get(d, "unknown")
            if label not in by_difficulty:
                by_difficulty[label] = {"count": 0, "total_time": 0.0, "total_exp": 0}
            by_difficulty[label]["count"] += 1
            by_difficulty[label]["total_time"] += rt
            by_difficulty[label]["total_exp"] += xp

        for label, stats in by_difficulty.items():
            stats["avg_time"] = (
                round(stats["total_time"] / stats["count"], 1) if stats["count"] else 0
            )
            del stats["total_time"]

        # Grade distribution (computed from scores)
        grades = {"S": 0, "A": 0, "B": 0}
        for gs in by_diff_rows:
            game_data = (
                json.loads(gs.game_data)
                if isinstance(gs.game_data, str)
                else (gs.game_data or {})
            )
            pn = game_data.get("puzzle_number", 0)
            rt = gs.time_seconds or 0

            try:
                d = get_puzzle_difficulty(pn)
            except Exception:
                continue
            g = calc_skill_grade(d, rt)
            grades[g] += 1

        # ELO
        elo = calc_elo_for_player(session, uuid)

        return {
            "status": "ok",
            "total_exp": overall.total_exp or 0,
            "total_diamonds": overall.total_diamonds or 0,
            "puzzles_solved": overall.puzzles_solved or 0,
            "avg_time": round(overall.avg_time, 1) if overall.avg_time else 0,
            "by_difficulty": by_difficulty,
            "grade_distribution": grades,
            "elo": elo,
        }
    finally:
        session.close()


@octile_router.get("/player/{uuid}/elo")
def get_player_elo(uuid: str):
    """Get ELO rating for a player."""
    session = get_session()
    try:
        count = (
            session.query(func.count(OctileScore.id))
            .filter(OctileScore.browser_uuid == uuid, OctileScore.flagged == 0)
            .scalar()
        )
        if not count:
            return {"elo": ELO_INITIAL, "solves": 0}
        elo = calc_elo_for_player(session, uuid)
        return {"elo": elo, "solves": count}
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Analytics — user-agent parsing and distribution endpoint
# ---------------------------------------------------------------------------


def _parse_ua(ua: str) -> dict:
    """Parse a user-agent string into platform, os, and browser."""
    if not ua:
        return {"platform": "Unknown", "os": "Unknown", "browser": "Unknown"}

    # OS detection
    if "Android" in ua:
        m = _re.search(r"Android\s*([\d.]+)", ua)
        os_name = "Android " + m.group(1) if m else "Android"
        platform = "Android"
    elif "iPhone" in ua or "iPad" in ua:
        m = _re.search(r"OS\s+([\d_]+)", ua)
        ver = m.group(1).replace("_", ".") if m else ""
        os_name = "iOS " + ver if ver else "iOS"
        platform = "iOS"
    elif "Windows" in ua:
        m = _re.search(r"Windows NT\s*([\d.]+)", ua)
        nt_map = {"10.0": "10/11", "6.3": "8.1", "6.2": "8", "6.1": "7"}
        ver = nt_map.get(m.group(1), m.group(1)) if m else ""
        os_name = "Windows " + ver if ver else "Windows"
        platform = "Desktop"
    elif "Macintosh" in ua or "Mac OS X" in ua:
        m = _re.search(r"Mac OS X\s+([\d_.]+)", ua)
        ver = m.group(1).replace("_", ".") if m else ""
        os_name = "macOS " + ver if ver else "macOS"
        platform = "Desktop"
    elif "Linux" in ua:
        os_name = "Linux"
        platform = "Desktop"
    elif "CrOS" in ua:
        os_name = "ChromeOS"
        platform = "Desktop"
    else:
        os_name = "Unknown"
        platform = "Unknown"

    # Browser detection (order matters)
    if "OctileAndroid" in ua or "OctileApp" in ua:
        browser = "Octile App"
        platform = "Android"
    elif "Edg/" in ua:
        m = _re.search(r"Edg/([\d.]+)", ua)
        browser = "Edge " + m.group(1).split(".")[0] if m else "Edge"
    elif "OPR/" in ua or "Opera" in ua:
        browser = "Opera"
    elif "Firefox/" in ua:
        m = _re.search(r"Firefox/([\d.]+)", ua)
        browser = "Firefox " + m.group(1).split(".")[0] if m else "Firefox"
    elif "CriOS/" in ua:
        browser = "Chrome (iOS)"
    elif "Chrome/" in ua:
        m = _re.search(r"Chrome/([\d.]+)", ua)
        browser = "Chrome " + m.group(1).split(".")[0] if m else "Chrome"
    elif "Safari/" in ua and "Version/" in ua:
        m = _re.search(r"Version/([\d.]+)", ua)
        browser = "Safari " + m.group(1).split(".")[0] if m else "Safari"
    elif "Safari/" in ua:
        browser = "Safari"
    else:
        browser = "Other"

    return {"platform": platform, "os": os_name, "browser": browser}


@octile_router.get("/analytics/games")
def get_available_games():
    """Return list of distinct game_ids in database."""
    session = get_session()
    try:
        games = (
            session.query(
                GameScore.game_id, func.count(GameScore.id).label("score_count")
            )
            .filter(GameScore.game_id.isnot(None), GameScore.game_id != "")
            .group_by(GameScore.game_id)
            .order_by(GameScore.game_id.asc())
            .all()
        )
        return {
            "games": [
                {"game_id": g.game_id, "score_count": g.score_count} for g in games
            ]
        }
    finally:
        session.close()


@octile_router.get("/analytics")
def get_analytics(game_id: Optional[str] = None):
    """Return user distribution by platform, OS, and browser.

    Args:
        game_id: Filter by game (e.g., 'octile', 'sudoku').
                 If None or 'all', aggregate across all games.
    """
    session = get_session()
    try:
        # Normalize game_id (strip whitespace, lowercase 'ALL')
        if game_id:
            game_id = game_id.strip()
            if game_id.upper() == "ALL":
                game_id = "all"

        # Build base query with optional game_id filter
        base_filter = []
        if game_id and game_id != "all":
            base_filter.append(GameScore.game_id == game_id)

        # User agent subquery (limit to recent 90 days to prevent large result sets)
        # Use two-stage query to avoid SQLite GROUP BY non-determinism
        cutoff_date = datetime.now(timezone.utc) - timedelta(days=90)
        subq_filters = base_filter + [
            GameScore.user_agent.isnot(None),
            GameScore.user_agent != "",
            GameScore.created_at >= cutoff_date,
        ]

        # Stage 1: Get last_seen for each player
        last_seen_subq = (
            session.query(
                GameScore.browser_uuid.label("uuid"),
                func.max(GameScore.created_at).label("last_seen"),
            )
            .filter(*subq_filters)
            .group_by(GameScore.browser_uuid)
        ).subquery()

        # Stage 2: Correlated subquery to find max(id) for tie-breaking
        # (When multiple scores have same timestamp, pick the one with highest id)
        max_id_subq = (
            select(func.max(GameScore.id))
            .where(
                and_(
                    GameScore.browser_uuid == last_seen_subq.c.uuid,
                    GameScore.created_at == last_seen_subq.c.last_seen,
                )
            )
            .correlate(last_seen_subq)
            .scalar_subquery()
        )

        # Stage 3: Join to get actual row data from last_seen timestamp
        # Filter by max_id ensures exactly one row per uuid (no SQLite DISTINCT ON issue)
        subq = (
            session.query(
                GameScore.browser_uuid,
                GameScore.user_agent,
                GameScore.country,
                GameScore.city,
                GameScore.platform,
                GameScore.ota_version,
                GameScore.game_data,
                last_seen_subq.c.last_seen,
            )
            .join(
                last_seen_subq,
                and_(
                    GameScore.browser_uuid == last_seen_subq.c.uuid,
                    GameScore.created_at
                    == last_seen_subq.c.last_seen,  # More precise join
                ),
            )
            .filter(GameScore.id == max_id_subq)  # Tie-breaker for same timestamp
            .all()
        )

        platform_counts = {}
        os_counts = {}
        browser_counts = {}
        country_counts = {}
        city_counts = {}
        reported_counts = {}
        ota_counts = {}
        players = []

        for row in subq:
            parsed = _parse_ua(row.user_agent)
            p, o, b = parsed["platform"], parsed["os"], parsed["browser"]
            platform_counts[p] = platform_counts.get(p, 0) + 1
            os_counts[o] = os_counts.get(o, 0) + 1
            browser_counts[b] = browser_counts.get(b, 0) + 1

            # Aggregate geo data
            country = row.country or "Unknown"
            city = row.city or "Unknown"
            country_counts[country] = country_counts.get(country, 0) + 1
            city_counts[city] = city_counts.get(city, 0) + 1

            gd = row.game_data
            if isinstance(gd, str):
                try:
                    gd = json.loads(gd)
                except Exception:
                    gd = {}
            if not isinstance(gd, dict):
                gd = {}
            app_v = gd.get("app_version_code")
            # ota/app version present = new client actually reported;
            # otherwise platform column is the legacy default, not truth
            reported = row.platform or "unknown"
            if row.ota_version is None and app_v is None:
                reported = reported + " (legacy?)"
            reported_counts[reported] = reported_counts.get(reported, 0) + 1
            ota_key = str(row.ota_version) if row.ota_version is not None else "none"
            ota_counts[ota_key] = ota_counts.get(ota_key, 0) + 1

            players.append(
                {
                    "reported_platform": reported,
                    "ota_version": row.ota_version,
                    "app_version_code": app_v,
                    "uuid": row.browser_uuid[:8] + "…",
                    "platform": p,
                    "os": o,
                    "browser": b,
                    "country": row.country or "",
                    "city": row.city or "",
                    "last_seen": row.last_seen.isoformat() if row.last_seen else "",
                    "ua": row.user_agent[:120] if row.user_agent else "",
                }
            )

        # Sort by count descending
        def _sorted(d):
            return sorted(d.items(), key=lambda x: -x[1])

        # Total unique players (including those without UA) from game_scores
        total_query = session.query(func.count(func.distinct(GameScore.browser_uuid)))
        if base_filter:
            total_query = total_query.filter(*base_filter)
        total_players = total_query.scalar()

        total_scores_query = session.query(func.count(GameScore.id))
        if base_filter:
            total_scores_query = total_scores_query.filter(*base_filter)
        total_scores = total_scores_query.scalar()

        # Abandon funnel from telemetry events (exclude test ids <=11803)
        abandon = {}
        ev_rows = (
            session.query(GameScore.game_data)
            .filter(GameScore.game_id == "game_octile", GameScore.id > 11803)
            .all()
        )
        for (gd,) in ev_rows:
            if isinstance(gd, str):
                try:
                    gd = json.loads(gd)
                except Exception:
                    continue
            if not isinstance(gd, dict):
                continue
            props = gd.get("event_props") or {}
            key = (props.get("level") or "?", props.get("slot"))
            bucket = abandon.setdefault(key, {"starts": 0, "abandons": 0})
            if gd.get("event_name") == "level_start":
                bucket["starts"] += 1
            elif gd.get("event_name") == "level_abandon":
                bucket["abandons"] += 1
        abandon_list = [
            {"level": lv, "slot": slot, **v,
             "rate": round(v["abandons"] / v["starts"] * 100, 1) if v["starts"] else None}
            for (lv, slot), v in sorted(abandon.items(), key=lambda kv: (str(kv[0][0]), kv[0][1] or 0))
        ]

        return {
            "reported_platform": _sorted(reported_counts),
            "ota_version": _sorted(ota_counts),
            "abandon": abandon_list,
            "game_id": game_id or "all",
            "total_players": total_players,
            "total_scores": total_scores,
            "players_with_ua": len(subq),
            "platform": _sorted(platform_counts),
            "os": _sorted(os_counts),
            "browser": _sorted(browser_counts),
            "country": _sorted(country_counts),
            "city": _sorted(city_counts),
            "players": sorted(players, key=lambda x: x["last_seen"], reverse=True),
        }
    finally:
        session.close()


@octile_router.get("/analytics/dashboard")
def analytics_dashboard():
    """Serve the analytics dashboard HTML."""
    import pathlib

    html_path = pathlib.Path(__file__).parent / "octile_analytics.html"
    if not html_path.exists():
        return HTMLResponse("<h1>Dashboard not found</h1>", status_code=404)
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# League endpoints
# ---------------------------------------------------------------------------

_TEAM_NAME_GEMS = [
    "Diamond",
    "Topaz",
    "Citrine",
    "Garnet",
    "Opal",
    "Pearl",
    "Jade",
    "Onyx",
    "Quartz",
    "Agate",
    "Zircon",
    "Beryl",
    "Coral",
    "Jasper",
    "Lapis",
    "Pyrite",
    "Malachite",
    "Turquoise",
    "Peridot",
    "Tanzanite",
]
_TEAM_NAME_ANIMALS = [
    "Wolves",
    "Eagles",
    "Panthers",
    "Hawks",
    "Foxes",
    "Dragons",
    "Tigers",
    "Bears",
    "Falcons",
    "Lions",
    "Owls",
    "Phoenix",
    "Cobras",
    "Stags",
    "Ravens",
    "Vipers",
    "Lynx",
    "Sharks",
]


def _gen_team_name():
    import random

    return random.choice(_TEAM_NAME_GEMS) + " " + random.choice(_TEAM_NAME_ANIMALS)


def _league_assign_team(session, user_id, tier):
    """Assign user to a team for the current month. Creates a new team if needed."""
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    team_size = LEAGUE_TIERS.get(tier, LEAGUE_TIERS[0])["team_size"]

    # Find a team with open slots
    teams = (
        session.query(LeagueTeam)
        .filter(LeagueTeam.tier == tier, LeagueTeam.month == current_month)
        .all()
    )
    for team in teams:
        member_count = (
            session.query(func.count(LeagueMember.user_id))
            .filter(LeagueMember.team_id == team.id)
            .scalar()
        )
        if member_count < team_size:
            return team.id

    # No open team — create new one
    new_team = LeagueTeam(tier=tier, month=current_month, team_name=_gen_team_name())
    session.add(new_team)
    session.flush()
    return new_team.id


@octile_router.post("/league/join")
def league_join(user: dict = Depends(require_octile_auth)):
    user_id = int(user["sub"])
    session = get_session()
    try:
        existing = (
            session.query(LeagueMember).filter(LeagueMember.user_id == user_id).first()
        )
        if existing:
            tier_info = LEAGUE_TIERS.get(existing.tier, LEAGUE_TIERS[0])
            return {
                "status": "already_joined",
                "tier": existing.tier,
                "tier_name": tier_info["name_en"],
                "team_id": existing.team_id,
            }

        member = LeagueMember(user_id=user_id, tier=0)
        session.add(member)
        session.flush()
        team_id = _league_assign_team(session, user_id, 0)
        member.team_id = team_id
        session.add(
            LeagueHistory(
                user_id=user_id,
                event="join",
                to_tier=0,
                date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            )
        )
        session.commit()
        return {
            "status": "ok",
            "tier": 0,
            "tier_name": "Bronze",
            "team_id": team_id,
        }
    finally:
        session.close()


@octile_router.get("/league/my-team")
def league_my_team(user: dict = Depends(require_octile_auth)):
    user_id = int(user["sub"])
    session = get_session()
    try:
        member = (
            session.query(LeagueMember).filter(LeagueMember.user_id == user_id).first()
        )
        if not member:
            return {"status": "not_joined"}
        if not member.team_id:
            return {"status": "no_team"}

        tier_info = LEAGUE_TIERS.get(member.tier, LEAGUE_TIERS[0])

        # Get all team members
        teammates = (
            session.query(LeagueMember)
            .filter(LeagueMember.team_id == member.team_id)
            .all()
        )

        # Look up display names and pictures
        user_ids = [m.user_id for m in teammates]
        users = session.query(OctileUser).filter(OctileUser.id.in_(user_ids)).all()
        user_map = {u.id: u for u in users}

        # Build member list sorted by today_exp descending
        members_data = []
        for m in teammates:
            u = user_map.get(m.user_id)
            members_data.append(
                {
                    "user_id": m.user_id,
                    "display_name": u.display_name if u else None,
                    "picture": u.picture if u else None,
                    "exp_today": m.today_exp or 0,
                    "inactive_days": m.inactive_days or 0,
                }
            )
        members_data.sort(key=lambda x: x["exp_today"], reverse=True)
        for i, m in enumerate(members_data):
            m["position"] = i + 1

        # My position
        my_pos = next(
            (m["position"] for m in members_data if m["user_id"] == user_id), 0
        )

        # Team info
        team = session.query(LeagueTeam).filter(LeagueTeam.id == member.team_id).first()

        return {
            "status": "ok",
            "tier": member.tier,
            "tier_name": tier_info["name_en"],
            "tier_name_zh": tier_info["name_zh"],
            "tier_color": tier_info["color"],
            "team_id": member.team_id,
            "team_name": team.team_name if team else "",
            "month": team.month if team else "",
            "my_position": my_pos,
            "my_exp_today": member.today_exp or 0,
            "promo_streak": member.promo_streak or 0,
            "demote_streak": member.demote_streak or 0,
            "active_count": sum(
                1 for m in members_data if (m.get("inactive_days") or 0) < 2
            ),
            "min_active": LEAGUE_MIN_ACTIVE_FOR_EVAL,
            "min_exp_for_promo": LEAGUE_MIN_EXP_FOR_PROMO,
            "members": members_data,
        }
    finally:
        session.close()


@octile_router.get("/league/history")
def league_history(user: dict = Depends(require_octile_auth)):
    user_id = int(user["sub"])
    session = get_session()
    try:
        events = (
            session.query(LeagueHistory)
            .filter(LeagueHistory.user_id == user_id)
            .order_by(LeagueHistory.created_at.desc())
            .limit(30)
            .all()
        )
        return {
            "status": "ok",
            "events": [
                {
                    "event": e.event,
                    "from_tier": e.from_tier,
                    "to_tier": e.to_tier,
                    "from_name": LEAGUE_TIERS.get(e.from_tier, {}).get("name_en")
                    if e.from_tier is not None
                    else None,
                    "to_name": LEAGUE_TIERS.get(e.to_tier, {}).get("name_en")
                    if e.to_tier is not None
                    else None,
                    "date": e.date,
                }
                for e in events
            ],
        }
    finally:
        session.close()


# ---------------------------------------------------------------------------
# League daily scheduler
# ---------------------------------------------------------------------------


def league_daily_evaluation():
    """Run daily at ~00:05 UTC: snapshot EXP, evaluate promotion/demotion, reset."""
    session = get_session()
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        all_members = (
            session.query(LeagueMember).filter(LeagueMember.team_id.isnot(None)).all()
        )

        # 1. Snapshot today_exp and track inactive
        for m in all_members:
            # Snapshot to history table
            existing = (
                session.query(LeagueDailyExp)
                .filter(
                    LeagueDailyExp.user_id == m.user_id, LeagueDailyExp.date == today
                )
                .first()
            )
            if not existing:
                session.add(
                    LeagueDailyExp(
                        user_id=m.user_id,
                        team_id=m.team_id,
                        date=today,
                        exp=m.today_exp or 0,
                    )
                )

            # Inactive tracking
            if (m.today_exp or 0) == 0:
                m.inactive_days = (m.inactive_days or 0) + 1
            else:
                m.inactive_days = 0

        # 2. Evaluate per team
        members_by_team = defaultdict(list)
        for m in all_members:
            if m.team_id:
                members_by_team[m.team_id].append(m)

        for team_id, members in members_by_team.items():
            # Filter active members for ranking
            active = [m for m in members if (m.inactive_days or 0) < 2]
            active.sort(key=lambda m: m.today_exp or 0, reverse=True)

            # Skip evaluation if not enough active members (cold-start protection)
            if len(active) < LEAGUE_MIN_ACTIVE_FOR_EVAL:
                for m in active:
                    m.last_eval_date = today
                continue

            for rank, m in enumerate(active):
                if m.last_eval_date == today:
                    continue

                # Anti-cheat
                if (m.today_exp or 0) > LEAGUE_DAILY_EXP_CAP:
                    m.last_eval_date = today
                    continue

                # Safety zone: top N for promotion
                # Must also meet minimum EXP threshold to prevent idle promotion
                if (
                    rank < LEAGUE_PROMO_TOP_N
                    and (m.today_exp or 0) >= LEAGUE_MIN_EXP_FOR_PROMO
                ):
                    m.promo_streak = (m.promo_streak or 0) + 1
                    m.demote_streak = 0
                # Last place for demotion
                elif rank == len(active) - 1:
                    m.demote_streak = (m.demote_streak or 0) + 1
                    m.promo_streak = 0
                else:
                    m.promo_streak = 0
                    m.demote_streak = 0

                m.last_eval_date = today

                # Promote?
                if (m.promo_streak or 0) >= LEAGUE_PROMO_DAYS and m.tier < 7:
                    old_tier = m.tier
                    m.tier += 1
                    m.promo_streak = 0
                    session.add(
                        LeagueHistory(
                            user_id=m.user_id,
                            event="promote",
                            from_tier=old_tier,
                            to_tier=m.tier,
                            date=today,
                        )
                    )

                # Demote?
                if (m.demote_streak or 0) >= LEAGUE_DEMOTE_DAYS and m.tier > 0:
                    old_tier = m.tier
                    m.tier -= 1
                    m.demote_streak = 0
                    session.add(
                        LeagueHistory(
                            user_id=m.user_id,
                            event="demote",
                            from_tier=old_tier,
                            to_tier=m.tier,
                            date=today,
                        )
                    )

            # Reset inactive members' streaks
            for m in members:
                if (m.inactive_days or 0) >= 2 and m.last_eval_date != today:
                    m.promo_streak = 0
                    m.demote_streak = 0
                    m.last_eval_date = today

        # 3. Reset today_exp atomically — use BEGIN IMMEDIATE to block
        # concurrent score submits from incrementing during the reset window
        session.commit()  # commit evaluation results first
        session.execute(sql_text("BEGIN IMMEDIATE"))
        session.execute(sql_text("UPDATE league_members SET today_exp = 0"))
        session.execute(sql_text("COMMIT"))

        # 4. Prune old daily_exp (keep 7 days)
        cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%d")
        session.query(LeagueDailyExp).filter(LeagueDailyExp.date < cutoff).delete()

        session.commit()
    except Exception as e:
        session.rollback()
        import logging

        logging.getLogger("octile").error(f"League daily evaluation failed: {e}")
    finally:
        session.close()


def league_monthly_reassign():
    """Run on 1st of each month: reassign all members to new teams."""
    session = get_session()
    try:
        current_month = datetime.now(timezone.utc).strftime("%Y-%m")
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # Check if already reassigned this month
        existing_teams = (
            session.query(LeagueTeam).filter(LeagueTeam.month == current_month).count()
        )
        if existing_teams > 0:
            return  # Already done

        all_members = session.query(LeagueMember).all()
        if not all_members:
            return

        # Group by tier, sub-sort by recent activity
        by_tier = defaultdict(list)
        for m in all_members:
            # Get 7-day EXP for activity sorting
            recent_exp = (
                session.query(func.coalesce(func.sum(LeagueDailyExp.exp), 0))
                .filter(LeagueDailyExp.user_id == m.user_id)
                .scalar()
            )
            by_tier[m.tier].append((m, recent_exp))

        for tier, members_with_exp in by_tier.items():
            # Sort by activity (most active first), then shuffle within activity bands
            members_with_exp.sort(key=lambda x: x[1], reverse=True)
            members = [m for m, _ in members_with_exp]

            team_size = LEAGUE_TIERS.get(tier, LEAGUE_TIERS[0])["team_size"]

            # Smart sizing: avoid tiny last team
            n = len(members)
            if n <= team_size:
                chunks = [members]
            else:
                full_teams = n // team_size
                remainder = n % team_size
                if remainder > 0 and remainder < team_size // 2:
                    # Distribute remainder: make last 2 teams more even
                    chunks = []
                    idx = 0
                    for i in range(full_teams - 1):
                        chunks.append(members[idx : idx + team_size])
                        idx += team_size
                    # Split remaining evenly
                    rest = members[idx:]
                    mid = len(rest) // 2
                    chunks.append(rest[:mid])
                    chunks.append(rest[mid:])
                else:
                    chunks = [
                        members[i : i + team_size] for i in range(0, n, team_size)
                    ]

            for chunk in chunks:
                if not chunk:
                    continue
                team = LeagueTeam(
                    tier=tier, month=current_month, team_name=_gen_team_name()
                )
                session.add(team)
                session.flush()
                for m in chunk:
                    m.team_id = team.id
                    m.promo_streak = 0
                    m.demote_streak = 0
                    m.inactive_days = 0
                    m.last_eval_date = None
                session.add(
                    LeagueHistory(
                        user_id=chunk[0].user_id,
                        event="reassign",
                        from_tier=tier,
                        to_tier=tier,
                        date=today,
                    )
                )

        session.commit()
    except Exception as e:
        session.rollback()
        import logging

        logging.getLogger("octile").error(f"League monthly reassignment failed: {e}")
    finally:
        session.close()


# ---------------------------------------------------------------------------
# Feedback endpoint
# ---------------------------------------------------------------------------

OCTILE_FEEDBACK_EMAIL = "octileapp@googlegroups.com"


class FeedbackRequest(BaseModel):
    type: str  # bug, feature, general
    email: Optional[str] = None
    message: str
    lang: Optional[str] = "en"
    version: Optional[str] = None
    platform: Optional[str] = None
    display_name: Optional[str] = None
    browser_uuid: Optional[str] = None
    device: Optional[str] = None
    origin: Optional[str] = None  # window.location.origin
    screenshot: Optional[str] = None  # data:image/...;base64,...
    screenshot_name: Optional[str] = None


# --- Daily Challenge (Steam-exclusive, backend-authoritative) ---
# Offline puzzles bundled in client — daily challenge must skip these
OFFLINE_PUZZLE_NUMS = frozenset(
    [
        1,
        1035,
        2069,
        3104,
        4138,
        5172,
        6207,
        7241,
        8275,
        9310,
        10344,
        11379,
        12413,
        13447,
        14482,
        15516,
        16550,
        17585,
        18619,
        19653,
        20688,
        21722,
        22757,
        23791,
        24825,
        25860,
        26894,
        27928,
        28963,
        29997,
        31031,
        32066,
        33100,
        34135,
        35169,
        36203,
        37238,
        38272,
        39306,
        40341,
        41375,
        42409,
        43444,
        44478,
        45513,
        46547,
        47581,
        48616,
        49650,
        50684,
        51719,
        52753,
        53787,
        54822,
        55856,
        56891,
        57925,
        58959,
        59994,
        61028,
        62062,
        63097,
        64131,
        65165,
        66200,
        67234,
        68269,
        69303,
        70337,
        71372,
        72406,
        73440,
        74475,
        75509,
        76543,
        77578,
        78612,
        79647,
        80681,
        81715,
        82750,
        83784,
        84818,
        85853,
        86887,
        87921,
        88956,
        89990,
    ]
)


def _daily_challenge_slot(level_name: str, date_str: str) -> int:
    """Deterministic daily slot via FNV-1a, identical to client getDailyChallengeSlot().

    Skips slots that map to offline puzzle numbers by probing forward.
    """
    level_num = next((k for k, v in DIFFICULTY_LABELS.items() if v == level_name), None)
    if level_num is None:
        raise ValueError(f"unknown level: {level_name}")

    key = f"{date_str}:{level_name}"
    h = 2166136261
    for ch in key:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF

    total = get_level_total(level_num)
    if total == 0:
        raise ValueError(f"level {level_name} has no puzzles")

    # Probe from the FNV slot; skip offline puzzles (max 100 probes)
    base_slot = (h % total) + 1
    for offset in range(100):
        slot = ((base_slot - 1 + offset) % total) + 1
        result = level_slot_to_puzzle(level_num, slot)
        if result and result[0] not in OFFLINE_PUZZLE_NUMS:
            return slot
    # Fallback (should never happen — offline set is tiny vs level totals)
    return base_slot


@octile_router.get("/daily-challenge/puzzle")
def get_daily_challenge_puzzle(level: str, date: str):
    """Return today's daily challenge puzzle for a given level.

    The puzzle is deterministically selected from the date+level,
    and offline-bundled puzzles are skipped so the client must be online.
    """
    if level not in ("easy", "medium", "hard", "hell"):
        return JSONResponse(
            status_code=400,
            content={"detail": "level must be easy, medium, hard, or hell (nightmare)"},
        )
    # Validate date format
    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        return JSONResponse(
            status_code=400,
            content={"detail": "date must be YYYY-MM-DD"},
        )

    try:
        slot = _daily_challenge_slot(level, date)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})

    level_num = next(k for k, v in DIFFICULTY_LABELS.items() if v == level)
    result = level_slot_to_puzzle(level_num, slot)
    if result is None:
        return JSONResponse(status_code=500, content={"detail": "slot mapping failed"})

    puzzle_number, _ = result
    cells = decode_puzzle_extended(puzzle_number)

    return {
        "puzzle_number": puzzle_number,
        "level": level,
        "slot": slot,
        "date": date,
        "cells": cells,
    }


@octile_router.get("/daily-challenge/scoreboard")
def get_daily_challenge_scoreboard(
    level: str, date: str, limit: int = 50, sort: str = "time"
):
    """Return the daily challenge leaderboard for a given level and date.

    Only includes scores submitted with daily_challenge=true for this date+level.
    sort=time: ranked by resolve_time ASC (default, fastest first).
    sort=elo: ranked by ELO delta DESC (who gained most today), filtered to ELO >= 2000.
    """
    if level not in ("easy", "medium", "hard", "hell"):
        return JSONResponse(
            status_code=400,
            content={"detail": "level must be easy, medium, hard, or hell (nightmare)"},
        )
    if not _re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        return JSONResponse(
            status_code=400,
            content={"detail": "date must be YYYY-MM-DD"},
        )
    if sort not in ("time", "elo"):
        return JSONResponse(
            status_code=400,
            content={"detail": "sort must be 'time' or 'elo'"},
        )
    limit = min(max(limit, 1), 100)

    # Compute the authoritative puzzle_number for this date+level
    try:
        slot = _daily_challenge_slot(level, date)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})

    level_num = next(k for k, v in DIFFICULTY_LABELS.items() if v == level)
    result = level_slot_to_puzzle(level_num, slot)
    if result is None:
        return {"scores": [], "date": date, "level": level}

    puzzle_number, _ = result

    # Query: best score per player for this puzzle, on this UTC date
    session = get_session()
    try:
        target_date = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        next_date = target_date + timedelta(days=1)

        # Subquery: min score_value per player for this puzzle on this date
        # Use unified GameScore table (not legacy OctileScore)
        # CRITICAL filters:
        # 1. daily_challenge = true (not false/null/regular plays)
        # 2. daily_date = requested date (prevent cross-date contamination)
        # Use string comparison for boolean stability across SQLite/PostgreSQL
        best_sub = (
            session.query(
                GameScore.browser_uuid,
                func.min(GameScore.score_value).label("best_time"),
            )
            .filter(
                GameScore.game_id == "octile",
                func.json_extract(GameScore.game_data, "$.puzzle_number").cast(Integer)
                == puzzle_number,
                # Boolean: use string comparison for stability (handles true/"true"/1)
                func.lower(
                    func.coalesce(
                        func.json_extract(GameScore.game_data, "$.daily_challenge"),
                        "false",
                    )
                )
                == "true",
                # Date: prevent cross-date contamination
                func.json_extract(GameScore.game_data, "$.daily_date") == date,
                GameScore.created_at >= target_date,
                GameScore.created_at < next_date,
                GameScore.flagged == 0,
            )
            .group_by(GameScore.browser_uuid)
            .subquery()
        )

        rows = (
            session.query(GameScore)
            .join(
                best_sub,
                (GameScore.browser_uuid == best_sub.c.browser_uuid)
                & (GameScore.score_value == best_sub.c.best_time)
                & (
                    func.json_extract(GameScore.game_data, "$.puzzle_number").cast(
                        Integer
                    )
                    == puzzle_number
                ),
            )
            .filter(
                GameScore.game_id == "octile",
                # Boolean: use string comparison for stability
                func.lower(
                    func.coalesce(
                        func.json_extract(GameScore.game_data, "$.daily_challenge"),
                        "false",
                    )
                )
                == "true",
                # Date: prevent cross-date contamination
                func.json_extract(GameScore.game_data, "$.daily_date") == date,
                GameScore.created_at >= target_date,
                GameScore.created_at < next_date,
                GameScore.flagged == 0,
            )
            .order_by(GameScore.score_value.asc())
            .limit(100 if sort == "elo" else limit)
            .all()
        )

        # Resolve display names for authenticated users
        user_ids = [r.user_id for r in rows if r.user_id]
        user_map = {}
        if user_ids:
            users = session.query(OctileUser).filter(OctileUser.id.in_(user_ids)).all()
            user_map = {u.id: u for u in users}

        difficulty = get_puzzle_difficulty(puzzle_number)

        if sort == "elo":
            # Compute ELO + delta for each player, filter to >= 2000
            elo_entries = []
            for r in rows:
                elo = calc_elo_for_player(session, r.browser_uuid)
                if elo < 2000:
                    continue
                grade = calc_skill_grade(difficulty, r.score_value)
                # Count player's total solves for K-factor (unified table)
                solve_count = (
                    session.query(func.count(GameScore.id))
                    .filter(
                        GameScore.game_id == "octile",
                        GameScore.browser_uuid == r.browser_uuid,
                        GameScore.flagged == 0,
                    )
                    .scalar()
                    or 0
                )
                elo_delta = calc_elo_change(elo, difficulty, grade, solve_count)
                user = user_map.get(r.user_id)
                elo_entries.append(
                    {
                        "browser_uuid": r.browser_uuid,
                        "resolve_time": r.score_value,  # Renamed for backward compat
                        "display_name": user.display_name if user else None,
                        "picture": user.picture if user else None,
                        "grade": grade,
                        "elo": round(elo, 1),
                        "elo_delta": round(elo_delta, 1),
                    }
                )
            # Sort by elo_delta DESC, then resolve_time ASC
            elo_entries.sort(key=lambda e: (-e["elo_delta"], e["resolve_time"]))
            return {
                "scores": elo_entries[:limit],
                "date": date,
                "level": level,
                "puzzle_number": puzzle_number,
            }

        scores = []
        for r in rows:
            user = user_map.get(r.user_id)
            scores.append(
                {
                    "browser_uuid": r.browser_uuid,
                    "resolve_time": r.score_value,  # Renamed for backward compat
                    "display_name": user.display_name if user else None,
                    "picture": user.picture if user else None,
                    "grade": calc_skill_grade(difficulty, r.score_value),
                }
            )

        return {
            "scores": scores,
            "date": date,
            "level": level,
            "puzzle_number": puzzle_number,
        }
    finally:
        session.close()


@octile_router.post("/feedback")
def submit_feedback(req: FeedbackRequest, request: Request):
    """Receive user feedback and email it to the team."""
    req.browser_uuid = _get_player_uuid(request, req.browser_uuid)
    msg = req.message.strip()
    if not msg or len(msg) < 3:
        return JSONResponse({"detail": "Message too short"}, status_code=400)
    if len(msg) > 5000:
        return JSONResponse({"detail": "Message too long"}, status_code=400)
    if req.type not in ("bug", "feature", "general"):
        return JSONResponse({"detail": "Invalid type"}, status_code=400)

    sender = _get_email_sender()
    if not sender:
        return JSONResponse({"detail": "Feedback service unavailable"}, status_code=503)

    client_ip = request.headers.get(
        "X-Real-IP", request.client.host if request.client else "unknown"
    )
    type_label = {
        "bug": "Bug Report",
        "feature": "Feature Request",
        "general": "General Feedback",
    }.get(req.type, req.type)
    # Build descriptive subject: [Octile Bug] first 50 chars of message (device)
    preview = msg[:50].replace("\n", " ").strip()
    if len(msg) > 50:
        preview += "..."
    device_short = (req.device or "")[:30]
    _ptag_map = {
        "electron-demo": "Demo",
        "electron": "Steam",
        "android": "Android",
        "ios": "iOS",
        "pwa": "PWA",
    }
    platform_tag = _ptag_map.get(req.platform or "", "")
    subject = (
        f"[Octile{' ' + platform_tag if platform_tag else ''} {type_label}] {preview}"
    )
    if device_short:
        subject += f" ({device_short})"

    body = f"""Type: {type_label}
From: {req.email or "(anonymous)"}
Name: {req.display_name or "(anonymous)"}
Language: {req.lang or "en"}
Version: {req.version or "unknown"}
UUID: {req.browser_uuid or "unknown"}
Device: {req.device or "unknown"}
Origin: {req.origin or "unknown"}
IP: {client_ip}
Platform: {(req.platform or "unknown")[:200]}

---
{msg}
"""

    # Decode screenshot if provided, save to temp file for attachment
    attachments = []
    if req.screenshot and req.screenshot.startswith("data:image/"):
        import base64
        import tempfile

        try:
            # data:image/png;base64,iVBOR...
            header, b64data = req.screenshot.split(",", 1)
            ext = "png" if "png" in header else "jpg"
            img_bytes = base64.b64decode(b64data)
            if len(img_bytes) <= 5 * 1024 * 1024:  # 5 MB limit
                suffix = f"_{req.screenshot_name}" if req.screenshot_name else f".{ext}"
                tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
                tmp.write(img_bytes)
                tmp.close()
                attachments.append(tmp.name)
        except Exception:
            pass  # skip bad screenshot silently

    result = sender.send_email(
        to_email=OCTILE_FEEDBACK_EMAIL,
        subject=subject,
        body=body,
        is_html=False,
        attachments=attachments if attachments else None,
    )

    # Clean up temp files
    for f in attachments:
        try:
            import os as _os

            _os.unlink(f)
        except Exception:
            pass

    if result.get("status") == "success":
        return {"status": "ok"}
    return JSONResponse({"detail": "Failed to send feedback"}, status_code=500)

# [STRIPPED 75 bytes]
# Worker exception alert: worker catches, posts here, we email via SMTP.
# HMAC-verified with the same scheme as /scores. Throttled per fingerprint.
# [STRIPPED 75 bytes]
_alert_last_sent: dict = {}

@octile_router.post("/internal/alert")
async def worker_alert(request: Request):
    raw_body = await request.body()
    if not _verify_worker_signature(request, raw_body):
        return JSONResponse(status_code=403, content={"detail": "bad signature"})
    try:
        data = json.loads(raw_body or b"{}")
    except Exception:
        data = {}
    fingerprint = str(data.get("fingerprint") or data.get("message") or "unknown")[:200]
    now = _time.time()
    if now - _alert_last_sent.get(fingerprint, 0) < 3600:
        return JSONResponse({"ok": True, "throttled": True})
    _alert_last_sent[fingerprint] = now
    sender = _get_email_sender()
    if not sender:
        return JSONResponse(status_code=503, content={"detail": "email unavailable"})
    subject = f"[worker] {str(data.get('message') or 'exception')[:80]}"
    body = (
        f"path: {data.get('path')}\n"
        f"method: {data.get('method')}\n"
        f"origin: {data.get('origin')}\n"
        f"time: {data.get('time')}\n\n"
        f"{data.get('stack') or data.get('message') or ''}\n"
    )
    result = sender.send_email(OCTILE_FEEDBACK_EMAIL, subject, body)
    return JSONResponse({"ok": True, "result": str(result)[:200]})
