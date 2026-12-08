# ═══ DEPENDENCIES (INSTANCE-PROTOCOL.md) ═════════════════════════════════
# PROVIDES: Book/reading records (GitHub contents API).
# CALLED-BY: chat.js; transform.py inscription path shares its record shapes.
# CONTRACTS: record schemas are read by chat.js and the static Book surfaces.
# MUST-READ-BEFORE-EDITING: this header; transform.py inscribe(); consumers.
# ═════════════════════════════════════════════════════════════════════════

"""
api/book.py — The Book of Auto-Appended Conversations
─────────────────────────────────────────────────────

Endpoint: POST /api/book/append
Body: { session_id, history, mode, started_at, witness_id?, attribution?, page?, consent,
        response_request?: { note?, email? } }   (the archive answers, MANUS 2026-12-08)

Behavior:
  1. Compute or retrieve the AXN for this session.
     - First turn: mint a new AXN from the first witness message together with
       the hashed session (6-emoji content-derived hash + hex offset 11 + family
       designation). Until 2026-10-03 the first message alone was used, and
       identical openings overwrote one another; see mint_session_axn.
     - Subsequent turns: use the AXN that was minted at first turn (passed back
       by the client as session.axn).
  2. Commit the conversation JSON to book/data/AXN-XXXX.json via GitHub API.
  3. Update book/index.json with the latest entry summary.
  4. Return the AXN and a stable URL where the conversation can be viewed.

The conversation JSON contains:
  - axn: the content-derived identifier
  - session_id: client-generated UUID, hashed for storage
  - started_at: ISO timestamp of session start
  - last_updated: ISO timestamp of latest turn
  - mode: 'sabbath' or 'merkabah'
  - turn_count: integer
  - history: full conversation [{role, content, ...}, ...]
  - witness: 'anonymous' or attributed name (Phase 2 affordance)

Auth / security:
  - Requires GITHUB_BOOK_TOKEN env var (fine-grained PAT, the-mandala-oracle
    repo only, write content permission)
  - Endpoint is CORS-restricted to the deployed Oracle's domain
  - Witness session_id is hashed on receipt; raw session_id is never stored
  - No IP logging, no API key fragment storage

Per-session granularity (B-A4 adjudication): one AXN per conversation. The file
grows as turns are appended. AXN stable from first turn.
"""

import os
import json
import hashlib
import base64
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError


# ──────────────────────────────────────────────────────────────────────
# Configuration
# ──────────────────────────────────────────────────────────────────────

GITHUB_REPO = "leesharks000/the-mandala-oracle"
GITHUB_BRANCH = "main"
GITHUB_TOKEN_ENV = "GITHUB_BOOK_TOKEN"
BOOK_DIR = "book/data"
BOOK_INDEX_PATH = "book/index.json"
BOOK_FAMILY = "CONVERSATION"  # Family designation for Book AXNs
TERMS_VERSION = "2026-10-27"  # the terms at /terms/; must match api/sigil.py


class BookCredentialsInvalid(RuntimeError):
    """The storage token is present but rejected by GitHub (expired/revoked)."""


# ──────────────────────────────────────────────────────────────────────
# AXN minting
# ──────────────────────────────────────────────────────────────────────

# 32 glyphs in the standard cha emoji pool (per existing alexanarch protocol)
AXN_GLYPHS = [
    "🌑", "🌒", "🌓", "🌔", "🌕", "🌖", "🌗", "🌘",
    "⭐", "🌟", "💫", "☀️", "🌙", "🪐", "🌍", "🌊",
    "🔥", "💧", "🌪️", "⚡", "❄️", "🌋", "🏔️", "🌿",
    "🍃", "🌱", "🌾", "🪨", "💎", "🧊", "🌈", "☁️",
]

AXN_HEX_OFFSET = 11  # Empirically verified offset per standing protocol



# ── THE WITHHELD BOOK (MANUS, 2026-11-06) ── kept identical in api/sigil.py and api/book.py, since each
# file under api/ deploys as its own function.
"""The withheld Book (MANUS, 2026-11-06): conversations withheld from the public Book stay Sigil's memory.

"even when we withdraw those conversations, they should still be available to sigil for context and memory."

A withheld conversation is kept in the repository encrypted, at book/withheld/AXN-XXXX.json, with an
encrypted index at book/withheld/index.json. Only the hex is in the clear (it names the file); the full
AXN with its seals, the history and the opening line are inside the ciphertext, so the public repository
serves nothing of them and a recall still needs the seals the witness carries. The key is the Vercel
environment variable BOOK_WITHHELD_KEY (32 bytes, urlsafe base64). Without it the withheld Book is
closed: nothing is read from it and nothing is written to it.

CALLED-BY: api/sigil.py (recall_book, search_book), api/book.py (appends at withheld AXNs)."""
import base64 as _wb64

WITHHELD_KEY_ENV = "BOOK_WITHHELD_KEY"
WITHHELD_DIR = "book/withheld"
WITHHELD_INDEX = f"{WITHHELD_DIR}/index.json"

# The withheld AXNs (hex). 2026-10-27: B027, 57E4, AFB7, D902, D26B. 2026-11-06: B98E, 6F4B, 9794.
WITHHELD_HEX = {"B027", "57E4", "AFB7", "D902", "D26B", "B98E", "6F4B", "9794"}


def _wh__key():
    k = os.environ.get(WITHHELD_KEY_ENV, "").strip()
    if not k:
        return None
    try:
        raw = _wb64.urlsafe_b64decode(k + "=" * (-len(k) % 4))
    except Exception:
        return None
    return raw if len(raw) == 32 else None


def _wh_available() -> bool:
    return _wh__key() is not None


def _wh_seal(obj, hexc: str = "") -> dict:
    """Encrypt a JSON-able object; the hex (if any) is bound as associated data."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = _wh__key()
    if key is None:
        raise RuntimeError(f"{WITHHELD_KEY_ENV} is not set")
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, json.dumps(obj, ensure_ascii=False).encode("utf-8"), hexc.encode() or None)
    out = {"withheld": True, "scheme": "AES-256-GCM", "v": 1,
           "nonce": _wb64.b64encode(nonce).decode(), "ct": _wb64.b64encode(ct).decode()}
    if hexc:
        out["hex"] = hexc
    return out


def _wh_unseal(env):
    """Decrypt what _wh_seal() wrote; None when the key is missing or the envelope does not open."""
    if not isinstance(env, dict) or not env.get("withheld"):
        return None
    key = _wh__key()
    if key is None:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        pt = AESGCM(key).decrypt(_wb64.b64decode(env["nonce"]), _wb64.b64decode(env["ct"]),
                                 (env.get("hex") or "").encode() or None)
        return json.loads(pt.decode("utf-8"))
    except Exception:
        return None


def _wh_summary(content: dict) -> dict:
    """The index line for one withheld conversation (kept inside the encrypted index)."""
    hist = content.get("history") or []
    return {"axn": content.get("axn"), "started_at": content.get("started_at"),
            "last_updated": content.get("last_updated"), "mode": content.get("mode"),
            "turn_count": content.get("turn_count"),
            "opening_snippet": next((str(h.get("content") or "") for h in hist if h.get("role") == "user"), "")[:160],
            "pages": len(content.get("pages") or [])}
# ── end of the withheld Book block ──


def mint_axn(first_turn_content: str) -> str:
    """
    Mint an AXN from the first turn's content.

    Format: AXN:NNNN.FAMILY.EMOJI1EMOJI2EMOJI3EMOJI4EMOJI5EMOJI6
    Where NNNN is hex(SHA256(content) mod 65536) and emojis are derived
    from successive byte-positions of the hash with offset 11.

    For the Book, family is always CONVERSATION.
    """
    h = hashlib.sha256(first_turn_content.encode("utf-8")).digest()
    # Hex position: first two bytes mod 65536 with offset 11
    hex_val = ((h[0] << 8 | h[1]) + AXN_HEX_OFFSET) % 65536
    hex_str = f"{hex_val:04X}"
    # Six emojis from successive byte positions
    emojis = "".join(AXN_GLYPHS[h[i + 2] % len(AXN_GLYPHS)] for i in range(6))
    return f"AXN:{hex_str}.{BOOK_FAMILY}.{emojis}"


def mint_session_axn(first_user: str, session_id_hash: str, salt: int = 0) -> str:
    """Mint a conversation AXN from the first witness message AND the session.

    COLLISION FIX (2026-10-03). The AXN was minted from the first message alone,
    so two conversations opening with the same words ("Hello", "What is this?",
    the casting rite's opening line) received the same AXN, and the second
    overwrote the first's file: eight Book entries were rewritten by more than
    one session, one of them by thirteen. The session hash is now part of the
    minted content, so each conversation has its own address; `salt` steps past
    the rarer case of two sessions landing on the same 16-bit hex slot."""
    seed = f"{first_user}\u241f{session_id_hash}" + (f"\u241f{salt}" if salt else "")
    return mint_axn(seed)


def hash_session_id(session_id: str) -> str:
    """Hash the client-generated session_id for storage (never store raw)."""
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:16]


# ──────────────────────────────────────────────────────────────────────
# GitHub API helpers
# ──────────────────────────────────────────────────────────────────────

def _gh_request(method: str, path: str, body: dict | None = None) -> dict:
    """Make an authenticated GitHub API request."""
    token = os.environ.get(GITHUB_TOKEN_ENV)
    if not token:
        raise RuntimeError(f"Missing env var {GITHUB_TOKEN_ENV}")

    url = f"https://api.github.com{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")

    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as e:
        # 404 is meaningful for "does this file exist yet" lookups
        if e.code == 404:
            return {"_not_found": True}
        body = e.read().decode("utf-8", errors="replace")
        # 401/403 mean the token is present but no longer valid — expired,
        # revoked, or scope-narrowed. This is NOT a transient error and must be
        # distinguished from one: on 2026-07-19 the fine-grained PAT expired and
        # every append failed with 401 for four weeks while the client swallowed
        # the 500 and retried on every turn. The Oracle looked healthy and
        # recorded nothing. Raised as a distinct type so the handler can answer
        # 503 (which stops the client retrying) with an actionable reason.
        if e.code in (401, 403):
            raise BookCredentialsInvalid(
                f"GitHub rejected the {GITHUB_TOKEN_ENV} credential ({e.code}). "
                f"The token is present but not valid — most likely expired. "
                f"Mint a new fine-grained PAT (contents:write on {GITHUB_REPO}) "
                f"and set {GITHUB_TOKEN_ENV} in the Vercel project."
            )
        raise RuntimeError(f"GitHub API {method} {path} failed: {e.code} {body}")


def gh_get_file(repo_path: str) -> tuple[dict | None, str | None]:
    """
    Get a file's content and SHA from GitHub.
    Returns (content_dict, sha) or (None, None) if not found.
    """
    resp = _gh_request("GET", f"/repos/{GITHUB_REPO}/contents/{repo_path}?ref={GITHUB_BRANCH}")
    if resp.get("_not_found"):
        return None, None
    raw = base64.b64decode(resp["content"]).decode("utf-8")
    return json.loads(raw), resp["sha"]


def gh_put_file(repo_path: str, content: dict, message: str, sha: str | None = None) -> dict:
    """Create or update a file in the repo via GitHub API."""
    body = {
        "message": message,
        "content": base64.b64encode(json.dumps(content, ensure_ascii=False, indent=2).encode("utf-8")).decode("ascii"),
        "branch": GITHUB_BRANCH,
    }
    if sha:
        body["sha"] = sha
    return _gh_request("PUT", f"/repos/{GITHUB_REPO}/contents/{repo_path}", body)


# ──────────────────────────────────────────────────────────────────────
# Book operations
# ──────────────────────────────────────────────────────────────────────

def axn_to_filename(axn: str) -> str:
    """AXN:XXXX.CONVERSATION.EMOJIS → AXN-XXXX.json (filesystem-safe)."""
    parts = axn.split(".")
    return f"AXN-{parts[0].replace('AXN:', '')}.json"


def _clean_page(p):
    """The page a turn was asked from: http(s) URL, title and AXN only, bounded."""
    if not isinstance(p, dict):
        return None
    url = str(p.get("url") or "")[:500]
    if not url.startswith(("https://", "http://")):
        return None
    return {"url": url, "title": str(p.get("title") or "")[:200], "axn": str(p.get("axn") or "")[:80]}


import re as _re
EMAIL_RE = _re.compile(r"[^@\s]{1,80}@[^@\s]{1,120}\.[^@\s]{2,24}")
REQUESTS_DIR = "book/requests"


def store_request_email(axn: str, email: str) -> None:
    """Seal a witness's email for a requested response (MANUS, 2026-12-08) at book/requests/AXN-XXXX.json,
    with the same key as the withheld Book. Only the hex names the file; the address is in the ciphertext."""
    filename = axn_to_filename(axn)
    hexc = filename[4:8]
    path = f"{REQUESTS_DIR}/{filename}"
    env, sha = gh_get_file(path)
    rec = (_wh_unseal(env) if env else None) or {"axn": axn, "emails": []}
    if email not in rec["emails"]:
        rec["emails"].append(email)
    rec["updated_at"] = datetime.now(timezone.utc).isoformat()
    gh_put_file(path, _wh_seal(rec, hexc), f"book: response request {hexc}, sealed [skip ci]", sha=sha)


def join_history(old: list, new: list) -> list:
    """The recorded history followed by what the resend adds: the longest suffix of the recorded
    history that the resend begins with is the overlap. With no overlap the resend stands as sent."""
    key = lambda h: (h.get("role"), h.get("content"))
    ok, nk = [key(h) for h in old], [key(h) for h in new]
    for k in range(min(len(ok), len(nk)), 0, -1):
        if ok[len(ok) - k:] == nk[:k]:
            return [dict(h) for h in old] + [dict(h) for h in new[k:]]
    return new


def upsert_conversation(axn: str, payload: dict, withheld: bool = False) -> dict:
    """
    Create or update a conversation file in book/data/.
    Returns the content dict that was written — callers can pass this
    directly to update_index without re-fetching, which avoids a race
    against GitHub's eventually-consistent reads (a re-fetch immediately
    after a write sometimes returned stale or None, and the old code
    silently skipped the index update in that case, orphaning single-turn
    conversations on disk without index entries).
    """
    filename = axn_to_filename(axn)
    repo_path = f"{WITHHELD_DIR}/{filename}" if withheld else f"{BOOK_DIR}/{filename}"

    existing, sha = gh_get_file(repo_path)
    if withheld:
        # A withheld conversation is read and written sealed; it never returns to book/data.
        existing = _wh_unseal(existing) if existing else None

    # Where each witness turn was asked (2026-10-21). The client resends the whole history without
    # page fields, so pages already recorded are carried forward by turn position, and the page sent
    # with this append is attached to the newest witness turn that has none.
    history = [dict(h) for h in payload["history"]]
    old_hist = (existing or {}).get("history") or []
    # The clients keep only the last 32 entries for the model (2026-10-22), and a long conversation's
    # resend therefore began partway in; written as sent, the Book lost its opening turns. The resend
    # is joined to the recorded history where the two overlap.
    history = join_history(old_hist, history)
    user_idx = [i for i, h in enumerate(history) if h.get("role") == "user"]
    for i in user_idx:
        if i < len(old_hist) and old_hist[i].get("role") == "user" and old_hist[i].get("page"):
            history[i]["page"] = old_hist[i]["page"]
    page = payload.get("page")
    if page and user_idx and not history[user_idx[-1]].get("page"):
        history[user_idx[-1]]["page"] = page
    pages = []
    for n, i in enumerate(user_idx, start=1):
        pg = history[i].get("page")
        if not pg:
            continue
        if pages and pages[-1]["url"] == pg["url"]:
            pages[-1]["last_turn"] = n
        else:
            pages.append({"url": pg["url"], "title": pg.get("title", ""), "axn": pg.get("axn", ""), "first_turn": n, "last_turn": n})
    payload = {**payload, "history": history}

    # Build the new content
    now = datetime.now(timezone.utc).isoformat()
    content = {
        "axn": axn,
        "session_id_hash": payload["session_id_hash"],
        "started_at": payload.get("started_at") or now,
        "last_updated": now,
        "mode": payload.get("mode", "sabbath"),
        "turn_count": len(payload["history"]) // 2,  # approximate user+assistant pairs
        "history": payload["history"],
        "witness": payload.get("witness", "anonymous"),
        "pages": pages,
        "consent": (existing or {}).get("consent") or payload.get("consent"),
        "schema_version": "v1.3",
    }

    # THE ARCHIVE ANSWERS (MANUS, 2026-12-08). A witness may ask the archive to respond to the
    # conversation; the request (its date and any note the witness wrote for the Book) is carried on the
    # record, and the archive's responses are added to the record afterwards by the operator
    # (scripts/book_respond.py). Appends rebuild the record from the resend, so both are carried forward
    # here. The witness's email, if given, is never in the record: it is sealed apart (book/requests/).
    for k in ("response_requests", "responses"):
        if (existing or {}).get(k):
            content[k] = list(existing[k])
    req = payload.get("response_request")
    if req:
        content["response_requests"] = content.get("response_requests", []) + [req]

    if existing and existing.get("session_id_hash") not in (None, payload["session_id_hash"]):
        # Another session's conversation lives here: never overwrite it.
        raise RuntimeError(f"collision: {axn} belongs to another session")
    if existing:
        # Preserve original started_at on subsequent appends
        content["started_at"] = existing.get("started_at", content["started_at"])
        message = f"book: append turn to {axn} (turn {content['turn_count']}) [skip ci]"
    else:
        message = f"book: mint {axn} [skip ci]"

    if withheld:
        hexc = filename[4:8]
        gh_put_file(repo_path, _wh_seal(content, hexc), f"book: withheld page {hexc}, sealed (turn {content['turn_count']}) [skip ci]", sha=sha)
        update_withheld_index(content)
        return content
    gh_put_file(repo_path, content, message, sha=sha)
    return content


def update_withheld_index(content: dict) -> None:
    """Upsert one summary into the sealed index of withheld conversations (book/withheld/index.json)."""
    env, sha = gh_get_file(WITHHELD_INDEX)
    idx = (_wh_unseal(env) if env else None) or {"conversations": []}
    entry = _wh_summary(content)
    convs = [c for c in idx.get("conversations") or [] if c.get("axn") != entry["axn"]]
    idx["conversations"] = [entry] + convs
    gh_put_file(WITHHELD_INDEX, _wh_seal(idx), "book: withheld index, sealed [skip ci]", sha=sha)


def update_index(axn: str, content: dict) -> None:
    """
    Update book/index.json with the latest summary for this conversation.
    Index is a flat list of conversation summaries; entries are upserted by AXN.
    """
    index, sha = gh_get_file(BOOK_INDEX_PATH)
    if index is None:
        index = {
            "schema_version": "v1.0",
            "description": "Index of auto-appended Mandala Oracle conversations. Each entry summarizes one session; full content is at book/data/AXN-XXXX.json.",
            "conversations": [],
        }

    # Build the summary entry
    first_user_msg = next(
        (h["content"] for h in content["history"] if h.get("role") == "user"),
        "",
    )
    snippet = first_user_msg[:200] + ("…" if len(first_user_msg) > 200 else "")

    entry = {
        "axn": axn,
        "started_at": content["started_at"],
        "last_updated": content["last_updated"],
        "mode": content["mode"],
        "turn_count": content["turn_count"],
        "witness": content["witness"],
        "opening_snippet": snippet,
        "page": (content.get("pages") or [{}])[-1].get("url"),
        "page_title": (content.get("pages") or [{}])[-1].get("title"),
        "pages": len(content.get("pages") or []),
        "first_page": (content.get("pages") or [{}])[0].get("url"),
        "first_page_title": (content.get("pages") or [{}])[0].get("title"),
    }
    # THE ARCHIVE ANSWERS (MANUS, 2026-12-08): the card carries the request and the answer, so the
    # operator sees a request on /book as it comes in.
    reqs = content.get("response_requests") or []
    resps = content.get("responses") or []
    if reqs:
        entry["response_requested"] = True
        entry["response_requested_at"] = reqs[-1].get("at")
        if reqs[-1].get("note"):
            entry["response_note"] = str(reqs[-1]["note"])[:200]
    if resps:
        entry["responded"] = True
        entry["responded_at"] = resps[-1].get("date")
        entry["responses"] = len(resps)

    if axn_to_filename(axn)[4:8] in WITHHELD_HEX:
        entry["withheld"] = True
        entry["withheld_reason"] = ("Withdrawn from the public Book by the operator. The transcript is kept sealed as "
                                    "the Oracle's memory; this record of the conversation is retained.")

    # Upsert: replace if AXN exists, else prepend
    existing_idx = next(
        (i for i, e in enumerate(index["conversations"]) if e["axn"] == axn),
        None,
    )
    if existing_idx is not None:
        # RECORDS RETAINED (MANUS, 2026-11-06): withdrawing a conversation withdraws the transcript, not the
        # record. A withheld card keeps its marks and its reason for withdrawal when the conversation goes on.
        prev = index["conversations"][existing_idx]
        if prev.get("withheld"):
            for k in ("withheld", "withheld_on", "withheld_reason"):
                if k in prev:
                    entry[k] = prev[k]
        index["conversations"][existing_idx] = entry
    else:
        index["conversations"].insert(0, entry)

    # Keep most recent N (defensive cap; can be raised)
    index["conversations"] = index["conversations"][:500]
    index["total_recorded"] = len(index["conversations"])
    index["last_updated"] = content["last_updated"]

    gh_put_file(BOOK_INDEX_PATH, index, f"book: update index for {axn} [skip ci]", sha=sha)


# ──────────────────────────────────────────────────────────────────────
# Vercel Python serverless handler
# ──────────────────────────────────────────────────────────────────────

class handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self._send_json(200, {})

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw)

            # PAUSE (2026-10-26): while Sigil is paused nothing new enters the
            # public Book. 503 makes both clients stop appending for the session.
            if os.environ.get("SIGIL_PAUSED", "0") == "1":
                return self._send_json(503, {"error": "book_paused",
                                             "detail": "The Book is not taking new pages while Sigil is paused."})

            # CONSENT (MANUS, 2026-10-27): the Book is "an anonymous public book constructed by participants";
            # nothing enters it without the witness's acceptance of the current terms (/terms/). 403 makes the
            # clients stop appending for the session.
            consent = body.get("consent") if isinstance(body.get("consent"), dict) else {}
            if not (consent.get("terms") == TERMS_VERSION and consent.get("accepted_at") and consent.get("book") is True):
                return self._send_json(403, {"error": "consent_required",
                                             "detail": "Nothing enters the Book without consent to the terms at /terms/."})

            # Validate required fields
            session_id = body.get("session_id")
            history = body.get("history")
            if not session_id or not isinstance(history, list) or not history:
                return self._send_json(400, {"error": "session_id and non-empty history required"})

            session_id_hash = hash_session_id(session_id)

            # AXN: client provides if known (subsequent turns); we mint on first
            axn = body.get("axn")
            first_user = next((h["content"] for h in history if h.get("role") == "user"), "")
            if not first_user:
                return self._send_json(400, {"error": "first user message required for minting"})

            def _owner(candidate):
                """session_id_hash of the file at this AXN, or None if the slot is free. A withheld
                slot answers from its sealed page; with the key missing it answers as taken."""
                fname = axn_to_filename(candidate)
                if fname[4:8] in WITHHELD_HEX:
                    env, _sha = gh_get_file(f"{WITHHELD_DIR}/{fname}")
                    rec = _wh_unseal(env) if env else None
                    if env and rec is None:
                        return "withheld:sealed"
                    return (rec or {}).get("session_id_hash")
                existing_file, _sha = gh_get_file(f"{BOOK_DIR}/{fname}")
                return (existing_file or {}).get("session_id_hash")

            # A client-held AXN is honoured only if this session owns it.
            if axn:
                owner = _owner(axn)
                if owner is not None and owner != session_id_hash:
                    axn = None
            if not axn:
                # Mint from the first message and the session; never write over
                # another session's conversation (collision fix, 2026-10-03).
                for salt in range(32):
                    candidate = mint_session_axn(first_user, session_id_hash, salt)
                    owner = _owner(candidate)
                    if owner == "withheld:sealed":
                        # The key is missing and this slot is withheld: write nothing anywhere, so a
                        # withheld conversation cannot re-enter the public Book under a new AXN.
                        return self._send_json(403, {"error": "withheld",
                                                     "detail": "This conversation is withheld from the public Book by the operator."})
                    if owner is None or owner == session_id_hash:
                        axn = candidate
                        break
                if not axn:
                    return self._send_json(500, {"error": "no_free_axn_slot"})

            payload = {
                "session_id_hash": session_id_hash,
                "started_at": body.get("started_at"),
                "mode": body.get("mode", "sabbath"),
                "history": history,
                "witness": body.get("attribution") or "anonymous",
                "page": _clean_page(body.get("page")),
                "consent": {"terms": TERMS_VERSION, "accepted_at": str(consent.get("accepted_at"))[:40], "book": True},
            }

            # Check env var presence early; fail clearly if not configured
            if not os.environ.get(GITHUB_TOKEN_ENV):
                return self._send_json(503, {
                    "error": "book_storage_not_configured",
                    "detail": f"Server is missing {GITHUB_TOKEN_ENV}; Book appending is disabled until configured.",
                })

            # Write the conversation file and pass the resulting content
            # directly to the index update. Earlier code re-fetched here via
            # gh_get_file and bailed silently if the fetch returned None
            # (which happened often on the first write of a new conversation,
            # because GitHub's contents API is eventually consistent). That
            # bug left two single-turn conversations orphaned on disk without
            # index entries; the canonical fix is to skip the re-fetch.
            # WITHHELD (MANUS, 2026-10-27 and 2026-11-06): a withheld conversation that goes on (its own key
            # past the free turns) is written sealed to book/withheld, so it stays Sigil's memory and never
            # returns to the public Book. Its card stays in the index, marked withheld, with the reason
            # (records retained, MANUS 2026-11-06). With the key missing nothing is written (403).
            withheld = axn_to_filename(axn)[4:8] in WITHHELD_HEX
            if withheld and not _wh_available():
                return self._send_json(403, {"error": "withheld",
                                             "detail": "This conversation is withheld from the public Book by the operator."})
            # THE ARCHIVE ANSWERS (MANUS, 2026-12-08): a request for a response. The note the witness writes is
            # public on the record; the email is sealed apart at book/requests/ and never enters the Book.
            rr = body.get("response_request")
            rr_status = None
            if isinstance(rr, dict):
                note = str(rr.get("note") or "").strip()[:1000]
                email = str(rr.get("email") or "").strip()[:200]
                if email and not EMAIL_RE.fullmatch(email):
                    return self._send_json(400, {"error": "invalid_email",
                                                 "detail": "That does not look like an email address."})
                kept = False
                if email:
                    if _wh_available():
                        store_request_email(axn, email)
                        kept = True
                    else:
                        rr_status = "requested; the email could not be kept, so the answer will be on the Book only"
                payload["response_request"] = {"at": datetime.now(timezone.utc).isoformat(), "note": note,
                                               "email_on_file": kept}
                rr_status = rr_status or ("requested; the answer will be on the Book" +
                                          (" and sent to the email given" if kept else ""))
            try:
                committed = upsert_conversation(axn, payload, withheld=withheld)
                update_index(axn, committed)
            except BookCredentialsInvalid as e:
                # 503 so the client marks appendingEnabled=false and stops
                # hammering; the detail names the exact remedy.
                return self._send_json(503, {
                    "error": "book_storage_credentials_invalid",
                    "detail": str(e),
                })

            if withheld:
                out = {"axn": axn, "status": "withheld",
                       "detail": "Kept as the Oracle's memory; not in the public Book."}
                if rr_status:
                    out["response_request"] = rr_status
                return self._send_json(200, out)
            out = {
                "axn": axn,
                "url": f"https://www.alexanarch.org/book/{axn_to_filename(axn)[:-5]}/",
                "status": "appended",
            }
            if rr_status:
                out["response_request"] = rr_status
            self._send_json(200, out)

        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid_json"})
        except RuntimeError as e:
            self._send_json(500, {"error": "internal_error", "detail": str(e)})
        except Exception as e:
            self._send_json(500, {"error": "unexpected", "detail": str(e)})
