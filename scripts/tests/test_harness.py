#!/usr/bin/env python3
"""Offline unit & security regression tests for archive, scan, and OCR harness scripts (no live internet)."""

from __future__ import annotations

import concurrent.futures
import http.client
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import archive_fetch  # noqa: E402
import browser_fetch  # noqa: E402
import census_scan  # noqa: E402
import ocr_guard  # noqa: E402

try:
    from PIL import Image  # type: ignore

    HAS_PIL = True
except ImportError:
    HAS_PIL = False

MIN_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
MIN_PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


class FakeTransport:
    """Deterministic offline HTTP transport recording call URLs and start/end timestamps."""

    def __init__(self, routes: dict[str, archive_fetch._HttpResponse | list[archive_fetch._HttpResponse]], *, delay: float = 0.0):
        self.routes = routes
        self.delay = delay
        self.calls: list[tuple[str, float]] = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def __call__(self, url: str, timeout: float = 30.0, headers: dict[str, str] | None = None):
        with self._lock:
            self.calls.append((url, time.monotonic()))
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            val = self.routes[url]
            resp = val.pop(0) if isinstance(val, list) else val
        try:
            if self.delay > 0:
                time.sleep(self.delay)
            return resp
        finally:
            with self._lock:
                self.active -= 1


class ArchiveFetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "cache"

    def tearDown(self):
        self.tmp.cleanup()

    def _write_cfg(self, hosts: dict, default_delay: float = 0.0) -> Path:
        cfg_path = Path(self.tmp.name) / f"hosts-{id(hosts)}-{time.monotonic_ns()}.json"
        cfg_path.write_text(json.dumps({
            "schema_version": 1,
            "default_min_delay_sec": default_delay,
            "hosts": hosts,
        }), encoding="utf-8")
        return cfg_path

    def test_blocked_hosts_refused_before_network(self):
        transport = FakeTransport({})
        blocked_urls = [
            "https://matricula-online.eu/de/oesterreich/",
            "https://data.matricula-online.eu/register/123",
            "https://www.ancestry.com/search/",
            "https://familysearch.org/ark:/61903/1:1:TEST",
            "https://aron.vychodoceskearchivy.cz/apu/abc",
        ]
        for url in blocked_urls:
            res = archive_fetch.fetch_url(
                url, project="t", run_id="r-blocked", cache_root=self.cache, transport=transport
            )
            self.assertEqual(res["status"], "blocked", url)
            self.assertTrue(res["human_handoff"], url)
            self.assertEqual(res["exit_code"], 3, url)
        self.assertEqual(transport.calls, [])

    def test_loc_gov_api_only_strict_param_matching(self):
        # reject missing param, substring spoof (info=json), and conflicting duplicates (fo=json&fo=html).
        bad_urls = [
            "https://www.loc.gov/resource/sn83000001/1900-01-01/ed-1/?sp=2",
            "https://www.loc.gov/resource/sn83000001/1900-01-01/ed-1/?info=json",
            "https://www.loc.gov/resource/sn83000001/1900-01-01/ed-1/?fo=json&fo=html",
            "https://www.loc.gov/resource/sn83000001/1900-01-01/ed-1/?fo=json&fo=json",
        ]
        json_url = "https://www.loc.gov/resource/sn83000001/1900-01-01/ed-1/?sp=2&fo=json"
        transport = FakeTransport({
            json_url: archive_fetch._HttpResponse(200, {"Content-Type": "application/json"}, b'{"ok":true}', json_url),
        })
        for url in bad_urls:
            res = archive_fetch.fetch_url(url, project="t", run_id="r-loc", cache_root=self.cache, transport=transport)
            self.assertEqual(res["status"], "blocked", url)
            self.assertEqual(res["policy"], "api_only", url)
            self.assertEqual(res["exit_code"], 3, url)
        self.assertEqual(len(transport.calls), 0)

        allowed = archive_fetch.fetch_url(json_url, project="t", run_id="r-loc", cache_root=self.cache, transport=transport)
        self.assertEqual(allowed["status"], "ok")
        self.assertEqual(allowed["exit_code"], 0)
        self.assertEqual(len(transport.calls), 1)

    def test_canonical_url_authority_validation(self):
        # reject userinfo, percent-encoded netloc, whitespace/controls, non-ASCII, IPv6 brackets, bad redirects.
        bad_urls = [
            "https://archive.org@ancestry.com/foo",
            "https://ancestry%2ecom/search",
            "https://archive.org/foo\r\nbar",
            "https://archive.org/has space",
            "https://münchen.de/",
            "https://[::1]/test",
            "ftp://archive.org/file",
        ]
        transport = FakeTransport({})
        for url in bad_urls:
            res = archive_fetch.fetch_url(url, project="t", run_id="r-auth", cache_root=self.cache, transport=transport)
            self.assertEqual(res["status"], "blocked", url)
            self.assertEqual(res["policy"], "invalid_url", url)
            self.assertEqual(res["exit_code"], 3, url)
        self.assertEqual(transport.calls, [])

        # Redirect to userinfo URL must also be refused before connecting.
        start = "https://catalog.archives.gov/redirect-bad"
        redir_transport = FakeTransport({
            start: archive_fetch._HttpResponse(302, {"Location": "https://catalog.archives.gov@evil.test/x"}, b"", start),
        })
        r_res = archive_fetch.fetch_url(start, project="t", run_id="r-auth2", cache_root=self.cache, transport=redir_transport)
        self.assertEqual(r_res["status"], "blocked")
        self.assertEqual(r_res["policy"], "invalid_url")
        self.assertEqual(len(redir_transport.calls), 1)

    def test_fail_closed_on_missing_or_corrupt_blocked_hosts(self):
        # missing, invalid JSON, missing 'hosts', unrecognized policy all fail closed.
        missing = Path(self.tmp.name) / "does-not-exist.json"
        corrupt = Path(self.tmp.name) / "corrupt.json"
        corrupt.write_text("{not valid json", encoding="utf-8")
        no_hosts = Path(self.tmp.name) / "no-hosts.json"
        no_hosts.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
        bad_policy = Path(self.tmp.name) / "bad-policy.json"
        bad_policy.write_text(json.dumps({"hosts": {"a.test": {"policy": "allow_all_yolo"}}}), encoding="utf-8")

        transport = FakeTransport({})
        for cfg in (missing, corrupt, no_hosts, bad_policy):
            res = archive_fetch.fetch_url(
                "https://catalog.archives.gov/api/v2/records",
                project="t",
                run_id="r-cfg",
                blocked_hosts_path=cfg,
                cache_root=self.cache,
                transport=transport,
            )
            self.assertEqual(res["status"], "blocked", cfg)
            self.assertEqual(res["policy"], "config_error", cfg)
            self.assertEqual(res["exit_code"], 3, cfg)
        self.assertEqual(transport.calls, [])

    def test_robots_ua_origin_key_soft_html_and_403_and_configured_host_check(self):
        # checks genealogy-hunt UA, caches by origin (scheme+host+port), treats non-challenge
        # HTML/403 robots fallbacks politely (no lockout), still blocks challenge robots,
        # checks configured allow hosts unless skip_robots: true, and charges budget.
        cfg = self._write_cfg({
            "cfg-check.test": {"policy": "allow", "min_delay_sec": 0.0, "max_per_run": 10},
            "cfg-403rob.test": {"policy": "allow", "min_delay_sec": 0.0, "max_per_run": 10},
            "cfg-skip.test": {"policy": "allow", "min_delay_sec": 0.0, "max_per_run": 10, "skip_robots": True},
        })
        robots_https_443 = "https://cfg-check.test/robots.txt"
        robots_http_8080 = "http://cfg-check.test:8080/robots.txt"
        robots_403 = "https://cfg-403rob.test/robots.txt"
        target_443 = "https://cfg-check.test/no-gh/page"
        target_8080 = "http://cfg-check.test:8080/ok"
        target_403 = "https://cfg-403rob.test/doc"
        skip_url = "https://cfg-skip.test/api"

        transport = FakeTransport({
            robots_https_443: archive_fetch._HttpResponse(
                200, {"Content-Type": "text/plain"}, b"User-agent: genealogy-hunt\nDisallow: /no-gh/\n", robots_https_443
            ),
            robots_http_8080: archive_fetch._HttpResponse(
                200, {"Content-Type": "text/html"}, b"<!DOCTYPE html><html><body>app page</body></html>", robots_http_8080
            ),
            target_8080: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"ok-8080", target_8080),
            robots_403: archive_fetch._HttpResponse(
                403, {"Content-Type": "application/xml"}, b"<Error><Code>AccessDenied</Code></Error>", robots_403
            ),
            target_403: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"ok-403", target_403),
            skip_url: archive_fetch._HttpResponse(200, {"Content-Type": "application/json"}, b"{}", skip_url),
        })

        r1 = archive_fetch.fetch_url(target_443, project="t", run_id="r-rob2", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(r1["status"], "blocked")
        self.assertEqual(r1["policy"], "robots_disallow")
        self.assertIn("genealogy-hunt", r1["reason"])
        self.assertTrue((self.cache / "robots" / "https_cfg-check.test_443.txt").exists())

        # Different origin (http + port 8080) with non-challenge HTML fallback on /robots.txt proceeds politely.
        r2 = archive_fetch.fetch_url(target_8080, project="t", run_id="r-rob2", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(r2["status"], "ok")
        self.assertTrue((self.cache / "robots" / "http_cfg-check.test_8080.txt").exists())

        # Plain HTTP 403 on /robots.txt (e.g. S3 AccessDenied) proceeds politely without host lockout.
        r_s3 = archive_fetch.fetch_url(target_403, project="t", run_id="r-rob2", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(r_s3["status"], "ok")

        # skip_robots: true bypasses robots fetch.
        r3 = archive_fetch.fetch_url(skip_url, project="t", run_id="r-rob2", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(r3["status"], "ok")
        self.assertEqual(sum(1 for u, _ in transport.calls if "cfg-skip.test/robots.txt" in u), 0)

        # Verify budget charged robots fetches (3) + actual fetches (3) = 6 total.
        run_state = json.loads((self.cache / "runs" / "r-rob2.json").read_text(encoding="utf-8"))
        self.assertEqual(run_state["total"], 6)

    def test_robots_txt_disallow_and_caching(self):
        robots_url = "https://example-archive.test/robots.txt"
        target_disallowed = "https://example-archive.test/private/doc.html"
        target_allowed = "https://example-archive.test/public/doc.html"
        robots_body = b"User-agent: *\nDisallow: /private/\n\nUser-agent: ClaudeBot\nDisallow: /ai-no/\n"
        claudebot_only = "https://example-archive.test/ai-no/doc.html"
        transport = FakeTransport({
            robots_url: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, robots_body, robots_url),
            claudebot_only: archive_fetch._HttpResponse(200, {"Content-Type": "text/html"}, b"<html>ok-ai</html>", claudebot_only),
            target_allowed: archive_fetch._HttpResponse(200, {"Content-Type": "text/html"}, b"<html>ok</html>", target_allowed),
        })
        r1 = archive_fetch.fetch_url(
            target_disallowed, project="t", run_id="r-rob", cache_root=self.cache, transport=transport, sleep_fn=lambda _: None
        )
        self.assertEqual(r1["status"], "blocked")
        self.assertEqual(r1["policy"], "robots_disallow")

        # ClaudeBot-only Disallow does not block genealogy-hunt when User-agent: * allows it.
        r2 = archive_fetch.fetch_url(
            claudebot_only, project="t", run_id="r-rob", cache_root=self.cache, transport=transport, sleep_fn=lambda _: None
        )
        self.assertEqual(r2["status"], "ok")

        r3 = archive_fetch.fetch_url(
            target_allowed, project="t", run_id="r-rob", cache_root=self.cache, transport=transport, sleep_fn=lambda _: None
        )
        self.assertEqual(r3["status"], "ok")
        self.assertEqual(sum(1 for u, _ in transport.calls if u == robots_url), 1)
        self.assertTrue((self.cache / "robots" / "https_example-archive.test_443.txt").exists())

    def test_anubis_turnstile_and_disguised_html_detection(self):
        cfg = self._write_cfg({"chal.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True}})
        cases = [
            (
                "https://chal.test/anubis",
                archive_fetch._HttpResponse(200, {"Content-Type": "text/html"}, b"<html><body>Making sure you're not a bot - Anubis</body></html>", "x"),
                "anubis-pow",
            ),
            (
                "https://chal.test/turnstile",
                archive_fetch._HttpResponse(200, {"Content-Type": "text/html"}, b"<html><title>Just a moment...</title><div class='cf-turnstile'></div></html>", "x"),
                "cloudflare-turnstile",
            ),
            (
                "https://chal.test/page/n100.jpg",
                archive_fetch._HttpResponse(200, {"Content-Type": "text/html"}, b"<!DOCTYPE html><html><body>Temporarily unavailable</body></html>", "x"),
                None,
            ),
        ]
        for idx, (url, resp, expected_challenge) in enumerate(cases):
            sub_cache = self.cache / f"case-{idx}"
            transport = FakeTransport({url: resp})
            res = archive_fetch.fetch_url(
                url, project="t", run_id=f"r-ch-{idx}", blocked_hosts_path=cfg, cache_root=sub_cache, transport=transport
            )
            self.assertEqual(res["status"], "blocked", url)
            self.assertEqual(res["exit_code"], 3, url)
            if expected_challenge:
                self.assertEqual(res.get("challenge"), expected_challenge)

    def test_sticky_ssn_redaction_cache_hit_binary_refusal_and_log(self):
        # sticky across redirects, redacts cache hits & logs & binary refusal.
        cfg = self._write_cfg({
            "ssn-start.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True, "strip_ssn": True},
            "ssn-dest.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True},
        })
        start_url = "https://ssn-start.test/redir?q=123-45-6789"
        dest_url = "https://ssn-dest.test/record.txt"
        bin_url = "https://ssn-start.test/dump.jpg"
        body = b"Name: Jane Doe SSN: 123-45-6789 Alt: 987654321 Keep10: 1234567890"
        transport = FakeTransport({
            start_url: archive_fetch._HttpResponse(302, {"Location": dest_url}, b"", start_url),
            dest_url: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, body, dest_url),
            bin_url: archive_fetch._HttpResponse(200, {"Content-Type": "image/jpeg"}, MIN_JPEG, bin_url),
        })
        res = archive_fetch.fetch_url(start_url, project="t", run_id="r-ssn", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["ssn_redacted"], 2)
        self.assertTrue(res["strip_ssn"])
        saved = Path(res["cache_path"]).read_text(encoding="utf-8")
        self.assertNotIn("123-45-6789", saved)
        self.assertNotIn("987654321", saved)
        self.assertIn("[SSN-REDACTED]", saved)
        self.assertIn("1234567890", saved)

        # Simulate a stale unredacted cache file; cache hit must re-redact before returning or copying to --out.
        Path(res["cache_path"]).write_text("Leaked: 555-66-7777", encoding="utf-8")
        out_copy = Path(self.tmp.name) / "copy.txt"
        hit = archive_fetch.fetch_url(
            dest_url, project="t", run_id="r-ssn2", strip_ssn=True, out_path=out_copy,
            blocked_hosts_path=cfg, cache_root=self.cache, transport=transport,
        )
        self.assertEqual(hit["status"], "ok")
        self.assertTrue(hit["cached"])
        self.assertEqual(hit["ssn_redacted"], 1)
        self.assertNotIn("555-66-7777", out_copy.read_text(encoding="utf-8"))
        self.assertNotIn("555-66-7777", Path(res["cache_path"]).read_text(encoding="utf-8"))

        # Unredactable binary response on strip_ssn host must be refused.
        b_res = archive_fetch.fetch_url(bin_url, project="t", run_id="r-ssn3", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(b_res["status"], "blocked")
        self.assertEqual(b_res["exit_code"], 3)
        self.assertIn("binary", b_res["reason"].lower())

        # fetch-log.jsonl must contain zero raw SSNs.
        log_text = (self.cache / "t" / "derived" / "fetch-log.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("123-45-6789", log_text)
        self.assertNotIn("555-66-7777", log_text)

    def test_deceased_only_enforcement(self):
        # require --deceased-verified or verified deceased person JSON.
        cfg = self._write_cfg({
            "aad.archives.gov": {
                "policy": "rate_limited",
                "min_delay_sec": 0.0,
                "max_per_run": 15,
                "strip_ssn": True,
                "deceased_only": True,
                "skip_robots": True,
            },
        })
        url = "https://aad.archives.gov/aad/record-detail.jsp?dt=3446"
        transport = FakeTransport({
            url: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"Record 123-45-6789", url),
        })
        # No flag, no person -> blocked.
        r_none = archive_fetch.fetch_url(url, project="t", run_id="r-dec", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(r_none["status"], "blocked")
        self.assertEqual(r_none["exit_code"], 3)
        self.assertEqual(len(transport.calls), 0)

        # Living person JSON -> blocked.
        proj = Path(self.tmp.name) / "proj"
        people_dir = proj / "data" / "people"
        people_dir.mkdir(parents=True, exist_ok=True)
        (people_dir / "P-0001.json").write_text(json.dumps({
            "id": "P-0001", "living": True, "status": "living",
            "events": [{"type": "BIRT", "year": 1990}],
        }), encoding="utf-8")
        r_liv = archive_fetch.fetch_url(
            url, project="t", run_id="r-dec", person_id="P-0001", project_root=proj,
            blocked_hosts_path=cfg, cache_root=self.cache, transport=transport,
        )
        self.assertEqual(r_liv["status"], "blocked")
        self.assertEqual(len(transport.calls), 0)

        # Deceased person JSON with DEAT -> allowed & SSN redacted.
        (people_dir / "P-0002.json").write_text(json.dumps({
            "id": "P-0002", "living": False, "status": "complete",
            "events": [{"type": "BIRT", "year": 1900}, {"type": "DEAT", "year": 1970}],
        }), encoding="utf-8")
        r_ok = archive_fetch.fetch_url(
            url, project="t", run_id="r-dec", person_id="P-0002", project_root=proj,
            blocked_hosts_path=cfg, cache_root=self.cache, transport=transport,
        )
        self.assertEqual(r_ok["status"], "ok")
        self.assertEqual(r_ok["ssn_redacted"], 1)

        # Explicit deceased_verified=True -> allowed (bypass cache to test live path).
        r_flag = archive_fetch.fetch_url(
            url, project="t", run_id="r-dec", deceased_verified=True, use_cache=False,
            blocked_hosts_path=cfg, cache_root=self.cache, transport=transport,
        )
        self.assertEqual(r_flag["status"], "ok")

    def test_immutable_run_budget_cannot_expand(self):
        # initial max_requests=2 persists as cap=2; later max_requests=50 cannot expand it.
        cfg = self._write_cfg({"bud.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True}})
        u1, u2, u3 = "https://bud.test/1", "https://bud.test/2", "https://bud.test/3"
        transport = FakeTransport({
            u: archive_fetch._HttpResponse(200, {"Content-Type": "application/json"}, b"{}", u)
            for u in (u1, u2, u3)
        })
        self.assertEqual(archive_fetch.fetch_url(u1, project="t", run_id="r-cap", max_requests=2, blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)["status"], "ok")
        self.assertEqual(archive_fetch.fetch_url(u2, project="t", run_id="r-cap", max_requests=50, blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)["status"], "ok")
        capped = archive_fetch.fetch_url(u3, project="t", run_id="r-cap", max_requests=50, blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(capped["status"], "budget_exceeded")
        self.assertEqual(capped["exit_code"], 4)
        self.assertEqual(len(transport.calls), 2)

    def test_max_host_requests_override_and_immutability(self):
        cfg = self._write_cfg({"hostcap.test": {"policy": "allow", "min_delay_sec": 0.0, "max_per_run": 2, "skip_robots": True}})
        urls = [f"https://hostcap.test/{i}" for i in range(5)]
        transport = FakeTransport({
            u: archive_fetch._HttpResponse(200, {"Content-Type": "application/json"}, b"{}", u)
            for u in urls
        })
        # Default respects config max_per_run=2.
        self.assertEqual(archive_fetch.fetch_url(urls[0], project="t", run_id="r-def", max_requests=10, blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)["status"], "ok")
        self.assertEqual(archive_fetch.fetch_url(urls[1], project="t", run_id="r-def", max_requests=10, blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)["status"], "ok")
        r_cap = archive_fetch.fetch_url(urls[2], project="t", run_id="r-def", max_requests=10, blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(r_cap["status"], "budget_exceeded")
        self.assertEqual(r_cap["exit_code"], 4)

        # Fresh run-id with max_host_requests=3 overrides config max_per_run=2, but cannot expand mid-run to 10.
        for i in range(3):
            res = archive_fetch.fetch_url(
                urls[i], project="t", run_id="r-ovr", max_requests=10, max_host_requests=3,
                use_cache=False, blocked_hosts_path=cfg, cache_root=self.cache, transport=transport,
            )
            self.assertEqual(res["status"], "ok")
        r_exp = archive_fetch.fetch_url(
            urls[3], project="t", run_id="r-ovr", max_requests=10, max_host_requests=10,
            use_cache=False, blocked_hosts_path=cfg, cache_root=self.cache, transport=transport,
        )
        self.assertEqual(r_exp["status"], "budget_exceeded")
        self.assertEqual(r_exp["exit_code"], 4)

    def test_corrupt_state_and_budget_files_fail_closed(self):
        # corrupt state files must NOT reset to {}.
        cfg = self._write_cfg({"st.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True}})
        url = "https://st.test/doc"
        transport = FakeTransport({url: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"ok", url)})

        runs_dir = self.cache / "runs"
        runs_dir.mkdir(parents=True, exist_ok=True)
        (runs_dir / "r-corrupt.json").write_text("{broken", encoding="utf-8")
        r_bud = archive_fetch.fetch_url(url, project="t", run_id="r-corrupt", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(r_bud["status"], "blocked")
        self.assertEqual(r_bud["policy"], "state_error")
        self.assertEqual(len(transport.calls), 0)

        locks_dir = self.cache / "locks"
        locks_dir.mkdir(parents=True, exist_ok=True)
        (locks_dir / "st.test.state.json").write_text("{broken", encoding="utf-8")
        r_lock = archive_fetch.fetch_url(url, project="t", run_id="r-clean", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(r_lock["status"], "blocked")
        self.assertEqual(r_lock["policy"], "state_error")
        self.assertEqual(len(transport.calls), 0)

    def test_rate_limited_host_sequential_lock_and_429_cooldown(self):
        # concurrent workers on rate_limited host must NEVER overlap live HTTP calls.
        cfg = self._write_cfg({
            "rate.test": {"policy": "rate_limited", "min_delay_sec": 0.10, "max_per_run": 10, "skip_robots": True},
        })
        u1, u2, u3 = "https://rate.test/a", "https://rate.test/b", "https://rate.test/c"
        transport = FakeTransport({
            u1: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"a", u1),
            u2: archive_fetch._HttpResponse(429, {"Content-Type": "text/plain"}, b"slow down", u2),
            u3: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"c", u3),
        }, delay=0.12)

        def _hit(url):
            return archive_fetch.fetch_url(
                url, project="t", run_id="r-lock", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_hit, u1)
            # Let u1 acquire the host lock and enter its 0.12s simulated HTTP request first.
            time.sleep(0.03)
            f2 = pool.submit(_hit, u2)
            r1, r2 = f1.result(), f2.result()

        self.assertEqual(transport.max_active, 1, "rate_limited host requests must not overlap")
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r2["status"], "blocked")
        self.assertEqual(len(transport.calls), 2)
        times = sorted(t for _, t in transport.calls)
        self.assertGreaterEqual(times[1] - times[0], 0.18)

        # Verify separate .lock and .state.json files exist.
        self.assertTrue((self.cache / "locks" / "rate.test.lock").exists())
        self.assertTrue((self.cache / "locks" / "rate.test.state.json").exists())

        r3 = _hit(u3)
        self.assertEqual(r3["status"], "blocked")
        self.assertEqual(r3["exit_code"], 3)
        self.assertIn("cooldown", r3["reason"].lower())
        self.assertEqual(len(transport.calls), 2)

    def test_redirect_to_blocked_host_refused(self):
        cfg = self._write_cfg({
            "src.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True},
            "www.ancestry.com": {"policy": "by_hand_only", "reason": "blocked"},
        })
        start = "https://src.test/redirect-out"
        transport = FakeTransport({
            start: archive_fetch._HttpResponse(302, {"Location": "https://www.ancestry.com/login"}, b"", start),
        })
        res = archive_fetch.fetch_url(start, project="t", run_id="r-redir", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport)
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["host"], "www.ancestry.com")
        self.assertEqual(res["exit_code"], 3)
        self.assertEqual(len(transport.calls), 1)

    def test_robots_redirect_path_prefixes_overrides_retry_sandbox_and_shard_403(self):
        # 1. robots.txt follows 301/302/307 redirects and caches under original origin key
        cfg = self._write_cfg({
            "redir-rob.test": {"policy": "allow", "min_delay_sec": 0.0},
            "www.redir-rob.test": {"policy": "allow", "min_delay_sec": 0.0},
            "tile.example.test": {
                "policy": "allow",
                "allowed_path_prefixes": ["/text-services/", "/image-services/"],
                "min_delay_sec": 0.0,
                "skip_robots": True,
            },
            "ia801601.us.archive.org": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True},
        })
        r_start = "https://redir-rob.test/robots.txt"
        r_dest = "https://www.redir-rob.test/robots.txt"
        target_ok = "https://redir-rob.test/item/1"
        transport = FakeTransport({
            r_start: archive_fetch._HttpResponse(301, {"Location": r_dest}, b"", r_start),
            r_dest: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"User-agent: *\nAllow: /\n", r_dest),
            target_ok: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"ok-data", target_ok),
        })
        res_rob = archive_fetch.fetch_url(
            target_ok, project="t", run_id="r-rdir", blocked_hosts_path=cfg, cache_root=self.cache, transport=transport, sleep_fn=lambda _: None
        )
        self.assertEqual(res_rob["status"], "ok")
        self.assertTrue((self.cache / "robots" / "https_redir-rob.test_443.txt").exists())

        # 2. allowed_path_prefixes blocks disallowed path before network with NO cooldown
        bad_tile = "https://tile.example.test/storage-services/service/item.jpg"
        ok_tile = "https://tile.example.test/text-services/word/item.txt"
        t2 = FakeTransport({
            ok_tile: archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"hello", ok_tile),
        })
        r_bad_path = archive_fetch.fetch_url(bad_tile, project="t", run_id="r-path", blocked_hosts_path=cfg, cache_root=self.cache, transport=t2)
        self.assertEqual(r_bad_path["status"], "blocked")
        self.assertEqual(r_bad_path["policy"], "path_disallowed")
        self.assertEqual(r_bad_path["exit_code"], 3)
        self.assertEqual(t2.calls, [])
        r_ok_path = archive_fetch.fetch_url(ok_tile, project="t", run_id="r-path", blocked_hosts_path=cfg, cache_root=self.cache, transport=t2)
        self.assertEqual(r_ok_path["status"], "ok")

        # 3. host-overrides.json merges cleanly on top of base policy
        ov_path = self.cache / "host-overrides.json"
        ov_path.parent.mkdir(parents=True, exist_ok=True)
        ov_path.write_text(json.dumps({
            "hosts": {
                "custom-local.example.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True},
            }
        }), encoding="utf-8")
        merged_cfg = archive_fetch.load_blocked_hosts(cfg, overrides_path=ov_path)
        self.assertIn("custom-local.example.test", merged_cfg["hosts"])

        # 4. Transient IncompleteRead / HTTP 500 retries once and succeeds
        flaky_url = "https://tile.example.test/text-services/flaky.txt"
        attempts = {"n": 0}

        def flaky_transport(url, timeout=30.0, headers=None):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise http.client.IncompleteRead(b"partial")
            return archive_fetch._HttpResponse(200, {"Content-Type": "text/plain"}, b"recovered", url)

        r_retry = archive_fetch.fetch_url(
            flaky_url, project="t", run_id="r-retry", blocked_hosts_path=cfg, cache_root=self.cache,
            transport=flaky_transport, sleep_fn=lambda _: None,
        )
        self.assertEqual(r_retry["status"], "ok")
        self.assertEqual(attempts["n"], 2)

        # 5. Sandbox proxy 403 -> policy=sandbox_domain_blocked, exit 3, NO cooldown, NO retry
        proxy_calls = {"n": 0}

        def proxy_blocked_transport(url, timeout=30.0, headers=None):
            proxy_calls["n"] += 1
            raise OSError("Tunnel connection failed: 403 Forbidden")

        r_sbx = archive_fetch.fetch_url(
            "https://tile.example.test/text-services/sbx.txt", project="t", run_id="r-sbx",
            blocked_hosts_path=cfg, cache_root=self.cache, transport=proxy_blocked_transport, sleep_fn=lambda _: None,
        )
        self.assertEqual(r_sbx["status"], "blocked")
        self.assertEqual(r_sbx["policy"], "sandbox_domain_blocked")
        self.assertEqual(r_sbx["exit_code"], 3)
        self.assertEqual(proxy_calls["n"], 1)

        # 6. Non-challenge 403 on ia*.archive.org shard does NOT apply 24h shard-wide cooldown
        u_dark = "https://ia801601.us.archive.org/1/items/dark/page.jpg"
        u_pub = "https://ia801601.us.archive.org/1/items/pub/page.jpg"
        t_shard = FakeTransport({
            u_dark: archive_fetch._HttpResponse(403, {"Content-Type": "text/plain"}, b"Access Denied", u_dark),
            u_pub: archive_fetch._HttpResponse(200, {"Content-Type": "image/jpeg"}, MIN_JPEG, u_pub),
        })
        r_dark = archive_fetch.fetch_url(u_dark, project="t", run_id="r-sh", blocked_hosts_path=cfg, cache_root=self.cache, transport=t_shard)
        self.assertEqual(r_dark["status"], "blocked")
        self.assertEqual(r_dark["policy"], "item_forbidden")
        self.assertNotIn("cooldown_until", r_dark)
        r_pub = archive_fetch.fetch_url(u_pub, project="t", run_id="r-sh", blocked_hosts_path=cfg, cache_root=self.cache, transport=t_shard)
        self.assertEqual(r_pub["status"], "ok")

        # 7. clear_host_cooldown clears cooldown cleanly and -o flag parses
        archive_fetch._set_host_cooldown("cool.test", 3600, "http_403", self.cache)
        clr = archive_fetch.clear_host_cooldown("cool.test", cache_root=self.cache)
        self.assertTrue(clr["cleared"])
        parsed_cli = archive_fetch.build_parser().parse_args(["https://example.test/x", "-o", "/tmp/out.jpg"])
        self.assertEqual(parsed_cli.out, "/tmp/out.jpg")


class BrowserFetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "cache"

    def tearDown(self):
        self.tmp.cleanup()

    def _write_cfg(self, hosts: dict) -> Path:
        p = Path(self.tmp.name) / f"bhosts-{time.monotonic_ns()}.json"
        p.write_text(json.dumps({"schema_version": 1, "default_min_delay_sec": 0.0, "hosts": hosts}), encoding="utf-8")
        return p

    def test_browse_allows_human_browser_only_refuses_by_hand_and_blocks_images_by_default(self):
        cfg = self._write_cfg({
            "ancestry.com": {"policy": "by_hand_only", "reason": "login paywall"},
            "historicpittsburgh.org": {"policy": "human_browser_only", "min_delay_sec": 0.0, "skip_robots": True},
        })
        seen_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout_sec: float):
            seen_cmds.append(cmd)
            out = json.dumps({
                "url": "https://historicpittsburgh.org/item/1",
                "status": 200,
                "title": "Pittsburgh Record",
                "content_type": "text/markdown",
                "content": "# Pittsburgh Record\nHello",
                "notes": [],
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        r_blk = browser_fetch.browse_url(
            "https://ancestry.com/search", project="t", run_id="r-b1",
            blocked_hosts_path=cfg, cache_root=self.cache, bb_bin="/fake/bb", runner=fake_runner,
        )
        self.assertEqual(r_blk["status"], "blocked")
        self.assertEqual(r_blk["exit_code"], 3)
        self.assertEqual(seen_cmds, [])

        r_ok = browser_fetch.browse_url(
            "https://historicpittsburgh.org/item/1", mode="markdown", project="t", run_id="r-b1",
            blocked_hosts_path=cfg, cache_root=self.cache, bb_bin="/fake/bb", runner=fake_runner,
        )
        self.assertEqual(r_ok["status"], "ok")
        self.assertEqual(r_ok["exit_code"], 0)
        self.assertIn("Pittsburgh Record", r_ok["content"])
        self.assertIn("--block", seen_cmds[0])
        self.assertIn("image", seen_cmds[0])

    def test_browse_detects_challenge_redacts_ssn_and_decodes_screenshot(self):
        cfg = self._write_cfg({
            "chal-b.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True},
            "ssn-b.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True, "strip_ssn": True},
            "img-b.test": {"policy": "allow", "min_delay_sec": 0.0, "skip_robots": True},
        })
        import base64

        def chal_runner(cmd, timeout_sec):
            out = json.dumps({
                "url": "https://chal-b.test/doc",
                "status": 200,
                "title": "Checking browser...",
                "content": "Making sure you're not a bot - Anubis",
                "notes": [],
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        r_ch = browser_fetch.browse_url(
            "https://chal-b.test/doc", mode="markdown", project="t", run_id="r-b2",
            blocked_hosts_path=cfg, cache_root=self.cache, bb_bin="/fake/bb", runner=chal_runner,
        )
        self.assertEqual(r_ch["status"], "blocked")
        self.assertEqual(r_ch["challenge"], "anubis-pow")
        self.assertEqual(r_ch["exit_code"], 3)

        def ssn_runner(cmd, timeout_sec):
            out = json.dumps({
                "url": "https://ssn-b.test/rec",
                "status": 200,
                "title": "Record 123-45-6789",
                "content": "Person SSN 123-45-6789",
                "notes": [],
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        r_ssn = browser_fetch.browse_url(
            "https://ssn-b.test/rec", mode="markdown", project="t", run_id="r-b2",
            blocked_hosts_path=cfg, cache_root=self.cache, bb_bin="/fake/bb", runner=ssn_runner,
        )
        self.assertEqual(r_ssn["status"], "ok")
        self.assertEqual(r_ssn["ssn_redacted"], 2)
        self.assertNotIn("123-45-6789", r_ssn["content"])

        r_bin_refused = browser_fetch.browse_url(
            "https://ssn-b.test/rec", mode="screenshot", project="t", run_id="r-b2",
            blocked_hosts_path=cfg, cache_root=self.cache, bb_bin="/fake/bb", runner=ssn_runner,
        )
        self.assertEqual(r_bin_refused["status"], "blocked")
        self.assertEqual(r_bin_refused["exit_code"], 3)

        def shot_runner(cmd, timeout_sec):
            out = json.dumps({
                "url": "https://img-b.test/page",
                "status": 200,
                "title": "Scan",
                "content_type": "image/jpeg",
                "width": 100,
                "height": 100,
                "base64": base64.b64encode(MIN_JPEG).decode("ascii"),
                "notes": [],
            })
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        out_img = Path(self.tmp.name) / "shot.jpg"
        r_shot = browser_fetch.browse_url(
            "https://img-b.test/page", mode="screenshot", out_path=out_img, project="t", run_id="r-b2",
            blocked_hosts_path=cfg, cache_root=self.cache, bb_bin="/fake/bb", runner=shot_runner,
        )
        self.assertEqual(r_shot["status"], "ok")
        self.assertEqual(out_img.read_bytes(), MIN_JPEG)


class CensusScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_american_soundex_vectors(self):
        expected = {
            "Robert": "R163",
            "Rupert": "R163",
            "Rubin": "R150",
            "Ashcraft": "A261",
            "Ashcroft": "A261",
            "Tymczak": "T522",
            "Pfister": "P236",
            "Honeyman": "H555",
            "Davis": "D120",
        }
        for name, code in expected.items():
            self.assertEqual(census_scan.soundex(name), code, name)

    def test_dm_soundex_variants_overlap(self):
        c1 = set(census_scan.dm_soundex("Schwartz"))
        c2 = set(census_scan.dm_soundex("Schwarz"))
        c3 = set(census_scan.dm_soundex("Shwartz"))
        self.assertTrue(c1 & c2 & c3)
        self.assertTrue(all(len(c) == 6 and c.isdigit() for c in c1))

    def test_parse_leaf_spec(self):
        self.assertEqual(census_scan.parse_leaf_spec("100-104", step=2), [100, 102, 104])
        self.assertEqual(census_scan.parse_leaf_spec("n5, 7-9, 8"), [5, 7, 8, 9])

    @unittest.skipUnless(HAS_PIL, "Pillow not installed")
    def test_crop_montage_and_evidence_dir_refusal(self):
        base = Path(self.tmp.name)
        imgs = []
        for idx, color in enumerate(((200, 60, 60), (60, 180, 60), (60, 60, 200), (200, 180, 60))):
            p = base / f"n010{idx}.png"
            Image.new("RGB", (200, 100), color).save(p)
            imgs.append(p)

        crop_out = base / "crop.jpg"
        c_res = census_scan.crop_image(imgs[0], (0.1, 0.2, 0.6, 0.8), crop_out)
        self.assertEqual(c_res["status"], "ok")
        with Image.open(crop_out) as ci:
            self.assertEqual(ci.size, (100, 60))

        montage_out = base / "montage.jpg"
        m_res = census_scan.build_montage(imgs, (0.0, 0.0, 0.5, 1.0), montage_out, cols=2, cell_width=120)
        self.assertEqual(m_res["status"], "ok")
        self.assertEqual(m_res["count"], 4)

        # refuse outputs inside sources/ or evidence/ by default, allow when allow_project_out=True
        for bad_dir in (base / "proj" / "sources" / "crop.jpg", base / "proj" / "evidence" / "m.jpg"):
            with self.assertRaises(ValueError):
                census_scan.crop_image(imgs[0], (0.0, 0.0, 0.5, 0.5), bad_dir)
            with self.assertRaises(ValueError):
                census_scan.build_montage(imgs, (0.0, 0.0, 0.5, 0.5), bad_dir)
        ok_proj = census_scan.crop_image(
            imgs[0], (0.0, 0.0, 0.5, 0.5), base / "proj" / "sources" / "approved.jpg", allow_project_out=True
        )
        self.assertEqual(ok_proj["status"], "ok")
        self.assertTrue((base / "proj" / "sources" / "approved.jpg").is_file())

    def test_fetch_leaves_item_flag_alias(self):
        out_dir = Path(self.tmp.name) / "leaves_item"
        fake_ok = {"status": "ok", "bytes": 24, "media_kind": "jpg", "cached": False}
        with mock.patch.object(archive_fetch, "fetch_url", return_value=fake_ok):
            args = census_scan.build_parser().parse_args([
                "fetch-leaves", "--item", "reelAlias", "--leaves", "5",
                "--project", "t", "--run-id", "r-alias", "--out-dir", str(out_dir),
            ])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = args.func(args)
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["archive_org_id"], "reelAlias")

    def test_fetch_leaves_cap_collision_free_keys_and_partial_error(self):
        out_dir = Path(self.tmp.name) / "leaves"
        # non-zero exit + earliest failed resume_cursor + reel/width/leaf filenames.
        responses = [
            {"status": "ok", "bytes": 24, "media_kind": "jpg", "cached": False},
            {"status": "error", "reason": "HTTP 500"},
            {"status": "ok", "bytes": 24, "media_kind": "jpg", "cached": False},
        ]
        with mock.patch.object(archive_fetch, "fetch_url", side_effect=responses) as m_fetch:
            args = census_scan.build_parser().parse_args([
                "fetch-leaves", "reelA", "--leaves", "545-547", "--width", "5000",
                "--max-pages", "5", "--project", "t", "--run-id", "r-err", "--out-dir", str(out_dir),
            ])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = args.func(args)
            self.assertEqual(rc, 1)
            summary = json.loads(buf.getvalue())
            self.assertEqual(summary["status"], "partial")
            self.assertEqual(summary["resume_cursor"], 546)
            self.assertTrue(summary["fetched"][0]["path"].endswith("reelA_w5000_n0545.jpg"))
            self.assertEqual(m_fetch.call_count, 3)

        # Refuse --out-dir inside sources/
        bad_args = census_scan.build_parser().parse_args([
            "fetch-leaves", "reelA", "--leaves", "1", "--project", "t", "--run-id", "r-bad",
            "--out-dir", str(Path(self.tmp.name) / "proj" / "sources" / "leaves"),
        ])
        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = bad_args.func(bad_args)
        self.assertEqual(rc2, 2)

        # Cap & resume_cursor on happy path.
        fake_ok = {"status": "ok", "bytes": 24, "media_kind": "jpg", "cached": False}
        with mock.patch.object(archive_fetch, "fetch_url", return_value=fake_ok):
            cap_args = census_scan.build_parser().parse_args([
                "fetch-leaves", "reelB", "--leaves", "10-14", "--width", "0",
                "--max-pages", "2", "--project", "t", "--run-id", "r-cap", "--out-dir", str(out_dir),
            ])
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = cap_args.func(cap_args)
            self.assertEqual(rc3, 0)
            s3 = json.loads(buf3.getvalue())
            self.assertEqual(s3["resume_cursor"], 12)
            self.assertTrue(s3["fetched"][0]["path"].endswith("reelB_wfull_n0010.jpg"))


class OcrGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self.tmp.name) / "cache"
        self.good_jpg = Path(self.tmp.name) / "page.jpg"
        self.good_jpg.write_bytes(MIN_JPEG)
        self.good_jpg2 = Path(self.tmp.name) / "page2.jpg"
        self.good_jpg2.write_bytes(MIN_JPEG)
        self.good_pdf = Path(self.tmp.name) / "doc.pdf"
        self.good_pdf.write_bytes(MIN_PDF)
        self.fake_html_jpg = Path(self.tmp.name) / "blocked.jpg"
        self.fake_html_jpg.write_bytes(b"<!DOCTYPE html><html><body>Cloudflare Turnstile</body></html>")

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_hand_refused_exit_2(self):
        res = ocr_guard.run_ocr([str(self.good_jpg)], hand=None, cache_root=self.cache)
        self.assertEqual(res["exit_code"], 2)

        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "ocr_guard.py"), str(self.good_jpg)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(proc.returncode, 2)

    def test_strict_script_allowlist_region_and_vlm_caps(self):
        # only kurrent/heritage/chandra allowed in script mode.
        for bad_model in ("fast", "vision", "glm", "text", "lighton", "deepseek"):
            res = ocr_guard.run_ocr(
                [str(self.good_jpg)], hand="script", model=bad_model, region="0.1,0.1,0.9,0.5", cache_root=self.cache
            )
            self.assertEqual(res["status"], "refused", bad_model)
            self.assertEqual(res["exit_code"], 2, bad_model)

        # Require --region or --pre-cropped in script mode.
        r_no_reg = ocr_guard.run_ocr([str(self.good_jpg)], hand="script", model="kurrent", cache_root=self.cache)
        self.assertEqual(r_no_reg["status"], "refused")
        self.assertEqual(r_no_reg["exit_code"], 2)

        # Reject invalid region bounds.
        r_bad_reg = ocr_guard.run_ocr(
            [str(self.good_jpg)], hand="script", model="kurrent", region="0.9,0.1,0.2,0.5", cache_root=self.cache
        )
        self.assertEqual(r_bad_reg["exit_code"], 2)

        # Refuse directories and batches exceeding max_batch in VLM mode (both script and print -m glm|lighton).
        scan_dir = Path(self.tmp.name) / "scans"
        scan_dir.mkdir()
        (scan_dir / "a.jpg").write_bytes(MIN_JPEG)
        for hand, model in (("script", "heritage"), ("print", "glm"), ("print", "lighton")):
            rd = ocr_guard.run_ocr([str(scan_dir)], hand=hand, model=model, pre_cropped=True, cache_root=self.cache)
            self.assertEqual(rd["exit_code"], 2, (hand, model))
            rm = ocr_guard.run_ocr(
                [str(self.good_jpg), str(self.good_jpg2)],
                hand=hand, model=model, pre_cropped=True, max_batch=1, cache_root=self.cache,
            )
            self.assertEqual(rm["exit_code"], 2, (hand, model))

    def test_vlm_bounded_batch_single_invocation_and_per_file_checks(self):
        # Multiple explicit single-page images run in ONE local-ocr vlm invocation (1 model load).
        called_cmds: list[list[str]] = []

        def fake_runner(cmd, **kwargs):
            called_cmds.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="=== page1 ===\nJohn Doe\n=== page2 ===\nJane Doe", stderr="")

        res = ocr_guard.run_ocr(
            [str(self.good_jpg), str(self.good_jpg2)],
            hand="script",
            model="chandra",
            pre_cropped=True,
            project="t",
            max_batch=5,
            cache_root=self.cache,
            runner=fake_runner,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(res["file_count"], 2)
        self.assertEqual(len(called_cmds), 1)
        self.assertIn(str(self.good_jpg), called_cmds[0])
        self.assertIn(str(self.good_jpg2), called_cmds[0])
        self.assertIn("-batch2-", Path(res["output_path"]).name)

        # Bad magic bytes in file #2 still blocks the entire batch before running local-ocr.
        r_bad = ocr_guard.run_ocr(
            [str(self.good_jpg), str(self.fake_html_jpg)],
            hand="script",
            model="chandra",
            pre_cropped=True,
            project="t",
            cache_root=self.cache,
            runner=fake_runner,
        )
        self.assertEqual(r_bad["status"], "blocked")
        self.assertEqual(r_bad["exit_code"], 3)
        self.assertEqual(len(called_cmds), 1)

        # Multi-page PDF in file #2 still refuses the batch.
        mp_pdf = Path(self.tmp.name) / "multi2.pdf"
        mp_pdf.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n2 0 obj << /Type /Page >> endobj\n%%EOF\n")
        r_mp = ocr_guard.run_ocr(
            [str(self.good_jpg), str(mp_pdf)],
            hand="script",
            model="kurrent",
            pre_cropped=True,
            project="t",
            cache_root=self.cache,
            runner=fake_runner,
        )
        self.assertEqual(r_mp["status"], "refused")
        self.assertEqual(r_mp["exit_code"], 2)
        self.assertEqual(len(called_cmds), 1)

    def test_output_containment_ssn_redaction_and_no_write_on_failure(self):
        # refuse --out / --crop outside derived cache.
        outside = Path(self.tmp.name) / "outside.txt"
        r_out = ocr_guard.run_ocr([str(self.good_jpg)], hand="print", project="t", out_path=outside, cache_root=self.cache)
        self.assertEqual(r_out["exit_code"], 2)
        ev_crop = Path(self.tmp.name) / "proj" / "evidence" / "crops"
        r_crop = ocr_guard.run_ocr([str(self.good_jpg)], hand="print", project="t", crop_dir=str(ev_crop), cache_root=self.cache)
        self.assertEqual(r_crop["exit_code"], 2)

        # Failure must NOT write output file.
        def fail_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="partial 123-45-6789", stderr="err 987-65-4321")

        r_fail = ocr_guard.run_ocr([str(self.good_jpg)], hand="print", project="t", cache_root=self.cache, runner=fail_runner)
        self.assertEqual(r_fail["status"], "error")
        self.assertIsNone(r_fail["output_path"])
        self.assertNotIn("987-65-4321", r_fail["stderr_tail"])
        self.assertIn("[SSN-REDACTED]", r_fail["stderr_tail"])

        # Success must redact SSNs in file & preview.
        def ssn_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="Line 1 SSN 123-45-6789 ok", stderr="")

        r_ok = ocr_guard.run_ocr([str(self.good_jpg)], hand="print", project="t", cache_root=self.cache, runner=ssn_runner)
        self.assertEqual(r_ok["status"], "ok")
        self.assertEqual(r_ok["ssn_redacted"], 1)
        self.assertNotIn("123-45-6789", r_ok["preview"])
        self.assertNotIn("123-45-6789", Path(r_ok["output_path"]).read_text(encoding="utf-8"))

    def test_html_disguised_as_jpg_refused_before_ocr(self):
        called = False

        def fake_runner(*args, **kwargs):
            nonlocal called
            called = True
            return subprocess.CompletedProcess(args[0], 0, stdout="should not run", stderr="")

        res = ocr_guard.run_ocr([str(self.fake_html_jpg)], hand="print", cache_root=self.cache, runner=fake_runner)
        self.assertEqual(res["status"], "blocked")
        self.assertEqual(res["exit_code"], 3)
        self.assertFalse(called)

    def test_schema_aligned_method_names_and_script_pre_cropped(self):
        # pdf_text for text, fast_ocr for fast, vlm_kurrent for kurrent.
        def fake_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="Johann Schmidt geb. 1842", stderr="")

        r_pdf = ocr_guard.run_ocr([str(self.good_pdf)], hand="print", model="text", project="t", cache_root=self.cache, runner=fake_runner)
        self.assertEqual(r_pdf["method"], "pdf_text")
        r_fast = ocr_guard.run_ocr([str(self.good_jpg)], hand="print", model="fast", project="t", cache_root=self.cache, runner=fake_runner)
        self.assertEqual(r_fast["method"], "fast_ocr")
        r_kur = ocr_guard.run_ocr(
            [str(self.good_jpg)], hand="script", model="kurrent", pre_cropped=True, project="t", cache_root=self.cache, runner=fake_runner
        )
        self.assertEqual(r_kur["status"], "ok")
        self.assertEqual(r_kur["method"], "vlm_kurrent")
        self.assertEqual(r_kur["model_version"], "b-straub/LightOnOCR-3-1B-Historic-German-Handwriting")
        self.assertTrue(r_kur["ocr_only_warning"])
        self.assertTrue(Path(r_kur["output_path"]).exists())

    def test_vlm_refuses_multipage_pdf_and_archive_early_error_ssn_redacted(self):
        # multi-page PDF refused in VLM mode
        mp_pdf = Path(self.tmp.name) / "multi.pdf"
        mp_pdf.write_bytes(b"%PDF-1.4\n1 0 obj << /Type /Page >> endobj\n2 0 obj << /Type /Page >> endobj\n%%EOF\n")
        r_mp = ocr_guard.run_ocr(
            [str(mp_pdf)], hand="script", model="kurrent", pre_cropped=True, project="t", cache_root=self.cache
        )
        self.assertEqual(r_mp["status"], "refused")
        self.assertEqual(r_mp["exit_code"], 2)

        # early config error still redacts SSNs in returned URL and fetch log
        r_cfg = archive_fetch.fetch_url(
            "https://aad.archives.gov/aad/record?ssn=123-45-6789",
            project="t",
            run_id="r-early",
            blocked_hosts_path=Path(self.tmp.name) / "missing-hosts.json",
            cache_root=self.cache,
        )
        self.assertEqual(r_cfg["status"], "blocked")
        self.assertNotIn("123-45-6789", r_cfg["url"])

        # empty {} JSON state fails closed
        st_file = self.cache / "locks" / "empty.test.state.json"
        st_file.parent.mkdir(parents=True, exist_ok=True)
        st_file.write_text("{}", encoding="utf-8")
        with self.assertRaises(archive_fetch.StateCorruptError):
            archive_fetch._read_json_state_strict(st_file)

        # deceased_only checks full merge chain (rejects if a merged stub is living)
        proj = Path(self.tmp.name) / "proj_chain"
        pdir = proj / "data" / "people"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "P-0001.json").write_text(json.dumps({
            "id": "P-0001", "living": True, "status": "living", "merged_into": "P-0002", "events": []
        }), encoding="utf-8")
        (pdir / "P-0002.json").write_text(json.dumps({
            "id": "P-0002", "living": False, "status": "complete", "merged_into": None,
            "events": [{"type": "DEAT", "year": 1970}]
        }), encoding="utf-8")
        ok, reason = archive_fetch._verify_deceased_person(deceased_verified=False, person_id="P-0002", project_root=proj)
        self.assertFalse(ok)
        self.assertIn("merge chain", reason)

    def test_bundled_local_ocr_cli_help_and_script_refusal(self):
        bundled = SCRIPTS_DIR.parent / "local-ocr" / "local-ocr"
        vlm_py = SCRIPTS_DIR.parent / "local-ocr" / "vlm_ocr.py"
        self.assertTrue(bundled.exists(), "bundled local-ocr/local-ocr missing")
        self.assertTrue(vlm_py.exists(), "bundled local-ocr/vlm_ocr.py missing")

        p_help = subprocess.run([str(bundled), "--help"], capture_output=True, text=True)
        self.assertEqual(p_help.returncode, 0, p_help.stderr)
        self.assertIn("local-ocr fast|vision", p_help.stdout)

        p_refuse = subprocess.run([str(bundled), "fast", "--hand", "script", "dummy.jpg"], capture_output=True, text=True)
        self.assertEqual(p_refuse.returncode, 2)
        self.assertIn("refused --hand script", p_refuse.stderr)

        p_vlm_help = subprocess.run([sys.executable, str(vlm_py), "--help"], capture_output=True, text=True)
        self.assertEqual(p_vlm_help.returncode, 0, p_vlm_help.stderr)
        self.assertIn("--region", p_vlm_help.stdout)

    def test_sandbox_metal_vision_diagnostics_and_tesseract_fallback(self):
        # 1. VLM Metal crash -> sandbox_no_metal error_code + hint
        def metal_fail_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="ImportError: [metal::load_device] No Metal device available"
            )

        r_metal = ocr_guard.run_ocr(
            [str(self.good_jpg)], hand="script", model="kurrent", pre_cropped=True,
            project="t", cache_root=self.cache, runner=metal_fail_runner,
        )
        self.assertEqual(r_metal["status"], "error")
        self.assertEqual(r_metal.get("error_code"), "sandbox_no_metal")
        self.assertIn("tesseract", r_metal.get("hint", ""))

        # 2. Apple Vision empty output -> sandbox_vision_empty warning_code (not when --grep is set)
        def empty_vision_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="=== page.jpg ===\n\n", stderr="")

        r_vis = ocr_guard.run_ocr(
            [str(self.good_jpg)], hand="print", model="fast", project="t",
            cache_root=self.cache, runner=empty_vision_runner,
        )
        self.assertEqual(r_vis["status"], "ok")
        self.assertEqual(r_vis.get("warning_code"), "sandbox_vision_empty")

        r_vis_grep = ocr_guard.run_ocr(
            [str(self.good_jpg)], hand="print", model="fast", grep="Smith", project="t",
            cache_root=self.cache, runner=empty_vision_runner,
        )
        self.assertNotIn("warning_code", r_vis_grep)

        # 3. Print tesseract fallback redacts SSNs and refuses PDFs cleanly
        def tess_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="John Doe 123-45-6789 printed", stderr="")

        r_tess = ocr_guard.run_ocr(
            [str(self.good_jpg)], hand="print", model="tesseract", project="t",
            cache_root=self.cache, runner=tess_runner,
        )
        self.assertEqual(r_tess["status"], "ok")
        self.assertEqual(r_tess["method"], "fast_ocr")
        self.assertEqual(r_tess["model_version"], "tesseract-ocr")
        self.assertEqual(r_tess["ssn_redacted"], 1)
        self.assertNotIn("123-45-6789", Path(r_tess["output_path"]).read_text(encoding="utf-8"))

        r_tess_pdf = ocr_guard.run_ocr(
            [str(self.good_pdf)], hand="print", model="tesseract", project="t",
            cache_root=self.cache, runner=tess_runner,
        )
        self.assertEqual(r_tess_pdf["status"], "refused")
        self.assertEqual(r_tess_pdf["exit_code"], 2)


if __name__ == "__main__":
    unittest.main()
