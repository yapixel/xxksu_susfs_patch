"""Comprehensive test suite for Upstream Watch permanent GitHub Issue dashboard."""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch

from v2.manifests.patch_manifest import verify_patch_manifest
from v2.watch.dashboard import (
    DASHBOARD_LABEL,
    DASHBOARD_TITLE,
    MAX_BODY_BYTES,
    MAX_DISPLAYED_ESCALATIONS,
    MAX_RECENT_EVENTS,
    OverallStatus,
    calculate_overall_status,
    combine_recent_events,
    extract_transition_events,
    load_manifest_patches,
    parse_dashboard_events,
    render_dashboard_body,
    sync_dashboard_issue,
    trim_body_if_needed,
)
from v2.watch.model import SourceResult, WatchClassification, WatchReport

REPO_ROOT = Path(__file__).resolve().parents[4]


def make_clean_report(timestamp: str = "2026-09-24T22:00:00Z") -> WatchReport:
    """Create a baseline all-NO_CHANGE report across all 5 tracked sources."""
    results = (
        SourceResult(
            source_id="backslashxx_kernelsu",
            source_type="authoritative",
            classification=WatchClassification.NO_CHANGE,
            old_identity="bb0be9297da42ff3f63819125314ce0b13935a06",
            new_identity="bb0be9297da42ff3f63819125314ce0b13935a06",
            old_content_hash="sha256:4e00b0314139",
            new_content_hash="sha256:4e00b0314139",
        ),
        SourceResult(
            source_id="susfs_sultan",
            source_type="authoritative",
            classification=WatchClassification.NO_CHANGE,
            old_identity="c254cf2dcdffcfb466b7ac6706f705a339adeaa0",
            new_identity="c254cf2dcdffcfb466b7ac6706f705a339adeaa0",
            old_content_hash="sha256:db2b7a373398",
            new_content_hash="sha256:db2b7a373398",
        ),
        SourceResult(
            source_id="susfs_gki",
            source_type="authoritative",
            classification=WatchClassification.NO_CHANGE,
            old_identity="2528bdb0e2e76d26b9b174a8314ac115c9f00b3c",
            new_identity="2528bdb0e2e76d26b9b174a8314ac115c9f00b3c",
            old_content_hash="sha256:016434f1d970",
            new_content_hash="sha256:016434f1d970",
        ),
    )
    return WatchReport(results=results, timestamp=timestamp)


class DashboardTests(unittest.TestCase):
    """Dashboard state, rendering, and publication boundaries."""

    # 1. dashboard creation when none exists
    @patch("v2.watch.dashboard.find_dashboard_issues", return_value=[])
    @patch("v2.watch.dashboard.create_dashboard_issue", return_value="https://github.com/yapixel/xxksu_susfs_patch/issues/100")
    @patch("v2.watch.dashboard.ensure_label_exists")
    @patch("v2.watch.dashboard.fetch_open_escalations", return_value=[])
    def test_01_dashboard_creation_when_none_exists(self, mock_esc, mock_lbl, mock_create, mock_find):
        report = make_clean_report()
        url, created = sync_dashboard_issue(report=report, repo="yapixel/xxksu_susfs_patch", repo_root=REPO_ROOT)
        self.assertTrue(created)
        self.assertEqual(url, "https://github.com/yapixel/xxksu_susfs_patch/issues/100")
        mock_create.assert_called_once()
        call_body = mock_create.call_args[0][1]
        self.assertIn("# 📡 Upstream Watch Status", call_body)
        self.assertIn("🟢 HEALTHY", call_body)

    @patch("v2.watch.dashboard.find_dashboard_issues", return_value=[])
    @patch("v2.watch.dashboard.create_dashboard_issue", return_value="https://github.com/yapixel/xxksu_susfs_patch/issues/100")
    @patch("v2.watch.dashboard.ensure_label_exists")
    @patch("v2.watch.dashboard.fetch_open_escalations", return_value=[
        {"number": 19, "title": "t", "url": "u", "source_id": "susfs_sultan", "classification": "SEMANTIC_DRIFT"}])
    def test_01b_just_resolved_escalation_does_not_mark_action_required(self, mock_esc, mock_lbl, mock_create, mock_find):
        sync_dashboard_issue(report=make_clean_report(), repo="yapixel/xxksu_susfs_patch", repo_root=REPO_ROOT)
        body = mock_create.call_args[0][1]
        self.assertIn("🟢 HEALTHY", body)
        self.assertNotIn("#19", body)

    # 2. update-in-place when exactly one exists
    @patch("v2.watch.dashboard.find_dashboard_issues")
    @patch("v2.watch.dashboard.update_dashboard_issue", return_value="https://github.com/yapixel/xxksu_susfs_patch/issues/42")
    @patch("v2.watch.dashboard.create_dashboard_issue")
    @patch("v2.watch.dashboard.fetch_open_escalations", return_value=[])
    def test_02_update_in_place_when_exactly_one_exists(self, mock_esc, mock_create, mock_update, mock_find):
        mock_find.return_value = [{"number": 42, "title": DASHBOARD_TITLE, "url": "https://github.com/yapixel/xxksu_susfs_patch/issues/42", "body": "old body"}]
        report = make_clean_report()
        url, created = sync_dashboard_issue(report=report, repo="yapixel/xxksu_susfs_patch", repo_root=REPO_ROOT)
        self.assertFalse(created)
        self.assertEqual(url, "https://github.com/yapixel/xxksu_susfs_patch/issues/42")
        mock_update.assert_called_once()
        self.assertEqual(mock_update.call_args[0][1], 42)
        mock_create.assert_not_called()

    # 3. duplicate dashboard detection
    @patch("v2.watch.dashboard.find_dashboard_issues")
    def test_03_duplicate_dashboard_detection(self, mock_find):
        mock_find.return_value = [
            {"number": 10, "title": DASHBOARD_TITLE, "body": ""},
            {"number": 20, "title": DASHBOARD_TITLE, "body": ""},
        ]
        report = make_clean_report()
        with self.assertRaises(RuntimeError) as ctx:
            sync_dashboard_issue(report=report, repo="yapixel/xxksu_susfs_patch", repo_root=REPO_ROOT)
        self.assertIn("Duplicate dashboard condition", str(ctx.exception))

    # 4. all-authoritative-NO_CHANGE → HEALTHY
    def test_status_and_precedence(self):
        with self.subTest(case='04_all_authoritative_no_change_is_healthy'):
            report = make_clean_report()
            status = calculate_overall_status(report, open_escalations=())
            self.assertEqual(status, OverallStatus.HEALTHY)
            body = render_dashboard_body(report=report, repo_root=REPO_ROOT)
            self.assertIn("**Overall Status:** 🟢 HEALTHY", body)
        with self.subTest(case='05_safe_regen_candidate_is_update_available'):
            cand_res = SourceResult(
                source_id="backslashxx_kernelsu",
                source_type="authoritative",
                classification=WatchClassification.SAFE_REGEN_CANDIDATE,
                old_identity="bb0be9297da4",
                new_identity="112233445566",
                old_content_hash="h1",
                new_content_hash="h2",
                candidate_patch="diff ...",
                candidate_patch_name="11_enable_susfs_for_ksu.patch",
            )
            report = WatchReport(results=(cand_res,), timestamp="2026-09-24T22:00:00Z")
            status = calculate_overall_status(report, open_escalations=())
            self.assertEqual(status, OverallStatus.UPDATE_AVAILABLE)
            body = render_dashboard_body(report=report, repo_root=REPO_ROOT)
            self.assertIn("**Overall Status:** 🔵 UPDATE AVAILABLE", body)
        with self.subTest(case='06_reference_only_real_drift_is_review_required'):
            clean = make_clean_report()
            ref_drift_res = SourceResult(
                source_id="midori_kernelsu_xx_patch",
                source_type="reference",
                classification=WatchClassification.REFERENCE_DRIFT,
                old_identity="bc1b8e371d80",
                new_identity="aaaaaaaaaaaa",
                old_content_hash="h_old",
                new_content_hash="h_new",
            )
            # Authoritative are NO_CHANGE, reference has drift
            results = tuple(r for r in clean.results if r.source_id != "midori_kernelsu_xx_patch") + (ref_drift_res,)
            report = WatchReport(results=results, timestamp="2026-09-24T22:00:00Z")
            status = calculate_overall_status(report, open_escalations=())
            self.assertEqual(status, OverallStatus.REVIEW_REQUIRED)
            body = render_dashboard_body(report=report, repo_root=REPO_ROOT)
            self.assertIn("**Overall Status:** 🟠 REVIEW REQUIRED", body)
        with self.subTest(case='07_authoritative_drift_is_action_required'):
            drift_classes = [
                WatchClassification.ANCHOR_DRIFT,
                WatchClassification.SEMANTIC_DRIFT,
                WatchClassification.SOURCE_IDENTITY_ERROR,
            ]
            for cls in drift_classes:
                drift_res = SourceResult(
                    source_id="backslashxx_kernelsu",
                    source_type="authoritative",
                    classification=cls,
                    old_identity="bb0be9297da4",
                    new_identity="deadbeef1234",
                    old_content_hash="h1",
                    new_content_hash="h2",
                )
                report = WatchReport(results=(drift_res,), timestamp="2026-09-24T22:00:00Z")
                status = calculate_overall_status(report, open_escalations=())
                self.assertEqual(status, OverallStatus.ACTION_REQUIRED, f"Failed for {cls}")

            # Also when an open authoritative escalation exists
            clean_report = make_clean_report()
            esc = [{"number": 4, "source_id": "backslashxx_kernelsu", "classification": "ANCHOR_DRIFT"}]
            status = calculate_overall_status(clean_report, open_escalations=esc)
            self.assertEqual(status, OverallStatus.ACTION_REQUIRED)
        with self.subTest(case='08_authoritative_status_precedence_over_reference_status'):
            r_auth = SourceResult(
                source_id="backslashxx_kernelsu",
                source_type="authoritative",
                classification=WatchClassification.SAFE_REGEN_CANDIDATE,
                old_identity="id1",
                new_identity="id2",
                old_content_hash="h1",
                new_content_hash="h2",
            )
            r_ref = SourceResult(
                source_id="midori_kernelsu_xx_patch",
                source_type="reference",
                classification=WatchClassification.REFERENCE_DRIFT,
                old_identity="id3",
                new_identity="id4",
                old_content_hash="h3",
                new_content_hash="h4",
            )
            report_a = WatchReport(results=(r_auth, r_ref), timestamp="2026-09-24T22:00:00Z")
            self.assertEqual(calculate_overall_status(report_a), OverallStatus.UPDATE_AVAILABLE)

            # Case B: Authoritative ANCHOR_DRIFT + Reference REFERENCE_DRIFT -> ACTION_REQUIRED
            r_auth_drift = SourceResult(
                source_id="backslashxx_kernelsu",
                source_type="authoritative",
                classification=WatchClassification.ANCHOR_DRIFT,
                old_identity="id1",
                new_identity="id2",
                old_content_hash="h1",
                new_content_hash="h2",
            )
            report_b = WatchReport(results=(r_auth_drift, r_ref), timestamp="2026-09-24T22:00:00Z")
            self.assertEqual(calculate_overall_status(report_b), OverallStatus.ACTION_REQUIRED)

            # Case C: Reference drift alone MUST NEVER trigger ACTION_REQUIRED
            report_c = WatchReport(results=(r_ref,), timestamp="2026-09-24T22:00:00Z")
            self.assertNotEqual(calculate_overall_status(report_c), OverallStatus.ACTION_REQUIRED)
            self.assertEqual(calculate_overall_status(report_c), OverallStatus.REVIEW_REQUIRED)

    # 5. SAFE_REGEN_CANDIDATE → UPDATE AVAILABLE

    # 6. reference-only real drift → REVIEW REQUIRED

    # 7. authoritative drift → ACTION REQUIRED

    # 8. authoritative status precedence over reference status

    # 9. production patches loaded from manifest.json
    def test_09_production_patches_loaded_from_manifest(self):
        manifest_patches = load_manifest_patches(REPO_ROOT)
        self.assertEqual(len(manifest_patches), 3)
        ids = {p["id"] for p in manifest_patches}
        self.assertEqual(ids, {"xxksu-patch11", "sultan-android14-6.1-patch51", "gki-android16-6.12-r38-patch51"})

        report = make_clean_report()
        body = render_dashboard_body(report=report, repo_root=REPO_ROOT)
        for p in manifest_patches:
            self.assertIn(f"`{p['id']}`", body)
            self.assertIn(f"`{p['relative_path']}`", body)
            self.assertIn(f"`{p['sha256'][:12]}`", body)

    # 10. maximum 5 displayed escalations
    def test_display_caps(self):
        with self.subTest(case='10_maximum_5_displayed_escalations'):
            report = make_clean_report()
            escalations = [
                {"number": 101 + i, "url": f"https://github.com/issues/{101+i}", "source_id": "test_src", "classification": "DRIFT"}
                for i in range(8)
            ]
            body = render_dashboard_body(report=report, repo_root=REPO_ROOT, open_escalations=escalations)
            self.assertIn("#101", body)
            self.assertIn("#105", body)
            self.assertNotIn("#106", body)
            self.assertIn("+ 3 additional open escalations", body)
        with self.subTest(case='11_maximum_10_recent_events'):
            events = [
                {"timestamp": f"2026-09-{16-i:02d}", "source_id": f"src_{i}", "text": f"Event {i}"}
                for i in range(16)
            ]
            combined = combine_recent_events([], events, max_events=MAX_RECENT_EVENTS)
            self.assertEqual(len(combined), MAX_RECENT_EVENTS)

            from v2.watch.dashboard import load_runtime_validation
            report = make_clean_report()
            runtime_state = load_runtime_validation(REPO_ROOT)
            runtime_only = dict(
                runtime_state,
                recent_events=[e for e in runtime_state["recent_events"] if e["source_id"].startswith("runtime-")],
            )
            with patch("v2.watch.dashboard.load_runtime_validation", return_value=runtime_only):
                body = render_dashboard_body(report=report, repo_root=REPO_ROOT, recent_events=combined)
            rendered = parse_dashboard_events(body)
            self.assertEqual(len(rendered), MAX_RECENT_EVENTS)
            self.assertTrue(any(e["source_id"] == "runtime-gki-6.12" for e in rendered))
            self.assertTrue(any(e["source_id"] == "runtime-sultan-6.1" for e in rendered))
            self.assertIn("Event 0", body)
            self.assertNotIn("Event 10", body)
            # Verify strict reverse chronological order (newest date first)
            timestamps = [e["timestamp"] for e in rendered]
            self.assertEqual(timestamps, sorted(timestamps, reverse=True))

    # 11. maximum 10 Recent Events

    # 12. routine NO_CHANGE does not grow Recent Events
    def test_12_routine_no_change_does_not_grow_recent_events(self):
        report = make_clean_report()
        transitions = extract_transition_events(report, "2026-09-24")
        self.assertEqual(transitions, [], "NO_CHANGE report must produce zero transition events")

        seed_events = [
            {"timestamp": "2026-09-24", "source_id": "backslashxx_kernelsu", "text": "Resolved #4"},
            {"timestamp": "2026-09-23", "source_id": "susfs_sultan", "text": "Resolved #3"},
        ]
        combined = combine_recent_events(seed_events, transitions)
        self.assertEqual(combined, seed_events)

        # SAFE_REGEN_CANDIDATE and REFERENCE_DRIFT must not append noisy events
        noisy_report = WatchReport(
            results=(
                SourceResult("backslashxx_kernelsu", "authoritative", WatchClassification.SAFE_REGEN_CANDIDATE, "a", "b", "h1", "h2", candidate_patch_name="11.patch"),
                SourceResult("ref", "reference", WatchClassification.REFERENCE_DRIFT, "c", "d", "h3", "h4"),
                SourceResult("susfs_gki", "authoritative", WatchClassification.ANCHOR_DRIFT, "11111111", "22222222", "h5", "h6"),
            ),
            timestamp="2026-09-24T22:00:00Z",
        )
        drift_events = extract_transition_events(noisy_report, "2026-09-24")
        self.assertEqual(len(drift_events), 1)
        self.assertEqual(drift_events[0]["source_id"], "susfs_gki")
        self.assertIn("ANCHOR_DRIFT", drift_events[0]["text"])

    # 13. repeated watcher runs do not cause unbounded body growth
    def test_repeated_render_bytes_and_size_limit(self):
        with self.subTest(case='13_repeated_watcher_runs_do_not_cause_unbounded_body_growth'):
            report = make_clean_report(timestamp="2026-09-24T22:00:00Z")
            events = [
                {"timestamp": "2026-09-24", "source_id": "backslashxx_kernelsu", "text": "Resolved #4"},
            ]
            body1 = render_dashboard_body(report=report, repo_root=REPO_ROOT, recent_events=events, revision="84743b5", branch="main")

            current_events = events
            for _ in range(15):
                transitions = extract_transition_events(report, "2026-09-24")
                current_events = combine_recent_events(current_events, transitions)
                body_n = render_dashboard_body(report=report, repo_root=REPO_ROOT, recent_events=current_events, revision="84743b5", branch="main")
                self.assertEqual(body_n.encode("utf-8"), body1.encode("utf-8"))
                self.assertEqual(current_events, events)
        with self.subTest(case='15_rendered_body_stays_below_30_kib'):
            report = make_clean_report()
            body = render_dashboard_body(report=report, repo_root=REPO_ROOT)
            size = len(body.encode("utf-8"))
            self.assertLessEqual(size, MAX_BODY_BYTES)

            # Test trimming with excessive text
            huge_events = [
                {"timestamp": "2099-01-01", "source_id": "test", "text": "x" * 20000}
                for _ in range(10)
            ]
            initial_body = render_dashboard_body(
                report=report,
                repo_root=REPO_ROOT,
                recent_events=huge_events,
            )
            self.assertGreater(len(initial_body.encode("utf-8")), MAX_BODY_BYTES)

            trimmed = trim_body_if_needed(
                body=initial_body,
                recent_events=huge_events,
                open_escalations=[],
                report=report,
                repo_root=REPO_ROOT,
            )
            trimmed_size = len(trimmed.encode("utf-8"))
            self.assertLessEqual(trimmed_size, MAX_BODY_BYTES)
            # Protected content must remain present
            self.assertIn("# 📡 Upstream Watch Status", trimmed)
            self.assertIn("## Upstream Sources", trimmed)
            self.assertIn("## Production Patches", trimmed)

    # 14. commit/rebase-only Midori change with identical normalized content remains NO_CHANGE
    def test_source_identity_presentation(self):
        from dataclasses import replace
        from v2.watch.cli import generate_markdown_summary
        from v2.watch.dashboard import render_source_identity
        state_path = REPO_ROOT / ".github/upstream-state.json"
        sources = json.loads(state_path.read_text())["sources"]
        report = make_clean_report()
        before = report.to_dict()
        issue = render_dashboard_body(report=report, repo_root=REPO_ROOT)
        summary = generate_markdown_summary(report, state_path)
        for result in report.results:
            info = sources[result.source_type][result.source_id]
            entry = render_source_identity(result, info)
            with self.subTest(source=result.source_id):
                self.assertIn(entry, issue)
                self.assertIn(entry, summary)
                self.assertNotIn("sha256:", entry)
                self.assertNotIn("**:**", entry)
                self.assertNotIn("``", entry)
                self.assertIn("`NO_CHANGE`", entry)
                repo = info["repository"].removesuffix(".git")
                separator = "/-/commit/" if "gitlab.com" in repo else "/commit/"
                self.assertIn(f"]({repo})", entry)
                self.assertIn(f"- Tracking ref: `{info['ref']}`", entry)
                self.assertIn(f"- Accepted commit: [`{result.old_identity[:12]}`]({repo}{separator}{result.old_identity})", entry)
                drift = replace(result, new_identity="f" * 40, classification=WatchClassification.SEMANTIC_DRIFT)
                changed = render_source_identity(drift, info)
                self.assertIn(f"- Discovered commit: [`{'f' * 12}`]({repo}{separator}{'f' * 40})", changed)
                self.assertIn("`SEMANTIC_DRIFT`", changed)
        for body in (issue, summary):
            self.assertNotIn("Old Content Hash", body)
            self.assertNotIn("New Content Hash", body)
            self.assertNotIn("normalized", body)
        self.assertEqual(report.to_dict(), before)

    # 15. rendered body stays below 30 KiB

    # 16. deterministic rendering for identical state

    # 17. dashboard failure does not modify production state
    def test_17_dashboard_failure_does_not_modify_production_state(self):
        protected = list((REPO_ROOT / "patches").rglob("*")) + [REPO_ROOT / ".github/upstream-state.json"]
        before = {p: p.read_bytes() for p in protected if p.is_file()}
        # 1. Verify manifest passes before
        ok_before, errs_before = verify_patch_manifest(REPO_ROOT)
        self.assertTrue(ok_before, f"Manifest verification failed before test: {errs_before}")

        # 2. Simulate dashboard exception
        report = make_clean_report()
        with patch("v2.watch.dashboard.find_dashboard_issues", side_effect=RuntimeError("Simulated gh failure")):
            with self.assertRaises(RuntimeError):
                sync_dashboard_issue(report=report, repo="yapixel/xxksu_susfs_patch", repo_root=REPO_ROOT)

        # 3. Verify manifest and production patches are still 100% untouched and passing
        ok_after, errs_after = verify_patch_manifest(REPO_ROOT)
        self.assertTrue(ok_after, f"Manifest verification failed after simulated error: {errs_after}")
        self.assertEqual({p: p.read_bytes() for p in before}, before)

    # 18. transient SOURCE_IDENTITY_ERROR never persisted to Recent Events
    def test_18_transient_source_identity_error_never_persisted_to_recent_events(self):
        err_res = SourceResult(
            source_id="susfs_sultan",
            source_type="authoritative",
            classification=WatchClassification.SOURCE_IDENTITY_ERROR,
            old_identity="c254cf2dcdff",
            new_identity="UNKNOWN",
            old_content_hash="h_old",
            new_content_hash="UNKNOWN",
            details="Command git ls-remote timed out after 30 seconds",
        )
        report = WatchReport(results=(err_res,), timestamp="2026-09-24T22:00:00Z")
        # 1. extract_transition_events must ignore transient SOURCE_IDENTITY_ERROR
        events = extract_transition_events(report, "2026-09-24")
        self.assertEqual(events, [], "Transient SOURCE_IDENTITY_ERROR must not produce a persistent Recent Event")

        # 2. combine_recent_events must strip any existing spurious SOURCE_IDENTITY_ERROR event
        spurious_events = [
            {"timestamp": "2026-09-24", "source_id": "susfs_sultan", "text": "Drift detected: SOURCE_IDENTITY_ERROR (old: `c254cf2d`, new: `UNKNOWN`)"},
            {"timestamp": "2026-09-24", "source_id": "backslashxx_kernelsu", "text": "Promoted authoritative bb0be929 pin and regenerated Patch 11 (resolved Issue #4)"},
        ]
        combined = combine_recent_events(spurious_events, [])
        texts = [e["text"] for e in combined]
        self.assertFalse(any("SOURCE_IDENTITY_ERROR" in t for t in texts))
        self.assertTrue(any("resolved Issue #4" in t for t in texts))

    # 20. reference parity retired from dashboard
    def test_20_reference_parity_retired_from_dashboard(self):
        report = make_clean_report()
        body = render_dashboard_body(report=report, repo_root=REPO_ROOT)
        self.assertNotIn("## Reference Parity", body)
        self.assertNotIn("midori", body.lower())
        paths = list((REPO_ROOT / "patches").rglob("*.patch")) + [REPO_ROOT / "patches/manifest.json"]
        before = {p: p.read_bytes() for p in paths}
        render_dashboard_body(report=report, repo_root=REPO_ROOT)
        self.assertEqual({p: p.read_bytes() for p in paths}, before)

    def test_runtime_state_rendering_order_events_and_status_independence(self):
        from dataclasses import replace
        from v2.watch.dashboard import load_runtime_validation
        state = load_runtime_validation(REPO_ROOT)
        report = make_clean_report()
        report = replace(report, results=(replace(report.results[0],
                         classification=WatchClassification.SAFE_REGEN_CANDIDATE),))
        old = [{"timestamp": "2026-09-27", "source_id": "patch51-validation",
                "text": "Sultan full build PASS (boot/runtime unreported)"}]
        body = render_dashboard_body(report, repo_root=REPO_ROOT, recent_events=old)
        section = body.split("## Runtime Validation", 1)[1].split("## Open Escalations", 1)[0]
        self.assertLess(body.index("## Production Patches"), body.index("## Runtime Validation"))
        self.assertIn("| Target | Mode | Device | Status | Evidence |", section)
        for row in state["targets"]:
            for key in ("target", "mode", "device", "status", "susfs"):
                self.assertIn(row[key], section)
            for evidence in row["evidence"]:
                self.assertIn(evidence, section)
        self.assertIn("unrelated vendor userspace", section)
        self.assertIn("not provable from runtime evidence alone", section)
        self.assertNotIn("boot/runtime unreported", body)
        self.assertEqual(calculate_overall_status(report), OverallStatus.UPDATE_AVAILABLE)
        self.assertIn("**Overall Status:** " + OverallStatus.UPDATE_AVAILABLE.value, body)
        reversed_state = dict(state, targets=list(reversed(state["targets"])),
                              recent_events=list(reversed(state["recent_events"])))
        with patch("v2.watch.dashboard.load_runtime_validation", return_value=reversed_state):
            self.assertEqual(render_dashboard_body(report, repo_root=REPO_ROOT, recent_events=old), body)
        events = parse_dashboard_events(body)
        self.assertEqual(len(events), len(state["recent_events"]))
        self.assertEqual(render_dashboard_body(report, repo_root=REPO_ROOT, recent_events=events), body)
        with patch("v2.watch.dashboard.load_runtime_validation", return_value={"targets": [], "recent_events": []}):
            missing = render_dashboard_body(report, repo_root=REPO_ROOT)
        self.assertIn("No runtime validation recorded", missing)
        self.assertIn("**Overall Status:** " + OverallStatus.UPDATE_AVAILABLE.value, missing)

    def test_runtime_historical_followups_preserve_binding_and_events(self):
        from dataclasses import replace
        from v2.watch.dashboard import load_runtime_validation
        live_state = load_runtime_validation(REPO_ROOT)
        followup_events = [
            {
                "timestamp": "2026-09-27",
                "source_id": "susfs_sultan",
                "text": "REAL_BUILD_COMPILE_DEFECT_CORRECTED: restored SUS_KSTAT fs/stat.c header/local declarations omitted by Patch 51 adaptation. ARM64 stat.o and target-backed compile regression pass; production run 36313866775 and clean-room 36313946809 pass. Full device kernel rebuild/boot pending user. Subsequent Sultan runtime validation completed on 2026-09-28 (Pixel 7 Pro/cheetah, manual hooks; healthy with warnings).",
                "replaces_text": "REAL_BUILD_COMPILE_DEFECT_CORRECTED: restored SUS_KSTAT fs/stat.c header/local declarations omitted by Patch 51 adaptation. ARM64 stat.o and target-backed compile regression pass; production run 36313866775 and clean-room 36313946809 pass. Full device kernel rebuild/boot pending user.",
            },
            {
                "timestamp": "2026-09-27",
                "source_id": "susfs_sultan",
                "text": "REAL_BUILD_LINK_DEFECT_CORRECTED: restored required SuSFS mount-helper definitions discarded by Patch 50-to-51 CONFIG-only hunk filtering. Real ARM64 object/link regression and mutations pass; production 36317132871 and clean-room 36317521764 pass. Full user vmlinux/boot and GOT/PLT/ID-map diagnostics await rebuild. Subsequent Sultan runtime validation completed on 2026-09-28 (Pixel 7 Pro/cheetah, manual hooks; healthy with warnings).",
                "replaces_text": "REAL_BUILD_LINK_DEFECT_CORRECTED: restored required SuSFS mount-helper definitions discarded by Patch 50-to-51 CONFIG-only hunk filtering. Real ARM64 object/link regression and mutations pass; production 36317132871 and clean-room 36317521764 pass. Full user vmlinux/boot and GOT/PLT/ID-map diagnostics await rebuild.",
            },
        ]
        state = dict(live_state, recent_events=followup_events)
        corrected = [e for e in state["recent_events"] if "replaces_text" in e]
        self.assertEqual(len(corrected), 2)
        originals = [dict(e, text=e["replaces_text"]) for e in corrected]
        # Another event from the same source/day must not disappear.
        unrelated = {"timestamp": "2026-09-27", "source_id": "susfs_sultan", "text": "Other historical event"}
        report = make_clean_report()
        report = replace(report, results=(replace(report.results[0],
                         classification=WatchClassification.SAFE_REGEN_CANDIDATE),))
        with patch("v2.watch.dashboard.load_runtime_validation", return_value=state):
            body = render_dashboard_body(report, repo_root=REPO_ROOT, recent_events=originals + [unrelated])
            events = parse_dashboard_events(body)
            for event in corrected:
                self.assertEqual(event["timestamp"], "2026-09-27")
                self.assertTrue(event["text"].startswith(event["replaces_text"] + " "))
                self.assertIn("Subsequent Sultan runtime validation completed on 2026-09-28", event["text"])
                self.assertEqual(sum(e["text"] == event["text"] for e in events), 1)
                self.assertFalse(any(e["text"] == event["replaces_text"] for e in events))
            self.assertIn(unrelated, events)
            self.assertEqual(body, render_dashboard_body(report, repo_root=REPO_ROOT, recent_events=events))
        production = body.split("## Production Patches", 1)[1].split("## Reference Parity", 1)[0]
        runtime = body.split("## Runtime Validation", 1)[1].split("## Open Escalations", 1)[0]
        self.assertIn("Pixel 8 / 8 Pro (Shiba/Husky)", production)
        self.assertIn("Pixel 7 Pro (cheetah)", runtime)
        self.assertIn("Pixel 7 Pro (Cheetah)", production)
        self.assertIn("Maintainer-confirmed Cheetah support", runtime)
        self.assertIn("**Overall Status:** " + OverallStatus.UPDATE_AVAILABLE.value, body)
        self.assertLessEqual(len(events), MAX_RECENT_EVENTS)

    def test_runtime_state_missing_and_malformed(self):
        import copy
        import tempfile
        from v2.watch.dashboard import load_runtime_validation
        valid = json.loads((REPO_ROOT / ".github/runtime-validation.json").read_text())
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(load_runtime_validation(root), {"targets": [], "recent_events": []})
            path = root / ".github/runtime-validation.json"
            path.parent.mkdir()
            invalid = ["{", "[]", json.dumps(dict(valid, schema="wrong")),
                       json.dumps(dict(valid, targets={}))]
            for key, value in (("mode", "unknown"), ("evidence", []), ("status", "")):
                changed = copy.deepcopy(valid)
                changed["targets"][0][key] = value
                invalid.append(json.dumps(changed))
            changed = copy.deepcopy(valid)
            changed["recent_events"][-1]["replaces_text"] = ""
            invalid.append(json.dumps(changed))
            invalid.append(json.dumps(dict(valid, targets=valid["targets"] * 2)))
            invalid.append(json.dumps(dict(valid, recent_events=[{"timestamp": "invalid"}])))
            for raw in invalid:
                with self.subTest(raw=raw[:80]):
                    path.write_text(raw)
                    with self.assertRaises(ValueError):
                        load_runtime_validation(root)
                    with self.assertRaises(ValueError):
                        render_dashboard_body(make_clean_report(), repo_root=root)

    # 21. sync_dashboard_issue supports extra_events
    @patch("v2.watch.dashboard.find_dashboard_issues")
    @patch("v2.watch.dashboard.update_dashboard_issue", return_value="https://github.com/yapixel/xxksu_susfs_patch/issues/5")
    @patch("v2.watch.dashboard.fetch_open_escalations", return_value=[])
    def test_21_sync_dashboard_issue_supports_extra_events(self, mock_esc, mock_update, mock_find):
        mock_find.return_value = [{
            "number": 5,
            "title": "📡 Upstream Watch Status",
            "body": "## Recent Events\n- **2026-09-24**: `watch` — test\n<!-- dashboard-events: [{\"timestamp\": \"2026-09-24\", \"source_id\": \"watch\", \"text\": \"test\"}] -->",
        }]
        report = make_clean_report()
        policy_event = {
            "timestamp": "2099-01-01",
            "source_id": "backslashxx_kernelsu",
            "text": "Reconciled Patch 11 policy: retired legacy try_umount and obsolete KSU_MARK_GET override (SHA: a0419c3a)",
        }
        url, created = sync_dashboard_issue(
            report=report,
            repo="yapixel/xxksu_susfs_patch",
            repo_root=REPO_ROOT,
            extra_events=[policy_event],
        )
        self.assertFalse(created)
        self.assertEqual(url, "https://github.com/yapixel/xxksu_susfs_patch/issues/5")
        mock_update.assert_called_once()
        updated_body = mock_update.call_args[0][2]
        self.assertIn("Reconciled Patch 11 policy", updated_body)

    # 22. Strict reverse chronological ordering invariant for Recent Events
    def test_22_recent_events_strict_reverse_chronological_invariant(self):
        from v2.watch.dashboard import event_sort_key
        import re

        # 1. combine_recent_events sorts scrambled inputs strictly descending
        scrambled_existing = [
            {"timestamp": "2026-05-10", "source_id": "src_may", "text": "May event"},
            {"timestamp": "2026-01-01", "source_id": "src_jan", "text": "Jan event"},
            {"timestamp": "2026-09-20", "source_id": "src_sep", "text": "Sep event"},
        ]
        scrambled_new = [
            {"timestamp": "2026-11-03", "source_id": "src_nov", "text": "Nov event"},
            {"timestamp": "2026-07-15", "source_id": "src_jul", "text": "Jul event"},
        ]
        combined = combine_recent_events(scrambled_existing, scrambled_new)
        combined_ts = [e["timestamp"] for e in combined]
        self.assertEqual(combined_ts, sorted(combined_ts, reverse=True))
        self.assertEqual(combined[0]["timestamp"], "2026-11-03")
        self.assertEqual(combined[-1]["timestamp"], "2026-01-01")

        # 2. render_dashboard_body guarantees newest dynamic event is at position 0
        report = make_clean_report()
        newer_event = {"timestamp": "2099-12-01", "source_id": "future_src", "text": "Future release"}
        older_event = {"timestamp": "2026-08-01", "source_id": "past_src", "text": "Past release"}
        body = render_dashboard_body(report=report, repo_root=REPO_ROOT, recent_events=[older_event, newer_event])

        # Verify parsed events
        parsed = parse_dashboard_events(body)
        self.assertGreaterEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["timestamp"], "2099-12-01")
        parsed_ts = [e["timestamp"] for e in parsed]
        self.assertEqual(parsed_ts, sorted(parsed_ts, reverse=True))

        # 3. Directly verify the raw markdown lines under ## Recent Events
        events_section = body.split("## Recent Events", 1)[1].split("## Quick Links", 1)[0]
        md_dates = re.findall(r"-\s+\*\*(\d{4}-\d{2}-\d{2})\*\*:", events_section)
        self.assertTrue(len(md_dates) >= 3)
        self.assertEqual(md_dates, sorted(md_dates, reverse=True))

        # 4. Invariant: arbitrary permuted input produces deterministic descending output
        import itertools
        test_events = [
            {"timestamp": "2026-11-03", "source_id": "src_3", "text": "E3"},
            {"timestamp": "2026-11-02", "source_id": "src_2", "text": "E2"},
            {"timestamp": "2026-11-01", "source_id": "src_1", "text": "E1"},
        ]
        reference_order = [e["timestamp"] for e in sorted(test_events, key=event_sort_key)]
        for perm in itertools.permutations(test_events):
            res = combine_recent_events([], list(perm))
            self.assertEqual([e["timestamp"] for e in res], reference_order)

    def test_get_git_revision_prefers_git_head_over_env(self):
        from v2.watch.dashboard import get_git_revision
        with patch.dict(os.environ, {"GITHUB_SHA": "old1234567890", "GITHUB_REF_NAME": "old_branch"}):
            rev, branch = get_git_revision(REPO_ROOT)
            # Should prefer the actual git repo's HEAD over GITHUB_SHA
            self.assertNotEqual(rev, "old1234")

    def test_get_git_revision_falls_back_to_env(self):
        from v2.watch.dashboard import get_git_revision
        with patch("v2.watch.dashboard.subprocess.run", side_effect=Exception("no git")):
            with patch.dict(os.environ, {"GITHUB_SHA": "abc1234567890", "GITHUB_REF_NAME": "test_ref"}):
                rev, branch = get_git_revision(Path("/nonexistent"))
                self.assertEqual(rev, "abc1234")
                self.assertEqual(branch, "test_ref")


class DashboardHeartbeatTests(unittest.TestCase):
    """P4: last_watch_at heartbeat rendering/parsing and accepted warnings."""

    def test_render_includes_last_watch_at_at_top(self):
        body = render_dashboard_body(report=make_clean_report(), repo_root=REPO_ROOT)
        self.assertIn("- **last_watch_at:** `2026-09-24T22:00:00Z`", body)
        # Heartbeat sits in the header, before the source list.
        self.assertLess(body.index("last_watch_at"), body.index("## Upstream Sources"))

    def test_parse_and_staleness(self):
        from datetime import datetime, timezone
        from v2.watch.dashboard import is_heartbeat_stale, parse_last_watch_at
        body = render_dashboard_body(report=make_clean_report(), repo_root=REPO_ROOT)
        parsed = parse_last_watch_at(body)
        self.assertEqual(parsed, datetime(2026, 9, 24, 22, 0, tzinfo=timezone.utc))
        self.assertFalse(is_heartbeat_stale(
            body, now=datetime(2026, 9, 26, 9, 0, tzinfo=timezone.utc)))  # 35h
        self.assertTrue(is_heartbeat_stale(
            body, now=datetime(2026, 9, 26, 11, 0, tzinfo=timezone.utc)))  # 37h
        # Legacy dashboard body (pre-rename) still parses.
        legacy = "- **Last Evaluated:** `2026-09-24T22:00:00+00:00`\n"
        self.assertEqual(parse_last_watch_at(legacy), parsed)
        # Missing/unparseable heartbeat is stale, never silently healthy.
        self.assertIsNone(parse_last_watch_at("no heartbeat here"))
        self.assertTrue(is_heartbeat_stale("no heartbeat here"))
        self.assertTrue(is_heartbeat_stale("- **last_watch_at:** `not-a-time`"))

    def test_accepted_warnings_render_and_require_action(self):
        clean = make_clean_report()
        report = WatchReport(
            results=clean.results, timestamp=clean.timestamp,
            accepted_warnings=("susfs_gki: accepted commit abc is not reachable",))
        self.assertTrue(report.has_failures)
        self.assertEqual(calculate_overall_status(report), OverallStatus.ACTION_REQUIRED)
        body = render_dashboard_body(report=report, repo_root=REPO_ROOT)
        self.assertIn("## ⚠️ Accepted Commit Reachability", body)
        self.assertIn("susfs_gki: accepted commit abc is not reachable", body)
        self.assertIn("🔴 ACTION REQUIRED", body)


if __name__ == "__main__":
    unittest.main()
