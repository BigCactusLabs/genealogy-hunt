#!/usr/bin/env python3
"""Unit tests for gen CLI v2 upgrades (status, show, find, policy, runs, validate,
multi-packet apply, rebuild, opt-in gdz export, query table/csv, cache clean, scan strips/info/enhance, help).
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import archive_fetch
import census_scan
import cli_ops
import gen
import store as store_mod
import wave_ops


def _write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


class CliV2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.cache = Path(self.tmp.name) / "cache"
        self.gen_py = str(SCRIPTS_DIR / "gen.py")

        st = store_mod.init_project(
            root=self.root,
            project="demo-tree",
            title="Demo Ancestors",
            proband_name="Alex Demo",
        )
        # Seed a deceased ancestor, search, and associate via finding packet
        pkt1 = _write_json(
            Path(self.tmp.name) / "p1.json",
            {
                "schema_version": 1,
                "worker_id": "w1",
                "new_sources": [
                    {
                        "temp_id": "$s1",
                        "title": "1880 US Census — Milwaukee, Wisconsin",
                        "repository": "archive.org",
                        "source_class": "original",
                        "info_class": "primary",
                        "read_method": "image",
                        "mentions_living": False,
                    }
                ],
                "new_people": [
                    {
                        "temp_id": "$p1",
                        "name": {"full": "Johann Schmidt", "given": "Johann", "surname": "Schmidt", "variants": ["John Smith"]},
                        "sex": "M",
                        "living": False,
                        "status": "partial",
                        "confidence": "high",
                        "events": [
                            {"type": "BIRT", "date": "1842", "year": 1842, "place": "Milwaukee, Wisconsin", "source_ids": ["$s1"]},
                            {"type": "DEAT", "date": "1910", "year": 1910, "place": "Milwaukee, Wisconsin", "source_ids": ["$s1"]},
                        ],
                    }
                ],
                "new_families": [
                    {
                        "temp_id": "$f1",
                        "partners": [{"person_id": "$p1", "role": "husband"}],
                        "children": [{"person_id": st.meta["proband_id"], "confidence": "confirmed", "pedigree": "birth"}],
                    }
                ],
                "searches": [
                    {
                        "target_ids": ["$p1"],
                        "repository": "archive.org",
                        "collection": "1880 Milwaukee census",
                        "query": "Johann Schmidt",
                        "method": "image_eye",
                        "outcome": "incomplete",
                        "coverage": "leaves 1-20",
                        "resume_cursor": "n21",
                    }
                ],
                "associates": [
                    {
                        "associate_name": "Heinrich Weber",
                        "category": "neighbor",
                        "location": "Milwaukee, Wisconsin",
                        "person_ids": ["$p1"],
                        "source_ids": ["$s1"],
                        "mentions_living": False,
                    }
                ],
            },
        )
        res = subprocess.run(
            [sys.executable, self.gen_py, "apply", str(pkt1), "--root", str(self.root)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_gen(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, self.gen_py, *args], capture_output=True, text=True, check=False)

    def test_help_lists_all_subcommands_including_passthrough(self) -> None:
        p = self._run_gen("--help")
        self.assertEqual(p.returncode, 0)
        for cmd in ("status", "show", "find", "query", "validate", "apply", "rebuild", "runs", "policy", "cache", "fetch", "scan", "ocr"):
            self.assertIn(cmd, p.stdout, f"missing {cmd} in gen --help")

    def test_status_show_find_and_query_formats(self) -> None:
        p_st = self._run_gen("status", "--root", str(self.root), "--json")
        self.assertEqual(p_st.returncode, 0, p_st.stderr)
        st_data = json.loads(p_st.stdout)
        self.assertEqual(st_data["counts"]["people_active"], 2)
        self.assertEqual(st_data["counts"]["searches"], 1)
        self.assertEqual(st_data["counts"]["handoff_open"], 1)

        # Text status works too
        self.assertEqual(self._run_gen("status", "--root", str(self.root)).returncode, 0)

        # `gen show` by P-ID and Ahnentafel shorthand (A-2)
        p_show = self._run_gen("show", "P-0002", "A-2", "Q-0001", "--root", str(self.root), "--json")
        self.assertEqual(p_show.returncode, 0, p_show.stderr)
        show_data = json.loads(p_show.stdout)
        self.assertEqual(len(show_data["items"]), 3)
        self.assertEqual(show_data["items"][1]["id"], "P-0002")
        self.assertEqual(len(show_data["items"][0]["context"]["searches"]), 1)

        # `gen find`
        p_find = self._run_gen("find", "Milwaukee", "--root", str(self.root), "--json")
        self.assertEqual(p_find.returncode, 0, p_find.stderr)
        find_data = json.loads(p_find.stdout)
        self.assertGreaterEqual(find_data["total_matches"], 3)

        # `gen query --format table` and `--format csv`
        p_tbl = self._run_gen("query", "SELECT id, outcome FROM searches", "--root", str(self.root), "--format", "table")
        self.assertEqual(p_tbl.returncode, 0, p_tbl.stderr)
        self.assertIn("Q-0001", p_tbl.stdout)
        self.assertIn("(1 row)", p_tbl.stdout)

        p_csv = self._run_gen("query", "SELECT id, outcome FROM searches", "--root", str(self.root), "--format", "csv")
        self.assertEqual(p_csv.returncode, 0, p_csv.stderr)
        self.assertIn("id,outcome", p_csv.stdout)
        self.assertIn("Q-0001,incomplete", p_csv.stdout)

    def test_validate_multi_apply_rebuild_and_export_ged_default(self) -> None:
        pkt2 = _write_json(
            Path(self.tmp.name) / "p2.json",
            {
                "schema_version": 1,
                "worker_id": "w2",
                "searches": [
                    {
                        "target_ids": ["P-0002"],
                        "repository": "loc.gov",
                        "collection": "Chronicling America",
                        "query": "Schmidt Milwaukee",
                        "method": "api",
                        "outcome": "none",
                        "coverage": "1880-1890",
                    }
                ],
            },
        )
        pkt3 = _write_json(
            Path(self.tmp.name) / "p3.json",
            {
                "schema_version": 1,
                "worker_id": "w3",
                "searches": [
                    {
                        "target_ids": ["P-0002"],
                        "repository": "findagrave.com",
                        "collection": "Wisconsin",
                        "query": "Johann Schmidt",
                        "method": "index",
                        "outcome": "blocked",
                        "coverage": "0 hits",
                        "resume_cursor": "manual lookup on findagrave",
                    }
                ],
            },
        )
        bad_pkt = _write_json(Path(self.tmp.name) / "bad.json", {"searches": [{"outcome": "bogus_status"}]})

        # `gen validate` accepts valid packets without writing
        p_val = self._run_gen("validate", str(pkt2), str(pkt3), "--root", str(self.root), "--json")
        self.assertEqual(p_val.returncode, 0, p_val.stderr)
        self.assertEqual(json.loads(p_val.stdout)["valid_count"], 2)

        # `gen validate` rejects invalid packet with exit 1
        p_bad = self._run_gen("validate", str(bad_pkt), "--root", str(self.root), "--json")
        self.assertEqual(p_bad.returncode, 1)

        # Multi-packet `gen apply --rebuild`
        p_app = self._run_gen("apply", str(pkt2), str(pkt3), "--root", str(self.root), "--rebuild")
        self.assertEqual(p_app.returncode, 0, p_app.stderr)
        app_data = json.loads(p_app.stdout)
        self.assertEqual(app_data["applied_count"], 2)
        self.assertEqual(app_data["totals"]["searches"], 3)
        self.assertEqual(app_data["rebuild"]["audit"], "ok")
        self.assertTrue((self.root / "tree.html").exists())
        self.assertTrue((self.root / "exports" / "tree-ged7.ged").exists())
        self.assertTrue((self.root / "exports" / "tree-551.ged").exists())
        self.assertFalse((self.root / "exports" / "tree-ged7.gdz").exists())

        # Default `gen export` uses `--format ged` (no .gdz)
        p_exp = self._run_gen("export", "--root", str(self.root))
        self.assertEqual(p_exp.returncode, 0, p_exp.stderr)
        exp_data = json.loads(p_exp.stdout)
        self.assertEqual(exp_data["format"], "ged")
        self.assertIn("ged7", exp_data["outputs"])
        self.assertIn("ged551", exp_data["outputs"])
        self.assertNotIn("gdz", exp_data["outputs"])

        # `gen rebuild --clean --with-gdz` writes clean outputs including .gdz to exports/clean/
        p_reb = self._run_gen("rebuild", "--root", str(self.root), "--clean", "--with-gdz", "--json")
        self.assertEqual(p_reb.returncode, 0, p_reb.stderr)
        self.assertTrue((self.root / "exports" / "clean" / "tree.html").exists())
        self.assertTrue((self.root / "exports" / "clean" / "tree-ged7.gdz").exists())

    def test_policy_runs_and_cache_clean(self) -> None:
        # Seed cached robots.txt disallowing /newspapers on news.google.com
        rob_path = archive_fetch._robots_cache_path("https", "news.google.com", 443, self.cache)
        rob_path.write_text("User-agent: *\nDisallow: /newspapers\n", encoding="utf-8")

        pol = cli_ops.check_policies(
            ["https://news.google.com/newspapers?nid=abc", "familysearch.org", "https://www.loc.gov/item/123/?fo=json"],
            cache_root=self.cache,
        )
        res_by_host = {r["host"]: r for r in pol["results"]}
        self.assertFalse(res_by_host["news.google.com"]["would_allow_fetch"])
        self.assertFalse(res_by_host["news.google.com"]["robots"]["allowed"])
        self.assertFalse(res_by_host["familysearch.org"]["would_allow_fetch"])
        self.assertTrue(res_by_host["www.loc.gov"]["would_allow_fetch"])
        self.assertTrue(res_by_host["www.loc.gov"]["api_query_ok"])

        # Seed run budget, active cooldown, fetch log, raw-archive, derived files, and packet
        _write_json(
            self.cache / "runs" / "w10-test.json",
            {"run_id": "w10-test", "cap": 80, "total": 12, "by_host": {"archive.org": 12}, "updated_at": "2026-12-23T18:00:00Z"},
        )
        _write_json(
            self.cache / "locks" / "slow.test.state.json",
            {"cooldown_until_ts": time.time() + 3600, "cooldown_reason": "http_429"},
        )
        der_dir = self.cache / "demo-tree" / "derived"
        der_dir.mkdir(parents=True, exist_ok=True)
        (der_dir / "fetch-log.jsonl").write_text(
            json.dumps({"run_id": "w10-test", "project": "demo-tree", "host": "archive.org", "status": "ok", "cached": False, "timestamp": "2026-12-23T18:00:01Z"}) + "\n",
            encoding="utf-8",
        )
        (der_dir / "montage-1.jpg").write_bytes(b"12345")
        raw_f = self.cache / "demo-tree" / "raw-archive" / "archive.org" / "abc.jpg"
        raw_f.parent.mkdir(parents=True, exist_ok=True)
        raw_f.write_bytes(b"raw-keep")
        pkt_f = self.cache / "demo-tree" / "packets" / "w10.packet.json"
        pkt_f.parent.mkdir(parents=True, exist_ok=True)
        pkt_f.write_text("{}", encoding="utf-8")

        runs = cli_ops.inspect_runs(project="demo-tree", cache_root=self.cache)
        self.assertEqual(runs["run_count"], 1)
        self.assertEqual(runs["runs"][0]["total"], 12)
        self.assertEqual(len(runs["active_cooldowns"]), 1)

        # Clean derived cache preserves fetch-log.jsonl, raw-archive, and packets
        dry = cli_ops.clean_derived_cache(project="demo-tree", dry_run=True, cache_root=self.cache)
        self.assertEqual(dry["removed_count"], 1)
        self.assertTrue((der_dir / "montage-1.jpg").exists())

        cleaned = cli_ops.clean_derived_cache(project="demo-tree", dry_run=False, cache_root=self.cache)
        self.assertEqual(cleaned["removed_count"], 1)
        self.assertFalse((der_dir / "montage-1.jpg").exists())
        self.assertTrue((der_dir / "fetch-log.jsonl").exists())
        self.assertTrue(raw_f.exists())
        self.assertTrue(pkt_f.exists())

    def test_scan_enhance_info_and_strips(self) -> None:
        from PIL import Image

        img_path = Path(self.tmp.name) / "census.jpg"
        im = Image.new("RGB", (400, 800), (200, 200, 200))
        im.save(img_path, format="JPEG")

        info = census_scan.inspect_images([img_path])
        self.assertEqual(info["status"], "ok")
        self.assertEqual(info["images"][0]["width"], 400)
        self.assertEqual(info["images"][0]["height"], 800)

        crop_out = Path(self.tmp.name) / "crop_enh.jpg"
        c_res = census_scan.crop_image(img_path, (0.0, 0.0, 0.5, 0.5), crop_out, enhance=True)
        self.assertTrue(c_res["enhanced"])
        self.assertEqual(c_res["crop_size"], [200, 400])

        strips_dir = Path(self.tmp.name) / "strips"
        s_res = census_scan.slice_strips(img_path, rows=4, out_dir=strips_dir, overlap=0.05, enhance=True)
        self.assertEqual(len(s_res["strips"]), 4)
        for st_item in s_res["strips"]:
            self.assertTrue(Path(st_item["path"]).exists())
            self.assertGreater(st_item["crop_size"][1], 200)  # includes overlap

    def test_scan_reels_rejects_leading_wildcard_and_allows_override(self) -> None:
        from unittest import mock

        self.assertEqual(
            census_scan.find_leading_wildcards("identifier:*example* AND title:?census"),
            ["*example*", "?census"],
        )
        self.assertEqual(
            census_scan.find_leading_wildcards("identifier:populationschedu* AND title:Ohio"),
            [],
        )

        with mock.patch.object(census_scan.archive_fetch, "fetch_url") as m_fetch:
            args = census_scan.build_parser().parse_args([
                "reels", "--query", "identifier:*example*", "--project", "demo",
            ])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = args.func(args)
            self.assertEqual(rc, 2)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["status"], "error")
            self.assertEqual(payload["leading_wildcards"], ["*example*"])
            self.assertEqual(m_fetch.call_count, 0)

        cache_json = Path(self.tmp.name) / "reels.json"
        cache_json.write_text(json.dumps({"response": {"numFound": 1, "docs": [{"identifier": "reel1"}]}}), encoding="utf-8")
        with mock.patch.object(
            census_scan.archive_fetch,
            "fetch_url",
            return_value={"status": "ok", "cache_path": str(cache_json)},
        ) as m_fetch:
            args_ok = census_scan.build_parser().parse_args([
                "reels", "--query", "identifier:*example*", "--allow-leading-wildcard", "--project", "demo",
            ])
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = args_ok.func(args_ok)
            self.assertEqual(rc2, 0)
            self.assertEqual(m_fetch.call_count, 1)

    def test_scan_fetch_leaves_default_width_full_flag_and_warning(self) -> None:
        from unittest import mock

        out_dir = Path(self.tmp.name) / "leaves_w"
        fake_ok = {"status": "ok", "bytes": 24, "media_kind": "jpg", "cached": False}

        # Default width is 2000 with no warning.
        with mock.patch.object(census_scan.archive_fetch, "fetch_url", return_value=fake_ok) as m_fetch:
            args = census_scan.build_parser().parse_args([
                "fetch-leaves", "reelX", "--leaves", "10", "--project", "t", "--run-id", "r1", "--out-dir", str(out_dir),
            ])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = args.func(args)
            self.assertEqual(rc, 0)
            s = json.loads(buf.getvalue())
            self.assertEqual(s["width"], "2000")
            self.assertNotIn("warning", s)
            self.assertTrue(m_fetch.call_args[0][0].endswith("/page/n10_w2000.jpg"))
            self.assertTrue(s["fetched"][0]["path"].endswith("reelX_w2000_n0010.jpg"))

        # --full fetches full original with no warning for <=10 leaves.
        with mock.patch.object(census_scan.archive_fetch, "fetch_url", return_value=fake_ok) as m_fetch:
            args = census_scan.build_parser().parse_args([
                "fetch-leaves", "reelX", "--leaves", "10", "--full", "--project", "t", "--run-id", "r2", "--out-dir", str(out_dir),
            ])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = args.func(args)
            self.assertEqual(rc, 0)
            s = json.loads(buf.getvalue())
            self.assertEqual(s["width"], "full")
            self.assertNotIn("warning", s)
            self.assertTrue(m_fetch.call_args[0][0].endswith("/page/n10.jpg"))

        # --full on >10 leaves succeeds but emits a sweep bandwidth warning.
        with mock.patch.object(census_scan.archive_fetch, "fetch_url", return_value=fake_ok):
            args = census_scan.build_parser().parse_args([
                "fetch-leaves", "reelX", "--leaves", "1-12", "--full", "--max-pages", "12",
                "--project", "t", "--run-id", "r3", "--out-dir", str(out_dir),
            ])
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = args.func(args)
            self.assertEqual(rc, 0)
            s = json.loads(buf.getvalue())
            self.assertIn("warning", s)
            self.assertIn("2000", s["warning"])

    def test_validate_warns_on_non_atomic_single_value_claim(self) -> None:
        pkt_warn = Path(self.tmp.name) / "warn_claim.packet.json"
        pkt_warn.write_text(
            json.dumps({
                "schema_version": 1,
                "worker_id": "w-atomic",
                "created_at": "2026-12-23T12:00:00Z",
                "new_sources": [
                    {"temp_id": "$s1", "title": "1906 Marriage Index", "source_class": "derivative", "info_class": "secondary", "read_method": "index", "mentions_living": False, "files": []}
                ],
                "new_people": [],
                "new_families": [],
                "person_updates": [],
                "claims": [
                    {
                        "temp_id": "$c1",
                        "source_id": "$s1",
                        "persona_name": "Jane Example",
                        "person_id": "P-0001",
                        "field": "birthplace",
                        "value": "Ohio; birth year 1882 estimated from age 24",
                        "quote": "Birth 1882 Estimated, Ohio",
                        "read_method": "index",
                    }
                ],
                "decisions": [],
                "searches": [],
                "associates": [],
                "merges": [],
            }),
            encoding="utf-8",
        )
        rc, rep = cli_ops.validate_packets(self.root, [pkt_warn])
        self.assertEqual(rc, 0)
        self.assertTrue(any("atomic" in w for w in rep["results"][0]["warnings"]))

        pkt_clean = Path(self.tmp.name) / "clean_claim.packet.json"
        pkt_clean.write_text(
            pkt_warn.read_text(encoding="utf-8").replace(
                "Ohio; birth year 1882 estimated from age 24", "Ohio"
            ),
            encoding="utf-8",
        )
        rc2, rep2 = cli_ops.validate_packets(self.root, [pkt_clean])
        self.assertEqual(rc2, 0)
        self.assertFalse(any("atomic" in w for w in rep2["results"][0]["warnings"]))

    def test_orient_packets_and_scaffold_cli(self) -> None:
        from unittest import mock

        # 1. gen orient --json
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = gen.main(["orient", "--root", str(self.root), "--json"])
        self.assertEqual(rc, 0)
        orient = json.loads(buf.getvalue())
        self.assertEqual(orient["project"], "demo-tree")
        self.assertIn("tentative_links", orient)
        self.assertIn("actionable_incomplete", orient)

        # 2. gen packets --json
        pkt = Path(self.tmp.name) / "w1-sample.packet.json"
        pkt.write_text(
            json.dumps({
                "schema_version": 1,
                "worker_id": "w1-sample",
                "created_at": "2026-12-24T12:00:00Z",
                "new_sources": [
                    {
                        "temp_id": "$s1",
                        "title": "1900 Sample Census",
                        "source_class": "original",
                        "info_class": "primary",
                        "read_method": "image",
                        "mentions_living": False,
                        "files": [],
                    }
                ],
                "new_people": [],
                "new_families": [],
                "person_updates": [],
                "claims": [],
                "decisions": [],
                "searches": [],
                "associates": [],
                "merges": [],
            }),
            encoding="utf-8",
        )
        buf_p = io.StringIO()
        with redirect_stdout(buf_p):
            rc_p = gen.main(["packets", str(pkt), "--root", str(self.root), "--json"])
        self.assertEqual(rc_p, 0)
        pkts_out = json.loads(buf_p.getvalue())
        self.assertEqual(len(pkts_out), 1)
        self.assertEqual(pkts_out[0]["validation"], "VALID")
        self.assertEqual(pkts_out[0]["counts"]["sources"], 1)

        # 3. gen scaffold (valid pinned model + reject alias)
        scratch = Path(self.tmp.name) / "orch"
        fake_cache = Path(self.tmp.name) / "fake_cache"
        spec_path = Path(self.tmp.name) / "wave.spec.json"
        spec_path.write_text(
            json.dumps({
                "scratchpad": str(scratch),
                "thread": "test-proj--wave1",
                "legs": [
                    {
                        "task": "w1-leg",
                        "run_id": "w1-run",
                        "model": "claude-sonnet-5-6",
                        "effort": "high",
                        "allowed_domains": ["archive.org", "*.archive.org"],
                        "goal": "Find 1900 census household.",
                    }
                ],
            }),
            encoding="utf-8",
        )
        with mock.patch.object(wave_ops, "CACHE_ROOT", fake_cache):
            buf_s = io.StringIO()
            with redirect_stdout(buf_s):
                rc_s = gen.main(["scaffold", str(spec_path), "--root", str(self.root), "--json"])
            self.assertEqual(rc_s, 0)
            scaf = json.loads(buf_s.getvalue())
            self.assertEqual(scaf["project"], "demo-tree")
            run_doc = json.loads(Path(scaf["run_paths"][0]).read_text(encoding="utf-8"))
            self.assertFalse(run_doc["require_worktree"])
            self.assertEqual(run_doc["model"], "claude-sonnet-5-6")
            self.assertEqual(
                run_doc["additional_dirs"],
                [str(self.root.resolve()), str(SCRIPTS_DIR.parent.resolve())],
            )
            brief_txt = Path(scaf["brief_paths"][0]).read_text(encoding="utf-8")
            self.assertIn(str(SCRIPTS_DIR.parent.resolve()), brief_txt)
            self.assertIn("staged_files", brief_txt)
            self.assertIn("supersedes", brief_txt)

            bad_spec = Path(self.tmp.name) / "bad.spec.json"
            bad_spec.write_text(
                spec_path.read_text(encoding="utf-8").replace("claude-sonnet-5-6", "sonnet"),
                encoding="utf-8",
            )
            rc_bad = gen.main(["scaffold", str(bad_spec), "--root", str(self.root), "--overwrite"])
            self.assertEqual(rc_bad, 2)

    def test_stage_decide_orient_filters_query_schema_and_policy_clear(self) -> None:
        # 1. gen stage copies verified JPEG from cache -> sources/, rewrites crop_path, validates
        min_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
        crop_src = Path(self.tmp.name) / "derived" / "crop_1900.jpg"
        crop_src.parent.mkdir(parents=True, exist_ok=True)
        crop_src.write_bytes(min_jpg)

        raw_pkt = Path(self.tmp.name) / "w2-stage.packet.json"
        raw_pkt.write_text(
            json.dumps({
                "schema_version": 1,
                "worker_id": "w2-stage",
                "created_at": "2026-12-24T12:00:00Z",
                "new_sources": [
                    {
                        "temp_id": "$s1",
                        "title": "1900 Staged Census",
                        "source_class": "original",
                        "info_class": "primary",
                        "read_method": "image",
                        "mentions_living": False,
                        "files": [],
                        "staged_files": [
                            {
                                "src": str(crop_src),
                                "target_relpath": "sources/census/1900-staged-crop.jpg",
                                "mentions_living": False,
                                "person_ids": ["P-0002"],
                            }
                        ],
                    }
                ],
                "claims": [
                    {
                        "temp_id": "$c1",
                        "source_id": "$s1",
                        "persona_name": "Harold Tester",
                        "person_id": "P-0002",
                        "field": "birth_year",
                        "value": "1900",
                        "quote": "b. 1900",
                        "read_method": "image",
                        "crop_path": str(crop_src),
                    }
                ],
                "searches": [
                    {
                        "target_ids": ["P-0002"],
                        "repository": "NARA",
                        "host": "archive.org",
                        "collection": "1900 Census Reel A",
                        "method": "image_eye",
                        "outcome": "incomplete",
                        "resume_cursor": "leaf n0101",
                    },
                    {
                        "target_ids": ["P-0002"],
                        "repository": "NARA",
                        "host": "archive.org",
                        "collection": "1900 Census Reel B",
                        "method": "image_eye",
                        "outcome": "incomplete",
                        "resume_cursor": "leaf n0201",
                    },
                ],
            }),
            encoding="utf-8",
        )
        buf_st = io.StringIO()
        with redirect_stdout(buf_st):
            rc_st = gen.main(["stage", str(raw_pkt), "--root", str(self.root), "--json"])
        self.assertEqual(rc_st, 0, buf_st.getvalue())
        stage_res = json.loads(buf_st.getvalue())
        self.assertEqual(stage_res["files_staged"], 1)
        self.assertEqual(stage_res["crop_paths_rewritten"], 1)
        staged_pkt_path = Path(stage_res["packets"][0]["staged_packet"])
        self.assertTrue((self.root / "sources" / "census" / "1900-staged-crop.jpg").is_file())
        staged_doc = json.loads(staged_pkt_path.read_text(encoding="utf-8"))
        self.assertNotIn("staged_files", staged_doc["new_sources"][0])
        self.assertEqual(staged_doc["new_sources"][0]["files"][0]["path"], "sources/census/1900-staged-crop.jpg")
        self.assertEqual(staged_doc["claims"][0]["crop_path"], "sources/census/1900-staged-crop.jpg")

        # 2. gen apply --summary applies staged packet; re-apply fails closed exit 2
        buf_app = io.StringIO()
        with redirect_stdout(buf_app):
            rc_app = gen.main(["apply", str(staged_pkt_path), "--root", str(self.root), "--summary"])
        self.assertEqual(rc_app, 0)
        self.assertIn("Applied 1 packet(s):", buf_app.getvalue())

        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            rc_dup = gen.main(["apply", str(staged_pkt_path), "--root", str(self.root)])
        self.assertEqual(rc_dup, 2)
        self.assertIn("already applied", err_buf.getvalue().lower())

        # 3. gen orient --max-incomplete 1 and structured supersedes filtering + --branch
        buf_o1 = io.StringIO()
        with redirect_stdout(buf_o1):
            rc_o1 = gen.main(["orient", "--root", str(self.root), "--max-incomplete", "1", "--json"])
        self.assertEqual(rc_o1, 0)
        o1 = json.loads(buf_o1.getvalue())
        self.assertEqual(o1["actionable_incomplete_total"], 3)
        self.assertEqual(len(o1["actionable_incomplete"]), 1)

        first_qid = o1["actionable_incomplete"][0]["id"]
        sup_pkt = Path(self.tmp.name) / "w3-sup.packet.json"
        sup_pkt.write_text(
            json.dumps({
                "schema_version": 1,
                "worker_id": "w3-sup",
                "searches": [{
                    "target_ids": ["P-0002"],
                    "repository": "NARA",
                    "host": "archive.org",
                    "collection": "1900 Census Followup",
                    "method": "image_eye",
                    "outcome": "found",
                    "supersedes": [first_qid],
                }],
            }),
            encoding="utf-8",
        )
        with redirect_stdout(io.StringIO()):
            self.assertEqual(gen.main(["apply", str(sup_pkt), "--root", str(self.root)]), 0)
        buf_o2 = io.StringIO()
        with redirect_stdout(buf_o2):
            rc_o2 = gen.main(["orient", "--root", str(self.root), "--branch", "P-0002", "--json"])
        self.assertEqual(rc_o2, 0)
        o2 = json.loads(buf_o2.getvalue())
        self.assertEqual(o2["branch"], "P-0002")
        self.assertEqual(o2["actionable_incomplete_total"], 2)
        self.assertNotIn(first_qid, [r["id"] for r in o2["actionable_incomplete"]])

        # 4. gen decide updates decision ledger cleanly
        buf_dec = io.StringIO()
        with redirect_stdout(buf_dec):
            rc_dec = gen.main([
                "decide", "--root", str(self.root),
                "--target", "P-0002",
                "--ruling", "accept",
                "--confidence", "confirmed",
                "--rationale", "Verified identity from 1900 census.",
                "--json",
            ])
        self.assertEqual(rc_dec, 0)
        self.assertTrue(json.loads(buf_dec.getvalue())["decision_id"].startswith("D-"))

        # 5. gen query --schema and people_flat
        buf_q = io.StringIO()
        with redirect_stdout(buf_q):
            rc_q = gen.main(["query", "--schema", "--root", str(self.root), "--format", "json"])
        self.assertEqual(rc_q, 0)
        q_sch = json.loads(buf_q.getvalue())
        self.assertIn("people_flat", q_sch)

        # 6. gen policy --clear-cooldown clears active cooldown
        tmp_cache = Path(self.tmp.name) / "pol_cache"
        archive_fetch._set_host_cooldown("demo.example.test", 3600, "http_403", tmp_cache)
        with mock.patch.object(archive_fetch, "default_cache_root", return_value=tmp_cache):
            buf_clr = io.StringIO()
            with redirect_stdout(buf_clr):
                rc_clr = gen.main(["policy", "demo.example.test", "--clear-cooldown", "--json"])
            self.assertEqual(rc_clr, 0)
            clr_res = json.loads(buf_clr.getvalue())
            self.assertTrue(clr_res["results"][0]["cleared"])


if __name__ == "__main__":
    unittest.main()
