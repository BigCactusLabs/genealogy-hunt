#!/usr/bin/env python3
"""Policy-aware headless browser wrapper (`gen browse`) powered by Blood Browser.

Reuses archive_fetch.py for canonical URL checks, blocked-hosts.json +
host-overrides.json enforcement, robots.txt (User-agent: genealogy-hunt / *),
per-host rate locks, run budgets, deceased_only gating, SSN redaction,
challenge-page detection, and fetch-log.jsonl auditing.

Unlike `gen fetch` (plain HTTP), `gen browse` executes JavaScript via
Blood Browser and permits `human_browser_only` hosts while continuing to
refuse `by_hand_only` hosts and stopping cleanly on CAPTCHA/Turnstile/Anubis PoW.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import archive_fetch  # noqa: E402

BROWSE_MODES = (
    "markdown",
    "text",
    "links",
    "tables",
    "extract",
    "html",
    "metadata",
    "screenshot",
    "eval",
    "render",
    "pdf",
    "doctor",
)
DISCOVERY_LIGHT_MODES = frozenset({"markdown", "text", "links", "tables", "extract", "metadata"})
BINARY_MODES = frozenset({"screenshot", "pdf"})
DEFAULT_TIMEOUT_MS = 25000


def find_blood_browser() -> dict[str, Any]:
    """Locate the installed blood-browser executable and query its version."""
    candidates: list[Path] = []
    env_bin = os.environ.get("BLOOD_BROWSER_BIN")
    if env_bin:
        candidates.append(Path(env_bin).expanduser())
    which_bin = shutil.which("blood-browser")
    if which_bin:
        candidates.append(Path(which_bin))
    candidates.append(Path.home() / ".local" / "bin" / "blood-browser")

    seen: set[str] = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        if cand.is_file() and os.access(cand, os.X_OK):
            try:
                proc = subprocess.run(
                    [str(cand), "version"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                ver = proc.stdout.strip() if proc.returncode == 0 else None
            except Exception:
                ver = None
            return {"available": True, "path": str(cand), "version": ver}

    return {
        "available": False,
        "detail": "blood-browser not found (install via ~/.local/bin/blood-browser or set BLOOD_BROWSER_BIN)",
    }


def _default_runner(cmd: list[str], timeout_sec: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_sec,
        check=False,
    )


def _extract_text_payload(parsed: dict[str, Any], mode: str) -> tuple[str | None, str]:
    """Return (string_payload, field_name) for text/markdown/html/json modes."""
    for field in ("content", "markdown", "html", "text"):
        if isinstance(parsed.get(field), str):
            return parsed[field], field
    for field in ("links", "tables", "data", "metadata"):
        if field in parsed and parsed[field] is not None:
            val = parsed[field]
            if isinstance(val, str):
                return val, field
            return json.dumps(val, indent=2, ensure_ascii=False), field
    if mode == "render":
        slim = {k: v for k, v in parsed.items() if k not in ("request_id",)}
        return json.dumps(slim, indent=2, ensure_ascii=False), "render"
    return None, ""


def _resolve_proxy(explicit_proxy: str | None, scheme: str) -> str | None:
    if explicit_proxy:
        return explicit_proxy
    if scheme == "https":
        return os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")
    return os.environ.get("HTTP_PROXY") or os.environ.get("http_proxy")


def browse_url(
    raw_url: str,
    *,
    mode: str = "markdown",
    project: str = "default",
    run_id: str | None = None,
    max_requests: int = archive_fetch.DEFAULT_MAX_REQUESTS,
    max_host_requests: int | None = None,
    out_path: Path | str | None = None,
    wait_until: str | None = None,
    wait_for: str | None = None,
    delay_ms: int | None = None,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
    selector: str | None = None,
    main_only: bool = False,
    spec: str | None = None,
    script: str | None = None,
    viewport: str | None = None,
    full_page: bool = False,
    outputs: str | None = None,
    fmt: str | None = None,
    load_images: bool = False,
    block_types: list[str] | None = None,
    no_js: bool = False,
    user_agent: str | None = None,
    browser_ua: bool = False,
    proxy: str | None = None,
    deceased_verified: bool = False,
    person_id: str | None = None,
    project_root: Path | str | None = None,
    strip_ssn: bool = False,
    blocked_hosts_path: Path | None = None,
    host_overrides_path: Path | None = None,
    cache_root: Path | None = None,
    bb_bin: str | None = None,
    runner: Callable[[list[str], float], subprocess.CompletedProcess[str]] | None = None,
    transport: Callable[..., archive_fetch._HttpResponse] | None = None,
    now_fn: Callable[[], float] = time.time,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Execute a policy-aware Blood Browser command and return a structured result."""
    if mode not in BROWSE_MODES or mode == "doctor":
        return {
            "status": "error",
            "url": raw_url,
            "reason": f"Unsupported browse mode: {mode!r}",
            "exit_code": 2,
        }

    croot = Path(cache_root) if cache_root else archive_fetch.default_cache_root()
    effective_run_id = run_id or f"browse-{int(now_fn())}"
    exec_runner = runner or _default_runner
    robots_transport = transport or archive_fetch.default_transport

    if not bb_bin:
        found = find_blood_browser()
        if not found["available"]:
            return {
                "status": "error",
                "url": raw_url,
                "reason": found.get("detail", "blood-browser binary not found"),
                "exit_code": 2,
            }
        bb_bin = found["path"]

    is_local_file = raw_url.strip().lower().startswith("file://")
    host = "local-file"
    scheme = "file"
    policy = "local"
    matched_key: str | None = None
    sticky_strip_ssn = bool(strip_ssn)
    canon_url = raw_url.strip()
    config: dict[str, Any] = {}
    state_path: Path | None = None
    sequential_lock = False

    def _finish(result: dict[str, Any]) -> dict[str, Any]:
        log_entry = {
            "ts": archive_fetch._utc_now_iso(),
            "tool": "gen_browse",
            "mode": mode,
            "run_id": effective_run_id,
            "project": project,
            "url": archive_fetch.redact_ssns(result.get("url") or raw_url)[0] if sticky_strip_ssn else (result.get("url") or raw_url),
            "host": result.get("host", host),
            "policy": result.get("policy", policy),
            "status": result.get("status"),
            "http_status": result.get("http_status"),
            "bytes": result.get("bytes"),
            "ssn_redacted": result.get("ssn_redacted", 0),
            "exit_code": result.get("exit_code"),
            "reason": archive_fetch.redact_ssns(result["reason"])[0] if (sticky_strip_ssn and result.get("reason")) else result.get("reason"),
        }
        try:
            archive_fetch._append_fetch_log(croot, project, log_entry)
        except Exception:
            pass
        return result

    if not is_local_file:
        try:
            canon_url, scheme, host, port, parsed_url = archive_fetch.canonicalize_url(raw_url)
        except ValueError as exc:
            return _finish({
                "status": "blocked",
                "url": raw_url,
                "host": "",
                "policy": "invalid_url",
                "reason": str(exc),
                "human_handoff": False,
                "exit_code": 3,
            })

        try:
            config = archive_fetch.load_blocked_hosts(
                blocked_hosts_path,
                cache_root=croot,
                overrides_path=host_overrides_path,
            )
        except archive_fetch.ConfigError as exc:
            return _finish({
                "status": "blocked",
                "url": canon_url,
                "host": host,
                "policy": "config_error",
                "reason": str(exc),
                "human_handoff": False,
                "exit_code": 3,
            })

        matched_key, host_cfg = archive_fetch.match_host_policy(host, config)
        policy = host_cfg.get("policy", "allow") if host_cfg else "unknown"
        default_delay = float(config.get("default_min_delay_sec", archive_fetch.DEFAULT_MIN_DELAY_SEC))
        min_delay = float(host_cfg.get("min_delay_sec", default_delay)) if host_cfg else default_delay
        cfg_host_cap = int(host_cfg["max_per_run"]) if (host_cfg and host_cfg.get("max_per_run") is not None) else None
        host_max_per_run = int(max_host_requests) if max_host_requests is not None else cfg_host_cap
        skip_robots = bool(host_cfg and host_cfg.get("skip_robots", False))
        sequential_lock = (policy == "rate_limited") or bool(host_cfg and host_cfg.get("sequential"))
        if host_cfg and host_cfg.get("strip_ssn"):
            sticky_strip_ssn = True

        # 1. Policy check: block by_hand_only, allow human_browser_only in gen browse.
        if policy == "by_hand_only":
            return _finish({
                "status": "blocked",
                "url": canon_url,
                "host": host,
                "matched_host": matched_key,
                "policy": policy,
                "reason": (host_cfg or {}).get("reason") or f"Host {host} is restricted ({policy}).",
                "human_handoff": True,
                "exit_code": 3,
            })

        if policy == "api_only":
            req_key, req_val = archive_fetch._parse_required_query_pair(
                host_cfg.get("allowed_query_substring"), matched_key or host
            )
            qs = archive_fetch.urllib.parse.parse_qs(parsed_url.query, keep_blank_values=True)
            if qs.get(req_key) != [req_val]:
                return _finish({
                    "status": "blocked",
                    "url": canon_url,
                    "host": host,
                    "matched_host": matched_key,
                    "policy": "api_only",
                    "reason": (host_cfg or {}).get("reason") or f"Host {host} is api_only; use gen fetch with {req_key}={req_val}.",
                    "human_handoff": False,
                    "exit_code": 3,
                })

        path_ok, path_reason = archive_fetch.check_path_policy(parsed_url.path, host_cfg)
        if not path_ok:
            return _finish({
                "status": "blocked",
                "url": canon_url,
                "host": host,
                "matched_host": matched_key,
                "policy": "path_disallowed",
                "reason": path_reason or f"Path {parsed_url.path!r} is disallowed by host policy for {host}.",
                "human_handoff": False,
                "exit_code": 3,
            })

        # 2. Enforce deceased_only before any network access.
        if host_cfg and host_cfg.get("deceased_only"):
            ok, dec_reason = archive_fetch._verify_deceased_person(
                deceased_verified=deceased_verified,
                person_id=person_id,
                project_root=project_root,
            )
            if not ok:
                return _finish({
                    "status": "blocked",
                    "url": canon_url,
                    "host": host,
                    "matched_host": matched_key,
                    "policy": policy,
                    "reason": dec_reason,
                    "human_handoff": True,
                    "exit_code": 3,
                })

        if sticky_strip_ssn and mode in BINARY_MODES:
            return _finish({
                "status": "blocked",
                "url": canon_url,
                "host": host,
                "policy": policy,
                "reason": f"Refusing binary mode ({mode}) while strip_ssn is active.",
                "human_handoff": False,
                "exit_code": 3,
            })

        # 3. Check robots.txt for our UA / '*' unless skip_robots: true.
        if not skip_robots:
            robots_err, effective_delay = archive_fetch._check_robots(
                canon_url,
                scheme,
                host,
                port,
                policy,
                min_delay,
                effective_run_id,
                max_requests,
                host_max_per_run,
                croot,
                max(10.0, timeout_ms / 1000.0),
                robots_transport,
                sequential_lock=sequential_lock,
                config=config,
                allow_browser_only=True,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
            )
            if robots_err:
                return _finish(robots_err)
            min_delay = effective_delay

        # 4. Run budget + host rate-limit lock.
        budget_err = archive_fetch._check_and_increment_budget(
            effective_run_id, host, max_requests, host_max_per_run, croot
        )
        if budget_err:
            return _finish({"url": canon_url, "host": host, "policy": policy, **budget_err})

        lock_path, state_path = archive_fetch._host_lock_paths(host, croot)
        try:
            with archive_fetch._file_lock(lock_path):
                gate_err = archive_fetch._gate_wait_locked(host, state_path, min_delay, now_fn, sleep_fn)
                if gate_err:
                    return _finish({**gate_err, "url": canon_url, "host": host, "policy": policy})
                st_now = archive_fetch._read_json_state_strict(state_path)
                st_now["last_request_ts"] = now_fn()
                archive_fetch._atomic_write_json(state_path, st_now)
        except archive_fetch.StateCorruptError as exc:
            return _finish({
                "status": "blocked",
                "url": canon_url,
                "host": host,
                "policy": "state_error",
                "reason": str(exc),
                "human_handoff": False,
                "exit_code": 3,
            })

    # Build blood-browser command.
    cmd: list[str] = [bb_bin, mode, canon_url, "--json", "--timeout", str(timeout_ms)]
    if not browser_ua:
        cmd.extend(["-A", user_agent or archive_fetch.USER_AGENT])
    if wait_until:
        cmd.extend(["--wait-until", wait_until])
    if wait_for:
        cmd.extend(["--wait-for", wait_for])
    if delay_ms is not None:
        cmd.extend(["--delay-ms", str(delay_ms)])
    if selector:
        cmd.extend(["--selector", selector])
    if main_only and mode == "markdown":
        cmd.append("--main-only")
    if spec and mode == "extract":
        cmd.extend(["--spec", spec])
    if script and mode in ("eval", "render"):
        cmd.extend(["--script", script])
    if viewport:
        cmd.extend(["--viewport", viewport])
    if full_page and mode == "screenshot":
        cmd.append("--full-page")
    if outputs and mode == "render":
        cmd.extend(["--outputs", outputs])
    if fmt and mode in ("screenshot", "tables"):
        cmd.extend(["--format", fmt])
    if no_js:
        cmd.append("--no-js")

    effective_blocks = list(block_types) if block_types is not None else (
        ["image", "font", "media"] if (mode in DISCOVERY_LIGHT_MODES and not load_images) else []
    )
    for b in effective_blocks:
        cmd.extend(["--block", b])

    if not is_local_file:
        eff_proxy = _resolve_proxy(proxy, scheme)
        if eff_proxy:
            cmd.extend(["--proxy", eff_proxy])

    try:
        proc = exec_runner(cmd, max(15.0, (timeout_ms / 1000.0) + 15.0))
    except subprocess.TimeoutExpired:
        return _finish({
            "status": "error",
            "url": canon_url,
            "host": host,
            "policy": policy,
            "reason": f"blood-browser timed out after {timeout_ms}ms",
            "exit_code": 1,
        })
    except Exception as exc:
        return _finish({
            "status": "error",
            "url": canon_url,
            "host": host,
            "policy": policy,
            "reason": f"Failed to execute blood-browser: {exc}",
            "exit_code": 1,
        })

    if proc.returncode != 0 and not proc.stdout.strip():
        err_msg = (proc.stderr or "").strip() or f"blood-browser exited with code {proc.returncode}"
        return _finish({
            "status": "error",
            "url": canon_url,
            "host": host,
            "policy": policy,
            "reason": err_msg[:500],
            "exit_code": 1,
        })

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return _finish({
            "status": "error",
            "url": canon_url,
            "host": host,
            "policy": policy,
            "reason": f"Unexpected non-JSON output from blood-browser: {(proc.stderr or proc.stdout)[:300]}",
            "exit_code": 1,
        })

    final_url = str(payload.get("url") or canon_url)
    http_status = payload.get("status")
    title = str(payload.get("title") or "")
    content_type = str(payload.get("content_type") or "")
    notes = payload.get("notes") if isinstance(payload.get("notes"), list) else []

    # Check if client/HTTP navigation landed on a by_hand_only host.
    if not is_local_file and final_url.startswith(("http://", "https://")):
        try:
            _, _, final_host, _, _ = archive_fetch.canonicalize_url(final_url)
            _, final_cfg = archive_fetch.match_host_policy(final_host, config)
            if final_cfg and final_cfg.get("policy") == "by_hand_only":
                return _finish({
                    "status": "blocked",
                    "url": final_url,
                    "host": final_host,
                    "policy": "by_hand_only",
                    "reason": final_cfg.get("reason") or f"Navigation redirected to restricted host {final_host} (by_hand_only).",
                    "human_handoff": True,
                    "exit_code": 3,
                })
            if final_cfg and final_cfg.get("strip_ssn"):
                sticky_strip_ssn = True
        except ValueError:
            pass

    if not is_local_file and isinstance(http_status, int):
        if http_status == 429:
            until = archive_fetch._set_host_cooldown(host, archive_fetch.COOLDOWN_429_SEC, "http_429", croot, now_fn=now_fn)
            return _finish({
                "status": "blocked",
                "url": final_url,
                "host": host,
                "policy": policy,
                "http_status": 429,
                "reason": "HTTP 429 rate limited; host paused for 60s.",
                "cooldown_until": until,
                "human_handoff": False,
                "exit_code": 3,
            })

    text_payload, text_field = _extract_text_payload(payload, mode)
    probe_text = f"<title>{title}</title>\n{text_payload or ''}"
    challenge = archive_fetch._detect_challenge(probe_text.encode("utf-8", errors="replace"), "text/html")
    if challenge and not is_local_file:
        until = archive_fetch._set_host_cooldown(host, archive_fetch.COOLDOWN_HARD_BLOCK_SEC, challenge, croot, now_fn=now_fn)
        return _finish({
            "status": "blocked",
            "url": final_url,
            "host": host,
            "policy": policy,
            "http_status": http_status,
            "title": title,
            "challenge": challenge,
            "reason": f"Bot/challenge page detected ({challenge}); host paused for {archive_fetch.COOLDOWN_HARD_BLOCK_SEC // 60}m.",
            "cooldown_until": until,
            "human_handoff": True,
            "exit_code": 3,
        })

    if not is_local_file and isinstance(http_status, int) and http_status == 403:
        until = archive_fetch._set_host_cooldown(host, archive_fetch.COOLDOWN_SOFT_BLOCK_SEC, "http_403", croot, now_fn=now_fn)
        return _finish({
            "status": "blocked",
            "url": final_url,
            "host": host,
            "policy": policy,
            "http_status": 403,
            "title": title,
            "reason": f"HTTP 403 forbidden/blocked; host paused for {archive_fetch.COOLDOWN_SOFT_BLOCK_SEC // 60}m.",
            "cooldown_until": until,
            "human_handoff": True,
            "exit_code": 3,
        })

    if not is_local_file and isinstance(http_status, int) and http_status >= 400:
        return _finish({
            "status": "error",
            "url": final_url,
            "host": host,
            "policy": policy,
            "http_status": http_status,
            "title": title,
            "reason": f"HTTP {http_status} response.",
            "exit_code": 1,
        })

    ssn_count = 0
    out_bytes: bytes = b""
    saved_out: str | None = None

    if mode in BINARY_MODES:
        if sticky_strip_ssn:
            return _finish({
                "status": "blocked",
                "url": final_url,
                "host": host,
                "policy": policy,
                "reason": f"Refusing binary output ({mode}) while strip_ssn is active.",
                "human_handoff": False,
                "exit_code": 3,
            })
        b64 = payload.get("base64")
        if not isinstance(b64, str) or not b64:
            return _finish({
                "status": "error",
                "url": final_url,
                "host": host,
                "policy": policy,
                "reason": f"blood-browser returned no base64 payload for {mode}.",
                "exit_code": 1,
            })
        out_bytes = base64.b64decode(b64)
        if out_path:
            op = Path(out_path).expanduser()
            archive_fetch._atomic_write_bytes(op, out_bytes)
            saved_out = str(op)
        result: dict[str, Any] = {
            "status": "ok",
            "mode": mode,
            "url": final_url,
            "host": host,
            "policy": policy,
            "http_status": http_status,
            "title": title,
            "content_type": content_type,
            "width": payload.get("width"),
            "height": payload.get("height"),
            "bytes": len(out_bytes),
            "sha256": hashlib.sha256(out_bytes).hexdigest(),
            "out_path": saved_out,
            "notes": notes,
            "exit_code": 0,
        }
        if not out_path:
            result["base64"] = b64
        return _finish(result)

    # Text / structured JSON modes.
    if sticky_strip_ssn and text_payload is not None:
        text_payload, ssn_count = archive_fetch.redact_ssns(text_payload)
        title, t_cnt = archive_fetch.redact_ssns(title)
        ssn_count += t_cnt

    out_bytes = (text_payload or "").encode("utf-8")
    if out_path:
        op = Path(out_path).expanduser()
        archive_fetch._atomic_write_bytes(op, out_bytes)
        saved_out = str(op)

    return _finish({
        "status": "ok",
        "mode": mode,
        "url": final_url,
        "host": host,
        "policy": policy,
        "http_status": http_status,
        "title": title,
        "content_type": content_type,
        "field": text_field,
        "content": text_payload,
        "bytes": len(out_bytes),
        "sha256": hashlib.sha256(out_bytes).hexdigest(),
        "out_path": saved_out,
        "ssn_redacted": ssn_count,
        "notes": notes,
        "exit_code": 0,
    })


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="gen browse",
        description="Policy-aware headless browser discovery & extraction powered by Blood Browser",
    )
    ap.add_argument(
        "mode_or_url",
        help=f"Browse mode ({'|'.join(BROWSE_MODES)}) or a URL (defaults to mode='markdown')",
    )
    ap.add_argument("url", nargs="?", default=None, help="Target URL (http://, https://, or file://)")
    ap.add_argument("--project", default="default", help="Project slug for fetch-log.jsonl")
    ap.add_argument("--run-id", default=None, help="Run ID for shared request budget accounting")
    ap.add_argument("--max-requests", type=int, default=archive_fetch.DEFAULT_MAX_REQUESTS)
    ap.add_argument("--max-host-requests", type=int, default=None)
    ap.add_argument("-o", "--out", "--output", dest="out", default=None, help="Write output content/image to file")
    ap.add_argument("--wait-until", default=None, help="settled, load, domcontentloaded, networkidle0, or networkidle2")
    ap.add_argument("--wait-for", "--wait-selector", dest="wait_for", default=None, help="Wait for CSS selector before capturing")
    ap.add_argument("--delay-ms", type=int, default=None, help="Extra wait in milliseconds after load")
    ap.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_MS, help="Total timeout in milliseconds (default: 25000)")
    ap.add_argument("--selector", default=None, help="Scope output to a CSS selector")
    ap.add_argument("--main-only", action="store_true", help="Heuristic main-content extraction (markdown mode)")
    ap.add_argument("--spec", default=None, help="Extraction JSON spec (extract mode)")
    ap.add_argument("--script", default=None, help="JavaScript expression/source (eval or render mode)")
    ap.add_argument("--viewport", default=None, help="Viewport WIDTHxHEIGHT (e.g. 1280x800)")
    ap.add_argument("--full-page", action="store_true", help="Capture full page (screenshot mode)")
    ap.add_argument("--outputs", default=None, help="Comma-separated outputs for render mode")
    ap.add_argument("--format", dest="fmt", default=None, help="png/jpeg (screenshot) or json/csv (tables)")
    ap.add_argument("--load-images", action="store_true", help="Load images/fonts/media even in text/discovery modes")
    ap.add_argument("--block", action="append", default=None, help="Block resource types (image,font,style,script,media)")
    ap.add_argument("--no-js", action="store_true", help="Disable JavaScript execution")
    ap.add_argument("-A", "--user-agent", default=None, help="Custom User-Agent string")
    ap.add_argument("--browser-ua", action="store_true", help="Use Blood Browser's default browser User-Agent")
    ap.add_argument("--proxy", default=None, help="Explicit HTTP(S)/SOCKS5 proxy URL (defaults to HTTPS_PROXY/HTTP_PROXY)")
    ap.add_argument("--deceased-verified", action="store_true", help="Confirm target is deceased (for deceased_only hosts)")
    ap.add_argument("--person-id", default=None, help="Canonical P-XXXX ID to verify deceased status")
    ap.add_argument("--root", default=None, help="Project root for --person-id lookup")
    ap.add_argument("--strip-ssn", action="store_true", help="Force SSN redaction on text outputs")
    ap.add_argument("--json", dest="as_json", action="store_true", help="Print full structured JSON result envelope")
    ap.add_argument("--raw", action="store_true", help="Print raw extracted content only (default for text modes when --json not set)")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    first = args.mode_or_url
    if first == "doctor":
        info = find_blood_browser()
        print(json.dumps(info, indent=2))
        return 0 if info["available"] else 1

    if first in BROWSE_MODES:
        mode = first
        url = args.url
    elif first.startswith(("http://", "https://", "file://")) and args.url is None:
        mode = "markdown"
        url = first
    else:
        ap.error(f"Expected mode ({', '.join(BROWSE_MODES)}) or URL, got {first!r}")
        return 2

    if not url:
        ap.error(f"URL is required for mode {mode!r}")
        return 2

    res = browse_url(
        url,
        mode=mode,
        project=args.project,
        run_id=args.run_id,
        max_requests=args.max_requests,
        max_host_requests=args.max_host_requests,
        out_path=args.out,
        wait_until=args.wait_until,
        wait_for=args.wait_for,
        delay_ms=args.delay_ms,
        timeout_ms=args.timeout,
        selector=args.selector,
        main_only=args.main_only,
        spec=args.spec,
        script=args.script,
        viewport=args.viewport,
        full_page=args.full_page,
        outputs=args.outputs,
        fmt=args.fmt,
        load_images=args.load_images,
        block_types=args.block,
        no_js=args.no_js,
        user_agent=args.user_agent,
        browser_ua=args.browser_ua,
        proxy=args.proxy,
        deceased_verified=args.deceased_verified,
        person_id=args.person_id,
        project_root=args.root,
        strip_ssn=args.strip_ssn,
    )

    rc = int(res.get("exit_code", 1))
    if args.as_json or rc != 0 or mode in BINARY_MODES or (args.out and not args.raw):
        out_obj = dict(res)
        if args.out and "content" in out_obj and not args.as_json:
            out_obj.pop("content", None)
        print(json.dumps(out_obj, indent=2, ensure_ascii=False))
    else:
        print(res.get("content") or "")
    return rc


if __name__ == "__main__":
    sys.exit(main())
