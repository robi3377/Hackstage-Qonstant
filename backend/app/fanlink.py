"""Fan Link: an account tied to a ticket. One ticket = one account.

- POST /api/fanlink/register  ticket code + password + birth year + zone
- POST /api/fanlink/login     ticket code + password -> session token
- GET  /api/me                the signed-in fan
- PUT  /api/me/passport       the fan's Clip Passport choice (a permission)

Passwords are hashed with PBKDF2-HMAC-SHA256 and a random salt, stored as
`pbkdf2_sha256$<iterations>$<salt>$<hash>`. Sessions are HMAC-SHA256 signed
tokens (`<payload>.<signature>`, base64url) sent as `Authorization: Bearer`.
No emails or phone numbers: a fan is a ticket, an age group and permissions.
A fan has a name only while they choose to be public on the leaderboard
(leaderboard.py); everybody else is a handle like "Fan 4821" (handles()).
The birth year is used once to work out the age group and is not stored.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from datetime import datetime, timezone
from functools import lru_cache

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field, field_validator

from . import config, db, passport

PBKDF2_ITERATIONS = 600_000      # OWASP 2023 recommendation for PBKDF2-HMAC-SHA256
_SALT_BYTES = 16
_HASH_ALGO = "pbkdf2_sha256"
MIN_PASSWORD_LENGTH = 8
REGISTRABLE_TICKET_KINDS = ("demo", "issued")   # simulated tickets belong to simulated fans

_secret_cache: dict[str, bytes] = {}


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, iterations: int | None = None) -> str:
    iterations = iterations or PBKDF2_ITERATIONS
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{_HASH_ALGO}${iterations}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str | None) -> bool:
    try:
        algo, iterations, salt, digest = (stored or "").split("$")
        if algo != _HASH_ALGO:
            return False
        expected = _unb64(digest)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), _unb64(salt), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# ---------------------------------------------------------------------------
# Session tokens
# ---------------------------------------------------------------------------
def _stored_secret(name: str) -> bytes:
    """A random key created once and kept in the DB."""
    cache_key = f"{config.settings.db_path}|{name}"
    if cache_key not in _secret_cache:
        with db.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (name, secrets.token_hex(32)))
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (name,)).fetchone()
        _secret_cache[cache_key] = row["value"].encode("utf-8")
    return _secret_cache[cache_key]


def session_secret() -> bytes:
    """AFTERGLOW_SECRET_KEY if set; otherwise a random key created once and kept in the DB."""
    if config.settings.secret_key:
        return config.settings.secret_key.encode("utf-8")
    return _stored_secret("session_secret")


def _sign(payload: str) -> str:
    return _b64(hmac.new(session_secret(), payload.encode("ascii"), hashlib.sha256).digest())


def issue_token(fan_id: int, ticket_code: str, *, now: float | None = None,
                ttl_s: int = config.SESSION_TTL_S) -> tuple[str, str]:
    """Return (token, expires_at ISO)."""
    issued = int(now if now is not None else time.time())
    claims = {"fid": fan_id, "tkt": ticket_code, "iat": issued, "exp": issued + ttl_s}
    payload = _b64(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    expires = datetime.fromtimestamp(claims["exp"], tz=timezone.utc).isoformat()
    return f"{payload}.{_sign(payload)}", expires


def read_token(token: str, *, now: float | None = None) -> dict | None:
    """Claims of a valid, unexpired token, else None."""
    try:
        payload, signature = token.split(".")
        if not hmac.compare_digest(signature, _sign(payload)):
            return None
        claims = json.loads(_unb64(payload))
    except (ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(claims, dict) or claims.get("exp", 0) <= (now if now is not None else time.time()):
        return None
    return claims


def signed_path(path: str, *, ttl_s: int = 3600, now: float | None = None) -> str:
    """`path` with an expiry and a signature: a <video> tag cannot send the Authorization header."""
    exp = int(now if now is not None else time.time()) + ttl_s
    return f"{path}?exp={exp}&sig={_sign(f'{path}|{exp}')}"


def path_is_signed(path: str, exp: int, sig: str, *, now: float | None = None) -> bool:
    return exp > (now if now is not None else time.time()) and hmac.compare_digest(
        sig.encode("utf-8"), _sign(f"{path}|{exp}").encode("ascii"))


# ---------------------------------------------------------------------------
# Tickets and fans
# ---------------------------------------------------------------------------
def handles() -> dict[int, str]:
    """{fan id: "Fan 4821"}: what others see instead of a name. The number comes from a hash of the account's internal
    number with a key that stays on the server, never from the ticket. A fan keeps the same handle, and no two fans
    share one: when a number is taken by an earlier account, the next hash is used."""
    key = _stored_secret("handle_key")
    taken: set[int] = set()
    out = {}
    for row in db.query_all("SELECT id FROM fans ORDER BY id"):
        for attempt in range(100):
            digest = int.from_bytes(hmac.new(key, f"{row['id']}/{attempt}".encode(), hashlib.sha256).digest()[:8], "big")
            low, span = (1000, 9000) if attempt < 10 else (100_000, 900_000)     # longer numbers for a very big show
            number = low + digest % span
            if number not in taken:
                break
        taken.add(number)
        out[row["id"]] = f"Fan {number}"
    return out


def normalize_ticket(code: str) -> str:
    return code.strip().upper()


def seed_demo_tickets() -> int:
    """Create the demo tickets (AG-DEMO-0001, AG-DEMO-0002) if missing. Returns how many were added."""
    now = db.now_iso()
    added = 0
    with db.transaction() as conn:
        for code in config.DEMO_TICKETS:
            added += conn.execute(
                "INSERT OR IGNORE INTO tickets(code, kind, zone, created_at) VALUES (?, 'demo', NULL, ?)",
                (code, now)).rowcount
    return added


def _load_fan(fan_id: int) -> dict | None:
    return db.query_one(
        "SELECT f.*, t.kind AS ticket_kind, t.zone AS zone FROM fans f "
        "JOIN tickets t ON t.code = f.ticket_code WHERE f.id = ?", (fan_id,))


def passport_settings(fan: dict) -> dict:
    """The fan's Clip Passport choice from their permissions, or {} if not accepted yet."""
    return (db.loads(fan.get("permissions"), {}) or {}).get("passport") or {}


_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}


def current_fan(authorization: str | None = Header(default=None)) -> dict:
    """FastAPI dependency: the fan behind `Authorization: Bearer <token>`."""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Log in first.", headers=_UNAUTHORIZED)
    claims = read_token(token.strip())
    if not claims:
        raise HTTPException(401, "Your session has expired. Log in again.", headers=_UNAUTHORIZED)
    fan = _load_fan(int(claims["fid"]))
    if not fan or fan["ticket_code"] != claims.get("tkt"):
        raise HTTPException(401, "This account no longer exists. Log in again.", headers=_UNAUTHORIZED)
    return fan


def optional_fan(authorization: str | None = Header(default=None)) -> dict | None:
    """FastAPI dependency: the signed-in fan, or None without a token (a bad token is still a 401)."""
    if not authorization:
        return None
    return current_fan(authorization)


# ---------------------------------------------------------------------------
# API models
# ---------------------------------------------------------------------------
class RegisterIn(BaseModel):
    ticket_code: str = Field(min_length=4, max_length=40, examples=["AG-DEMO-0001"])
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=128)
    birth_year: int = Field(ge=1900, examples=[1999])
    zone: str = Field(examples=["Front-Left"])
    parent_confirmed: bool = Field(
        default=False, description="Under 16 only: a parent or guardian confirms (simulated check).")

    @field_validator("birth_year")
    @classmethod
    def _not_in_future(cls, v: int) -> int:
        if v > config.show_start().year:
            raise ValueError(f"birth year must be {config.show_start().year} or earlier")
        return v

    @field_validator("zone")
    @classmethod
    def _known_zone(cls, v: str) -> str:
        if v not in config.ZONES:
            raise ValueError(f"zone must be one of: {', '.join(config.ZONES)}")
        return v


class LoginIn(BaseModel):
    ticket_code: str = Field(min_length=1, max_length=40)
    password: str = Field(min_length=1, max_length=128)


class PassportIn(BaseModel):
    consent_level: str = Field(examples=["artist_use"])


class PassportSettingsOut(BaseModel):
    accepted: bool
    consent_level: str | None = None
    consent_label: str | None = None
    accepted_at: str | None = None
    allowed_levels: list[str]


class LeaderboardSettingsOut(BaseModel):
    """How the fan appears on the leaderboard (leaderboard.py). Only the fan sees this."""
    visibility: str = Field(description="public, anonymous or hidden")
    display_name: str | None = Field(description="Set only while the fan is public.")
    handle: str = Field(description='What others see while the fan is anonymous, e.g. "Fan 4821".')
    public_allowed: bool = Field(description="False for fans under 16.")


def may_be_public(age_group: str) -> bool:
    return age_group != "under16"


class MeOut(BaseModel):
    fan_id: int
    ticket_code: str
    ticket_kind: str
    zone: str | None
    age_group: str
    age_group_label: str
    parent_consent: bool
    parent_consent_simulated: bool = True
    is_simulated: bool
    passport: PassportSettingsOut
    leaderboard: LeaderboardSettingsOut
    clip_count: int
    created_at: str
    last_login_at: str | None


class SessionOut(BaseModel):
    token: str
    token_type: str = "bearer"
    expires_at: str
    fan: MeOut


class DemoTicketOut(BaseModel):
    ticket_code: str
    kind: str = "demo"
    simulated: bool = True
    note: str = "A fresh demo ticket (simulated). Sign up with it: one ticket = one account."


MAX_EXTRA_DEMO_TICKETS = 500


def me_out(fan: dict) -> MeOut:
    p = passport_settings(fan)
    level = p.get("consent_level")
    clips = db.query_one("SELECT COUNT(*) AS n FROM clips WHERE fan_id = ?", (fan["id"],))
    return MeOut(
        fan_id=fan["id"],
        ticket_code=fan["ticket_code"],
        ticket_kind=fan["ticket_kind"],
        zone=fan["zone"],
        age_group=fan["age_group"],
        age_group_label=passport.AGE_GROUP_LABELS[fan["age_group"]],
        parent_consent=bool(fan["parent_consent"]),
        is_simulated=bool(fan["is_simulated"]),
        passport=PassportSettingsOut(
            accepted=bool(level),
            consent_level=level,
            consent_label=passport.CONSENT_LEVEL_INFO[level]["label"] if level else None,
            accepted_at=p.get("accepted_at"),
            allowed_levels=passport.allowed_consent_levels(fan["age_group"]),
        ),
        leaderboard=LeaderboardSettingsOut(
            visibility=fan["leaderboard_visibility"], display_name=fan["display_name"], handle=handles()[fan["id"]],
            public_allowed=may_be_public(fan["age_group"])),
        clip_count=int(clips["n"]) if clips else 0,
        created_at=fan["created_at"],
        last_login_at=fan["last_login_at"],
    )


def _session(fan_id: int) -> SessionOut:
    fan = _load_fan(fan_id)
    token, expires = issue_token(fan["id"], fan["ticket_code"])
    return SessionOut(token=token, expires_at=expires, fan=me_out(fan))


# ---------------------------------------------------------------------------
# Routes (plain `def`: PBKDF2 is CPU-bound, FastAPI runs these in a thread pool)
# ---------------------------------------------------------------------------
router = APIRouter(tags=["fanlink"])


@router.post("/api/fanlink/register", response_model=SessionOut, status_code=201)
def register(body: RegisterIn) -> SessionOut:
    code = normalize_ticket(body.ticket_code)
    ticket = db.get("tickets", "code", code)
    if not ticket:
        raise HTTPException(404, "Ticket not found. Check the code printed on your ticket.")
    if ticket["kind"] not in REGISTRABLE_TICKET_KINDS:
        raise HTTPException(403, "This ticket belongs to a simulated fan and cannot be registered.")
    if db.get("fans", "ticket_code", code):
        raise HTTPException(409, "This ticket already has an account. One ticket = one account: log in instead.")

    age_group = passport.age_group_for_birth_year(body.birth_year)
    if age_group == "under16" and not body.parent_confirmed:
        raise HTTPException(400, "Under 16: a parent or guardian must confirm before you sign up "
                                 "(simulated check in this demo).")

    password_hash = hash_password(body.password)
    now = db.now_iso()
    try:
        with db.transaction() as conn:
            fan_id = db.insert("fans", {
                "ticket_code": code,
                "password_hash": password_hash,
                "age_group": age_group,
                "parent_consent": int(age_group == "under16" and body.parent_confirmed),
                "permissions": db.dumps({}),
                "is_simulated": 0,
                "created_at": now,
                "last_login_at": now,
            }, conn=conn)
            db.update("tickets", "code", code, {"zone": body.zone}, conn=conn)
    except sqlite3.IntegrityError:  # two sign-ups for the same ticket at the same moment
        raise HTTPException(409, "This ticket already has an account. One ticket = one account: log in instead.")
    return _session(fan_id)


@router.post("/api/fanlink/demo-ticket", response_model=DemoTicketOut, status_code=201)
def new_demo_ticket() -> DemoTicketOut:
    """Issue a fresh demo ticket (simulated), for when AG-DEMO-0001 and AG-DEMO-0002 are already taken.
    Used by scripts/smoke_flow.py and the fan page."""
    extra = db.query_one("SELECT COUNT(*) AS n FROM tickets WHERE kind = 'demo' AND code NOT IN (?, ?)",
                         tuple(config.DEMO_TICKETS[:2]))
    if extra and extra["n"] >= MAX_EXTRA_DEMO_TICKETS:
        raise HTTPException(429, "No more demo tickets can be issued on this server.")
    for _ in range(10):
        code = "AG-DEMO-" + secrets.token_hex(3).upper()
        added = db.execute("INSERT OR IGNORE INTO tickets(code, kind, zone, created_at) VALUES (?, 'demo', NULL, ?)",
                           (code, db.now_iso()))
        if added:
            return DemoTicketOut(ticket_code=code)
    raise HTTPException(503, "Could not issue a demo ticket. Try again.")


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    """Checked when the ticket is unknown, so a wrong ticket takes as long as a wrong password."""
    return hash_password(secrets.token_hex(8))


@router.post("/api/fanlink/login", response_model=SessionOut)
def login(body: LoginIn) -> SessionOut:
    fan = db.get("fans", "ticket_code", normalize_ticket(body.ticket_code))
    ok = verify_password(body.password, (fan["password_hash"] if fan else None) or _dummy_hash())
    if not fan or not fan["password_hash"] or not ok:
        raise HTTPException(401, "Wrong ticket code or password.")
    db.update("fans", "id", fan["id"], {"last_login_at": db.now_iso()})
    return _session(fan["id"])


@router.get("/api/me", response_model=MeOut)
def me(fan: dict = Depends(current_fan)) -> MeOut:
    return me_out(fan)


@router.put("/api/me/passport", response_model=MeOut)
def set_passport(body: PassportIn, fan: dict = Depends(current_fan)) -> MeOut:
    error = passport.consent_level_error(body.consent_level, fan["age_group"])
    if error:
        raise HTTPException(422, error)
    permissions = db.loads(fan["permissions"], {}) or {}
    permissions["passport"] = {"consent_level": body.consent_level, "accepted_at": db.now_iso()}
    db.update("fans", "id", fan["id"], {"permissions": db.dumps(permissions)})
    return me_out(_load_fan(fan["id"]))
