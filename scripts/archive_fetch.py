#!/usr/bin/env python3
"""Tool-enforced HTTP fetcher for genealogy research (stdlib only).

Enforces blocked-hosts.json policy (fail-closed), canonical URL authority
validation, dynamic origin-keyed robots.txt caching, cross-worker OS-level rate
limiting & sequential request locks (fcntl.flock), immutable per-run request
budgets (including robots.txt fetches), challenge/disguised-HTML detection,
sticky SSN redaction at the fetch boundary, deceased_only gating, atomic state
persistence, and persistent two-tier caching under ~/.cache/genealogy/.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import http.client
import json
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from pathlib import Path
from typing import Any, Callable, Iterator

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_BLOCKED_HOSTS = SKILL_DIR / "references" / "blocked-hosts.json"
ROBOTS_TTL_SEC = 7 * 86400
COOLDOWN_429_SEC = 60
COOLDOWN_HARD_BLOCK_SEC = 86400
DEFAULT_MAX_REQUESTS = 50
DEFAULT_MIN_DELAY_SEC = 2.0
MAX_REDIRECTS = 5
TRANSIENT_RETRY_STATUSES = frozenset({500, 502, 520})
TRANSIENT_RETRY_DELAY_SEC = 2.0
ARCHIVE_MEDIA_SHARD_RE = re.compile(r"^(?:ia\d+|dn\d+)\.[a-z0-9-]+\.archive\.org$")
OUR_UA_TOKEN = "genealogy-hunt"
ROBOTS_UAS = (OUR_UA_TOKEN, "ClaudeBot", "Claude-Web", "anthropic-ai", "GPTBot", "*")
USER_AGENT = "genealogy-hunt/1.0 (local-research-harness; respectful-rate-limit)"

VALID_POLICIES = frozenset({"by_hand_only", "human_browser_only", "api_only", "rate_limited", "allow"})
PERSON_ID_RE = re.compile(r"^P-\d{4,}$")
YEAR_RE = re.compile(r"\b(1[4-9]\d{2}|20[0-9]\d)\b")
HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
SSN_RE = re.compile(r"\b\d{3}-?\d{2}-?\d{4}\b(?!\d)")

CHALLENGE_PATTERNS = (
    ("cloudflare-turnstile", re.compile(r"cf-turnstile|challenges\.cloudflare\.com|__cf_chl_|cf-chl-opt", re.I)),
    ("cloudflare-interstitial", re.compile(r"just a moment\.\.\.|<title>\s*just a moment|attention required!\s*\|\s*cloudflare", re.I)),
    ("anubis-pow", re.compile(r"making sure you['’]re not a bot|anubis_challenge|anubis_version|anubis_auth|within\.website.*anubis", re.I)),
    ("captcha", re.compile(r"g-recaptcha|h-captcha|hcaptcha|recaptcha|altcha|verify you are human|captcha-delivery|px-captcha|datadome|robot check", re.I)),
)

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".tif", ".tiff", ".bmp"}
PDF_EXTS = {".pdf"}
TEXT_CT_PREFIXES = ("text/", "application/json", "application/xml", "application/xhtml", "application/javascript")


class ConfigError(RuntimeError):
    """Raised when blocked-hosts.json is missing, unreadable, or invalid."""


class StateCorruptError(RuntimeError):
    """Raised when a lock-state or run-budget JSON file is corrupt/unreadable."""


def default_cache_root() -> Path:
    env = os.environ.get("GENEALOGY_CACHE_DIR")
    return Path(env).expanduser() if env else Path.home() / ".cache" / "genealogy"


def _sanitize_name(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("._")
    return cleaned or "default"


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def detect_media_kind(data: bytes) -> str | None:
    """Detect real binary format from magic bytes; returns extension-like tag or None."""
    if not data:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "tif"
    if data.startswith(b"BM"):
        return "bmp"
    if data.startswith(b"%PDF-"):
        return "pdf"
    head = data[:1024].lstrip().lower()
    if head.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<script", b"<!--")):
        return "html"
    if head.startswith(b"<?xml") or head.startswith(b"<xml"):
        return "xml"
    return None


def redact_ssns(text: str) -> tuple[str, int]:
    """Replace U.S. SSN-like patterns with [SSN-REDACTED]."""
    return SSN_RE.subn("[SSN-REDACTED]", text)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    with tmp_path.open("wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_bytes(path, (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))


def _read_json_state_strict(path: Path) -> dict[str, Any]:
    """Read a JSON state file strictly; fail closed on empty/corrupt existing files."""
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StateCorruptError(f"Unreadable state file {path}: {exc}") from exc
    if not raw.strip():
        raise StateCorruptError(f"Corrupt empty state file {path}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateCorruptError(f"Invalid JSON in state file {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise StateCorruptError(f"State file {path} must contain a JSON object")
    if not data:
        raise StateCorruptError(f"Empty JSON object in state file {path}")
    return data


def canonicalize_url(raw_url: str) -> tuple[str, str, str, int, urllib.parse.SplitResult]:
    """Validate and canonicalize an HTTP(S) URL authority.

    Rejects control chars/whitespace, userinfo (@), percent-encoding in netloc,
    backslashes, non-ASCII/ambiguous hostnames, and invalid ports. Verifies
    urllib.request.Request resolves to the exact same host.
    """
    if not isinstance(raw_url, str) or not raw_url:
        raise ValueError("Empty URL")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in raw_url):
        raise ValueError("URL contains whitespace or control characters")

    sp = urllib.parse.urlsplit(raw_url)
    scheme = sp.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {sp.scheme!r}")

    netloc = sp.netloc
    if not netloc:
        raise ValueError("URL missing host authority")
    if "@" in netloc:
        raise ValueError("URL userinfo (@) is disallowed")
    if "%" in netloc:
        raise ValueError("Percent-encoded characters in URL authority are disallowed")
    if "\\" in netloc or "?" in netloc or "#" in netloc:
        raise ValueError("Invalid delimiter in URL authority")
    if not netloc.isascii():
        raise ValueError("Non-ASCII host authority is disallowed")
    if netloc.startswith("[") or "]" in netloc:
        raise ValueError("Bracketed IPv6 literals are disallowed for policy matching")

    default_port = 443 if scheme == "https" else 80
    if netloc.count(":") > 1:
        raise ValueError("Malformed port in URL authority")
    if ":" in netloc:
        host_raw, port_str = netloc.split(":", 1)
        if not port_str.isdigit():
            raise ValueError(f"Invalid port: {port_str!r}")
        port = int(port_str)
        if not (1 <= port <= 65535):
            raise ValueError(f"Port out of range: {port}")
    else:
        host_raw = netloc
        port = default_port

    if not host_raw or not host_raw.isascii():
        raise ValueError("Missing or non-ASCII hostname")
    host = host_raw.lower().rstrip(".")
    if not host or ".." in host:
        raise ValueError(f"Ambiguous hostname: {host_raw!r}")
    labels = host.split(".")
    for label in labels:
        if not HOST_LABEL_RE.fullmatch(label):
            raise ValueError(f"Invalid hostname label: {label!r}")

    canon_netloc = host if port == default_port else f"{host}:{port}"
    canon_url = urllib.parse.urlunsplit((scheme, canon_netloc, sp.path, sp.query, ""))

    # Verify urllib.request.Request agrees on the exact authority host.
    req = urllib.request.Request(canon_url)
    req_host = (req.host or "").lower()
    if "@" in req_host or "%" in req_host or "\\" in req_host:
        raise ValueError("urllib parsed ambiguous Request.host")
    req_host_only = req_host.split(":", 1)[0].rstrip(".")
    if req_host_only != host:
        raise ValueError(f"Host mismatch after Request canonicalization: {req_host_only!r} != {host!r}")

    return canon_url, scheme, host, port, urllib.parse.urlsplit(canon_url)


def _parse_required_query_pair(raw: Any, host_key: str) -> tuple[str, str]:
    if not isinstance(raw, str) or "=" not in raw:
        raise ConfigError(f"Host {host_key!r} with policy 'api_only' requires 'allowed_query_substring' in 'key=value' form.")
    key, value = raw.split("=", 1)
    if not key or not value:
        raise ConfigError(f"Host {host_key!r} has invalid 'allowed_query_substring': {raw!r}")
    return key, value


def _validate_host_entries(hosts: dict[str, Any], source_path: Path) -> None:
    for host_key, entry in hosts.items():
        if not isinstance(host_key, str) or not host_key.strip():
            raise ConfigError(f"Invalid host key in host policy file {source_path}: {host_key!r}")
        if not isinstance(entry, dict):
            raise ConfigError(f"Policy entry for {host_key!r} in {source_path} must be a JSON object")
        policy = entry.get("policy")
        if not isinstance(policy, str) or policy not in VALID_POLICIES:
            raise ConfigError(
                f"Unrecognized policy {policy!r} for host {host_key!r} in {source_path} "
                f"(valid: {sorted(VALID_POLICIES)})"
            )
        if policy == "api_only":
            _parse_required_query_pair(entry.get("allowed_query_substring"), host_key)
        for pref_field in ("allowed_path_prefixes", "disallowed_path_prefixes"):
            raw_prefs = entry.get(pref_field)
            if raw_prefs is not None:
                if (
                    not isinstance(raw_prefs, list)
                    or not raw_prefs
                    or any(not isinstance(p, str) or not p.startswith("/") for p in raw_prefs)
                ):
                    raise ConfigError(
                        f"Host {host_key!r} field {pref_field!r} in {source_path} must be a non-empty list of '/'-prefixed strings."
                    )


def load_blocked_hosts(
    path: Path | None = None,
    *,
    overrides_path: Path | None = None,
    cache_root: Path | None = None,
) -> dict[str, Any]:
    """Load and validate blocked-hosts.json plus optional user-local host-overrides.json; fail closed on any error."""
    target = Path(path) if path else DEFAULT_BLOCKED_HOSTS
    if not target.exists():
        raise ConfigError(f"Missing blocked-hosts policy file: {target}")
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Unreadable or invalid JSON in blocked-hosts policy file {target}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"blocked-hosts policy root must be a JSON object: {target}")
    hosts = data.get("hosts")
    if not isinstance(hosts, dict):
        raise ConfigError(f"blocked-hosts policy missing required 'hosts' object: {target}")
    _validate_host_entries(hosts, target)

    # Merge optional user-local host overrides when using default policy file or when explicitly passed.
    ov_target: Path | None = Path(overrides_path) if overrides_path is not None else None
    if ov_target is None and path is None:
        croot = Path(cache_root) if cache_root else default_cache_root()
        candidate = croot / "host-overrides.json"
        if candidate.exists():
            ov_target = candidate

    if ov_target is not None and ov_target.exists():
        try:
            ov_data = json.loads(ov_target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"Unreadable or invalid JSON in host overrides file {ov_target}: {exc}") from exc
        if not isinstance(ov_data, dict):
            raise ConfigError(f"Host overrides root must be a JSON object: {ov_target}")
        ov_hosts = ov_data.get("hosts")
        if not isinstance(ov_hosts, dict):
            raise ConfigError(f"Host overrides file missing required 'hosts' object: {ov_target}")
        _validate_host_entries(ov_hosts, ov_target)

        merged_hosts: dict[str, Any] = {}
        key_lookup: dict[str, str] = {}
        for k, v in hosts.items():
            merged_hosts[k] = v
            key_lookup[k.lower().rstrip(".")] = k
        for k, v in ov_hosts.items():
            norm = k.lower().rstrip(".")
            if norm in key_lookup and key_lookup[norm] != k:
                merged_hosts.pop(key_lookup[norm], None)
            merged_hosts[k] = v
            key_lookup[norm] = k
        data = dict(data)
        data["hosts"] = merged_hosts
        data["overrides_path"] = str(ov_target)
    return data


def check_path_policy(path_str: str, host_cfg: dict[str, Any] | None) -> tuple[bool, str | None]:
    """Check allowed_path_prefixes / disallowed_path_prefixes on a URL path."""
    if not host_cfg:
        return True, None
    norm_path = path_str if path_str else "/"
    disallowed = host_cfg.get("disallowed_path_prefixes")
    if isinstance(disallowed, list):
        for pref in disallowed:
            if norm_path.startswith(pref):
                return False, f"Path {norm_path!r} matches disallowed_path_prefixes ({pref!r})."
    allowed = host_cfg.get("allowed_path_prefixes")
    if isinstance(allowed, list):
        if not any(norm_path.startswith(pref) for pref in allowed):
            return False, f"Path {norm_path!r} is outside allowed_path_prefixes ({allowed})."
    return True, None


def _is_sandbox_proxy_error(err_msg: str) -> bool:
    low = (err_msg or "").lower()
    return "tunnel connection failed: 403" in low or ("tunnel connection failed" in low and "403" in low)


def _is_transient_network_error(exc: Exception) -> bool:
    msg = str(exc)
    if _is_sandbox_proxy_error(msg):
        return False
    if isinstance(
        exc,
        (
            http.client.IncompleteRead,
            http.client.RemoteDisconnected,
            TimeoutError,
            socket.timeout,
            ConnectionResetError,
            BrokenPipeError,
        ),
    ):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(
            reason,
            (
                http.client.IncompleteRead,
                http.client.RemoteDisconnected,
                TimeoutError,
                socket.timeout,
                ConnectionResetError,
                BrokenPipeError,
            ),
        ):
            return True
    low = msg.lower()
    return any(
        tok in low
        for tok in (
            "incompleteread",
            "remotedisconnected",
            "timed out",
            "connection reset by peer",
            "broken pipe",
            "eof occurred in violation of protocol",
        )
    )


def _is_item_scoped_media_shard(host: str, policy: str) -> bool:
    return policy == "allow" and bool(ARCHIVE_MEDIA_SHARD_RE.fullmatch(host.lower().rstrip(".")))


def match_host_policy(host: str, config: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Match exact host or parent domain against blocked-hosts.json."""
    h = host.lower().rstrip(".")
    hosts = {k.lower().rstrip("."): v for k, v in config.get("hosts", {}).items()}
    if h in hosts:
        return h, hosts[h]
    parts = h.split(".")
    for i in range(1, len(parts) - 1):
        parent = ".".join(parts[i:])
        if parent in hosts:
            return parent, hosts[parent]
    return None, None


def _is_text_content_type(content_type: str, media_kind: str | None) -> bool:
    if media_kind in ("jpg", "png", "gif", "webp", "tif", "bmp", "pdf"):
        return False
    ct = content_type.lower().split(";", 1)[0].strip()
    if any(ct.startswith(p) for p in TEXT_CT_PREFIXES) or "+json" in ct or "+xml" in ct:
        return True
    if not ct and media_kind in ("html", "xml", None):
        return True
    return False


def _is_redactable_text(data: bytes, content_type: str, media_kind: str | None) -> bool:
    if media_kind in ("jpg", "png", "gif", "webp", "tif", "bmp", "pdf"):
        return False
    if b"\x00" in data[:8192]:
        return False
    ct = content_type.lower().split(";", 1)[0].strip()
    if ct in ("application/octet-stream", "application/zip", "application/gzip", "application/x-tar"):
        return False
    if not _is_text_content_type(content_type, media_kind):
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        # Allow Latin-1 only when content-type explicitly claims text/json/xml.
        if not any(ct.startswith(p) for p in TEXT_CT_PREFIXES) and "+json" not in ct and "+xml" not in ct:
            return False
    return True


def _is_html_response(content_type: str, body: bytes) -> bool:
    ct = content_type.lower().split(";", 1)[0].strip()
    if ct in ("text/html", "application/xhtml+xml"):
        return True
    head = body[:1024].lstrip().lower()
    return head.startswith((b"<!doctype html", b"<html", b"<head", b"<body"))


def _detect_challenge(body: bytes, content_type: str) -> str | None:
    media_kind = detect_media_kind(body)
    if media_kind in ("jpg", "png", "gif", "webp", "tif", "bmp", "pdf"):
        return None
    if not _is_text_content_type(content_type, media_kind):
        return None
    sample = body[:65536].decode("utf-8", errors="ignore")
    for label, pattern in CHALLENGE_PATTERNS:
        if pattern.search(sample):
            return label
    low = sample.lower()
    if "anubis" in low and any(tok in low for tok in ("bot", "challenge", "proof", "cookie", "javascript", "reload", "loading")):
        return "anubis-pow"
    return None


def _guess_ext(url: str, content_type: str, media_kind: str | None) -> str:
    if media_kind in ("jpg", "png", "gif", "webp", "tif", "bmp", "pdf", "html", "xml"):
        return f".{media_kind}"
    ct = content_type.lower().split(";", 1)[0].strip()
    if ct == "application/json" or ct.endswith("+json"):
        return ".json"
    if ct == "text/plain":
        return ".txt"
    if ct == "text/html":
        return ".html"
    if ct:
        guessed = mimetypes.guess_extension(ct)
        if guessed:
            return guessed
    path_ext = Path(urllib.parse.urlsplit(url).path).suffix.lower()
    if path_ext and re.fullmatch(r"\.[a-z0-9]{1,6}", path_ext):
        return path_ext
    return ".bin"


def _url_expects_image(url: str) -> bool:
    return Path(urllib.parse.urlsplit(url).path).suffix.lower() in IMAGE_EXTS


def _url_expects_pdf(url: str) -> bool:
    return Path(urllib.parse.urlsplit(url).path).suffix.lower() in PDF_EXTS


def _verify_deceased_person(
    *,
    deceased_verified: bool,
    person_id: str | None,
    project_root: str | Path | None,
) -> tuple[bool, str]:
    """Verify deceased_only gate via explicit flag or canonical person JSON record."""
    if deceased_verified:
        return True, "deceased_verified flag set"
    if not person_id or not project_root:
        return False, "deceased_only policy requires verified deceased subject (--deceased-verified or --person-id P-XXXX --root <proj>)."
    if not PERSON_ID_RE.fullmatch(person_id.strip()):
        return False, f"Invalid person ID for deceased verification: {person_id!r}"
    person_path = Path(project_root).expanduser().resolve() / "data" / "people" / f"{person_id.strip()}.json"
    people_dir = Path(project_root).expanduser().resolve() / "data" / "people"
    if not person_path.exists():
        return False, f"Person record not found for deceased verification: {person_path}"
    try:
        # Load all people to walk merged_into chains and detect living aliases/stubs
        all_people: dict[str, dict[str, Any]] = {}
        for pfile in sorted(people_dir.glob("P-*.json")):
            obj = json.loads(pfile.read_text(encoding="utf-8"))
            all_people[obj.get("id") or pfile.stem] = obj
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"Unreadable person records under {people_dir}: {exc}"

    start_pid = person_id.strip()
    if start_pid not in all_people:
        return False, f"Person record not found for deceased verification: {person_path}"

    # Follow merged_into with cycle protection and collect full equivalence chain (including stubs pointing in)
    visited: list[str] = []
    cur = start_pid
    while cur in all_people:
        if cur in visited:
            return False, f"Merge cycle detected on {start_pid}; refusing deceased_only host."
        visited.append(cur)
        nxt = all_people[cur].get("merged_into")
        if not nxt:
            break
        if nxt not in all_people:
            return False, f"Dangling merged_into target {nxt} from {cur}; refusing deceased_only host."
        cur = nxt
    survivor_id = cur
    chain_ids = set(visited)
    # Also include any stubs that resolve to survivor_id
    for pid in list(all_people):
        c2 = pid
        v2: set[str] = set()
        while c2 in all_people and c2 not in v2:
            v2.add(c2)
            n2 = all_people[c2].get("merged_into")
            if not n2:
                break
            c2 = n2
        if c2 == survivor_id:
            chain_ids.update(v2)

    cutoff = dt.datetime.now().year - 110
    has_death_or_burial = False
    birth_years: list[int] = []
    for pid in sorted(chain_ids):
        rec = all_people[pid]
        if rec.get("living") is not False or rec.get("status") == "living":
            return False, f"Person {pid} in merge chain of {start_pid} is marked living (or missing living=false); refusing deceased_only host."
        for ev in rec.get("events") or []:
            if not isinstance(ev, dict):
                continue
            if ev.get("type") in ("DEAT", "BURI"):
                has_death_or_burial = True
            elif ev.get("type") in ("BIRT", "CHR", "BAPM"):
                yr = ev.get("year")
                if isinstance(yr, int):
                    birth_years.append(yr)
                elif isinstance(ev.get("date"), str):
                    birth_years.extend(int(m) for m in YEAR_RE.findall(ev["date"]))

    if has_death_or_burial:
        return True, f"Person {start_pid} (chain survivor {survivor_id}) has DEAT/BURI event and living=false across merge chain"
    if birth_years and min(birth_years) <= cutoff:
        return True, f"Person {start_pid} earliest birth/baptism {min(birth_years)} <= {cutoff} and living=false across merge chain"
    return False, f"Person {start_pid} lacks DEAT/BURI event and birth year <= {cutoff}; refusing deceased_only host."


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HttpResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes, final_url: str):
        self.status = status
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.body = body
        self.final_url = final_url

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "")


def default_transport(url: str, timeout: float = 30.0, headers: dict[str, str] | None = None) -> _HttpResponse:
    req_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return _HttpResponse(resp.status, dict(resp.headers.items()), resp.read(), resp.geturl())
    except urllib.error.HTTPError as err:
        body = err.read() if err.fp is not None else b""
        return _HttpResponse(err.code, dict(err.headers.items()) if err.headers else {}, body, url)


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _host_lock_paths(host: str, cache_root: Path) -> tuple[Path, Path]:
    safe = _sanitize_name(host)
    lock_dir = cache_root / "locks"
    return lock_dir / f"{safe}.lock", lock_dir / f"{safe}.state.json"


def _gate_wait_locked(
    host: str,
    state_path: Path,
    min_delay_sec: float,
    now_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> dict[str, Any] | None:
    """Enforce cooldown and min_delay_sec while caller holds the host lock."""
    state = _read_json_state_strict(state_path)
    now = now_fn()
    cooldown_until = float(state.get("cooldown_until_ts", 0.0) or 0.0)
    if now < cooldown_until:
        until_iso = dt.datetime.fromtimestamp(cooldown_until, dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        return {
            "status": "blocked",
            "reason": f"Host {host} is in cooldown until {until_iso} ({state.get('cooldown_reason', 'rate_limit')}).",
            "cooldown_until": until_iso,
            "human_handoff": False,
            "exit_code": 3,
        }
    last_ts = float(state.get("last_request_ts", 0.0) or 0.0)
    wait = (last_ts + min_delay_sec) - now
    if wait > 0:
        sleep_fn(wait)
    state["last_request_ts"] = now_fn()
    _atomic_write_json(state_path, state)
    return None


def _set_cooldown_locked(
    state_path: Path,
    duration_sec: float,
    reason: str,
    now_fn: Callable[[], float],
) -> str:
    state = _read_json_state_strict(state_path)
    until = now_fn() + duration_sec
    existing = float(state.get("cooldown_until_ts", 0.0) or 0.0)
    if until > existing:
        state["cooldown_until_ts"] = until
        state["cooldown_reason"] = reason
        _atomic_write_json(state_path, state)
    else:
        until = existing
    return dt.datetime.fromtimestamp(until, dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _set_host_cooldown(host: str, duration_sec: float, reason: str, cache_root: Path, now_fn: Callable[[], float] = time.time) -> str:
    lock_path, state_path = _host_lock_paths(host, cache_root)
    with _file_lock(lock_path):
        return _set_cooldown_locked(state_path, duration_sec, reason, now_fn)


def clear_host_cooldown(
    host: str,
    *,
    cache_root: Path | None = None,
    now_fn: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Clear an active cooldown on a host while preserving last_request_ts atomically."""
    norm_host = host.strip().lower().rstrip(".")
    croot = Path(cache_root) if cache_root else default_cache_root()
    lock_path, state_path = _host_lock_paths(norm_host, croot)
    with _file_lock(lock_path):
        if not state_path.exists():
            return {"host": norm_host, "cleared": False, "reason": "no state file"}
        try:
            state = _read_json_state_strict(state_path)
        except StateCorruptError:
            state = {"last_request_ts": 0.0}
        prev_until = float(state.get("cooldown_until_ts", 0.0) or 0.0)
        prev_reason = state.get("cooldown_reason")
        was_active = prev_until > now_fn()
        state.pop("cooldown_until_ts", None)
        state.pop("cooldown_reason", None)
        if not state:
            state["last_request_ts"] = 0.0
        _atomic_write_json(state_path, state)
        prev_iso = (
            dt.datetime.fromtimestamp(prev_until, dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            if prev_until > 0
            else None
        )
        return {
            "host": norm_host,
            "cleared": was_active or (prev_until > 0),
            "was_active": was_active,
            "previous_until": prev_iso,
            "previous_reason": prev_reason,
        }


def _check_and_increment_budget(
    run_id: str,
    host: str,
    requested_max_requests: int,
    host_max_per_run: int | None,
    cache_root: Path,
) -> dict[str, Any] | None:
    if requested_max_requests < 0:
        return {
            "status": "budget_exceeded",
            "reason": f"Invalid --max-requests ({requested_max_requests}).",
            "run_id": run_id,
            "human_handoff": False,
            "exit_code": 4,
        }
    if host_max_per_run is not None and host_max_per_run < 0:
        return {
            "status": "budget_exceeded",
            "reason": f"Invalid --max-host-requests ({host_max_per_run}).",
            "run_id": run_id,
            "human_handoff": False,
            "exit_code": 4,
        }
    runs_dir = cache_root / "runs"
    safe_run = _sanitize_name(run_id)
    lock_path = runs_dir / f"{safe_run}.lock"
    state_path = runs_dir / f"{safe_run}.json"
    with _file_lock(lock_path):
        try:
            data = _read_json_state_strict(state_path)
        except StateCorruptError as exc:
            return {
                "status": "blocked",
                "policy": "state_error",
                "reason": str(exc),
                "run_id": run_id,
                "human_handoff": False,
                "exit_code": 3,
            }
        if not data:
            effective_cap = requested_max_requests
            total = 0
            by_host: dict[str, int] = {}
            host_caps: dict[str, int] = {}
        else:
            stored_cap = data.get("cap")
            total = data.get("total")
            by_host_raw = data.get("by_host")
            host_caps_raw = data.get("host_caps", {})
            if (
                not isinstance(stored_cap, int)
                or isinstance(stored_cap, bool)
                or stored_cap <= 0
                or not isinstance(total, int)
                or isinstance(total, bool)
                or total < 0
                or not isinstance(by_host_raw, dict)
                or any(
                    not isinstance(v, int) or isinstance(v, bool) or v < 0
                    for v in by_host_raw.values()
                )
                or not isinstance(host_caps_raw, dict)
                or any(
                    not isinstance(v, int) or isinstance(v, bool) or v < 0
                    for v in host_caps_raw.values()
                )
            ):
                return {
                    "status": "blocked",
                    "policy": "state_error",
                    "reason": f"Corrupt run-budget schema in {state_path}",
                    "run_id": run_id,
                    "human_handoff": False,
                    "exit_code": 3,
                }
            # Stored cap is immutable against expansion; a lower requested cap still tightens.
            effective_cap = min(stored_cap, requested_max_requests)
            by_host = dict(by_host_raw)
            host_caps = dict(host_caps_raw)

        stored_host_cap = host_caps.get(host)
        if stored_host_cap is not None and host_max_per_run is not None:
            effective_host_cap: int | None = min(stored_host_cap, host_max_per_run)
        elif stored_host_cap is not None:
            effective_host_cap = stored_host_cap
        else:
            effective_host_cap = host_max_per_run

        host_count = int(by_host.get(host, 0))
        if total >= effective_cap:
            return {
                "status": "budget_exceeded",
                "reason": f"Run '{run_id}' reached request cap ({total}/{effective_cap}).",
                "run_id": run_id,
                "total_requests": total,
                "max_requests": effective_cap,
                "human_handoff": False,
                "exit_code": 4,
            }
        if effective_host_cap is not None and host_count >= effective_host_cap:
            return {
                "status": "budget_exceeded",
                "reason": f"Run '{run_id}' reached max_per_run for {host} ({host_count}/{effective_host_cap}).",
                "run_id": run_id,
                "host_requests": host_count,
                "host_max_per_run": effective_host_cap,
                "human_handoff": False,
                "exit_code": 4,
            }

        by_host[host] = host_count + 1
        if effective_host_cap is not None and host not in host_caps:
            host_caps[host] = effective_host_cap
        new_state = {
            "run_id": run_id,
            "cap": stored_cap if data else requested_max_requests,
            "total": total + 1,
            "by_host": by_host,
            "host_caps": host_caps,
            "updated_at": _utc_now_iso(),
        }
        _atomic_write_json(state_path, new_state)
    return None


def _robots_cache_path(scheme: str, host: str, port: int, cache_root: Path) -> Path:
    robots_dir = cache_root / "robots"
    robots_dir.mkdir(parents=True, exist_ok=True)
    origin_key = _sanitize_name(f"{scheme}_{host}_{port}")
    return robots_dir / f"{origin_key}.txt"


def _check_robots(
    url: str,
    scheme: str,
    host: str,
    port: int,
    policy: str,
    min_delay_sec: float,
    run_id: str,
    max_requests: int,
    host_max_per_run: int | None,
    cache_root: Path,
    timeout: float,
    transport: Callable[..., _HttpResponse],
    *,
    sequential_lock: bool,
    config: dict[str, Any] | None = None,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, float]:
    """Fetch/cache origin-keyed robots.txt (7d TTL), following up to MAX_REDIRECTS, and enforce disallow rules."""
    robots_path = _robots_cache_path(scheme, host, port, cache_root)
    default_port = 443 if scheme == "https" else 80
    canon_netloc = host if port == default_port else f"{host}:{port}"
    robots_url = f"{scheme}://{canon_netloc}/robots.txt"

    text: str | None = None
    if robots_path.exists():
        age = now_fn() - robots_path.stat().st_mtime
        if age < ROBOTS_TTL_SEC:
            cached_text = robots_path.read_text(encoding="utf-8", errors="replace")
            if _is_html_response("", cached_text.encode("utf-8", errors="replace")):
                return {
                    "status": "blocked",
                    "url": url,
                    "host": host,
                    "policy": "robots_invalid",
                    "reason": f"Cached robots.txt for {scheme}://{canon_netloc} contains HTML; refusing.",
                    "robots_path": str(robots_path),
                    "human_handoff": True,
                    "exit_code": 3,
                }, min_delay_sec
            text = cached_text

    if text is None:
        cur_robots_url = robots_url
        cur_host = host
        cur_policy = policy
        cur_delay = min_delay_sec
        cur_host_cap = host_max_per_run
        cur_seq = sequential_lock

        for hop in range(MAX_REDIRECTS + 1):
            # Charge run budget for each outbound robots.txt request.
            budget_err = _check_and_increment_budget(run_id, cur_host, max_requests, cur_host_cap, cache_root)
            if budget_err:
                return {"url": url, "host": cur_host, "policy": cur_policy, **budget_err}, min_delay_sec

            lock_path, state_path = _host_lock_paths(cur_host, cache_root)
            resp: _HttpResponse | None = None
            exc_msg: str | None = None
            try:
                with _file_lock(lock_path):
                    gate_err = _gate_wait_locked(cur_host, state_path, cur_delay, now_fn, sleep_fn)
                    if gate_err:
                        return {**gate_err, "url": url, "host": cur_host, "policy": cur_policy}, min_delay_sec
                    if cur_seq:
                        try:
                            resp = transport(cur_robots_url, timeout=timeout)
                        except Exception as exc:
                            exc_msg = str(exc)
                        finally:
                            st_after = _read_json_state_strict(state_path)
                            st_after["last_request_ts"] = now_fn()
                            _atomic_write_json(state_path, st_after)
                        if exc_msg is None and resp is not None and resp.status not in (301, 302, 303, 307, 308):
                            if resp.status == 429:
                                until = _set_cooldown_locked(state_path, COOLDOWN_429_SEC, "robots_429", now_fn)
                                return {
                                    "status": "blocked",
                                    "url": url,
                                    "host": cur_host,
                                    "policy": cur_policy,
                                    "reason": "robots.txt returned HTTP 429 rate limit.",
                                    "cooldown_until": until,
                                    "human_handoff": False,
                                    "exit_code": 3,
                                }, min_delay_sec
                            if resp.status == 403:
                                until = _set_cooldown_locked(state_path, COOLDOWN_HARD_BLOCK_SEC, "robots_403", now_fn)
                                return {
                                    "status": "blocked",
                                    "url": url,
                                    "host": cur_host,
                                    "policy": cur_policy,
                                    "reason": "robots.txt returned HTTP 403 forbidden.",
                                    "cooldown_until": until,
                                    "human_handoff": True,
                                    "exit_code": 3,
                                }, min_delay_sec
                            challenge = _detect_challenge(resp.body, resp.content_type) if 200 <= resp.status < 300 else None
                            if challenge:
                                until = _set_cooldown_locked(state_path, COOLDOWN_HARD_BLOCK_SEC, f"robots_{challenge}", now_fn)
                                return {
                                    "status": "blocked",
                                    "url": url,
                                    "host": cur_host,
                                    "policy": cur_policy,
                                    "reason": f"robots.txt returned challenge page ({challenge}).",
                                    "cooldown_until": until,
                                    "human_handoff": True,
                                    "exit_code": 3,
                                }, min_delay_sec
            except StateCorruptError as exc:
                return {
                    "status": "blocked",
                    "url": url,
                    "host": cur_host,
                    "policy": "state_error",
                    "reason": str(exc),
                    "human_handoff": False,
                    "exit_code": 3,
                }, min_delay_sec

            if not cur_seq:
                try:
                    resp = transport(cur_robots_url, timeout=timeout)
                except Exception as exc:
                    exc_msg = str(exc)

            if exc_msg is not None or resp is None:
                if exc_msg and _is_sandbox_proxy_error(exc_msg):
                    return {
                        "status": "blocked",
                        "url": url,
                        "host": cur_host,
                        "policy": "sandbox_domain_blocked",
                        "reason": (
                            f"Sandbox network proxy blocked host {cur_host} while checking robots.txt ({exc_msg}). "
                            f"Add '{cur_host}' to allowed_domains in the wave spec."
                        ),
                        "human_handoff": False,
                        "exit_code": 3,
                    }, min_delay_sec
                return {
                    "status": "error",
                    "url": url,
                    "host": cur_host,
                    "policy": cur_policy,
                    "reason": f"Failed to fetch robots.txt: {exc_msg}",
                    "human_handoff": False,
                    "exit_code": 1,
                }, min_delay_sec

            if resp.status in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    return {
                        "status": "error",
                        "url": url,
                        "host": cur_host,
                        "policy": cur_policy,
                        "reason": f"robots.txt returned HTTP {resp.status} without Location header.",
                        "human_handoff": False,
                        "exit_code": 1,
                    }, min_delay_sec
                if hop == MAX_REDIRECTS:
                    return {
                        "status": "error",
                        "url": url,
                        "host": cur_host,
                        "policy": cur_policy,
                        "reason": f"robots.txt exceeded maximum redirects ({MAX_REDIRECTS}).",
                        "human_handoff": False,
                        "exit_code": 1,
                    }, min_delay_sec
                next_raw = urllib.parse.urljoin(cur_robots_url, location)
                try:
                    next_url, _, next_host, _, _ = canonicalize_url(next_raw)
                except ValueError as exc:
                    return {
                        "status": "blocked",
                        "url": url,
                        "host": cur_host,
                        "policy": "invalid_url",
                        "reason": f"robots.txt redirected to invalid URL authority: {exc}",
                        "human_handoff": False,
                        "exit_code": 3,
                    }, min_delay_sec
                if config is not None:
                    _, next_cfg = match_host_policy(next_host, config)
                    next_pol = next_cfg.get("policy", "allow") if next_cfg else "unknown"
                    if next_pol in ("by_hand_only", "human_browser_only"):
                        return {
                            "status": "blocked",
                            "url": url,
                            "host": next_host,
                            "policy": next_pol,
                            "reason": f"robots.txt redirected to restricted host {next_host} ({next_pol}).",
                            "human_handoff": True,
                            "exit_code": 3,
                        }, min_delay_sec
                    default_delay = float(config.get("default_min_delay_sec", DEFAULT_MIN_DELAY_SEC))
                    cur_delay = float(next_cfg.get("min_delay_sec", default_delay)) if next_cfg else default_delay
                    cur_host_cap = int(next_cfg["max_per_run"]) if (next_cfg and next_cfg.get("max_per_run") is not None) else None
                    cur_seq = (next_pol == "rate_limited") or bool(next_cfg and next_cfg.get("sequential"))
                    cur_policy = next_pol
                cur_robots_url = next_url
                cur_host = next_host
                continue

            if resp.status in (404, 410):
                text = f"# HTTP {resp.status} - no robots.txt\n"
                _atomic_write_bytes(robots_path, text.encode("utf-8"))
                break
            elif resp.status == 429:
                until = _set_host_cooldown(cur_host, COOLDOWN_429_SEC, "robots_429", cache_root, now_fn=now_fn)
                return {
                    "status": "blocked",
                    "url": url,
                    "host": cur_host,
                    "policy": cur_policy,
                    "reason": "robots.txt returned HTTP 429 rate limit.",
                    "cooldown_until": until,
                    "human_handoff": False,
                    "exit_code": 3,
                }, min_delay_sec
            elif resp.status == 403:
                until = _set_host_cooldown(cur_host, COOLDOWN_HARD_BLOCK_SEC, "robots_403", cache_root, now_fn=now_fn)
                return {
                    "status": "blocked",
                    "url": url,
                    "host": cur_host,
                    "policy": cur_policy,
                    "reason": "robots.txt returned HTTP 403 forbidden.",
                    "cooldown_until": until,
                    "human_handoff": True,
                    "exit_code": 3,
                }, min_delay_sec
            elif 200 <= resp.status < 300:
                challenge = _detect_challenge(resp.body, resp.content_type)
                if challenge:
                    until = _set_host_cooldown(cur_host, COOLDOWN_HARD_BLOCK_SEC, f"robots_{challenge}", cache_root, now_fn=now_fn)
                    return {
                        "status": "blocked",
                        "url": url,
                        "host": cur_host,
                        "policy": cur_policy,
                        "reason": f"robots.txt returned challenge page ({challenge}).",
                        "cooldown_until": until,
                        "human_handoff": True,
                        "exit_code": 3,
                    }, min_delay_sec
                if _is_html_response(resp.content_type, resp.body):
                    return {
                        "status": "blocked",
                        "url": url,
                        "host": cur_host,
                        "policy": "robots_invalid",
                        "reason": f"{cur_robots_url} returned HTML instead of plain-text robots.txt directives.",
                        "human_handoff": True,
                        "exit_code": 3,
                    }, min_delay_sec
                text = resp.body.decode("utf-8", errors="replace")
                _atomic_write_bytes(robots_path, text.encode("utf-8"))
                break
            else:
                return {
                    "status": "error",
                    "url": url,
                    "host": cur_host,
                    "policy": cur_policy,
                    "reason": f"robots.txt returned unexpected HTTP {resp.status}.",
                    "human_handoff": False,
                    "exit_code": 1,
                }, min_delay_sec

        if text is None:
            return {
                "status": "error",
                "url": url,
                "host": host,
                "policy": policy,
                "reason": "robots.txt redirect loop exhausted.",
                "human_handoff": False,
                "exit_code": 1,
            }, min_delay_sec

    rp = urllib.robotparser.RobotFileParser()
    rp.parse(text.splitlines())

    effective_delay = min_delay_sec
    for ua in ROBOTS_UAS:
        cd = rp.crawl_delay(ua)
        if cd is not None:
            effective_delay = max(effective_delay, float(cd))
        if not rp.can_fetch(ua, url):
            return {
                "status": "blocked",
                "url": url,
                "host": host,
                "policy": "robots_disallow",
                "reason": f"Disallowed by {scheme}://{canon_netloc}/robots.txt for user-agent '{ua}'.",
                "robots_path": str(robots_path),
                "human_handoff": True,
                "exit_code": 3,
            }, effective_delay

    return None, effective_delay


def _append_fetch_log(cache_root: Path, project: str, entry: dict[str, Any]) -> str:
    log_dir = cache_root / _sanitize_name(project) / "derived"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "fetch-log.jsonl"
    lock_path = log_dir / ".fetch-log.lock"
    with _file_lock(lock_path):
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
    return str(log_path)


def _find_cached_file(raw_dir: Path, url_hash16: str) -> Path | None:
    if not raw_dir.exists():
        return None
    matches = sorted(raw_dir.glob(f"{url_hash16}.*"))
    return matches[0] if matches else None


def _classify_response_error(
    resp: _HttpResponse,
    *,
    current_url: str,
    host: str,
    policy: str,
    need_image: bool,
    need_pdf: bool,
    cooldown_fn: Callable[[float, str], str],
) -> dict[str, Any] | None:
    if resp.status == 429:
        until = cooldown_fn(COOLDOWN_429_SEC, "http_429")
        return {
            "status": "blocked",
            "url": current_url,
            "host": host,
            "policy": policy,
            "http_status": 429,
            "content_type": resp.content_type,
            "reason": "HTTP 429 rate limited; host paused for 60s.",
            "cooldown_until": until,
            "human_handoff": False,
            "exit_code": 3,
        }
    challenge = _detect_challenge(resp.body, resp.content_type)
    if challenge:
        until = cooldown_fn(COOLDOWN_HARD_BLOCK_SEC, challenge)
        return {
            "status": "blocked",
            "url": current_url,
            "host": host,
            "policy": policy,
            "http_status": resp.status,
            "content_type": resp.content_type,
            "challenge": challenge,
            "reason": f"Bot/challenge page detected ({challenge}); host paused for 24h.",
            "cooldown_until": until,
            "human_handoff": True,
            "exit_code": 3,
        }
    if resp.status == 403:
        if _is_item_scoped_media_shard(host, policy):
            return {
                "status": "blocked",
                "url": current_url,
                "host": host,
                "policy": "item_forbidden",
                "http_status": 403,
                "content_type": resp.content_type,
                "reason": (
                    "HTTP 403 on Archive.org item storage shard (no shard-wide cooldown applied; "
                    "item may be restricted or borrow-only)."
                ),
                "human_handoff": True,
                "exit_code": 3,
            }
        until = cooldown_fn(COOLDOWN_HARD_BLOCK_SEC, "http_403")
        return {
            "status": "blocked",
            "url": current_url,
            "host": host,
            "policy": policy,
            "http_status": 403,
            "content_type": resp.content_type,
            "reason": "HTTP 403 forbidden/blocked; host paused for 24h.",
            "cooldown_until": until,
            "human_handoff": True,
            "exit_code": 3,
        }
    if resp.status >= 400:
        if resp.status == 503:
            cooldown_fn(COOLDOWN_429_SEC, "http_503")
        return {
            "status": "error",
            "url": current_url,
            "host": host,
            "policy": policy,
            "http_status": resp.status,
            "content_type": resp.content_type,
            "reason": f"HTTP {resp.status} response.",
            "human_handoff": False,
            "exit_code": 1,
        }
    media_kind = detect_media_kind(resp.body)
    if need_image and media_kind not in ("jpg", "png", "gif", "webp", "tif", "bmp"):
        return {
            "status": "blocked",
            "url": current_url,
            "host": host,
            "policy": policy,
            "http_status": resp.status,
            "content_type": resp.content_type,
            "media_kind": media_kind,
            "bytes": len(resp.body),
            "reason": f"Expected image bytes but received {media_kind or resp.content_type or 'unknown content'}.",
            "human_handoff": False,
            "exit_code": 3,
        }
    if need_pdf and media_kind != "pdf":
        return {
            "status": "blocked",
            "url": current_url,
            "host": host,
            "policy": policy,
            "http_status": resp.status,
            "content_type": resp.content_type,
            "media_kind": media_kind,
            "bytes": len(resp.body),
            "reason": f"Expected PDF bytes but received {media_kind or resp.content_type or 'unknown content'}.",
            "human_handoff": False,
            "exit_code": 3,
        }
    return None


def fetch_url(
    url: str,
    project: str = "default",
    *,
    run_id: str | None = None,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    max_host_requests: int | None = None,
    strip_ssn: bool = False,
    deceased_verified: bool = False,
    person_id: str | None = None,
    project_root: str | Path | None = None,
    expect_image: bool = False,
    expect_pdf: bool = False,
    use_cache: bool = True,
    out_path: str | Path | None = None,
    timeout: float = 30.0,
    blocked_hosts_path: Path | None = None,
    cache_root: Path | None = None,
    transport: Callable[..., _HttpResponse] | None = None,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fetch a URL under all genealogy-hunt policy, robots, rate, budget, and privacy guards."""
    croot = Path(cache_root) if cache_root else default_cache_root()
    effective_run_id = run_id or os.environ.get("GENEALOGY_RUN_ID", "default")
    send = transport or default_transport
    sticky_strip_ssn = bool(strip_ssn)
    current_url = url

    def _safe_text(val: str | None) -> str | None:
        if val is None:
            return val
        # Always redact SSN-shaped substrings in logged/returned URLs and error reasons
        return redact_ssns(val)[0]

    def _finish(result: dict[str, Any]) -> dict[str, Any]:
        if isinstance(result.get("url"), str):
            result["url"] = redact_ssns(result["url"])[0]
        if isinstance(result.get("reason"), str):
            result["reason"] = redact_ssns(result["reason"])[0]
        if sticky_strip_ssn:
            result["strip_ssn"] = True
        entry = {
            "timestamp": _utc_now_iso(),
            "run_id": effective_run_id,
            "project": _sanitize_name(project),
            "url": _safe_text(result.get("url", current_url)),
            "host": result.get("host", ""),
            "policy": result.get("policy", ""),
            "status": result.get("status", ""),
            "http_status": result.get("http_status"),
            "content_type": result.get("content_type", ""),
            "bytes": result.get("bytes", 0),
            "sha256": result.get("sha256"),
            "cache_path": result.get("cache_path"),
            "cached": bool(result.get("cached", False)),
            "ssn_redacted": int(result.get("ssn_redacted", 0)),
            "reason": _safe_text(result.get("reason")),
        }
        result["fetch_log"] = _append_fetch_log(croot, project, entry)
        return result

    # Fail closed if blocked-hosts.json (or host-overrides.json) is missing, corrupt, or has unknown policies.
    try:
        config = load_blocked_hosts(blocked_hosts_path, cache_root=croot)
    except ConfigError as exc:
        return _finish({
            "status": "blocked",
            "url": current_url,
            "host": "",
            "policy": "config_error",
            "reason": str(exc),
            "human_handoff": True,
            "exit_code": 3,
        })

    default_delay = float(config.get("default_min_delay_sec", DEFAULT_MIN_DELAY_SEC))
    need_image = expect_image
    need_pdf = expect_pdf

    for hop in range(MAX_REDIRECTS + 1):
        try:
            canon_url, scheme, host, port, parsed = canonicalize_url(current_url)
        except ValueError as exc:
            return _finish({
                "status": "blocked",
                "url": current_url,
                "host": "",
                "policy": "invalid_url",
                "reason": f"Invalid or ambiguous URL authority: {exc}",
                "human_handoff": False,
                "exit_code": 3,
            })

        current_url = canon_url
        need_image = need_image or _url_expects_image(current_url)
        need_pdf = need_pdf or _url_expects_pdf(current_url)

        matched_key, host_cfg = match_host_policy(host, config)
        policy = host_cfg.get("policy", "allow") if host_cfg else "unknown"
        min_delay = float(host_cfg.get("min_delay_sec", default_delay)) if host_cfg else default_delay
        host_max_per_run = host_cfg.get("max_per_run") if host_cfg else None
        if host_max_per_run is not None:
            host_max_per_run = int(host_max_per_run)
        if max_host_requests is not None:
            host_max_per_run = int(max_host_requests)
        # Sticky across the entire redirect chain.
        sticky_strip_ssn = sticky_strip_ssn or bool(host_cfg and host_cfg.get("strip_ssn"))
        sequential_lock = (policy == "rate_limited") or bool(host_cfg and host_cfg.get("sequential"))
        skip_robots = bool(host_cfg and host_cfg.get("skip_robots") is True)

        # 1. Explicit policy gate (BEFORE any network request or cache read).
        if policy in ("by_hand_only", "human_browser_only"):
            return _finish({
                "status": "blocked",
                "url": current_url,
                "host": host,
                "matched_host": matched_key,
                "policy": policy,
                "reason": host_cfg.get("reason", f"Host {host} is restricted ({policy})."),
                "human_handoff": True,
                "exit_code": 3,
            })

        if policy == "api_only":
            req_key, req_val = _parse_required_query_pair(host_cfg.get("allowed_query_substring"), matched_key or host)
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            if qs.get(req_key) != [req_val]:
                return _finish({
                    "status": "blocked",
                    "url": current_url,
                    "host": host,
                    "matched_host": matched_key,
                    "policy": "api_only",
                    "reason": host_cfg.get("reason") or f"Host {host} is api_only; query must set exact parameter {req_key}={req_val}.",
                    "required_query_param": f"{req_key}={req_val}",
                    "human_handoff": False,
                    "exit_code": 3,
                })

        path_ok, path_reason = check_path_policy(parsed.path, host_cfg)
        if not path_ok:
            return _finish({
                "status": "blocked",
                "url": current_url,
                "host": host,
                "matched_host": matched_key,
                "policy": "path_disallowed",
                "reason": path_reason or f"Path {parsed.path!r} is disallowed by host policy for {host}.",
                "human_handoff": False,
                "exit_code": 3,
            })

        # 2. Enforce deceased_only BEFORE any cache read or network call.
        if host_cfg and host_cfg.get("deceased_only"):
            ok, dec_reason = _verify_deceased_person(
                deceased_verified=deceased_verified,
                person_id=person_id,
                project_root=project_root,
            )
            if not ok:
                return _finish({
                    "status": "blocked",
                    "url": current_url,
                    "host": host,
                    "matched_host": matched_key,
                    "policy": policy,
                    "reason": dec_reason,
                    "human_handoff": True,
                    "exit_code": 3,
                })

        # 3. Persistent two-tier cache check (after policy & deceased gates).
        url_hash16 = hashlib.sha256(current_url.encode("utf-8")).hexdigest()[:16]
        raw_dir = croot / _sanitize_name(project) / "raw-archive" / _sanitize_name(host)
        if use_cache:
            cached_path = _find_cached_file(raw_dir, url_hash16)
            if cached_path is not None:
                data = cached_path.read_bytes()
                media_kind = detect_media_kind(data)
                if need_image and media_kind not in ("jpg", "png", "gif", "webp", "tif", "bmp"):
                    return _finish({
                        "status": "blocked",
                        "url": current_url,
                        "host": host,
                        "policy": policy,
                        "reason": f"Cached file for image request is not a valid image ({media_kind or 'unknown'}).",
                        "cache_path": str(cached_path),
                        "cached": True,
                        "human_handoff": False,
                        "exit_code": 3,
                    })
                if need_pdf and media_kind != "pdf":
                    return _finish({
                        "status": "blocked",
                        "url": current_url,
                        "host": host,
                        "policy": policy,
                        "reason": f"Cached file for PDF request is not a valid PDF ({media_kind or 'unknown'}).",
                        "cache_path": str(cached_path),
                        "cached": True,
                        "human_handoff": False,
                        "exit_code": 3,
                    })
                ssn_count = 0
                if sticky_strip_ssn:
                    if not _is_redactable_text(data, "", media_kind):
                        return _finish({
                            "status": "blocked",
                            "url": current_url,
                            "host": host,
                            "policy": policy,
                            "reason": "Unredactable binary cached response while strip_ssn is active.",
                            "cached": True,
                            "human_handoff": False,
                            "exit_code": 3,
                        })
                    decoded = data.decode("utf-8", errors="replace")
                    redacted, ssn_count = redact_ssns(decoded)
                    data = redacted.encode("utf-8")
                    if ssn_count > 0:
                        _atomic_write_bytes(cached_path, data)
                if out_path:
                    op = Path(out_path).expanduser()
                    _atomic_write_bytes(op, data)
                return _finish({
                    "status": "ok",
                    "url": current_url,
                    "host": host,
                    "policy": policy,
                    "http_status": 200,
                    "media_kind": media_kind,
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "cache_path": str(cached_path),
                    "out_path": str(Path(out_path).expanduser()) if out_path else None,
                    "cached": True,
                    "ssn_redacted": ssn_count,
                    "exit_code": 0,
                })

        # 4. robots.txt gate for unknown AND configured hosts unless skip_robots: true.
        if not skip_robots:
            robots_err, effective_delay = _check_robots(
                current_url,
                scheme,
                host,
                port,
                policy,
                min_delay,
                effective_run_id,
                max_requests,
                host_max_per_run,
                croot,
                timeout,
                send,
                sequential_lock=sequential_lock,
                config=config,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
            )
            if robots_err:
                return _finish(robots_err)
            min_delay = effective_delay

        # 5-6. Per-run budget cap + OS-level rate gate + single automatic retry on transient errors.
        lock_path, state_path = _host_lock_paths(host, croot)
        req_headers = {"Accept": "image/*,*/*;q=0.8"} if need_image else None
        resp: _HttpResponse | None = None
        classified_err: dict[str, Any] | None = None
        net_err: str | None = None
        net_exc: Exception | None = None

        for attempt in range(2):
            budget_err = _check_and_increment_budget(effective_run_id, host, max_requests, host_max_per_run, croot)
            if budget_err:
                if attempt == 0:
                    return _finish({"url": current_url, "host": host, "policy": policy, **budget_err})
                # Out of budget on retry: keep the prior attempt's error result rather than masking it.
                break

            resp = None
            classified_err = None
            net_err = None
            net_exc = None

            try:
                with _file_lock(lock_path):
                    gate_err = _gate_wait_locked(host, state_path, min_delay, now_fn, sleep_fn)
                    if gate_err:
                        return _finish({**gate_err, "url": current_url, "host": host, "policy": policy})
                    if sequential_lock:
                        try:
                            resp = send(current_url, timeout=timeout, headers=req_headers)
                        except Exception as exc:
                            net_exc = exc
                            net_err = str(exc)
                        finally:
                            st_after = _read_json_state_strict(state_path)
                            st_after["last_request_ts"] = now_fn()
                            _atomic_write_json(state_path, st_after)
                        if net_err is None and resp is not None and resp.status not in (301, 302, 303, 307, 308):
                            is_transient_http = (
                                attempt == 0
                                and resp.status in TRANSIENT_RETRY_STATUSES
                                and not _detect_challenge(resp.body, resp.content_type)
                            )
                            if not is_transient_http:
                                classified_err = _classify_response_error(
                                    resp,
                                    current_url=current_url,
                                    host=host,
                                    policy=policy,
                                    need_image=need_image,
                                    need_pdf=need_pdf,
                                    cooldown_fn=lambda dur, rsn: _set_cooldown_locked(state_path, dur, rsn, now_fn),
                                )
            except StateCorruptError as exc:
                return _finish({
                    "status": "blocked",
                    "url": current_url,
                    "host": host,
                    "policy": "state_error",
                    "reason": str(exc),
                    "human_handoff": False,
                    "exit_code": 3,
                })

            if not sequential_lock:
                try:
                    resp = send(current_url, timeout=timeout, headers=req_headers)
                except Exception as exc:
                    net_exc = exc
                    net_err = str(exc)

            if net_err is not None:
                if _is_sandbox_proxy_error(net_err):
                    return _finish({
                        "status": "blocked",
                        "url": current_url,
                        "host": host,
                        "policy": "sandbox_domain_blocked",
                        "reason": (
                            f"Sandbox network proxy blocked host {host} ({net_err}). "
                            f"Add '{host}' to allowed_domains in the wave spec."
                        ),
                        "human_handoff": False,
                        "exit_code": 3,
                    })
                if attempt == 0 and net_exc is not None and _is_transient_network_error(net_exc):
                    sleep_fn(max(min_delay, TRANSIENT_RETRY_DELAY_SEC))
                    continue
                break

            if (
                attempt == 0
                and resp is not None
                and resp.status in TRANSIENT_RETRY_STATUSES
                and not _detect_challenge(resp.body, resp.content_type)
            ):
                sleep_fn(max(min_delay, TRANSIENT_RETRY_DELAY_SEC))
                continue
            break

        if net_err is not None or resp is None:
            return _finish({
                "status": "error",
                "url": current_url,
                "host": host,
                "policy": policy,
                "reason": f"Network error: {net_err}",
                "human_handoff": False,
                "exit_code": 1,
            })

        if classified_err is not None:
            return _finish(classified_err)

        # Handle redirects explicitly so canonical validation, policy, deceased_only, robots, and budget apply.
        if resp.status in (301, 302, 303, 307, 308):
            location = resp.headers.get("location")
            if not location:
                return _finish({
                    "status": "error",
                    "url": current_url,
                    "host": host,
                    "policy": policy,
                    "http_status": resp.status,
                    "reason": "Redirect without Location header.",
                    "human_handoff": False,
                    "exit_code": 1,
                })
            if hop == MAX_REDIRECTS:
                return _finish({
                    "status": "error",
                    "url": current_url,
                    "host": host,
                    "policy": policy,
                    "http_status": resp.status,
                    "reason": f"Exceeded maximum redirects ({MAX_REDIRECTS}).",
                    "human_handoff": False,
                    "exit_code": 1,
                })
            current_url = urllib.parse.urljoin(current_url, location)
            continue

        # 7. Response classification for non-sequential hosts (or sequential retry fallback).
        if classified_err is None:
            try:
                classified_err = _classify_response_error(
                    resp,
                    current_url=current_url,
                    host=host,
                    policy=policy,
                    need_image=need_image,
                    need_pdf=need_pdf,
                    cooldown_fn=lambda dur, rsn: _set_host_cooldown(host, dur, rsn, croot, now_fn=now_fn),
                )
            except StateCorruptError as exc:
                return _finish({
                    "status": "blocked",
                    "url": current_url,
                    "host": host,
                    "policy": "state_error",
                    "reason": str(exc),
                    "human_handoff": False,
                    "exit_code": 3,
                })
            if classified_err is not None:
                return _finish(classified_err)

        # 8. Sticky SSN redaction at fetch boundary (refuse unredactable binary bodies).
        media_kind = detect_media_kind(resp.body)
        body = resp.body
        ssn_count = 0
        if sticky_strip_ssn:
            if not _is_redactable_text(body, resp.content_type, media_kind):
                return _finish({
                    "status": "blocked",
                    "url": current_url,
                    "host": host,
                    "policy": policy,
                    "http_status": resp.status,
                    "content_type": resp.content_type,
                    "media_kind": media_kind,
                    "reason": "Unredactable binary response while strip_ssn is active.",
                    "human_handoff": False,
                    "exit_code": 3,
                })
            decoded = body.decode("utf-8", errors="replace")
            redacted, ssn_count = redact_ssns(decoded)
            body = redacted.encode("utf-8")

        # 9. Persist original (or SSN-redacted text) atomically in raw-archive cache.
        ext = _guess_ext(current_url, resp.content_type, media_kind)
        cache_path = raw_dir / f"{url_hash16}{ext}"
        _atomic_write_bytes(cache_path, body)

        if out_path:
            op = Path(out_path).expanduser()
            _atomic_write_bytes(op, body)

        return _finish({
            "status": "ok",
            "url": current_url,
            "host": host,
            "policy": policy,
            "http_status": resp.status,
            "content_type": resp.content_type,
            "media_kind": media_kind,
            "bytes": len(body),
            "sha256": hashlib.sha256(body).hexdigest(),
            "cache_path": str(cache_path),
            "out_path": str(Path(out_path).expanduser()) if out_path else None,
            "cached": False,
            "ssn_redacted": ssn_count,
            "exit_code": 0,
        })

    return _finish({
        "status": "error",
        "url": current_url,
        "host": "",
        "policy": "unknown",
        "reason": "Redirect loop exhausted.",
        "human_handoff": False,
        "exit_code": 1,
    })


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Tool-enforced genealogy archive fetcher")
    p.add_argument("url", help="URL to fetch")
    p.add_argument("--project", default="default", help="Project slug for ~/.cache/genealogy/<project>/")
    p.add_argument("--run-id", default=None, help="Run ID for per-run request budget tracking")
    p.add_argument("--max-requests", type=int, default=DEFAULT_MAX_REQUESTS, help="Max total requests per run-id (default: 50; cannot expand an existing run's cap)")
    p.add_argument("--max-host-requests", type=int, default=None, help="Per-run override for host max_per_run (use on a fresh --run-id instead of editing blocked-hosts.json)")
    p.add_argument("--strip-ssn", action="store_true", help="Redact SSN patterns before caching, copying, or printing")
    p.add_argument("--deceased-verified", action="store_true", help="Confirm subject is deceased for deceased_only hosts")
    p.add_argument("--person-id", default=None, help="Canonical P-XXXX ID for deceased_only verification")
    p.add_argument("--root", dest="project_root", default=None, help="Project root containing data/people/<P-XXXX>.json")
    p.add_argument("--expect-image", action="store_true", help="Require valid image magic bytes")
    p.add_argument("--expect-pdf", action="store_true", help="Require valid PDF magic bytes")
    p.add_argument("--no-cache", action="store_true", help="Bypass cached raw-archive file and re-fetch")
    p.add_argument("-o", "--out", default=None, help="Optional extra output path to copy fetched bytes")
    p.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds")
    p.add_argument("--print-body", action="store_true", help="Include fetched text body (capped by --max-preview) in JSON output")
    p.add_argument("--max-preview", type=int, default=16000, help="Max characters when --print-body is set")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = fetch_url(
        args.url,
        project=args.project,
        run_id=args.run_id,
        max_requests=args.max_requests,
        max_host_requests=args.max_host_requests,
        strip_ssn=args.strip_ssn,
        deceased_verified=args.deceased_verified,
        person_id=args.person_id,
        project_root=args.project_root,
        expect_image=args.expect_image,
        expect_pdf=args.expect_pdf,
        use_cache=not args.no_cache,
        out_path=args.out,
        timeout=args.timeout,
    )
    if args.print_body and result.get("status") == "ok" and result.get("cache_path"):
        cp = Path(result["cache_path"])
        raw = cp.read_bytes()
        kind = detect_media_kind(raw)
        if kind not in ("jpg", "png", "gif", "webp", "tif", "bmp", "pdf"):
            text = raw.decode("utf-8", errors="replace")
            if args.strip_ssn or result.get("strip_ssn"):
                text, _ = redact_ssns(text)
            result["body"] = text[: args.max_preview]
            result["body_truncated"] = len(text) > args.max_preview
    exit_code = int(result.pop("exit_code", 0))
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
