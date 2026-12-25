#!/usr/bin/env python3
"""Comprehensive unit & regression tests for core modules:
schema.py, store.py, apply.py, audit.py, export_gedcom.py, and gen.py CLI.
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import apply as apply_mod
import audit as audit_mod
import export_gedcom as export_mod
import schema
import store as store_mod


def _write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


class TestCoreGenealogyToolkit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.store = store_mod.init_project(
            root=self.root,
            project="test-family",
            title="Alex Rivera Family History",  # Intentionally names living proband to test clean title redaction
            proband_name="Alex Rivera",
            submitter="Alex Rivera",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Init, overwrite guard, & privacy rules
    # ------------------------------------------------------------------
    def test_init_project_structure_overwrite_guard_and_sqlite(self) -> None:
        self.assertTrue((self.root / "data" / "meta.json").exists())
        self.assertTrue((self.root / "data" / "people" / "P-0001.json").exists())
        self.assertTrue((self.root / ".gitignore").exists())
        gi = (self.root / ".gitignore").read_text(encoding="utf-8")
        for line in (".gen/", ".cache/", "node_modules/", ".DS_Store"):
            self.assertIn(line, gi)
        for ledger in ("claims.jsonl", "decisions.jsonl", "searches.jsonl", "associates.jsonl"):
            self.assertTrue((self.root / "data" / ledger).exists())
        db_path = self.root / ".gen" / "index.sqlite"
        self.assertTrue(db_path.exists())

        # Refuse destructive overwrite unless force=True
        with self.assertRaises(FileExistsError):
            store_mod.init_project(
                root=self.root,
                project="overwrite-attempt",
                title="Oops",
                proband_name="Someone Else",
            )
        # With force=True it succeeds
        forced_root = Path(self.tmp.name) / "forced-proj"
        store_mod.init_project(forced_root, "p1", "T1", "First Person")
        store_mod.init_project(forced_root, "p2", "T2", "Second Person", force=True)
        self.assertEqual(store_mod.GenealogyStore(forced_root).meta["project"], "p2")

        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute("SELECT id, full_name, living FROM people WHERE id = 'P-0001'").fetchone()
            self.assertEqual(row, ("P-0001", "Alex Rivera", 1))
        finally:
            conn.close()

        code, report, _ = audit_mod.run_audit(self.root, strict_check=True)
        self.assertEqual(code, 0, report["integrity_errors"])

    def test_living_and_strict_media_privacy_rules(self) -> None:
        # 110-year living rule
        p_recent = {"living": False, "status": "partial", "events": [{"type": "BIRT", "year": 1950}]}
        self.assertTrue(schema.is_person_living(p_recent, current_year=2026))
        p_dead = {
            "living": False,
            "status": "complete",
            "events": [{"type": "BIRT", "year": 1950}, {"type": "DEAT", "year": 2020}],
        }
        self.assertFalse(schema.is_person_living(p_dead, current_year=2026))
        p_old = {"living": False, "status": "partial", "events": [{"type": "BIRT", "year": 1916}]}
        self.assertFalse(schema.is_person_living(p_old, current_year=2026))
        p_border = {"living": False, "status": "partial", "events": [{"type": "BIRT", "year": 1917}]}
        self.assertTrue(schema.is_person_living(p_border, current_year=2026))

        # Strict fail-closed media privacy rules
        self.assertFalse(schema.is_media_private({"mentions_living": False}, None, 2026))
        self.assertTrue(schema.is_media_private({"mentions_living": True}, None, 2026))
        self.assertTrue(schema.is_media_private({"mentions_living": "unknown", "year": 1940}, None, 2026))
        self.assertTrue(schema.is_media_private({"mentions_living": "unknown", "year": 1880}, None, 2026))

        # Omitted or None file_entry.mentions_living ALWAYS fails closed (True)
        self.assertTrue(schema.is_media_private({"mentions_living": False}, {"path": "sources/x.jpg"}, 2026))
        self.assertTrue(
            schema.is_media_private({"mentions_living": False}, {"path": "sources/x.jpg", "mentions_living": None}, 2026)
        )
        # Cleared crop on private source -> False
        self.assertFalse(
            schema.is_media_private(
                {"mentions_living": True}, {"kind": "crop", "mentions_living": False}, 2026
            )
        )
        # Non-crop on private source -> still True even if file_entry says False
        self.assertTrue(
            schema.is_media_private(
                {"mentions_living": True}, {"kind": "original", "mentions_living": False}, 2026
            )
        )
        # Non-crop on non-private source with explicit mentions_living=False -> False
        self.assertFalse(
            schema.is_media_private(
                {"mentions_living": False}, {"kind": "original", "mentions_living": False}, 2026
            )
        )
        # validate_source requires mentions_living on every file entry
        bad_src = {
            "id": "S-0001",
            "title": "Test",
            "source_class": "original",
            "info_class": "primary",
            "read_method": "image",
            "mentions_living": False,
            "files": [{"path": "sources/a.jpg", "kind": "original"}],
        }
        errs = schema.validate_source(bad_src)
        self.assertTrue(any("mentions_living is required" in e for e in errs))

    def test_safe_project_relpath_containment(self) -> None:
        # Reject absolute paths, .., URI schemes, outside roots, directories, escaping symlinks
        for bad in (
            "/etc/passwd",
            "sources/../../etc/passwd",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "http://example.com/a.jpg",
            "data/meta.json",
            "sources",
        ):
            ok, err, _ = schema.validate_project_relpath(self.root, bad, allowed_roots=("sources",))
            self.assertFalse(ok, f"Expected rejection for {bad!r}")
            self.assertIsNotNone(err)

        # Directory rejected when check_exists=True
        subdir = self.root / "sources" / "folder"
        subdir.mkdir(parents=True, exist_ok=True)
        ok, err, _ = schema.validate_project_relpath(
            self.root, "sources/folder", allowed_roots=("sources",), check_exists=True
        )
        self.assertFalse(ok)
        self.assertIn("regular file", err or "")

        # Symlink escaping project root rejected
        outside = Path(self.tmp.name) / "secret.txt"
        outside.write_text("SECRET", encoding="utf-8")
        link = self.root / "sources" / "escape.txt"
        link.symlink_to(outside)
        ok, err, _ = schema.validate_project_relpath(
            self.root, "sources/escape.txt", allowed_roots=("sources",), check_exists=True
        )
        self.assertFalse(ok)
        self.assertIn("escapes allowed root", err or "")

    # ------------------------------------------------------------------
    # Helper: create rich sample tree
    # ------------------------------------------------------------------
    def _create_sample_tree(self) -> dict:
        pub_png = self.root / "sources" / "census" / "1900-public.png"
        pub_png.parent.mkdir(parents=True, exist_ok=True)
        pub_png.write_bytes(b"\x89PNG\r\n\x1a\nPUBLIC-PNG")

        pub_jpg = self.root / "sources" / "census" / "1900-public.jpg"
        pub_jpg.write_bytes(b"\xff\xd8\xff\xe0PUBLIC-JPG")

        priv_img = self.root / "sources" / "census" / "1950-private.png"
        priv_img.write_bytes(b"\x89PNG\r\n\x1a\nPRIVATE-IMG")

        packet = {
            "schema_version": 1,
            "worker_id": "test-worker",
            "new_sources": [
                {
                    "temp_id": "$s_pub",
                    "title": "1900 U.S. census, Allegheny Co., PA, ED 10, sheet 2A",
                    "source_class": "original",
                    "info_class": "primary",
                    "read_method": "image",
                    "repository": "NARA T623",
                    "census_year": 1900,
                    "year": 1900,
                    "mentions_living": False,
                    "files": [
                        {
                            "path": "sources/census/1900-public.png",
                            "kind": "crop",
                            "caption": "1900 census household of John Rivera",
                            "mentions_living": False,
                            "person_ids": ["$p_gf"],
                        },
                        {
                            "path": "sources/census/1900-public.jpg",
                            "kind": "original",
                            "caption": "1900 census JPEG scan",
                            "mentions_living": False,
                            "person_ids": ["$p_gf"],
                        },
                    ],
                },
                {
                    "temp_id": "$s_priv",
                    "title": "1950 U.S. census, Allegheny Co., PA, ED 20, sheet 3B",
                    "source_class": "original",
                    "info_class": "primary",
                    "read_method": "image",
                    "repository": "NARA 1950",
                    "census_year": 1950,
                    "year": 1950,
                    "mentions_living": True,
                    "files": [
                        {
                            "path": "sources/census/1950-private.png",
                            "kind": "original",
                            "caption": "1950 sheet mentioning living child",
                            "mentions_living": True,
                            "person_ids": ["P-0001", "$p_dad"],
                        }
                    ],
                },
                {
                    "temp_id": "$s_auth",
                    "title": "Geneanet compiled family tree",
                    "source_class": "authored",
                    "info_class": "secondary",
                    "read_method": "database",
                    "year": 2020,
                    "mentions_living": False,
                    "files": [],
                },
            ],
            "new_people": [
                {
                    "temp_id": "$p_dad",
                    "name": {"full": "Carlos Rivera", "given": "Carlos", "surname": "Rivera"},
                    "sex": "M",
                    "living": True,
                    "status": "living",
                    "confidence": "high",
                    "events": [
                        {
                            "type": "BIRT",
                            "date": "12 MAY 1960",
                            "year": 1960,
                            "month": 5,
                            "place": "Pittsburgh, Pennsylvania, USA",
                            "source_ids": ["$s_priv"],
                        }
                    ],
                    "source_ids": ["$s_priv"],
                },
                {
                    "temp_id": "$p_mom",
                    "name": {"full": "Elena Rivera", "given": "Elena", "surname": "Rivera"},
                    "sex": "F",
                    "living": False,
                    "status": "complete",
                    "confidence": "high",
                    "events": [
                        {"type": "BIRT", "date": "1961", "year": 1961, "place": "Pittsburgh, PA"},
                        {"type": "DEAT", "date": "2010", "year": 2010, "place": "Pittsburgh, PA"},
                    ],
                    "source_ids": ["$s_auth"],
                },
                {
                    "temp_id": "$p_gf",
                    "name": {"full": "John Rivera", "given": "John", "surname": "Rivera"},
                    "sex": "M",
                    "living": False,
                    "status": "partial",
                    "confidence": "medium",
                    "events": [
                        {
                            "type": "BIRT",
                            "date": "15 AUG 1880",
                            "year": 1880,
                            "month": 8,
                            "place": "Pittsburgh, Pennsylvania, USA",
                            "source_ids": ["$s_pub"],
                            "claim_ids": ["$c1"],
                        },
                        {
                            "type": "CENS",
                            "date": "1900",
                            "year": 1900,
                            "place": "Pittsburgh, Pennsylvania, USA",
                            "source_ids": ["$s_pub"],
                        },
                        {
                            "type": "DEAT",
                            "date": "10 FEB 1920",
                            "year": 1920,
                            "month": 2,
                            "place": "Pittsburgh, Pennsylvania, USA",
                            "source_ids": ["$s_auth"],
                        },
                    ],
                    "source_ids": ["$s_pub", "$s_auth"],
                    "notes": ["Long note " + ("word " * 60) + "\nSecond line of note."],
                },
                {
                    "temp_id": "$p_ggf",
                    "name": {"full": "Patrick Rivera", "given": "Patrick", "surname": "Rivera"},
                    "sex": "M",
                    "living": False,
                    "status": "low_confidence",
                    "confidence": "low",
                    "events": [
                        {
                            "type": "BIRT",
                            "date": "12 FEB 1720/21",  # Dual-year date for GEDCOM 7 test
                            "year": 1721,
                            "place": "Cork, Ireland",
                            "source_ids": ["$s_auth"],
                        },
                        {
                            "type": "DEAT",
                            "date": "1780",
                            "year": 1780,
                            "place": "Cork, Ireland",
                            "source_ids": ["$s_auth"],
                        },
                    ],
                    "source_ids": ["$s_auth"],
                },
            ],
            "new_families": [
                {
                    "temp_id": "$f_parents",
                    "partners": [
                        {"person_id": "$p_dad", "role": "husband"},
                        {"person_id": "$p_mom", "role": "wife"},
                    ],
                    "children": [{"person_id": "P-0001", "pedigree": "birth", "confidence": "confirmed"}],
                    "events": [
                        {
                            "type": "MARR",
                            "date": "20 JUN 1985",
                            "year": 1985,
                            "month": 6,
                            "place": "Secret Living Wedding Chapel, PA",
                            "source_ids": ["$s_priv"],
                        }
                    ],
                },
                {
                    "temp_id": "$f_gp",
                    "partners": [{"person_id": "$p_gf", "role": "husband"}],
                    "children": [{"person_id": "$p_dad", "pedigree": "birth", "confidence": "confirmed"}],
                },
                {
                    "temp_id": "$f_ggp",
                    "partners": [{"person_id": "$p_ggf", "role": "husband"}],
                    "children": [{"person_id": "$p_gf", "pedigree": "birth", "confidence": "probable"}],
                },
            ],
            "person_updates": [
                {
                    "person_id": "P-0001",
                    "set_sex": "M",
                    "add_events": [
                        {
                            "type": "BIRT",
                            "date": "01 JAN 1990",
                            "year": 1990,
                            "month": 1,
                            "place": "Secret Living Birthplace, PA",
                            "source_ids": ["$s_priv"],
                        }
                    ],
                    "add_notes": ["Sensitive living proband note"],
                },
                {
                    "person_id": "$p_gf",
                    "add_parent_families": [
                        {
                            "family_id": "$f_ggp",
                            "decision_id": "$d_link",
                            # Deliberately omit confidence & pedigree to test preservation!
                        }
                    ],
                    "set_warm_with": "Check 1910 census ED 10",
                },
            ],
            "claims": [
                {
                    "temp_id": "$c1",
                    "source_id": "$s_pub",
                    "persona_name": "John Rivera",
                    "person_id": "$p_gf",
                    "field": "birth_year",
                    "value": "1880",
                    "quote": "Aug 1880, age 19",
                    "read_method": "image",
                }
            ],
            "decisions": [
                {
                    "temp_id": "$d_link",
                    "target": "edge:$p_gf->$f_ggp",
                    "ruling": "tentative",
                    "confidence": "probable",
                    "supporting_claims": ["$c1"],
                    "conflicting_claims": [],
                    "rationale": "Same parish and naming pattern, awaiting 1880 baptism.",
                }
            ],
            "searches": [
                {
                    "target_ids": ["$p_gf"],
                    "repository": "NARA T624",
                    "host": "archive.org",
                    "collection": "1910 US Census",
                    "query": "John Rivera",
                    "method": "fast_ocr",
                    "model_version": "apple-vision",
                    "outcome": "ocr_only",
                    "reopen_if": "heritage model available",
                },
                {
                    "target_ids": ["$p_ggf"],
                    "repository": "IrishGenealogy",
                    "host": "irishgenealogy.ie",
                    "collection": "Cork civil births",
                    "query": "Rivera 1720",
                    "method": "browser",
                    "outcome": "blocked",
                    "resume_cursor": "page=4&offset=80",
                    "notes": "Rate limited",
                },
            ],
            "associates": [
                {
                    "associate_name": "Thomas Brennan",
                    "category": "neighbor",
                    "event_context": "1900 census next-door household",
                    "location": "Pittsburgh, PA",
                    "person_ids": ["$p_gf"],
                    "source_ids": ["$s_pub"],
                    "mentions_living": False,
                },
                {
                    "associate_name": "Living Neighbor Secret",
                    "category": "witness",
                    "event_context": "1985 wedding",
                    "location": "Pittsburgh, PA",
                    "person_ids": ["$p_gf", "$p_dad"],  # Mixed living+deceased -> must be excluded!
                    "source_ids": ["$s_pub"],
                    "mentions_living": False,
                },
            ],
        }
        pkt_path = _write_json(self.root / ".cache" / "sample.packet.json", packet)
        return apply_mod.apply_packet(self.root, pkt_path)

    # ------------------------------------------------------------------
    # 2. Apply packet: lock, typed temps, event conflicts, preservation,
    #    collision remapping, duplicate detection, and merge safety
    # ------------------------------------------------------------------
    def test_apply_dry_run_preservation_and_typed_temps(self) -> None:
        summary = self._create_sample_tree()
        self.assertTrue((self.root / ".gen" / "apply.lock").exists())

        st = store_mod.GenealogyStore(self.root)
        gf_id = summary["temp_map"]["$p_gf"]
        f_ggp_id = summary["temp_map"]["$f_ggp"]
        # Preserved probable confidence when add_parent_families omitted confidence!
        pf = next(pf for pf in st.people[gf_id]["parent_families"] if pf["family_id"] == f_ggp_id)
        self.assertEqual(pf["confidence"], "probable")
        self.assertEqual(pf["pedigree"], "birth")
        self.assertEqual(pf["decision_id"], summary["temp_map"]["$d_link"])

        # Wrong temp-ID type rejected ($s_bad used as person_id)
        bad_typed = {
            "schema_version": 1,
            "worker_id": "w-badtype",
            "new_sources": [
                {
                    "temp_id": "$s_bad",
                    "title": "Some Source",
                    "source_class": "original",
                    "info_class": "primary",
                    "read_method": "image",
                    "mentions_living": False,
                    "files": [],
                }
            ],
            "new_families": [
                {
                    "temp_id": "$f_bad",
                    "partners": [{"person_id": "$s_bad", "role": "husband"}],
                }
            ],
        }
        with self.assertRaises(ValueError) as ctx:
            apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "badtype.json", bad_typed))
        self.assertIn("does not match expected type", str(ctx.exception))

        # Invalid person_updates set_status rejected
        bad_upd = {
            "schema_version": 1,
            "worker_id": "w-badupd",
            "person_updates": [{"person_id": gf_id, "set_status": "bogus_status"}],
        }
        with self.assertRaises(ValueError):
            apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "badupd.json", bad_upd))

        # Event conflict temp claim resolution + colliding event ID remapping
        existing_eid = st.people[gf_id]["events"][0]["id"]
        ev_pkt = {
            "schema_version": 1,
            "worker_id": "w-ev",
            "claims": [
                {
                    "temp_id": "$c_alt",
                    "source_id": summary["temp_map"]["$s_auth"],
                    "persona_name": "John Rivera",
                    "person_id": gf_id,
                    "field": "birth_year",
                    "value": "1881",
                    "read_method": "database",
                }
            ],
            "person_updates": [
                {
                    "person_id": gf_id,
                    "add_events": [
                        {
                            "id": existing_eid,  # Deliberate collision with existing event ID!
                            "type": "EVEN",
                            "subtype": "Note",
                            "year": 1905,
                            "conflicts": ["$c_alt", {"claim_id": "$c_alt", "value": "1881"}],
                        }
                    ],
                }
            ],
        }
        res_ev = apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "ev.json", ev_pkt))
        self.assertTrue(any("remapped colliding event ID" in w for w in res_ev["warnings"]))
        cid_real = res_ev["temp_map"]["$c_alt"]
        st2 = store_mod.GenealogyStore(self.root)
        added_ev = st2.people[gf_id]["events"][-1]
        self.assertNotEqual(added_ev["id"], existing_eid)
        self.assertEqual(added_ev["conflicts"][0], cid_real)
        self.assertEqual(added_ev["conflicts"][1]["claim_id"], cid_real)

    def test_duplicate_detection_merge_safety_and_living_death_block(self) -> None:
        summary = self._create_sample_tree()
        gf_id = summary["temp_map"]["$p_gf"]
        dad_id = summary["temp_map"]["$p_dad"]

        # Merging living person with deceased (DEAT) person is REJECTED
        bad_merge = {
            "schema_version": 1,
            "worker_id": "w-badmerge",
            "merges": [{"from_id": dad_id, "into_id": gf_id, "rationale": "Bad merge"}],
        }
        with self.assertRaises(ValueError) as ctx:
            apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "badmerge.json", bad_merge))
        self.assertIn("Cannot merge living person", str(ctx.exception))

        # merged_into in new_people is forbidden
        bad_new = {
            "schema_version": 1,
            "worker_id": "w-badnew",
            "new_people": [
                {
                    "temp_id": "$p_stub",
                    "name": {"full": "Stub Person"},
                    "sex": "M",
                    "living": False,
                    "status": "partial",
                    "confidence": "low",
                    "merged_into": gf_id,
                }
            ],
        }
        with self.assertRaises(ValueError):
            apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "badnew.json", bad_new))

        # Valid duplicate detection -> force -> merge (verify stub events cleared)
        dup_pkt = {
            "schema_version": 1,
            "worker_id": "w-dup",
            "new_people": [
                {
                    "temp_id": "$p_dup",
                    "name": {"full": "John Rivera"},
                    "sex": "M",
                    "living": False,
                    "status": "partial",
                    "confidence": "low",
                    "events": [{"type": "OCCU", "year": 1910, "description": "Steelworker"}],
                }
            ],
        }
        dup_path = _write_json(self.root / ".cache" / "dup.packet.json", dup_pkt)
        with self.assertRaises(apply_mod.DuplicatePersonError):
            apply_mod.apply_packet(self.root, dup_path)
        forced = apply_mod.apply_packet(self.root, dup_path, force=True)
        dup_id = forced["minted"]["people"][0]

        merge_pkt = {
            "schema_version": 1,
            "worker_id": "w-merge",
            "merges": [{"from_id": dup_id, "into_id": gf_id, "rationale": "Same man"}],
        }
        apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "merge.json", merge_pkt))

        st = store_mod.GenealogyStore(self.root)
        self.assertEqual(st.people[dup_id]["merged_into"], gf_id)
        self.assertEqual(st.people[dup_id]["events"], [])  # cleared on merged stub
        self.assertTrue(any(ev.get("type") == "OCCU" for ev in st.people[gf_id]["events"]))

        code, report, _ = audit_mod.run_audit(self.root, strict_check=True, current_year=2026)
        self.assertEqual(code, 0, report["integrity_errors"])

    # ------------------------------------------------------------------
    # 3. Unified accepted-edge lineage & conflict resolution
    # ------------------------------------------------------------------
    def test_rejected_edges_competing_parents_and_conflict_resolution(self) -> None:
        summary = self._create_sample_tree()
        gf_id = summary["temp_map"]["$p_gf"]
        s_pub = summary["temp_map"]["$s_pub"]
        s_auth = summary["temp_map"]["$s_auth"]

        # Add a second competing birth parent family AND a third rejected birth parent family,
        # plus a conflicting birth_year claim + tentative decision (must NOT resolve!)
        pkt = {
            "schema_version": 1,
            "worker_id": "w-edges",
            "new_people": [
                {
                    "temp_id": "$p_alt1",
                    "name": {"full": "Confirmed Father"},
                    "sex": "M",
                    "living": False,
                    "status": "complete",
                    "confidence": "high",
                    "events": [{"type": "BIRT", "year": 1850}, {"type": "DEAT", "year": 1910}],
                },
                {
                    "temp_id": "$p_rej",
                    "name": {"full": "Rejected Father"},
                    "sex": "M",
                    "living": False,
                    "status": "partial",
                    "confidence": "low",
                    "events": [{"type": "BIRT", "year": 1848}, {"type": "DEAT", "year": 1900}],
                },
            ],
            "new_families": [
                {
                    "temp_id": "$f_conf",
                    "partners": [{"person_id": "$p_alt1", "role": "husband"}],
                    "children": [{"person_id": gf_id, "pedigree": "birth", "confidence": "confirmed"}],
                },
                {
                    "temp_id": "$f_rej",
                    "partners": [{"person_id": "$p_rej", "role": "husband"}],
                    "children": [{"person_id": gf_id, "pedigree": "birth", "confidence": "confirmed"}],
                },
            ],
            "claims": [
                {
                    "temp_id": "$c_conf",
                    "source_id": s_auth,
                    "persona_name": "John Rivera",
                    "person_id": gf_id,
                    "field": "birth_year",
                    "value": "1881",
                    "read_method": "database",
                }
            ],
            "decisions": [
                {
                    "temp_id": "$d_rej",
                    "target": f"edge:{gf_id}->$f_rej",
                    "ruling": "reject",
                    "confidence": "confirmed",
                    "supporting_claims": [],
                    "conflicting_claims": [],
                    "rationale": "Wrong county and age.",
                },
                {
                    "temp_id": "$d_tent",
                    "target": gf_id,
                    "ruling": "tentative",  # Tentative must NOT mark conflict resolved!
                    "confidence": "probable",
                    "supporting_claims": ["C-0001"],
                    "conflicting_claims": ["$c_conf"],
                    "rationale": "Tentative preference for 1880.",
                },
            ],
        }
        res = apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "edges.json", pkt))
        f_conf_id = res["temp_map"]["$f_conf"]
        f_rej_id = res["temp_map"]["$f_rej"]
        p_alt1_id = res["temp_map"]["$p_alt1"]
        p_rej_id = res["temp_map"]["$p_rej"]

        st = store_mod.GenealogyStore(self.root)
        lineage = schema.compute_ahnentafel_and_effective_confidence(st)
        # Rejected father excluded from Ahnentafel; confirmed father wins slot 8; competing family reported
        self.assertNotIn(p_rej_id, lineage["by_person"])
        self.assertEqual(lineage["by_person"][p_alt1_id]["ahnentafel"], 8)
        self.assertEqual(len(lineage["competing_parent_families"]), 1)
        self.assertEqual(lineage["competing_parent_families"][0]["selected_family_id"], f_conf_id)

        # Rejected FAMC omitted from GEDCOM 7 export
        ged7_text, _, _ = export_mod.render_gedcom_7(st, clean=False, current_year=2026)
        self.assertNotIn(f"1 FAMC {export_mod._xref(f_rej_id)}", ged7_text)

        # Tentative decision does NOT resolve conflict
        _, report, _ = audit_mod.run_audit(self.root, current_year=2026)
        cf = next(c for c in report["claim_conflicts"] if c["person_id"] == gf_id and c["field"] == "birth_year")
        self.assertFalse(cf["resolved"])

        # Now add a conclusive `accept` decision superseding the tentative one -> resolved!
        resolve_pkt = {
            "schema_version": 1,
            "worker_id": "w-resolve",
            "decisions": [
                {
                    "target": gf_id,
                    "ruling": "accept",
                    "confidence": "confirmed",
                    "supporting_claims": ["C-0001"],
                    "conflicting_claims": [res["temp_map"]["$c_conf"]],
                    "supersedes": res["temp_map"]["$d_tent"],
                    "rationale": "1900 census primary evidence confirms 1880.",
                }
            ],
        }
        apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "resolve.json", resolve_pkt))
        _, report2, _ = audit_mod.run_audit(self.root, current_year=2026)
        cf2 = next(c for c in report2["claim_conflicts"] if c["person_id"] == gf_id and c["field"] == "birth_year")
        self.assertTrue(cf2["resolved"])

    # ------------------------------------------------------------------
    # 4. Audit hard checks
    # ------------------------------------------------------------------
    def test_audit_hard_checks_duplicate_ids_merge_cycles_and_searches(self) -> None:
        summary = self._create_sample_tree()
        dad_id = summary["temp_map"]["$p_dad"]

        # Corrupt store with:
        # - Duplicate person ID in a mismatched filename
        # - Duplicate claim ID in claims.jsonl
        # - Search targeting living person + blocked search missing resume_cursor
        # - Reciprocal confidence mismatch
        # - Merge cycle
        # - Family event dangling claim_id
        dup_file = self.root / "data" / "people" / "P-9999.json"
        dup_file.write_text((self.root / "data" / "people" / "P-0001.json").read_text(encoding="utf-8"), encoding="utf-8")

        claims_path = self.root / "data" / "claims.jsonl"
        c_line = claims_path.read_text(encoding="utf-8").strip()
        claims_path.write_text(c_line + "\n" + c_line + "\n", encoding="utf-8")

        searches_path = self.root / "data" / "searches.jsonl"
        extra_searches = [
            {
                "id": "Q-0090",
                "target_ids": [dad_id],  # living!
                "repository": "SomeDB",
                "method": "pdf_text",  # valid method!
                "outcome": "found",
            },
            {
                "id": "Q-0091",
                "target_ids": [summary["temp_map"]["$p_gf"]],
                "repository": "SomeDB",
                "method": "browser",
                "outcome": "incomplete",
                "resume_cursor": None,  # missing resume_cursor!
            },
        ]
        with open(searches_path, "a", encoding="utf-8") as fh:
            for s in extra_searches:
                fh.write(json.dumps(s) + "\n")

        # Reciprocal confidence mismatch on F-0003
        f_ggp_path = self.root / "data" / "families" / f"{summary['temp_map']['$f_ggp']}.json"
        f_ggp_obj = json.loads(f_ggp_path.read_text(encoding="utf-8"))
        f_ggp_obj["children"][0]["confidence"] = "confirmed"  # person says probable!
        f_ggp_obj["events"] = [{"type": "MARR", "year": 1875, "claim_ids": ["C-9999"]}]
        f_ggp_path.write_text(json.dumps(f_ggp_obj, indent=2), encoding="utf-8")

        # Merge cycle P-0080 <-> P-0081
        for a, b in (("P-0080", "P-0081"), ("P-0081", "P-0080")):
            (self.root / "data" / "people" / f"{a}.json").write_text(
                json.dumps(
                    {
                        "id": a,
                        "legacy_ids": [],
                        "ahnentafel": None,
                        "merged_into": b,
                        "name": schema.normalize_name_parts(f"Cycle {a}"),
                        "sex": "M",
                        "living": False,
                        "status": "partial",
                        "confidence": "low",
                        "events": [],
                        "parent_families": [],
                        "spouse_families": [],
                        "source_ids": [],
                        "notes": [],
                    }
                ),
                encoding="utf-8",
            )

        code, report, _ = audit_mod.run_audit(
            self.root, strict_check=True, current_year=2026, installed_models={"kurrent", "heritage"}
        )
        self.assertEqual(code, 1)
        err_blob = "\n".join(report["integrity_errors"])
        self.assertIn("filename/ID mismatch", err_blob)
        self.assertIn("Duplicate person ID 'P-0001'", err_blob)
        self.assertIn("Duplicate claim ID in claims.jsonl: C-0001", err_blob)
        self.assertIn("targets living person", err_blob)
        self.assertIn("missing non-empty resume_cursor", err_blob)
        self.assertIn("Reciprocal confidence mismatch", err_blob)
        self.assertIn("Dangling family event claim_id", err_blob)
        self.assertIn("Merge cycle detected", err_blob)
        # Reopenable OCR-only search is tracked in search_audit
        self.assertTrue(report["search_audit"]["reopenable_negative_searches"])

    # ------------------------------------------------------------------
    # 5. GEDCOM 7/5.5.1/GEDZip compliance & airtight --clean redaction
    # ------------------------------------------------------------------
    def test_export_privacy_containment_and_gedcom_compliance(self) -> None:
        summary = self._create_sample_tree()
        mom_id = summary["temp_map"]["$p_mom"]
        dad_id = summary["temp_map"]["$p_dad"]
        f_parents_id = summary["temp_map"]["$f_parents"]

        # Add a duplicate source pointing to the SAME physical private file (1950-private.png)
        # falsely labeled mentions_living=false -> canonical resolved-path privacy map MUST block it everywhere!
        dup_src_pkt = {
            "schema_version": 1,
            "worker_id": "w-dupsrc",
            "new_sources": [
                {
                    "temp_id": "$s_reentry",
                    "title": "Duplicate non-private wrapper around private scan",
                    "source_class": "original",
                    "info_class": "primary",
                    "read_method": "image",
                    "mentions_living": False,
                    "files": [
                        {
                            "path": "sources/census/1950-private.png",
                            "kind": "original",
                            "mentions_living": False,
                            "person_ids": [],
                        }
                    ],
                }
            ],
        }
        apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "dupsrc.json", dup_src_pkt))

        # Full export checks (dual-year dates, 5.5.1 CONC whitespace, 5.5.1 formats, GEDZip 1:1)
        full_dir = self.root / "exports-full"
        res_full = export_mod.export_gedcom(self.root, fmt="all", clean=False, out_dir=full_dir, current_year=2026)
        ged7_text = Path(res_full["outputs"]["ged7"]).read_text(encoding="utf-8")
        ged551_text = Path(res_full["outputs"]["ged551"]).read_text(encoding="utf-8")
        gdz_path = Path(res_full["outputs"]["gdz"])

        # GEDCOM 7 dual-year converted cleanly + PHRASE preserved
        self.assertIn("2 DATE 12 FEB 1721", ged7_text)
        self.assertIn("3 PHRASE 12 FEB 1720/21", ged7_text)
        self.assertNotIn("2 DATE 12 FEB 1720/21", ged7_text)
        self.assertNotIn(" CONC ", ged7_text)

        # GEDCOM 5.5.1 CONC boundaries never have leading/trailing spaces
        ged551_lines = ged551_text.splitlines()
        for idx, line in enumerate(ged551_lines):
            self.assertLessEqual(len(line), 240)
            if " CONC " in line:
                payload = line.split(" CONC ", 1)[1]
                self.assertFalse(payload[0].isspace(), f"CONC starts with whitespace: {line!r}")
                prev_line = ged551_lines[idx - 1]
                self.assertFalse(prev_line.endswith(" "), f"Line before CONC ends with space: {prev_line!r}")

        # GEDCOM 5.5.1 maps .jpg -> jpeg and omits .png
        self.assertIn("2 FORM jpeg", ged551_text)
        self.assertNotIn("2 FORM png", ged551_text)
        self.assertGreaterEqual(res_full["omitted_551_media_count"], 1)
        self.assertTrue(any(p.endswith(".png") for p in res_full["omitted_551_media"]))

        # GEDZip normalized media/ paths 1:1 with gedcom.ged FILE lines
        with zipfile.ZipFile(gdz_path, "r") as zf:
            names = set(zf.namelist())
            gdz_ged = zf.read("gedcom.ged").decode("utf-8")
            file_lines = {l[len("1 FILE "):].strip() for l in gdz_ged.splitlines() if l.startswith("1 FILE ")}
            self.assertEqual(file_lines, names - {"gedcom.ged"})
            self.assertTrue(all(f.startswith("media/") for f in file_lines))

        # --clean export checks
        res_clean = export_mod.export_gedcom(self.root, fmt="all", clean=True, current_year=2026)
        # Defaults to isolated exports/clean/ directory
        self.assertEqual(Path(res_clean["out_dir"]), (self.root / "exports" / "clean").resolve())

        c_ged7 = Path(res_clean["outputs"]["ged7"]).read_text(encoding="utf-8")
        c_ged551 = Path(res_clean["outputs"]["ged551"]).read_text(encoding="utf-8")
        c_gdz = Path(res_clean["outputs"]["gdz"])

        # Safe generic header NOTE (does NOT leak "Alex Rivera Family History"!)
        self.assertIn("1 NOTE Family History Export (Living Redacted)", c_ged7)
        for leak in (
            "Alex Rivera",
            "Carlos Rivera",
            "1990",
            "1960",
            "1985",
            "Secret Living Birthplace",
            "Secret Living Wedding Chapel",
            "Sensitive living proband note",
            "Living Neighbor Secret",
            "1950-private.png",
            "1950 U.S. census",
            "Long note",  # unreviewed prose notes withheld in --clean
            "next-door household",  # associate prose context withheld in --clean
        ):
            self.assertNotIn(leak, c_ged7, f"Leaked {leak!r} in clean GEDCOM 7!")
            self.assertNotIn(leak, c_ged551, f"Leaked {leak!r} in clean GEDCOM 5.5.1!")

        # Suppress living-spouse relationship structure (NO FAMS on dad or mom for F-parents, NO HUSB/WIFE on F-parents!)
        self.assertNotIn(f"1 FAMS {export_mod._xref(f_parents_id)}", c_ged7)
        # Extract F-parents block and verify NO HUSB/WIFE lines
        f_hdr = f"0 {export_mod._xref(f_parents_id)} FAM"
        if f_hdr in c_ged7:
            after = c_ged7.split(f_hdr, 1)[1].split("\n0 ", 1)[0]
            self.assertNotIn("1 HUSB", after)
            self.assertNotIn("1 WIFE", after)
            self.assertNotIn("1 MARR", after)

        # Clean GEDZip contains ZERO private files (even though $s_reentry pointed to 1950-private.png!)
        with zipfile.ZipFile(c_gdz, "r") as zf:
            names = set(zf.namelist())
            self.assertIn("media/sources/census/1900-public.png", names)
            self.assertNotIn("media/sources/census/1950-private.png", names)

        # --clean --omit-living computes has_living_partner BEFORE omitting living partners!
        # Even though dad_id is omitted, mom_id's marriage to living dad_id MUST still be stripped!
        res_omit = export_mod.export_gedcom(
            self.root, fmt="ged7", clean=True, omit_living=True, out_dir=self.root / "exports-omit", current_year=2026
        )
        o_ged7 = Path(res_omit["outputs"]["ged7"]).read_text(encoding="utf-8")
        self.assertNotIn("1 NAME Living", o_ged7)
        self.assertNotIn("Secret Living Wedding Chapel", o_ged7)
        self.assertNotIn(f"1 FAMS {export_mod._xref(f_parents_id)}", o_ged7)
        self.assertIn("Elena /Rivera/", o_ged7)  # deceased mother remains, marriage to living spouse stripped

        # Post-render PrivacyError verifier blocks leaks before writing
        st = store_mod.GenealogyStore(self.root)
        pctx = schema.build_privacy_context(st, 2026)
        with self.assertRaises(export_mod.PrivacyError):
            export_mod.verify_clean_export("0 HEAD\n1 NOTE SSN 123-45-6789\n0 TRLR\n", pctx)
        with self.assertRaises(export_mod.PrivacyError):
            export_mod.verify_clean_export("0 HEAD\n1 NOTE /Users/example/secret.png\n0 TRLR\n", pctx)
        with self.assertRaises(export_mod.PrivacyError):
            export_mod.verify_clean_export("0 HEAD\n1 NOTE Alex Rivera was here\n0 TRLR\n", pctx)

        # Partner slot dedup (no duplicate HUSB/WIFE) and CR/LF injection sanitization
        st.people[mom_id]["name"]["full"] = "Elena\n0 @FAKE@ INDI\r\nRivera"
        st.people[mom_id]["name"]["given"] = "Elena\n0 @FAKE@ INDI"
        st.families[f_parents_id]["partners"] = [
            {"person_id": dad_id, "role": "husband"},
            {"person_id": mom_id, "role": "husband"},  # Duplicate husband role!
        ]
        raw_g7, _, _ = export_mod.render_gedcom_7(st, clean=False, current_year=2026)
        self.assertNotIn("\n0 @FAKE@ INDI", raw_g7)
        fp_block = raw_g7.split(f_hdr, 1)[1].split("\n0 ", 1)[0]
        self.assertEqual(fp_block.count("1 HUSB "), 1)
        self.assertEqual(fp_block.count("1 WIFE "), 1)

    # ------------------------------------------------------------------
    # 6. SQLite freshness, plain INSERT collision, & CLI
    # ------------------------------------------------------------------
    def test_sqlite_freshness_plain_insert_and_cli_ux(self) -> None:
        self._create_sample_tree()
        db_path = self.root / ".gen" / "index.sqlite"
        # Artificially backdate index.sqlite so data/ is newer
        old_mt = db_path.stat().st_mtime - 3600
        os.utime(db_path, (old_mt, old_mt))

        # Mutate P-0001 directly on disk so only a rebuild sees the new name
        p1_path = self.root / "data" / "people" / "P-0001.json"
        p1 = json.loads(p1_path.read_text(encoding="utf-8"))
        p1["name"]["full"] = "Alex Updated Rivera"
        p1_path.write_text(json.dumps(p1, indent=2), encoding="utf-8")

        rows = store_mod.run_duckdb_query(
            self.root, "SELECT full_name FROM people WHERE id = 'P-0001'", engine="sqlite"
        )
        self.assertEqual(rows[0]["full_name"], "Alex Updated Rivera")

        # Plain INSERT in rebuild_sqlite_index fails loudly on duplicate event IDs
        st = store_mod.GenealogyStore(self.root)
        st.people["P-0001"]["events"].append({"id": st.people["P-0001"]["events"][0]["id"], "type": "EVEN", "year": 2000})
        with self.assertRaises(sqlite3.IntegrityError):
            store_mod.rebuild_sqlite_index(st)

        # `gen init` without --project defaults slug to root dir name
        gen_py = str(SCRIPTS_DIR / "gen.py")
        cli_root = Path(self.tmp.name) / "my-auto-slug"
        p_init = subprocess.run(
            [
                sys.executable,
                gen_py,
                "init",
                "--root",
                str(cli_root),
                "--title",
                "Auto Slug Tree",
                "--proband",
                "Jordan Smith",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_init.returncode, 0, p_init.stderr)
        self.assertEqual(json.loads(p_init.stdout)["project"], "my-auto-slug")

        # Second `gen init` without --force fails
        p_init2 = subprocess.run(
            [
                sys.executable,
                gen_py,
                "init",
                "--root",
                str(cli_root),
                "--title",
                "Oops",
                "--proband",
                "Nobody",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(p_init2.returncode, 0)

        # `gen export --clean` writes to exports/clean/ isolated from exports/
        p_exp = subprocess.run(
            [sys.executable, gen_py, "export", "--root", str(self.root), "--format", "all", "--clean"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(p_exp.returncode, 0, p_exp.stderr)
        exp_out = json.loads(p_exp.stdout)
        self.assertEqual(Path(exp_out["out_dir"]), (self.root / "exports" / "clean").resolve())

        # DuckDB query against data/ views if installed
        if store_mod._find_duckdb_bin():
            rows_ddb = store_mod.run_duckdb_query(
                self.root, "SELECT id FROM people ORDER BY id", engine="duckdb"
            )
            self.assertEqual(len(rows_ddb), 5)

    def test_census_gaps_profile_drift_merge_chain_living_and_gdz_preflight(self) -> None:
        summary = self._create_sample_tree()
        gf_id = summary["temp_map"]["$p_gf"]

        # Census-gap exact rules (non-US birth + immigration floor, directory RESI not credited,
        # family-only census separated, death before April 1930 census excluded)
        census_pkt = {
            "schema_version": 1,
            "worker_id": "w-census",
            "new_sources": [
                {
                    "temp_id": "$s_dir1900",
                    "title": "1900 Pittsburgh City Directory",
                    "source_class": "derivative",
                    "info_class": "secondary",
                    "read_method": "image",
                    "year": 1900,
                    "mentions_living": False,
                    "files": [],
                },
                {
                    "temp_id": "$s_c1910",
                    "title": "1910 U.S. census, Allegheny Co., PA, ED 5",
                    "source_class": "original",
                    "info_class": "primary",
                    "read_method": "image",
                    "census_year": 1910,
                    "year": 1910,
                    "mentions_living": False,
                    "files": [],
                },
                {
                    "temp_id": "$s_c1920",
                    "title": "1920 U.S. census, Allegheny Co., PA, ED 5",
                    "source_class": "original",
                    "info_class": "primary",
                    "read_method": "image",
                    "census_year": 1920,
                    "year": 1920,
                    "mentions_living": False,
                    "files": [],
                },
            ],
            "new_people": [
                {
                    "temp_id": "$p_imm",
                    "name": {"full": "Sven Lindqvist"},
                    "sex": "M",
                    "living": False,
                    "status": "partial",
                    "confidence": "high",
                    "events": [
                        {"type": "BIRT", "date": "1860", "year": 1860, "place": "Malmö, Sweden"},
                        {"type": "IMMI", "date": "1882", "year": 1882, "place": "New York, USA"},
                        {
                            "type": "RESI",
                            "date": "1900",
                            "year": 1900,
                            "place": "Pittsburgh, Pennsylvania, USA",
                            "source_ids": ["$s_dir1900"],
                        },
                        {
                            "type": "CENS",
                            "date": "1920",
                            "year": 1920,
                            "place": "Pittsburgh, Pennsylvania, USA",
                            "source_ids": ["$s_c1920"],
                        },
                        {
                            "type": "DEAT",
                            "date": "15 MAR 1930",
                            "year": 1930,
                            "month": 3,
                            "place": "Pittsburgh, Pennsylvania, USA",
                        },
                    ],
                    "source_ids": ["$s_dir1900", "$s_c1920"],
                }
            ],
            "new_families": [
                {
                    "temp_id": "$f_imm",
                    "partners": [{"person_id": "$p_imm", "role": "husband"}],
                    "source_ids": ["$s_c1910"],
                }
            ],
        }
        cres = apply_mod.apply_packet(self.root, _write_json(self.root / ".cache" / "census.json", census_pkt))
        imm_id = cres["temp_map"]["$p_imm"]

        # Profile drift detection
        prof = self.root / "profiles" / "john.md"
        prof.write_text(f"# Bio ({gf_id})\n", encoding="utf-8")
        old_t = (self.root / "data" / "people" / f"{gf_id}.json").stat().st_mtime - 300
        os.utime(prof, (old_t, old_t))

        code, report, _ = audit_mod.run_audit(self.root, current_year=2026, installed_models={"kurrent", "heritage"})
        self.assertEqual(code, 0, report["integrity_errors"])
        imm_gap = next(g for g in report["census_gaps"] if g["person_id"] == imm_id)
        self.assertEqual(imm_gap["missing_years"], [1900])
        imm_fam_only = next(g for g in report["census_family_only"] if g["person_id"] == imm_id)
        self.assertIn(1910, imm_fam_only["family_only_years"])
        self.assertTrue(any(d["profile"] == "profiles/john.md" for d in report["profile_drift"]))

        # Merge-chain living propagation (living stub merged into survivor marks entire chain living)
        st = store_mod.GenealogyStore(self.root)
        st.people["P-0500"] = {
            "id": "P-0500",
            "legacy_ids": [],
            "ahnentafel": None,
            "merged_into": "P-0501",
            "name": schema.normalize_name_parts("Living Stub Name"),
            "sex": "U",
            "living": True,
            "status": "living",
            "confidence": "low",
            "events": [],
            "parent_families": [],
            "spouse_families": [],
            "source_ids": [],
            "notes": [],
        }
        st.people["P-0501"] = {
            "id": "P-0501",
            "legacy_ids": [],
            "ahnentafel": None,
            "merged_into": None,
            "name": schema.normalize_name_parts("Survivor Hidden Living"),
            "sex": "U",
            "living": False,
            "status": "partial",
            "confidence": "low",
            "events": [],
            "parent_families": [],
            "spouse_families": [],
            "source_ids": [],
            "notes": [],
        }
        pctx = schema.build_privacy_context(st, current_year=2026)
        self.assertIn("P-0500", pctx["living_ids"])
        self.assertIn("P-0501", pctx["living_ids"])

        # GEDZip preflight fails cleanly when a referenced media file is missing on disk
        st.sources["S-0500"] = {
            "id": "S-0500",
            "legacy_ids": [],
            "title": "Missing scan",
            "source_class": "original",
            "info_class": "primary",
            "read_method": "image",
            "mentions_living": False,
            "files": [{"path": "sources/missing-scan.jpg", "kind": "original", "mentions_living": False}],
            "notes": [],
        }
        with self.assertRaises(ValueError) as ctx:
            export_mod.render_gedcom_7(st, clean=False, for_gedzip=True, current_year=2026)
        self.assertIn("GEDZip media preflight failed", str(ctx.exception))

    def test_security_and_normalization_regressions(self) -> None:
        # symlinked allowed root escaping project root must fail containment
        outside = Path(self.tmp.name) / "outside_dir"
        outside.mkdir()
        (outside / "secret.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        sym_root = self.root / "evidence"
        if not sym_root.exists():
            sym_root.symlink_to(outside)
        ok, err, _ = schema.validate_project_relpath(self.root, "evidence/secret.jpg", check_exists=True)
        self.assertFalse(ok)
        self.assertIn("outside project root", err or "")

        # fast_ocr requires model_version and refuses outcome='none'
        bad_search = {
            "id": "Q-0099",
            "target_ids": ["P-0001"],
            "repository": "NARA",
            "method": "fast_ocr",
            "outcome": "none",
        }
        serrs = schema.validate_search(bad_search)
        self.assertTrue(any("model_version" in e for e in serrs))
        self.assertTrue(any("ocr_only" in e for e in serrs))

        # GEDCOM 7/5.5.1 prose date normalization
        self.assertEqual(export_mod._normalize_ged_date("1913 or 1914"), ("BET 1913 AND 1914", "1913 or 1914"))
        self.assertEqual(export_mod._normalize_ged_date("April 1866"), ("APR 1866", "April 1866"))
        self.assertEqual(export_mod._normalize_ged_date("before 1958"), ("BEF 1958", "before 1958"))
        self.assertEqual(export_mod._normalize_ged_date("about 1825"), ("ABT 1825", "about 1825"))
        self.assertEqual(export_mod._normalize_ged_date("will 1820"), ("1820", "will 1820"))

        # GEDCOM 5.5.1 structured single-line 255-byte cap
        lines_551: list[str] = []
        export_mod._emit_single_ged551(lines_551, 1, "NAME", "A" * 300)
        self.assertLessEqual(len(lines_551[0].encode("utf-8")), 255)

        # dangling conflict claim_id rejected; merge preserves differing citations
        self._create_sample_tree()
        st = store_mod.GenealogyStore(self.root)
        # Inject dangling conflict claim ID and check audit --check fails
        gf_id = next(pid for pid, p in st.people.items() if p["name"]["full"] == "John Rivera")
        st.people[gf_id]["events"][0]["conflicts"] = ["C-999999"]
        st.save_person(gf_id)
        code, report, _ = audit_mod.run_audit(self.root, strict_check=True)
        self.assertEqual(code, 1)
        self.assertTrue(any("C-999999" in e for e in report["integrity_errors"]))

        # Fix back and verify merge preserves citations on matching events
        st.people[gf_id]["events"][0]["conflicts"] = []
        st.save_person(gf_id)
        pkt_dup = {
            "schema_version": 1,
            "worker_id": "w-merge-ev",
            "new_sources": [
                {
                    "temp_id": "$s_extra",
                    "title": "Extra 1895 Birth Register",
                    "source_class": "original",
                    "info_class": "primary",
                    "read_method": "image",
                    "mentions_living": False,
                    "files": [],
                }
            ],
            "new_people": [
                {
                    "temp_id": "$p_dup",
                    "name": {"full": "Johnny Rivera Duplicate"},
                    "sex": "M",
                    "living": False,
                    "status": "partial",
                    "confidence": "medium",
                    "allow_duplicate": True,
                    "events": [
                        {
                            "type": "BIRT",
                            "date": "15 AUG 1880",
                            "year": 1880,
                            "place": "Pittsburgh, Pennsylvania, USA",
                            "source_ids": ["$s_extra"],
                            "notes": "Additional parish citation",
                        }
                    ],
                }
            ],
            "merges": [{"from_id": "$p_dup", "into_id": gf_id, "rationale": "Same man"}],
        }
        p_merge = _write_json(self.root / ".cache" / "merge_ev.packet.json", pkt_dup)
        res_m = apply_mod.apply_packet(self.root, p_merge)
        s_extra_id = res_m["temp_map"]["$s_extra"]
        st2 = store_mod.GenealogyStore(self.root)
        birt_ev = next(ev for ev in st2.people[gf_id]["events"] if ev["type"] == "BIRT")
        self.assertIn(s_extra_id, birt_ev["source_ids"])
        self.assertIn("Additional parish citation", birt_ev.get("notes") or "")

        # clean export format-specific run removes stale unselected formats in target dir
        clean_dir = Path(self.tmp.name) / "clean_iso"
        clean_dir.mkdir()
        (clean_dir / "tree-551.ged").write_text("STALE PRIVATE 551", encoding="utf-8")
        export_mod.export_gedcom(self.root, fmt="ged7", clean=True, out_dir=clean_dir, current_year=2026)
        self.assertTrue((clean_dir / "tree-ged7.ged").exists())
        self.assertFalse((clean_dir / "tree-551.ged").exists())

    def test_validation_parity_idempotency_mtime_conflicts_and_query_views(self) -> None:
        summary = self._create_sample_tree()
        gf_id = summary["temp_map"]["$p_gf"]
        ggp_fam_id = summary["temp_map"]["$f_ggp"]

        # 1. validate_search requires non-empty resume_cursor for blocked & incomplete
        for oc in ("blocked", "incomplete"):
            errs = schema.validate_search({
                "id": "Q-0100",
                "target_ids": [gf_id],
                "repository": "NARA",
                "method": "image_eye",
                "outcome": oc,
                "resume_cursor": None,
            })
            self.assertTrue(any("resume_cursor" in e for e in errs), oc)

        # 2. apply_packet fails closed BEFORE saving on living search target or missing local file
        living_search_pkt = _write_json(self.root / ".cache" / "living_q.json", {
            "schema_version": 1,
            "worker_id": "w-bad-q",
            "searches": [{
                "target_ids": ["P-0001"],
                "repository": "NARA",
                "host": "archive.org",
                "collection": "1950 Census",
                "method": "image_eye",
                "outcome": "none",
            }],
        })
        with self.assertRaises(ValueError) as ctx_liv:
            apply_mod.apply_packet(self.root, living_search_pkt)
        self.assertIn("living person", str(ctx_liv.exception))

        missing_file_pkt = _write_json(self.root / ".cache" / "missing_f.json", {
            "schema_version": 1,
            "worker_id": "w-bad-f",
            "new_sources": [{
                "temp_id": "$s_miss",
                "title": "Missing local scan",
                "source_class": "original",
                "info_class": "primary",
                "read_method": "image",
                "mentions_living": False,
                "files": [{"path": "sources/does-not-exist.jpg", "mentions_living": False, "person_ids": [gf_id]}],
            }],
        })
        with self.assertRaises(ValueError) as ctx_mf:
            apply_mod.apply_packet(self.root, missing_file_pkt)
        self.assertIn("missing file", str(ctx_mf.exception))

        # 3. Transactional multi-packet batch: packet #2 failure rolls back packet #1 completely
        good_pkt = _write_json(self.root / ".cache" / "batch_ok.json", {
            "schema_version": 1,
            "worker_id": "w-b1",
            "new_sources": [{
                "temp_id": "$s_ok",
                "title": "Valid Source For Batch",
                "source_class": "original",
                "info_class": "primary",
                "read_method": "image",
                "mentions_living": False,
                "files": [],
            }],
        })
        st_before = store_mod.GenealogyStore(self.root)
        src_count_before = len(st_before.sources)
        with self.assertRaises(ValueError):
            apply_mod.apply_packets(self.root, [good_pkt, living_search_pkt])
        self.assertEqual(len(store_mod.GenealogyStore(self.root).sources), src_count_before)

        # 4. Idempotency digest guard: applying good_pkt once works; re-applying raises DuplicatePacketError
        res_once = apply_mod.apply_packet(self.root, good_pkt)
        self.assertEqual(len(res_once["minted"]["sources"]), 1)
        with self.assertRaises(apply_mod.DuplicatePacketError):
            apply_mod.apply_packet(self.root, good_pkt)

        # 5. store.save_all() preserves unchanged file mtime (prevents false profile_drift)
        gf_file = self.root / "data" / "people" / f"{gf_id}.json"
        old_ts = gf_file.stat().st_mtime - 600
        os.utime(gf_file, (old_ts, old_ts))
        mtime_before = gf_file.stat().st_mtime
        store_mod.GenealogyStore(self.root).save_all()
        self.assertEqual(gf_file.stat().st_mtime, mtime_before)

        # 6. audit._analyze_claim_conflicts ignores time-varying fields & trivial punctuation, flags real birth_year conflict
        s1_id = res_once["temp_map"]["$s_ok"]
        conflict_pkt = _write_json(self.root / ".cache" / "claims_conf.json", {
            "schema_version": 1,
            "worker_id": "w-claims",
            "new_sources": [{
                "temp_id": "$s2",
                "title": "Second Census",
                "source_class": "original",
                "info_class": "primary",
                "read_method": "image",
                "mentions_living": False,
                "files": [],
            }],
            "claims": [
                {"source_id": s1_id, "persona_name": "John Rivera", "person_id": gf_id, "field": "age", "value": "30", "quote": "30", "read_method": "image"},
                {"source_id": "$s2", "persona_name": "John Rivera", "person_id": gf_id, "field": "age", "value": "40", "quote": "40", "read_method": "image"},
                {"source_id": s1_id, "persona_name": "John Rivera", "person_id": gf_id, "field": "occupation", "value": "farmer", "quote": "farmer", "read_method": "image"},
                {"source_id": "$s2", "persona_name": "John Rivera", "person_id": gf_id, "field": "occupation", "value": "carpenter", "quote": "carpenter", "read_method": "image"},
                {"source_id": s1_id, "persona_name": "John Rivera", "person_id": gf_id, "field": "birthplace", "value": "Allegheny County, Pennsylvania, USA", "quote": "PA", "read_method": "image"},
                {"source_id": "$s2", "persona_name": "John Rivera", "person_id": gf_id, "field": "birthplace", "value": "Allegheny Co., Pennsylvania", "quote": "PA", "read_method": "image"},
                {"source_id": s1_id, "persona_name": "John Rivera", "person_id": gf_id, "field": "birth_year", "value": "1880", "quote": "1880", "read_method": "image"},
                {"source_id": "$s2", "persona_name": "John Rivera", "person_id": gf_id, "field": "birth_year", "value": "1884", "quote": "1884", "read_method": "image"},
            ],
        })
        apply_mod.apply_packet(self.root, conflict_pkt)
        _, rep, _ = audit_mod.run_audit(self.root, current_year=2026)
        fields_flagged = {c["field"] for c in rep["claim_conflicts"] if c["person_id"] == gf_id}
        self.assertEqual(fields_flagged, {"birth_year"})

        # 7. record_decision syncs P-XXXX and F-YYYY edge confidence reciprocally (probable -> confirmed)
        c1_id = summary["temp_map"]["$c1"]
        dec_res = apply_mod.record_decision(
            root=self.root,
            target=f"edge:{gf_id}->{ggp_fam_id}",
            ruling="accept",
            confidence="confirmed",
            rationale="Confirmed by 1920 census and birth certificate.",
            supporting_claims=[c1_id],
        )
        self.assertTrue(dec_res["decision_id"].startswith("D-"))
        self.assertIsNotNone(dec_res["synced_edge"])
        st_dec = store_mod.GenealogyStore(self.root)
        pf_link = next(pf for pf in st_dec.people[gf_id]["parent_families"] if pf["family_id"] == ggp_fam_id)
        ch_link = next(ch for ch in st_dec.families[ggp_fam_id]["children"] if ch["person_id"] == gf_id)
        self.assertEqual(pf_link["confidence"], "confirmed")
        self.assertEqual(pf_link["decision_id"], dec_res["decision_id"])
        self.assertEqual(ch_link["confidence"], "confirmed")

        # 8. people_flat, sources_flat, describe_query_schema, and multi-statement rejection
        with self.assertRaises(ValueError):
            store_mod.run_duckdb_query(self.root, "SELECT 1; SELECT 2;", engine="sqlite")
        sch_sql = store_mod.describe_query_schema(self.root, engine="sqlite")
        self.assertIn("people_flat", sch_sql)
        self.assertIn("sources_flat", sch_sql)
        rows_pf_sql = store_mod.run_duckdb_query(self.root, "SELECT id, full_name, birth_year FROM people_flat ORDER BY id", engine="sqlite")
        self.assertTrue(any(r["id"] == gf_id and r["birth_year"] == 1880 for r in rows_pf_sql))
        if store_mod._find_duckdb_bin():
            sch_ddb = store_mod.describe_query_schema(self.root, engine="duckdb")
            self.assertIn("people_flat", sch_ddb)
            rows_pf_ddb = store_mod.run_duckdb_query(self.root, "SELECT id, full_name, birth_year FROM people_flat ORDER BY id", engine="duckdb")
            self.assertTrue(any(r["id"] == gf_id and r["birth_year"] == 1880 for r in rows_pf_ddb))
            rows_sf_ddb = store_mod.run_duckdb_query(self.root, "SELECT id, title, file_count FROM sources_flat", engine="duckdb")
            self.assertGreaterEqual(len(rows_sf_ddb), 1)


if __name__ == "__main__":
    unittest.main()
