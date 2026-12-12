"""Pigeon cloud server: accounts, teams, roles, encrypted profile sync, run locks, key rotation, audit.

Metadata: SQLite (default) or Postgres.  Blobs: a directory (default) or S3.
The server never sees plaintext fingerprints, proxies, templates, runner keys or
browser data: clients encrypt them with the team key (see crypto.py / client.py).
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from . import analytics as an
from .compat import default_dir, env, server_db_file
from .logging_sop import DEFAULT_LOGGING_CONFIG, logging_options, normalize_logging_config, should_log_action
from .storage import Conflict, Database, open_blobs

ROLES = ("owner", "admin", "member")
LEVELS = ("run", "edit")  # per-profile share level for plain members
LOCK_TTL = 120  # seconds; clients heartbeat every ~30s
KEEP_VERSIONS = 5
# Profile columns without the (large) fingerprint ciphertext.
PCOLS = ("id, team_id, name, os, folder_id, notes, tags, proxy, start_url, canvas, created_by, created, updated, "
         "version, deleted")


def _hash_pw(pw: str, salt: Optional[bytes] = None) -> str:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + "$" + h.hex()


def _check_pw(pw: str, stored: str) -> bool:
    salt, _ = stored.split("$")
    return secrets.compare_digest(_hash_pw(pw, bytes.fromhex(salt)), stored)


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


# ---------------------------------------------------------------- models
class Register(BaseModel):
    email: str
    password: str = Field(min_length=8)
    name: str = ""
    invite: Optional[str] = None


class Login(BaseModel):
    email: str
    password: str


class TeamIn(BaseModel):
    name: str


class InviteIn(BaseModel):
    role: str = "member"
    days: float = 7


class RoleIn(BaseModel):
    role: str


class FolderIn(BaseModel):
    name: str


class ProfileIn(BaseModel):
    name: str
    os: str = "windows"
    folder_id: Optional[int] = None
    notes: str = ""
    tags: list[str] = []
    proxy: Optional[str] = None  # client-encrypted JSON
    start_url: str = ""
    canvas: str = "noise"  # noise | real
    fingerprint: str  # client-encrypted JSON


class ProfilePatch(BaseModel):
    name: Optional[str] = None
    folder_id: Optional[int] = None
    notes: Optional[str] = None
    tags: Optional[list[str]] = None
    proxy: Optional[str] = None  # client-encrypted JSON
    clear_proxy: bool = False
    start_url: Optional[str] = None
    canvas: Optional[str] = None


class ShareIn(BaseModel):
    user_id: int
    level: str = "run"


class KeyIn(BaseModel):
    wrapped: str
    epoch: int


class KeypairIn(BaseModel):
    pubkey: str
    privkey: str  # wrapped with the user's vault key


class TemplateIn(BaseModel):
    name: str
    payload: str  # client-encrypted settings JSON


class RunnerIn(BaseModel):
    name: str
    url: str
    secret: str  # client-encrypted runner API key


class LockIn(BaseModel):
    device: str = "unknown"


class StageIn(BaseModel):
    fingerprint: str
    proxy: Optional[str] = None


class Grant(BaseModel):
    user_id: int
    sealed: str  # new team key sealed to the member's public key


class Reenc(BaseModel):
    id: int
    payload: str


class CommitIn(BaseModel):
    epoch: int
    self_wrapped: str  # new team key wrapped with the rotator's vault key
    grants: list[Grant] = []
    templates: list[Reenc] = []
    runners: list[Reenc] = []
    pigeon_setup: Optional[str] = None  # the team's shared Pigeon setup, re-encrypted with the new key


# ---------------------------------------------------------------- app
PIGEON_KINDS = "^(dm|comment|post|lead|upvote|reply)$"
LEAD_TTL = 7 * 86400  # a queued lead is only "taken" for a week


class PigeonClaim(BaseModel):
    kind: str = Field(pattern=PIGEON_KINDS)
    target: str = Field(min_length=1, max_length=500)
    target_user: str = Field(default="", max_length=60)  # whose content this is, to refuse our own accounts
    profile_id: Optional[int] = None
    subreddit: str = Field(default="", max_length=100)
    title: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=20000)  # sealed by the client with the team key
    url: str = Field(default="", max_length=1000)
    at: Optional[float] = None  # backfilling history: when it really happened (never in the future)


class PigeonFinish(BaseModel):
    status: str = Field(pattern="^(done|failed|blocked)$")
    error: str = Field(default="", max_length=500)


class PigeonSeen(BaseModel):
    kind: str = Field(pattern=PIGEON_KINDS)
    targets: list[str] = Field(max_length=500)


class PigeonAccount(BaseModel):
    username: str = Field(min_length=1, max_length=60)


class PigeonConfigIn(BaseModel):
    setup: Optional[str] = None  # the team's shared Pigeon setup, sealed by the client (the server can't read it)
    limits: Optional[dict] = None  # plain numbers: the server enforces them
    logging: Optional[dict] = None  # agency logging SOP
    base_version: int = 0


class AuditIn(BaseModel):
    action: str
    profile_id: Optional[int] = None
    detail: str = ""


class LoggingIn(BaseModel):
    config: dict


def create_app(data_dir: str | Path | None = None, open_signup: Optional[bool] = None,
               db_url: Optional[str] = None, blobs_url: Optional[str] = None) -> FastAPI:
    data = Path(data_dir or env("DATA") or default_dir(".pigeon-server", ".loft-server", ("loft.db", "pigeon.db", "blobs"))).expanduser()
    data.mkdir(parents=True, exist_ok=True)
    db = Database(db_url or env("DB") or str(server_db_file(data)))
    blobs = open_blobs(blobs_url or env("BLOBS") or data / "blobs")
    if open_signup is None:
        open_signup = env("OPEN_SIGNUP", "0") == "1"

    app = FastAPI(title="Pigeon", version="0.2")
    app.state.db, app.state.blobs = db, blobs
    an.set_surface("server")
    an.track("server_started", db=db.dialect, blobs=type(blobs).__name__, is_open_signup=bool(open_signup))

    # Analytics: the server acts for many people, so each event names the person it is for (`u:<id>@<host hash>`, the same id the
    # desktop app identifies them with) and the team from the route. The host hash is set per request by the middleware below.
    req_host: contextvars.ContextVar[str] = contextvars.ContextVar("pigeon_req_host", default="")

    def who(user_id) -> Optional[str]:
        return f"u:{user_id}@{an.host_hash(req_host.get())}" if user_id is not None and req_host.get() else None

    def team_group(tid) -> dict:
        return {"$groups": {"team": f"team:{tid}@{an.host_hash(req_host.get())}"}} if tid is not None and req_host.get() else {}

    def track_ev(event: str, user_id=None, tid=None, **props) -> None:
        an.track(event, distinct_id=who(user_id), team_id=tid, **team_group(tid), **props)

    @app.middleware("http")
    async def analytics_mw(request: Request, call_next):
        tok = req_host.set(request.url.hostname or "")
        t0, status = time.perf_counter(), 500
        try:
            resp = await call_next(request)
            status = resp.status_code
            return resp
        finally:
            try:
                route = getattr(request.scope.get("route"), "path", None) or "unmatched"
                if route != "/health":
                    tid = (request.scope.get("path_params") or {}).get("tid")
                    uid = getattr(request.state, "uid", None)
                    an.track("server_request", distinct_id=who(uid), method=request.method, route=route, status=status, ok=status < 400,
                             duration_ms=int((time.perf_counter() - t0) * 1000), is_authed=uid is not None, **team_group(tid))
            except Exception:
                pass
            req_host.reset(tok)

    def audit(con, team_id, user_id, action, profile_id=None, detail=""):
        con.execute("INSERT INTO audit(team_id,user_id,profile_id,action,detail,at) VALUES(?,?,?,?,?,?)",
                    (team_id, user_id, profile_id, action, detail, time.time()))
        # every audited action is also a product event (`server_profile_created`, ...); the detail (names, emails) never is
        track_ev("server_" + re.sub(r"[^a-z0-9]+", "_", str(action).lower()).strip("_")[:60], user_id, team_id, profile_id=profile_id,
           detail_len=len(detail or ""))

    def issue_token(con, user_id: int) -> str:
        tok = secrets.token_urlsafe(32)
        con.execute("INSERT INTO tokens(hash,user_id,created) VALUES(?,?,?)", (_sha(tok), user_id, time.time()))
        return tok

    def current_user(request: Request, authorization: str = Header(default="")) -> dict:
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token")
        with db.tx() as con:
            row = con.execute("SELECT u.id,u.email,u.name FROM tokens t JOIN users u ON u.id=t.user_id "
                              "WHERE t.hash=?", (_sha(authorization[7:]),)).fetchone()
        if not row:
            raise HTTPException(401, "bad token")
        request.state.uid = row["id"]  # for the analytics middleware
        return dict(row)

    def role_in(con, team_id: int, user_id: int) -> Optional[str]:
        r = con.execute("SELECT role FROM members WHERE team_id=? AND user_id=?", (team_id, user_id)).fetchone()
        return r["role"] if r else None

    def need_role(con, team_id: int, user: dict, *allowed: str) -> str:
        role = role_in(con, team_id, user["id"])
        if role is None:
            raise HTTPException(404, "team not found")
        if allowed and role not in allowed:
            raise HTTPException(403, f"needs role {'/'.join(allowed)}")
        return role

    def team_row(con, tid: int):
        return con.execute("SELECT * FROM teams WHERE id=?", (tid,)).fetchone()

    def not_rotating(con, tid: int) -> None:
        if team_row(con, tid)["rotating_by"] is not None:
            raise HTTPException(423, "team key rotation in progress; try again in a minute")

    def check_epoch(con, tid: int, header: str) -> None:
        """Ciphertext writes must be made with the team's current key."""
        epoch = team_row(con, tid)["key_epoch"]
        if str(header).strip() != str(epoch):
            raise HTTPException(409, f"team key rotated (now epoch {epoch}); refresh the key and retry")

    def profile_access(con, pid: int, user: dict) -> tuple[dict, str]:
        """Return (profile, level) where level is 'edit' or 'run'. 404 if no access."""
        p = con.execute(f"SELECT {PCOLS} FROM profiles WHERE id=? AND deleted=0", (pid,)).fetchone()
        if not p:
            raise HTTPException(404, "profile not found")
        role = role_in(con, p["team_id"], user["id"])
        if role in ("owner", "admin") or (role and p["created_by"] == user["id"]):
            return p, "edit"
        if role:
            s = con.execute("SELECT level FROM shares WHERE profile_id=? AND user_id=?", (pid, user["id"])).fetchone()
            if s:
                return p, s["level"]
        raise HTTPException(404, "profile not found")

    def need_edit(level: str):
        if level != "edit":
            raise HTTPException(403, "you can run this profile but not edit it")

    def profile_out(con, p, level) -> dict:
        lock = con.execute("SELECT l.user_id,l.device,l.expires,u.name,u.email FROM locks l JOIN users u "
                           "ON u.id=l.user_id WHERE profile_id=? AND expires>?", (p["id"], time.time())).fetchone()
        return {
            "id": p["id"], "team_id": p["team_id"], "name": p["name"], "os": p["os"],
            "folder_id": p["folder_id"], "notes": p["notes"], "tags": json.loads(p["tags"]),
            "proxy": p["proxy"], "start_url": p["start_url"], "canvas": p["canvas"],
            "created_by": p["created_by"], "updated": p["updated"], "version": p["version"], "access": level,
            "running": ({"user_id": lock["user_id"], "by": lock["name"] or lock["email"],
                         "device": lock["device"]} if lock else None),
        }

    def check_lock(con, pid: int, user: dict, lock_token: str):
        l = con.execute("SELECT * FROM locks WHERE profile_id=? AND expires>?", (pid, time.time())).fetchone()
        if not l or l["user_id"] != user["id"] or not secrets.compare_digest(l["token"], lock_token or ""):
            raise HTTPException(423, "you must hold the run lock to upload profile data")

    def owner_count(con, tid: int) -> int:
        return con.execute("SELECT COUNT(*) c FROM members WHERE team_id=? AND role='owner'", (tid,)).fetchone()["c"]

    def use_invite(con, code: str, uid: int):
        inv = con.execute("UPDATE invites SET used_by=? WHERE code=? AND used_by IS NULL AND expires>? "
                          "RETURNING team_id, role", (uid, code, time.time())).fetchone()
        if not inv:
            raise HTTPException(400, "invite invalid or expired")
        not_rotating(con, inv["team_id"])
        return inv

    # ------------------------------------------------------------ auth
    @app.get("/auth/status")
    def auth_status():
        """Lets a sign-in page open on "create the first account" for a brand-new server. Says only whether any account exists."""
        with db.tx() as con:
            return {"accounts": con.execute("SELECT COUNT(*) c FROM users").fetchone()["c"] > 0, "open_signup": open_signup}

    @app.post("/auth/register")
    def register(body: Register):
        email = body.email.strip().lower()
        with db.tx() as con:
            # an existing email is the more useful answer than "needs an invite": that person should sign in instead
            if con.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
                raise HTTPException(409, "email already registered")
            first = con.execute("SELECT COUNT(*) c FROM users").fetchone()["c"] == 0
            if not body.invite and not (open_signup or first):
                raise HTTPException(403, "signup needs an invite")
            salt = base64.urlsafe_b64encode(secrets.token_bytes(16)).decode().rstrip("=")
            try:
                uid = con.insert("INSERT INTO users(email,name,pw_hash,vault_salt,created) VALUES(?,?,?,?,?)",
                                 (email, body.name or email.split("@")[0], _hash_pw(body.password), salt, time.time()))
            except Conflict:
                raise HTTPException(409, "email already registered")
            inv = None
            if body.invite:
                inv = use_invite(con, body.invite, uid)
                con.execute("INSERT INTO members(team_id,user_id,role) VALUES(?,?,?)", (inv["team_id"], uid, inv["role"]))
                audit(con, inv["team_id"], uid, "member.joined", detail=inv["role"])
            track_ev("server_user_registered", uid, inv["team_id"] if inv else None, is_first_user=first, has_invite=bool(body.invite),
               is_open_signup=bool(open_signup))
            return {"token": issue_token(con, uid), "user_id": uid, "vault_salt": salt,
                    "team_id": inv["team_id"] if inv else None}

    @app.post("/auth/login")
    def login(body: Login):
        with db.tx() as con:
            u = con.execute("SELECT * FROM users WHERE email=?", (body.email.strip().lower(),)).fetchone()
            if not u or not _check_pw(body.password, u["pw_hash"]):
                track_ev("server_user_logged_in", u["id"] if u else None, ok=False, error_kind="bad_password" if u else "no_account")
                raise HTTPException(401, "wrong email or password")
            track_ev("server_user_logged_in", u["id"], ok=True)
            return {"token": issue_token(con, u["id"]), "user_id": u["id"], "vault_salt": u["vault_salt"]}

    @app.post("/auth/logout")
    def logout(authorization: str = Header(default="")):
        with db.tx() as con:
            con.execute("DELETE FROM tokens WHERE hash=?", (_sha(authorization[7:]),))
        return {"ok": True}

    @app.get("/me")
    def me(user=Depends(current_user)):
        with db.tx() as con:
            u = con.execute("SELECT pubkey, privkey FROM users WHERE id=?", (user["id"],)).fetchone()
            teams = con.execute("SELECT t.id,t.name,m.role,t.key_epoch,t.rotating_by FROM teams t JOIN members m "
                                "ON m.team_id=t.id WHERE m.user_id=? ORDER BY t.id", (user["id"],)).fetchall()
        return {**user, "pubkey": u["pubkey"], "privkey": u["privkey"],
                "teams": [{**dict(t), "rotating": t["rotating_by"] is not None} for t in teams]}

    @app.patch("/me")
    def patch_me(body: dict, user=Depends(current_user)):
        """Change your own display name. 1-80 characters after trimming."""
        name = str(body.get("name") or "").strip()
        if not name or len(name) > 80:
            raise HTTPException(400, "Use a name between 1 and 80 characters.")
        with db.tx() as con:
            con.execute("UPDATE users SET name=? WHERE id=?", (name, user["id"]))
        return {"ok": True, "name": name}

    @app.put("/me/keypair")
    def put_keypair(body: KeypairIn, user=Depends(current_user)):
        with db.tx() as con:
            r = con.execute("UPDATE users SET pubkey=?, privkey=? WHERE id=? AND pubkey IS NULL RETURNING id",
                            (body.pubkey, body.privkey, user["id"])).fetchone()
        if not r:
            raise HTTPException(409, "keypair already set")
        return {"ok": True}

    # ------------------------------------------------------------ teams
    @app.post("/teams")
    def create_team(body: TeamIn, user=Depends(current_user)):
        with db.tx() as con:
            tid = con.insert("INSERT INTO teams(name,created) VALUES(?,?)", (body.name, time.time()))
            con.execute("INSERT INTO members(team_id,user_id,role) VALUES(?,?,?)", (tid, user["id"], "owner"))
            audit(con, tid, user["id"], "team.created", detail=body.name)
        return {"id": tid, "name": body.name, "role": "owner", "key_epoch": 1}

    @app.get("/teams/{tid}/members")
    def members(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            rows = con.execute("SELECT u.id,u.email,u.name,m.role FROM members m JOIN users u ON u.id=m.user_id "
                               "WHERE m.team_id=? ORDER BY u.id", (tid,)).fetchall()
        return [dict(r) for r in rows]

    @app.post("/teams/{tid}/invites")
    def invite(tid: int, body: InviteIn, user=Depends(current_user)):
        if body.role not in ("admin", "member"):
            raise HTTPException(400, "role must be admin or member")
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            not_rotating(con, tid)
            code = secrets.token_urlsafe(12)
            con.execute("INSERT INTO invites(code,team_id,role,created_by,expires) VALUES(?,?,?,?,?)",
                        (code, tid, body.role, user["id"], time.time() + body.days * 86400))
            audit(con, tid, user["id"], "invite.created", detail=body.role)
            epoch = team_row(con, tid)["key_epoch"]
        return {"code": code, "role": body.role, "epoch": epoch}

    @app.post("/invites/{code}/accept")
    def accept(code: str, user=Depends(current_user)):
        with db.tx() as con:
            pending = con.execute("SELECT team_id FROM invites WHERE code=?", (code,)).fetchone()
            if pending and role_in(con, pending["team_id"], user["id"]):
                raise HTTPException(409, "already a member")
            inv = use_invite(con, code, user["id"])
            con.execute("INSERT INTO members(team_id,user_id,role) VALUES(?,?,?)", (inv["team_id"], user["id"], inv["role"]))
            audit(con, inv["team_id"], user["id"], "member.joined", detail=inv["role"])
        return {"team_id": inv["team_id"], "role": inv["role"]}

    @app.patch("/teams/{tid}/members/{uid}")
    def set_role(tid: int, uid: int, body: RoleIn, user=Depends(current_user)):
        if body.role not in ROLES:
            raise HTTPException(400, "bad role")
        with db.tx() as con:
            mine = need_role(con, tid, user, "owner", "admin")
            theirs = role_in(con, tid, uid)
            if theirs is None:
                raise HTTPException(404, "not a member")
            if "owner" in (body.role, theirs) and mine != "owner":
                raise HTTPException(403, "only an owner can grant or remove owner")
            if theirs == "owner" and body.role != "owner" and owner_count(con, tid) <= 1:
                raise HTTPException(400, "team needs at least one owner")
            con.execute("UPDATE members SET role=? WHERE team_id=? AND user_id=?", (body.role, tid, uid))
            audit(con, tid, user["id"], "member.role", detail=f"user {uid} -> {body.role}")
        return {"ok": True}

    @app.delete("/teams/{tid}/members/{uid}")
    def remove_member(tid: int, uid: int, user=Depends(current_user)):
        with db.tx() as con:
            mine = need_role(con, tid, user) if uid == user["id"] else need_role(con, tid, user, "owner", "admin")
            theirs = role_in(con, tid, uid)
            if theirs is None:
                raise HTTPException(404, "not a member")
            if theirs == "owner":
                if mine != "owner":
                    raise HTTPException(403, "only an owner can remove an owner")
                if owner_count(con, tid) <= 1:
                    raise HTTPException(400, "team needs at least one owner")
            con.execute("DELETE FROM members WHERE team_id=? AND user_id=?", (tid, uid))
            con.execute("DELETE FROM team_keys WHERE team_id=? AND user_id=?", (tid, uid))
            con.execute("DELETE FROM shares WHERE user_id=? AND profile_id IN (SELECT id FROM profiles WHERE team_id=?)",
                        (uid, tid))
            con.execute("DELETE FROM locks WHERE user_id=? AND profile_id IN (SELECT id FROM profiles WHERE team_id=?)",
                        (uid, tid))
            audit(con, tid, user["id"], "member.removed", detail=f"user {uid}")
        return {"ok": True, "rotate_recommended": True}

    @app.get("/teams/{tid}/overview")
    def overview(tid: int, user=Depends(current_user)):
        """Admin dashboard: counts, storage, who is running what, key-health, rotation status."""
        now = time.time()
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            t = team_row(con, tid)
            profiles = con.execute("SELECT COUNT(*) c FROM profiles WHERE team_id=? AND deleted=0", (tid,)).fetchone()["c"]
            members = con.execute("SELECT COUNT(*) c FROM members WHERE team_id=?", (tid,)).fetchone()["c"]
            no_key = con.execute("SELECT u.email FROM members m JOIN users u ON u.id=m.user_id "
                                 "WHERE m.team_id=? AND u.pubkey IS NULL", (tid,)).fetchall()
            store = con.execute("SELECT COUNT(*) n, COALESCE(SUM(v.size),0) b FROM versions v "
                                "JOIN profiles p ON p.id=v.profile_id WHERE p.team_id=?", (tid,)).fetchone()
            running = [dict(r) for r in con.execute(
                "SELECT p.name, p.id, l.device, u.email, l.expires FROM locks l JOIN profiles p ON p.id=l.profile_id "
                "JOIN users u ON u.id=l.user_id WHERE p.team_id=? AND l.expires>? ORDER BY p.name", (tid, now))]
            invites = con.execute("SELECT COUNT(*) c FROM invites WHERE team_id=? AND used_by IS NULL AND expires>?",
                                  (tid, now)).fetchone()["c"]
            last_rot = con.execute("SELECT MAX(at) a FROM audit WHERE team_id=? AND action='team.key_rotated'",
                                   (tid,)).fetchone()["a"]
            recent = [dict(r) for r in con.execute(
                "SELECT a.action, a.detail, a.at, u.email FROM audit a LEFT JOIN users u ON u.id=a.user_id "
                "WHERE a.team_id=? ORDER BY a.id DESC LIMIT 8", (tid,))]
        return {"profiles": profiles, "members": members, "members_without_key": [r["email"] for r in no_key],
                "versions": store["n"], "bytes": store["b"], "running": running, "open_invites": invites,
                "key_epoch": t["key_epoch"], "rotating": t["rotating_by"] is not None,
                "last_rotation": last_rot, "recent": recent}

    @app.get("/teams/{tid}/audit")
    def get_audit(tid: int, limit: int = 200, category: Optional[str] = None, profile_id: Optional[int] = None,
                  user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")  # the team's history (who did what, invites, roles) stays with admins
            q = "SELECT a.*,u.email FROM audit a LEFT JOIN users u ON u.id=a.user_id WHERE a.team_id=?"
            args: list[Any] = [tid]
            if profile_id:
                q += " AND a.profile_id=?"
                args.append(profile_id)
            if category == "actions":
                q += " AND a.action LIKE 'action.%'"
            elif category == "infra":
                q += " AND a.action LIKE 'infra.%'"
            elif category == "safety":
                q += " AND a.action LIKE 'safety.%'"
            elif category == "team":
                q += " AND a.action NOT LIKE 'action.%' AND a.action NOT LIKE 'infra.%' AND a.action NOT LIKE 'safety.%'"
            q += " ORDER BY a.id DESC LIMIT ?"
            args.append(min(limit, 1000))
            rows = con.execute(q, args).fetchall()
        return [dict(r) for r in rows]

    @app.get("/teams/{tid}/audit/counts")
    def audit_counts(tid: int, profile_id: Optional[int] = None, user=Depends(current_user)):
        """How many events of each kind the whole history holds, for the Activity filters (the list itself is paged)."""
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            q = ("SELECT SUM(CASE WHEN action LIKE 'action.%' THEN 1 ELSE 0 END) actions, SUM(CASE WHEN action LIKE 'infra.%' THEN 1 ELSE 0 END) infra, "
                 "SUM(CASE WHEN action LIKE 'safety.%' THEN 1 ELSE 0 END) safety, COUNT(*) n FROM audit WHERE team_id=?")
            args: list[Any] = [tid]
            if profile_id:
                q += " AND profile_id=?"
                args.append(profile_id)
            r = dict(con.execute(q, args).fetchone())
        a, i, s = (int(r[k] or 0) for k in ("actions", "infra", "safety"))
        return {"all": int(r["n"]), "actions": a, "infra": i, "safety": s, "team": int(r["n"]) - a - i - s}

    @app.post("/teams/{tid}/audit")
    def post_audit_event(tid: int, body: AuditIn, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin", "member")
            cfg = pcfg(con, tid)["logging"]
            if not should_log_action(cfg, body.action):
                return {"ok": True, "logged": False, "reason": "suppressed by team logging SOP"}
            audit(con, tid, user["id"], body.action, body.profile_id, body.detail)
        return {"ok": True, "logged": True}

    # ------------------------------------------------------------ folders
    @app.get("/teams/{tid}/folders")
    def folders(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            return [dict(r) for r in con.execute("SELECT id,name FROM folders WHERE team_id=? ORDER BY name", (tid,))]

    @app.post("/teams/{tid}/folders")
    def make_folder(tid: int, body: FolderIn, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            fid = con.insert("INSERT INTO folders(team_id,name) VALUES(?,?)", (tid, body.name))
        return {"id": fid, "name": body.name}

    # ------------------------------------------------------------ profiles
    @app.get("/teams/{tid}/profiles")
    def list_profiles(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            role = need_role(con, tid, user)
            if role in ("owner", "admin"):
                rows = con.execute(f"SELECT {PCOLS}, 'edit' lvl FROM profiles WHERE team_id=? AND deleted=0 ORDER BY id",
                                   (tid,)).fetchall()
            else:
                cols = ", ".join("p." + c.strip() for c in PCOLS.split(","))
                rows = con.execute(
                    f"SELECT {cols}, CASE WHEN p.created_by=? THEN 'edit' ELSE s.level END lvl FROM profiles p "
                    "LEFT JOIN shares s ON s.profile_id=p.id AND s.user_id=? WHERE p.team_id=? AND p.deleted=0 "
                    "AND (p.created_by=? OR s.user_id IS NOT NULL) ORDER BY p.id",
                    (user["id"], user["id"], tid, user["id"])).fetchall()
            return [profile_out(con, r, r["lvl"]) for r in rows]

    @app.post("/teams/{tid}/profiles")
    def create_profile(tid: int, body: ProfileIn, x_key_epoch: str = Header(default=""), user=Depends(current_user)):
        if body.canvas not in ("noise", "real"):
            raise HTTPException(400, "canvas must be noise or real")
        now = time.time()
        with db.tx() as con:
            need_role(con, tid, user)
            not_rotating(con, tid)
            check_epoch(con, tid, x_key_epoch)
            pid = con.insert(
                "INSERT INTO profiles(team_id,name,os,folder_id,notes,tags,proxy,start_url,canvas,fingerprint,"
                "created_by,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, body.name, body.os, body.folder_id, body.notes, json.dumps(body.tags), body.proxy,
                 body.start_url, body.canvas, body.fingerprint, user["id"], now, now))
            audit(con, tid, user["id"], "profile.created", pid, body.name)
            return profile_out(con, con.execute(f"SELECT {PCOLS} FROM profiles WHERE id=?", (pid,)).fetchone(), "edit")

    @app.get("/profiles/{pid}")
    def get_profile(pid: int, user=Depends(current_user)):
        with db.tx() as con:
            p, lvl = profile_access(con, pid, user)
            return profile_out(con, p, lvl)

    @app.get("/profiles/{pid}/launch")
    def launch_info(pid: int, user=Depends(current_user)):
        """Everything a client needs to start the browser (run access is enough)."""
        with db.tx() as con:
            p, lvl = profile_access(con, pid, user)
            out = profile_out(con, p, "edit")
            out["fingerprint"] = con.execute("SELECT fingerprint FROM profiles WHERE id=?", (pid,)).fetchone()["fingerprint"]
            out["key_epoch"] = team_row(con, p["team_id"])["key_epoch"]
        out["access"] = lvl
        return out

    @app.patch("/profiles/{pid}")
    def patch_profile(pid: int, body: ProfilePatch, x_key_epoch: str = Header(default=""), user=Depends(current_user)):
        with db.tx() as con:
            p, lvl = profile_access(con, pid, user)
            need_edit(lvl)
            sets, vals = [], []
            if body.canvas is not None and body.canvas not in ("noise", "real"):
                raise HTTPException(400, "canvas must be noise or real")
            for k in ("name", "folder_id", "notes", "start_url", "canvas"):
                v = getattr(body, k)
                if v is not None:
                    sets.append(f"{k}=?")
                    vals.append(v)
            if body.tags is not None:
                sets.append("tags=?")
                vals.append(json.dumps(body.tags))
            if body.clear_proxy:
                sets.append("proxy=NULL")
            elif body.proxy is not None:
                not_rotating(con, p["team_id"])
                check_epoch(con, p["team_id"], x_key_epoch)
                sets.append("proxy=?")
                vals.append(body.proxy)
            sets.append("updated=?")
            vals.append(time.time())
            con.execute(f"UPDATE profiles SET {','.join(sets)} WHERE id=?", (*vals, pid))
            audit(con, p["team_id"], user["id"], "profile.edited", pid,
                  ",".join(k for k, v in body.model_dump().items() if v not in (None, False)))
            return profile_out(con, con.execute(f"SELECT {PCOLS} FROM profiles WHERE id=?", (pid,)).fetchone(), lvl)

    @app.delete("/profiles/{pid}")
    def delete_profile(pid: int, user=Depends(current_user)):
        with db.tx() as con:
            p, lvl = profile_access(con, pid, user)
            need_edit(lvl)
            con.execute("UPDATE profiles SET deleted=1, updated=? WHERE id=?", (time.time(), pid))
            con.execute("DELETE FROM locks WHERE profile_id=?", (pid,))
            audit(con, p["team_id"], user["id"], "profile.deleted", pid, p["name"])
        return {"ok": True}

    # ------------------------------------------------------------ sharing
    @app.get("/profiles/{pid}/shares")
    def shares(pid: int, user=Depends(current_user)):
        with db.tx() as con:
            _, lvl = profile_access(con, pid, user)
            need_edit(lvl)
            rows = con.execute("SELECT s.user_id,s.level,u.email,u.name FROM shares s JOIN users u ON u.id=s.user_id "
                               "WHERE profile_id=?", (pid,)).fetchall()
        return [dict(r) for r in rows]

    @app.post("/profiles/{pid}/shares")
    def share(pid: int, body: ShareIn, user=Depends(current_user)):
        if body.level not in LEVELS:
            raise HTTPException(400, "level must be run or edit")
        with db.tx() as con:
            p, lvl = profile_access(con, pid, user)
            need_edit(lvl)
            if not role_in(con, p["team_id"], body.user_id):
                raise HTTPException(400, "can only share with members of the same team")
            con.execute("INSERT INTO shares(profile_id,user_id,level) VALUES(?,?,?) "
                        "ON CONFLICT(profile_id,user_id) DO UPDATE SET level=excluded.level",
                        (pid, body.user_id, body.level))
            audit(con, p["team_id"], user["id"], "profile.shared", pid, f"user {body.user_id}:{body.level}")
        return {"ok": True}

    @app.delete("/profiles/{pid}/shares/{uid}")
    def unshare(pid: int, uid: int, user=Depends(current_user)):
        with db.tx() as con:
            p, lvl = profile_access(con, pid, user)
            need_edit(lvl)
            con.execute("DELETE FROM shares WHERE profile_id=? AND user_id=?", (pid, uid))
            audit(con, p["team_id"], user["id"], "profile.unshared", pid, f"user {uid}")
        return {"ok": True}

    # ------------------------------------------------------------ run lock
    @app.post("/profiles/{pid}/lock")
    def lock(pid: int, body: LockIn, user=Depends(current_user)):
        now = time.time()
        tok = secrets.token_urlsafe(16)
        with db.tx() as con:
            p, _ = profile_access(con, pid, user)
            not_rotating(con, p["team_id"])
            # Atomic: take the lock if free, expired, or already ours on this device.
            got = con.execute(
                "INSERT INTO locks(profile_id,user_id,device,token,expires) VALUES(?,?,?,?,?) "
                "ON CONFLICT(profile_id) DO UPDATE SET user_id=excluded.user_id, device=excluded.device, "
                "token=excluded.token, expires=excluded.expires "
                "WHERE locks.expires <= ? OR (locks.user_id = excluded.user_id AND locks.device = excluded.device) "
                "RETURNING token", (pid, user["id"], body.device, tok, now + LOCK_TTL, now)).fetchone()
            if not got:
                l = con.execute("SELECT l.device,u.email FROM locks l JOIN users u ON u.id=l.user_id WHERE profile_id=?",
                                (pid,)).fetchone()
                raise HTTPException(409, f"profile is running: {l['email']} on {l['device']}")
            audit(con, p["team_id"], user["id"], "profile.started", pid, body.device)
            epoch = team_row(con, p["team_id"])["key_epoch"]
        return {"lock": tok, "ttl": LOCK_TTL, "version": p["version"], "key_epoch": epoch}

    @app.post("/profiles/{pid}/lock/heartbeat")
    def heartbeat(pid: int, x_lock: str = Header(default=""), user=Depends(current_user)):
        with db.tx() as con:
            profile_access(con, pid, user)
            check_lock(con, pid, user, x_lock)
            con.execute("UPDATE locks SET expires=? WHERE profile_id=?", (time.time() + LOCK_TTL, pid))
        return {"ok": True}

    @app.delete("/profiles/{pid}/lock")
    def unlock(pid: int, x_lock: str = Header(default=""), force: bool = False, user=Depends(current_user)):
        with db.tx() as con:
            p, _ = profile_access(con, pid, user)
            if force:
                need_role(con, p["team_id"], user, "owner", "admin")
            else:
                check_lock(con, pid, user, x_lock)
            con.execute("DELETE FROM locks WHERE profile_id=?", (pid,))
            audit(con, p["team_id"], user["id"], "profile.force_unlocked" if force else "profile.stopped", pid)
        return {"ok": True}

    # ------------------------------------------------------------ data sync
    def prune_versions(con, pid: int) -> list[str]:
        old = con.execute("SELECT version FROM versions WHERE profile_id=? ORDER BY version DESC LIMIT 100000 OFFSET ?",
                          (pid, KEEP_VERSIONS)).fetchall()
        for o in old:
            con.execute("DELETE FROM versions WHERE profile_id=? AND version=?", (pid, o["version"]))
        return [f"data-{pid}-{o['version']}.zip" for o in old]

    @app.put("/profiles/{pid}/data")
    async def upload(pid: int, request: Request, x_lock: str = Header(default=""), x_base_version: int = Header(default=-1),
                     x_key_epoch: str = Header(default=""), user=Depends(current_user)):
        data = await request.body()
        sha = hashlib.sha256(data).hexdigest()
        with db.tx() as con:
            p, _ = profile_access(con, pid, user)
            check_lock(con, pid, user, x_lock)
            check_epoch(con, p["team_id"], x_key_epoch)
            row = con.execute("UPDATE profiles SET version=version+1, updated=? WHERE id=? AND version=? RETURNING version",
                              (time.time(), pid, x_base_version)).fetchone()
            if not row:
                raise HTTPException(409, f"stale base version {x_base_version}; server has {p['version']}")
            v = row["version"]
            blobs.put(f"data-{pid}-{v}.zip", data)  # inside the tx: a failed write rolls the version back
            con.execute("INSERT INTO versions(profile_id,version,sha256,size,created_by,created) VALUES(?,?,?,?,?,?)",
                        (pid, v, sha, len(data), user["id"], time.time()))
            drop = prune_versions(con, pid)
            audit(con, p["team_id"], user["id"], "profile.synced", pid, f"v{v} {len(data)}B")
        for k in drop:
            blobs.delete(k)
        track_ev("server_profile_uploaded", user["id"], p["team_id"], profile_id=pid, size_bytes=len(data), version=v, pruned_count=len(drop))
        return {"version": v, "sha256": sha}

    @app.get("/profiles/{pid}/data")
    def download(pid: int, version: Optional[int] = None, user=Depends(current_user)):
        with db.tx() as con:
            p, _ = profile_access(con, pid, user)
            v = version or p["version"]
        if v == 0:
            return Response(status_code=204, headers={"X-Version": "0"})
        data = blobs.get(f"data-{pid}-{v}.zip")
        if data is None:
            raise HTTPException(404, "version not found")
        track_ev("server_profile_downloaded", user["id"], p["team_id"], profile_id=pid, size_bytes=len(data), version=v,
           is_old_version=version is not None)
        return Response(data, media_type="application/octet-stream", headers={"X-Version": str(v)})

    @app.get("/profiles/{pid}/versions")
    def versions(pid: int, user=Depends(current_user)):
        with db.tx() as con:
            profile_access(con, pid, user)
            rows = con.execute("SELECT v.version,v.size,v.sha256,v.created,u.email FROM versions v "
                               "JOIN users u ON u.id=v.created_by WHERE profile_id=? ORDER BY version DESC",
                               (pid,)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ team keys
    @app.get("/teams/{tid}/keys/me")
    def my_key(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            epoch = team_row(con, tid)["key_epoch"]
            r = con.execute("SELECT epoch, kind, wrapped FROM team_keys WHERE team_id=? AND user_id=?",
                            (tid, user["id"])).fetchone()
        if not r or r["epoch"] != epoch:
            raise HTTPException(404, "no current team key for you: ask an admin to rotate the key or re-invite you")
        return dict(r)

    @app.put("/teams/{tid}/keys/me")
    def put_key(tid: int, body: KeyIn, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            if body.epoch != team_row(con, tid)["key_epoch"]:
                raise HTTPException(409, "stale key epoch")
            con.execute("INSERT INTO team_keys(team_id,user_id,epoch,kind,wrapped) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(team_id,user_id) DO UPDATE SET epoch=excluded.epoch, kind=excluded.kind, "
                        "wrapped=excluded.wrapped", (tid, user["id"], body.epoch, "vault", body.wrapped))
        return {"ok": True}

    # ------------------------------------------------------------ key rotation
    def rotator(con, tid: int, user: dict, epoch: Optional[int] = None):
        t = team_row(con, tid)
        if t["rotating_by"] != user["id"]:
            raise HTTPException(409, "no rotation in progress by you")
        if epoch is not None and t["rotating_epoch"] != epoch:
            raise HTTPException(409, "rotation epoch mismatch")
        return t

    @app.get("/teams/{tid}/rotation/preview")
    def rotation_preview(tid: int, user=Depends(current_user)):
        """What a key rotation would do, without starting it (read-only)."""
        now = time.time()
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            profiles = con.execute("SELECT COUNT(*) c FROM profiles WHERE team_id=? AND deleted=0", (tid,)).fetchone()["c"]
            mems = [dict(r) for r in con.execute(
                "SELECT u.id user_id, u.email, (u.pubkey IS NOT NULL) has_key FROM members m JOIN users u "
                "ON u.id=m.user_id WHERE m.team_id=? ORDER BY u.email", (tid,))]
            invites = con.execute("SELECT COUNT(*) c FROM invites WHERE team_id=? AND used_by IS NULL AND expires>?",
                                  (tid, now)).fetchone()["c"]
            running = [dict(r) for r in con.execute(
                "SELECT p.name, l.device FROM locks l JOIN profiles p ON p.id=l.profile_id "
                "WHERE p.team_id=? AND l.expires>?", (tid, now))]
            epoch = team_row(con, tid)["key_epoch"]
        return {"epoch": epoch, "profiles": profiles,
                "rekey": [m for m in mems if m["has_key"] and m["user_id"] != user["id"]],
                "without_key": [m for m in mems if not m["has_key"] and m["user_id"] != user["id"]],
                "invites_to_revoke": invites, "running": running}

    @app.post("/teams/{tid}/rotation/start")
    def rotation_start(tid: int, user=Depends(current_user)):
        now = time.time()
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            live = con.execute("SELECT p.name, l.device FROM locks l JOIN profiles p ON p.id=l.profile_id "
                               "WHERE p.team_id=? AND l.expires>?", (tid, now)).fetchall()
            if live:
                raise HTTPException(409, "stop running profiles first: " +
                                    ", ".join(f"{r['name']} ({r['device']})" for r in live))
            t = con.execute("UPDATE teams SET rotating_by=?, rotating_epoch=key_epoch+1 WHERE id=? AND rotating_by IS NULL "
                            "RETURNING rotating_epoch", (user["id"], tid)).fetchone()
            if not t:
                raise HTTPException(409, "a rotation is already in progress")
            con.execute("DELETE FROM rotation_stage WHERE team_id=?", (tid,))
            profiles = [dict(r) for r in con.execute("SELECT id, version FROM profiles WHERE team_id=? AND deleted=0 "
                                                     "ORDER BY id", (tid,))]
            mems = [dict(r) for r in con.execute("SELECT u.id user_id, u.pubkey FROM members m JOIN users u "
                                                 "ON u.id=m.user_id WHERE m.team_id=?", (tid,))]
            audit(con, tid, user["id"], "team.key_rotation_started", detail=f"epoch {t['rotating_epoch']}")
        return {"epoch": t["rotating_epoch"], "profiles": profiles, "members": mems}

    @app.put("/teams/{tid}/rotation/profiles/{pid}")
    def rotation_stage_profile(tid: int, pid: int, body: StageIn, user=Depends(current_user)):
        with db.tx() as con:
            t = rotator(con, tid, user)
            if not con.execute("SELECT 1 FROM profiles WHERE id=? AND team_id=? AND deleted=0", (pid, tid)).fetchone():
                raise HTTPException(404, "profile not in team")
            has = 1 if blobs.get(f"stage-{tid}-{t['rotating_epoch']}-{pid}.zip") is not None else 0
            con.execute("INSERT INTO rotation_stage(team_id,profile_id,epoch,fingerprint,proxy,has_data) VALUES(?,?,?,?,?,?) "
                        "ON CONFLICT(team_id,profile_id) DO UPDATE SET epoch=excluded.epoch, "
                        "fingerprint=excluded.fingerprint, proxy=excluded.proxy, has_data=excluded.has_data",
                        (tid, pid, t["rotating_epoch"], body.fingerprint, body.proxy, has))
        return {"ok": True, "has_data": bool(has)}

    @app.put("/teams/{tid}/rotation/profiles/{pid}/data")
    async def rotation_stage_data(tid: int, pid: int, request: Request, user=Depends(current_user)):
        data = await request.body()
        with db.tx() as con:
            t = rotator(con, tid, user)
            if not con.execute("SELECT 1 FROM profiles WHERE id=? AND team_id=? AND deleted=0", (pid, tid)).fetchone():
                raise HTTPException(404, "profile not in team")
        blobs.put(f"stage-{tid}-{t['rotating_epoch']}-{pid}.zip", data)
        return {"ok": True}

    @app.post("/teams/{tid}/rotation/commit")
    def rotation_commit(tid: int, body: CommitIn, user=Depends(current_user)):
        now = time.time()
        drop: list[str] = []
        with db.tx() as con:
            t = rotator(con, tid, user, body.epoch)
            live = {r["id"]: r for r in con.execute(f"SELECT {PCOLS} FROM profiles WHERE team_id=? AND deleted=0", (tid,))}
            staged = {r["profile_id"]: r for r in con.execute("SELECT * FROM rotation_stage WHERE team_id=? AND epoch=?",
                                                              (tid, body.epoch))}
            missing = sorted(set(live) - set(staged))
            if missing:
                raise HTTPException(400, f"profiles not re-encrypted: {missing}")
            for pid, p in live.items():
                if p["version"] > 0 and not staged[pid]["has_data"]:
                    raise HTTPException(400, f"profile {pid} has data but none was staged")
            tpl_ids = {r["id"] for r in con.execute("SELECT id FROM templates WHERE team_id=?", (tid,))}
            run_ids = {r["id"] for r in con.execute("SELECT id FROM runners WHERE team_id=?", (tid,))}
            if {x.id for x in body.templates} != tpl_ids or {x.id for x in body.runners} != run_ids:
                raise HTTPException(400, "every template and runner must be re-encrypted")
            cfg = pcfg(con, tid)
            if cfg["setup"] and not body.pigeon_setup:
                raise HTTPException(400, "the team's shared agent setup must be re-encrypted")
            mems = {r["user_id"]: r["pubkey"] for r in con.execute(
                "SELECT u.id user_id, u.pubkey FROM members m JOIN users u ON u.id=m.user_id WHERE m.team_id=?", (tid,))}
            grants = {g.user_id: g.sealed for g in body.grants}
            if set(grants) - set(mems):
                raise HTTPException(400, "grant for a non-member")
            for pid, st in staged.items():
                if pid not in live:
                    continue
                con.execute("UPDATE profiles SET fingerprint=?, proxy=?, updated=? WHERE id=?",
                            (st["fingerprint"], st["proxy"], now, pid))
                if st["has_data"]:
                    v = con.execute("UPDATE profiles SET version=version+1 WHERE id=? RETURNING version", (pid,)).fetchone()["version"]
                    src = f"stage-{tid}-{body.epoch}-{pid}.zip"
                    data = blobs.get(src)
                    blobs.put(f"data-{pid}-{v}.zip", data)
                    old = con.execute("SELECT version FROM versions WHERE profile_id=?", (pid,)).fetchall()
                    drop += [f"data-{pid}-{o['version']}.zip" for o in old] + [src]
                    con.execute("DELETE FROM versions WHERE profile_id=?", (pid,))  # old ones are under the old key
                    con.execute("INSERT INTO versions(profile_id,version,sha256,size,created_by,created) VALUES(?,?,?,?,?,?)",
                                (pid, v, hashlib.sha256(data).hexdigest(), len(data), user["id"], now))
            for x in body.templates:
                con.execute("UPDATE templates SET payload=? WHERE id=?", (x.payload, x.id))
            for x in body.runners:
                con.execute("UPDATE runners SET secret=? WHERE id=?", (x.payload, x.id))
            if cfg["setup"]:
                con.execute("UPDATE pigeon_config SET setup=? WHERE team_id=?", (body.pigeon_setup, tid))
            con.execute("DELETE FROM team_keys WHERE team_id=?", (tid,))
            con.execute("INSERT INTO team_keys(team_id,user_id,epoch,kind,wrapped) VALUES(?,?,?,?,?)",
                        (tid, user["id"], body.epoch, "vault", body.self_wrapped))
            for uid, sealed in grants.items():
                if uid != user["id"]:
                    con.execute("INSERT INTO team_keys(team_id,user_id,epoch,kind,wrapped) VALUES(?,?,?,?,?)",
                                (tid, uid, body.epoch, "sealed", sealed))
            revoked = con.execute("DELETE FROM invites WHERE team_id=? AND used_by IS NULL RETURNING code", (tid,)).fetchall()
            con.execute("DELETE FROM rotation_stage WHERE team_id=?", (tid,))
            con.execute("UPDATE teams SET key_epoch=?, rotating_by=NULL, rotating_epoch=NULL WHERE id=?", (body.epoch, tid))
            no_key = sorted(u for u in mems if u != user["id"] and u not in grants)
            audit(con, tid, user["id"], "team.key_rotated",
                  detail=f"epoch {body.epoch}; {len(grants)} members re-keyed; {len(revoked)} invites revoked"
                         + (f"; no key for users {no_key}" if no_key else ""))
        for k in drop:
            blobs.delete(k)
        return {"epoch": body.epoch, "rekeyed": sorted(grants), "without_key": no_key, "invites_revoked": len(revoked)}

    @app.post("/teams/{tid}/rotation/abort")
    def rotation_abort(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            role = need_role(con, tid, user)
            t = team_row(con, tid)
            if t["rotating_by"] is None:
                return {"ok": True}
            if t["rotating_by"] != user["id"] and role != "owner":
                raise HTTPException(403, "only the rotator or an owner can abort")
            epoch = t["rotating_epoch"]
            con.execute("DELETE FROM rotation_stage WHERE team_id=?", (tid,))
            con.execute("UPDATE teams SET rotating_by=NULL, rotating_epoch=NULL WHERE id=?", (tid,))
            audit(con, tid, user["id"], "team.key_rotation_aborted", detail=f"epoch {epoch}")
        for k in blobs.keys(f"stage-{tid}-{epoch}-"):
            blobs.delete(k)
        return {"ok": True}

    # ------------------------------------------------------------ templates
    @app.get("/teams/{tid}/templates")
    def templates(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            return [dict(r) for r in con.execute("SELECT id,name,payload FROM templates WHERE team_id=? ORDER BY name",
                                                 (tid,))]

    @app.post("/teams/{tid}/templates")
    def add_template(tid: int, body: TemplateIn, x_key_epoch: str = Header(default=""), user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            not_rotating(con, tid)
            check_epoch(con, tid, x_key_epoch)
            i = con.insert("INSERT INTO templates(team_id,name,payload,created_by,created) VALUES(?,?,?,?,?)",
                           (tid, body.name, body.payload, user["id"], time.time()))
            audit(con, tid, user["id"], "template.created", detail=body.name)
        return {"id": i, "name": body.name}

    @app.delete("/templates/{xid}")
    def del_template(xid: int, user=Depends(current_user)):
        with db.tx() as con:
            r = con.execute("SELECT * FROM templates WHERE id=?", (xid,)).fetchone()
            if not r:
                raise HTTPException(404, "template not found")
            need_role(con, r["team_id"], user, "owner", "admin")
            con.execute("DELETE FROM templates WHERE id=?", (xid,))
            audit(con, r["team_id"], user["id"], "template.deleted", detail=r["name"])
        return {"ok": True}

    # ------------------------------------------------------------ cloud runners
    @app.get("/teams/{tid}/runners")
    def runners(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            return [dict(r) for r in con.execute("SELECT id,name,url,secret FROM runners WHERE team_id=? ORDER BY id", (tid,))]

    @app.post("/teams/{tid}/runners")
    def add_runner(tid: int, body: RunnerIn, x_key_epoch: str = Header(default=""), user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            not_rotating(con, tid)
            check_epoch(con, tid, x_key_epoch)
            i = con.insert("INSERT INTO runners(team_id,name,url,secret,created_by) VALUES(?,?,?,?,?)",
                           (tid, body.name, body.url.rstrip("/"), body.secret, user["id"]))
            audit(con, tid, user["id"], "runner.added", detail=f"{body.name} {body.url}")
        return {"id": i}

    @app.delete("/runners/{rid}")
    def del_runner(rid: int, user=Depends(current_user)):
        with db.tx() as con:
            r = con.execute("SELECT * FROM runners WHERE id=?", (rid,)).fetchone()
            if not r:
                raise HTTPException(404, "runner not found")
            need_role(con, r["team_id"], user, "owner", "admin")
            con.execute("DELETE FROM runners WHERE id=?", (rid,))
            audit(con, r["team_id"], user["id"], "runner.removed", detail=r["name"])
        return {"ok": True}

    # ------------------------------------------------------------ pigeon: the team's shared memory
    # Every Pigeon session on every account reports here, so nobody DMs the same person twice, comments in the same thread twice,
    # targets one of our own accounts, or loses track of what the team has already said in a subreddit. Who/where/when stays
    # readable (de-duplication, limits and counts need it); message text arrives sealed with the team key.
    def pnorm(kind: str, target: str) -> str:
        t = target.strip().lower()
        if kind in ("dm", "lead", "reply"):
            return t.removeprefix("/").removeprefix("u/").removeprefix("user/").strip("/")
        if kind in ("comment", "upvote"):  # a thread or comment, however it was linked
            return re.sub(r"^https?://[^/]+", "", t.split("?")[0].split("#")[0]).rstrip("/")
        return " ".join(t.split())

    def pev(con, row) -> dict:
        d = dict(row)
        pr = con.execute("SELECT name FROM profiles WHERE id=?", (d["profile_id"],)).fetchone() if d.get("profile_id") else None
        u = con.execute("SELECT email FROM users WHERE id=?", (d["user_id"],)).fetchone() if d.get("user_id") else None
        d["profile"] = pr["name"] if pr else None
        d["by"] = u["email"] if u else None
        return d

    def pcfg(con, tid: int) -> dict:
        r = con.execute("SELECT * FROM pigeon_config WHERE team_id=?", (tid,)).fetchone()
        if not r:
            return {"version": 0, "setup": "", "limits": {}, "logging": dict(DEFAULT_LOGGING_CONFIG), "updated": 0.0}
        r_keys = r.keys() if hasattr(r, "keys") else [col[0] for col in con.raw.description]
        log_raw = r["logging"] if "logging" in r_keys and r["logging"] else "{}"
        try:
            log_dict = json.loads(log_raw)
        except Exception:
            log_dict = {}
        return {"version": r["version"], "setup": r["setup"], "limits": json.loads(r["limits"]),
                "logging": normalize_logging_config(log_dict), "updated": r["updated"]}

    def pused(con, tid: int, kind: str, since: float, subreddit: str = "") -> int:
        q, args = ("SELECT COUNT(*) n FROM pigeon_events WHERE team_id=? AND kind=? AND status IN ('claimed','done') AND at>?",
                   [tid, kind, since])
        if subreddit:
            q += " AND subreddit=?"
            args.append(subreddit)
        return con.execute(q, args).fetchone()["n"]

    def pcheck_limits(con, tid: int, body: PigeonClaim, sub: str) -> None:
        """Team-wide caps (set by an admin), over a rolling 24 hours. 429 says which limit and how much is used."""
        lim = pcfg(con, tid)["limits"]
        since = time.time() - 86400
        checks = {"dm": [("team", "team_dm_per_day", ""), ("subreddit", "subreddit_dm_per_day", sub)],
                  "comment": [("team", "team_comment_per_day", "")],
                  "post": [("team", "team_post_per_day", ""), ("subreddit", "subreddit_post_per_day", sub)]}.get(body.kind, [])
        for scope, key, only_sub in checks:
            cap = lim.get(key)
            if cap and (scope == "team" or sub):
                used = pused(con, tid, body.kind, since, only_sub)
                if used >= cap:
                    track_ev("server_pigeon_limit_hit", None, tid, kind=body.kind, scope=scope, cap_count=cap, used_count=used)
                    raise HTTPException(429, json.dumps({"limit": {"scope": scope, "kind": body.kind, "cap": cap, "used": used,
                                                                   "subreddit": only_sub}}))

    @app.post("/teams/{tid}/pigeon/claim")
    def pigeon_claim(tid: int, body: PigeonClaim, user=Depends(current_user)):
        """Atomically reserve a target before acting on it. 409 if the team already has it, or it is one of our own
        accounts; 429 if a team-wide limit is reached."""
        with db.tx() as con:
            need_role(con, tid, user)
            if body.profile_id is not None:
                p, _ = profile_access(con, body.profile_id, user)
                if p["team_id"] != tid:
                    raise HTTPException(404, "profile not found")
            key, now = pnorm(body.kind, body.target), time.time()
            sub = body.subreddit.lower().removeprefix("r/")
            tu = pnorm("dm", body.target_user or (body.target if body.kind in ("dm", "lead") else ""))
            if tu:
                own = con.execute("SELECT a.username, p.name profile FROM pigeon_accounts a LEFT JOIN profiles p ON p.id=a.profile_id "
                                  "WHERE a.team_id=? AND a.username=?", (tid, tu)).fetchone()
                if own:
                    raise HTTPException(409, json.dumps({"own_account": dict(own)}))
            if body.at is None:  # real-time claims count against the limits; backfilled history does not
                pcheck_limits(con, tid, body, sub)
            at = min(body.at, now) if body.at else now
            # ON CONFLICT DO NOTHING (not catching an error): on Postgres a failed statement would abort the whole transaction
            row = con.execute(
                "INSERT INTO pigeon_events(team_id,kind,target,subreddit,title,body,url,profile_id,user_id,status,at,updated) "
                "VALUES(?,?,?,?,?,?,?,?,?,'claimed',?,?) "
                "ON CONFLICT (team_id,kind,target) WHERE status IN ('claimed','done','blocked') DO NOTHING RETURNING id",
                (tid, body.kind, key, sub, body.title, body.body, body.url, body.profile_id, user["id"], at, now)).fetchone()
            if row:
                track_ev("server_pigeon_claimed", user["id"], tid, kind=body.kind, ok=True, is_backfill=body.at is not None, has_subreddit=bool(sub))
                return {"claimed": True, "id": row["id"]}
            ex = con.execute("SELECT * FROM pigeon_events WHERE team_id=? AND kind=? AND target=? "
                             "AND status IN ('claimed','done','blocked') ORDER BY id DESC LIMIT 1", (tid, body.kind, key)).fetchone()
            if body.kind == "lead" and ex["at"] < now - LEAD_TTL:  # a lead nobody acted on for a week is up for grabs
                con.execute("UPDATE pigeon_events SET profile_id=?,user_id=?,subreddit=?,title=?,body=?,url=?,at=?,updated=?,status='claimed' WHERE id=?",
                            (body.profile_id, user["id"], sub, body.title, body.body, body.url, at, now, ex["id"]))
                track_ev("server_pigeon_claimed", user["id"], tid, kind=body.kind, ok=True, is_stale_lead=True)
                return {"claimed": True, "id": ex["id"]}
            track_ev("server_pigeon_claimed", user["id"], tid, kind=body.kind, ok=False, error_kind="duplicate", is_dedupe_hit=True)
            raise HTTPException(409, json.dumps({"existing": pev(con, ex)}))

    @app.post("/teams/{tid}/pigeon/events/{eid}")
    def pigeon_finish(tid: int, eid: int, body: PigeonFinish, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            ev = con.execute("SELECT * FROM pigeon_events WHERE id=? AND team_id=?", (eid, tid)).fetchone()
            if not ev:
                raise HTTPException(404, "event not found")
            # only the claimer, or an admin (to release a claim that got stuck), may settle it
            if ev["user_id"] != user["id"]:
                need_role(con, tid, user, "owner", "admin")
            con.execute("UPDATE pigeon_events SET status=?,error=?,updated=? WHERE id=?", (body.status, body.error, time.time(), eid))
        track_ev("server_pigeon_finished", user["id"], tid, kind=ev["kind"], status=body.status, has_error=bool(body.error))
        return {"ok": True}

    @app.post("/teams/{tid}/pigeon/seen")
    def pigeon_seen(tid: int, body: PigeonSeen, user=Depends(current_user)):
        """Which of these targets has the team already acted on (or is acting on right now)?"""
        with db.tx() as con:
            need_role(con, tid, user)
            out = {}
            for t in body.targets:
                q, args = ("SELECT * FROM pigeon_events WHERE team_id=? AND kind=? AND target=? "
                           "AND status IN ('claimed','done','blocked')", [tid, body.kind, pnorm(body.kind, t)])
                if body.kind == "lead":
                    q += " AND at>?"
                    args.append(time.time() - LEAD_TTL)
                r = con.execute(q + " LIMIT 1", args).fetchone()
                if r:
                    out[t] = pev(con, r)
        track_ev("server_pigeon_seen_checked", user["id"], tid, kind=body.kind, target_count=len(body.targets), seen_count=len(out))
        return {"seen": out}

    @app.get("/teams/{tid}/pigeon/events")
    def pigeon_events(tid: int, kind: str = "", subreddit: str = "", profile_id: int = 0, status: str = "",
                      days: float = 0, limit: int = 100, user=Depends(current_user)):
        q, args = "SELECT * FROM pigeon_events WHERE team_id=?", [tid]
        for col, val in (("kind", kind), ("subreddit", subreddit.lower().removeprefix("r/")), ("status", status)):
            if val:
                q += f" AND {col}=?"
                args.append(val)
        if profile_id:
            q += " AND profile_id=?"
            args.append(profile_id)
        if days:
            q += " AND at>?"
            args.append(time.time() - days * 86400)
        with db.tx() as con:
            need_role(con, tid, user)
            rows = con.execute(q + " ORDER BY id DESC LIMIT ?", (*args, min(limit, 1000))).fetchall()
            return [pev(con, r) for r in rows]

    @app.get("/teams/{tid}/pigeon/summary")
    def pigeon_summary(tid: int, days: float = 14, user=Depends(current_user)):
        since = time.time() - days * 86400
        live = "status IN ('claimed','done','blocked')"
        n = lambda k: f"COUNT(CASE WHEN kind='{k}' THEN 1 END)"  # portable: SUM(boolean) isn't valid on Postgres
        cols = f"{n('dm')} dms, {n('comment')} comments, {n('post')} posts, {n('reply')} replies, {n('upvote')} upvotes, MAX(at) last_at"
        with db.tx() as con:
            need_role(con, tid, user)
            kinds = {r["kind"]: r["n"] for r in con.execute(
                f"SELECT kind, COUNT(*) n FROM pigeon_events WHERE team_id=? AND at>? AND {live} GROUP BY kind", (tid, since))}
            subs = [dict(r) for r in con.execute(
                f"SELECT subreddit, {cols} FROM pigeon_events WHERE team_id=? AND at>? AND {live} AND subreddit!='' "
                f"AND kind!='lead' GROUP BY subreddit ORDER BY MAX(at) DESC", (tid, since))]
            profs = [dict(r) for r in con.execute(
                f"SELECT e.profile_id, p.name profile, "
                + ", ".join(f"COUNT(CASE WHEN e.kind='{k}' THEN 1 END) {c}" for k, c in
                            (("dm", "dms"), ("comment", "comments"), ("post", "posts"), ("reply", "replies"), ("upvote", "upvotes")))
                + f", MAX(e.at) last_at FROM pigeon_events e LEFT JOIN profiles p ON p.id=e.profile_id "
                f"WHERE e.team_id=? AND e.at>? AND e.{live} AND e.kind!='lead' GROUP BY e.profile_id, p.name "
                f"ORDER BY MAX(e.at) DESC", (tid, since))]
            stuck = con.execute("SELECT COUNT(*) n FROM pigeon_events WHERE team_id=? AND status='claimed' AND at<?",
                                (tid, time.time() - 3600)).fetchone()["n"]
            lim = pcfg(con, tid)["limits"]
            now24 = time.time() - 86400
            today = {k: pused(con, tid, k, now24) for k in ("dm", "comment", "post")}
        return {"days": days, "by_kind": kinds, "by_subreddit": subs, "by_profile": profs, "stuck_claims": stuck,
                "limits": lim, "last_24h": today}

    # ---- our own Reddit accounts, so none of them ever targets another
    @app.put("/teams/{tid}/pigeon/accounts/{pid}")
    def pigeon_set_account(tid: int, pid: int, body: PigeonAccount, user=Depends(current_user)):
        name = pnorm("dm", body.username)
        if not re.fullmatch(r"[a-z0-9_-]{3,40}", name):
            raise HTTPException(400, "that doesn't look like a Reddit username")
        with db.tx() as con:
            need_role(con, tid, user)
            p, _ = profile_access(con, pid, user)
            if p["team_id"] != tid:
                raise HTTPException(404, "profile not found")
            clash = con.execute("SELECT profile_id FROM pigeon_accounts WHERE team_id=? AND username=? AND profile_id!=?",
                                (tid, name, pid)).fetchone()
            if clash:
                raise HTTPException(409, f"u/{name} is already registered to another profile")
            con.execute("INSERT INTO pigeon_accounts(team_id,profile_id,username,updated) VALUES(?,?,?,?) "
                        "ON CONFLICT(profile_id) DO UPDATE SET username=excluded.username, updated=excluded.updated",
                        (tid, pid, name, time.time()))
        return {"ok": True, "username": name}

    @app.get("/teams/{tid}/pigeon/accounts")
    def pigeon_accounts(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            rows = con.execute("SELECT a.profile_id, p.name profile, a.username FROM pigeon_accounts a "
                               "LEFT JOIN profiles p ON p.id=a.profile_id WHERE a.team_id=? ORDER BY a.username", (tid,)).fetchall()
        return [dict(r) for r in rows]

    # ---- one shared setup for the team (sealed) and the team-wide limits (plain, enforced here)
    @app.get("/teams/{tid}/pigeon/config")
    def pigeon_get_config(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user)
            return pcfg(con, tid)

    @app.put("/teams/{tid}/pigeon/config")
    def pigeon_put_config(tid: int, body: PigeonConfigIn, x_key_epoch: str = Header(default=""), user=Depends(current_user)):
        """Owners and admins publish the team's shared setup and limits. Optimistic: base_version must be the current one."""
        if body.setup is not None and len(body.setup) > 400_000:
            raise HTTPException(413, "team setup is too large")
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            not_rotating(con, tid)
            if body.setup is not None:
                check_epoch(con, tid, x_key_epoch)  # ciphertext must be made with the team's current key
            cur = pcfg(con, tid)
            if body.base_version != cur["version"]:
                raise HTTPException(409, f"someone published a newer setup (version {cur['version']}); pull it first")
            setup = cur["setup"] if body.setup is None else body.setup
            limits = cur["limits"] if body.limits is None else {k: v for k, v in body.limits.items() if isinstance(v, int) and v > 0}
            logging_cfg = cur["logging"] if body.logging is None else normalize_logging_config(body.logging)
            con.execute("INSERT INTO pigeon_config(team_id,setup,limits,logging,version,updated,updated_by) VALUES(?,?,?,?,?,?,?) "
                        "ON CONFLICT(team_id) DO UPDATE SET setup=excluded.setup, limits=excluded.limits, logging=excluded.logging, version=excluded.version, "
                        "updated=excluded.updated, updated_by=excluded.updated_by",
                        (tid, setup, json.dumps(limits), json.dumps(logging_cfg), cur["version"] + 1, time.time(), user["id"]))
            audit(con, tid, user["id"], "pigeon.config", detail=f"version {cur['version'] + 1}")
        return {"version": cur["version"] + 1}

    @app.get("/teams/{tid}/pigeon/logging")
    def get_logging_sop_route(tid: int, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin", "member")
            return {"config": pcfg(con, tid)["logging"], **logging_options()}

    @app.put("/teams/{tid}/pigeon/logging")
    def put_logging_sop_route(tid: int, body: LoggingIn, user=Depends(current_user)):
        with db.tx() as con:
            need_role(con, tid, user, "owner", "admin")
            cur = pcfg(con, tid)
            clean = normalize_logging_config(body.config)
            con.execute("INSERT INTO pigeon_config(team_id,setup,limits,logging,version,updated,updated_by) "
                        "VALUES(?,?,?,?,?,?,?) "
                        "ON CONFLICT(team_id) DO UPDATE SET logging=excluded.logging, updated=excluded.updated, updated_by=excluded.updated_by",
                        (tid, cur["setup"], json.dumps(cur["limits"]), json.dumps(clean), cur["version"], time.time(), user["id"]))
            audit(con, tid, user["id"], "pigeon.logging_config", detail=f"preset {clean.get('preset', 'custom')}")
        return {"ok": True, "config": clean}

    @app.get("/health")
    def health():
        return {"ok": True, "db": db.dialect, "blobs": type(blobs).__name__}

    return app


def app_factory() -> FastAPI:  # for `uvicorn --factory pigeon.server:app_factory`
    return create_app()
