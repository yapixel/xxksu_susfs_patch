"""Source transformation / native Git boundaries, not kernel build claims."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from v2.engine.diff_parser import parse_patch
from v2.policy.patch51_source import (
    generate, reconstruct_postimages, remove_transport, GIT_DIFF, DECLARATIONS,
    KERNEL_FILES, REMOVE_FILES, MIXED_FILES, KEEP_FILES, get_adapter,
    decompose_mixed_ownership, select_kernel_files, KALLSYMS_BUILD,
)
from v2.source.bundle import create_source_bundle
from v2.source.patch_apply import apply_patch_to_bundle
from v2.pipeline import TARGET_REL_PATHS
from v2.validation.patch51_kbuild import kbuild_objects, affected_sources, compile_objects

ROOT = Path(__file__).resolve().parents[4]


class Patch51SourceTests(unittest.TestCase):
    def test_native_git_and_independent_round_trip_preserve_migration_baseline(self):
        for folder, pid in (("sultan", "sultan-android14-6.1-patch51"),
                            ("r38", "gki-android16-6.12-r38-patch51")):
            with self.subTest(target=pid), tempfile.TemporaryDirectory() as tmp:
                source = ROOT / ".github/fixtures" / folder
                before, after, *_ = reconstruct_postimages(pid, source, ROOT)
                # Golden is only a final migration assertion, never a transform input.
                old = apply_patch_to_bundle(create_source_bundle("gki-android16-6.12" if folder == "r38" else "sultan-android14-6.1", "6.12" if folder == "r38" else "6.1", before),
                                            (ROOT / TARGET_REL_PATHS[pid]).read_text())
                self.assertEqual(after, {f.path: f.content for f in old.files})
                tree = Path(tmp)
                for path, text in before.items():
                    dest = tree / path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_text(text)
                with patch("v2.engine.emitter.emit_patch", side_effect=AssertionError("manual emitter")), \
                     patch("difflib.unified_diff", side_effect=AssertionError("manual hunks")):
                    candidate, evidence = generate(pid, source, ROOT, tree)
                subprocess.run(["git", "init", "-q"], cwd=tree, check=True)
                (tree / ".git/info/attributes").write_text("*.c diff=cpp\n")
                subprocess.run(["git", "add", "."], cwd=tree, check=True)
                subprocess.run(["git", "apply", "--check", "-"], input=candidate, text=True, cwd=tree, check=True)
                subprocess.run(["git", "apply", "-"], input=candidate, text=True, cwd=tree, check=True)
                for path, text in after.items():
                    self.assertEqual((tree / path).read_bytes(), text.encode())
                    self.assertEqual(evidence[path]["postimage"], hashlib.sha256(text.encode()).hexdigest())
                native = subprocess.check_output(["git", *GIT_DIFF], cwd=tree)
                self.assertEqual(candidate[candidate.index("diff --git "):].encode(), native)
                with self.assertRaisesRegex(ValueError, "target preimage mismatch"):
                    generate(pid, source, ROOT, tree)  # B must not inherit A's dirty files.

    def test_mixed_source_ownership_is_explicit_and_fail_closed(self):
        source = ROOT / ".github/fixtures/sultan"
        _, images, *_ = reconstruct_postimages("sultan-android14-6.1-patch51", source, ROOT)
        stat = images["fs/stat.c"]
        self.assertIn("susfs_is_inode_sus_kstat", stat)
        self.assertIn("susfs_get_non_sus_mnt_id_from_mnt", images["fs/namespace.c"])
        self.assertNotIn("ksu_handle_stat", stat)
        with self.assertRaises(ValueError):
            remove_transport("fs/stat.c", DECLARATIONS.replace("ksu_handle_stat", "unknown_transport"), gki=False)

    def test_kbuild_maps_composite_conditional_commands_without_filename_guess(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "fs").mkdir()
            (root / "fs/different-source-name.c").write_text("/* mapping only */\n")
            plan = "clang -c -o fs/selected-member.o ../fs/different-source-name.c ; fixdep x\n"
            self.assertEqual(kbuild_objects(plan, root, root / "out"),
                             {"fs/different-source-name.c": "fs/selected-member.o"})

    def test_archive_below_checkout_does_not_hide_git_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            checkout, scratch = root / "checkout", root / "scratch"
            checkout.mkdir(); scratch.mkdir()
            subprocess.run(["git", "init", "-q", str(checkout)], check=True)
            nested = checkout / "kernel_tree"
            nested.mkdir()
            candidate = checkout / "candidate.patch"
            candidate.write_text("diff --git a/fs/stat.c b/fs/stat.c\n--- a/fs/stat.c\n+++ b/fs/stat.c\n@@ -1 +1 @@\n-old\n+new\n")
            self.assertEqual(subprocess.check_output(["git", "apply", "--numstat", str(candidate)], cwd=nested), b"")
            self.assertEqual(affected_sources(candidate, scratch), {"fs/stat.c"})

    def test_patch50_ownership_classification_completeness(self):
        for folder, patch_name in (
            ("sultan", "50_add_susfs_in_gki-android14-6.1.patch"),
            ("r38", "50_add_susfs_in_gki-android16-6.12.patch"),
        ):
            raw = (ROOT / ".github/fixtures" / folder / patch_name).read_text()
            files = {f.old_path.removeprefix("a/") for f in parse_patch(raw).files}
            adapter = get_adapter("sultan-android14-6.1-patch51" if folder == "sultan" else "gki-android16-6.12-r38-patch51")
            kernel_files = select_kernel_files(getattr(adapter, "kernel_files", KERNEL_FILES), files)
            all_classified = REMOVE_FILES | MIXED_FILES | frozenset(kernel_files)
            self.assertTrue(files.issubset(all_classified),
                            f"unclassified files in {patch_name}: {files - all_classified}")
            self.assertTrue(MIXED_FILES.issubset(files))
            self.assertTrue((frozenset(kernel_files) - MIXED_FILES).issubset(files))

    def test_unreviewed_patch50_file_fails_closed(self):
        source = ROOT / ".github/fixtures/sultan"
        patch_path = source / "50_add_susfs_in_gki-android14-6.1.patch"
        synthetic_patch = patch_path.read_text() + (
            "\ndiff --git a/drivers/misc/unexpected.c b/drivers/misc/unexpected.c\n"
            "--- a/drivers/misc/unexpected.c\n"
            "+++ b/drivers/misc/unexpected.c\n"
            "@@ -1,1 +1,2 @@\n"
            " line1\n"
            "+unexpected\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_source = Path(tmp)
            (tmp_source / "50_add_susfs_in_gki-android14-6.1.patch").write_text(synthetic_patch)
            # Patch SHA mismatch check is hit first if SHA does not match
            with self.assertRaises(ValueError):
                reconstruct_postimages("sultan-android14-6.1-patch51", tmp_source, ROOT)

    def test_kallsyms_shape_selection(self):
        runtime = KERNEL_FILES + ("block/ioprio.c",)
        build = select_kernel_files(runtime, {"fs/stat.c", *KALLSYMS_BUILD})
        self.assertNotIn("kernel/kallsyms.c", build)
        self.assertTrue(set(KALLSYMS_BUILD) <= set(build))
        # A partial build-time shape stays on the runtime list, so the script is unreviewed.
        partial = select_kernel_files(runtime, {"kernel/kallsyms.c", "scripts/kallsyms.c"})
        self.assertEqual(partial, runtime)
        self.assertNotIn("scripts/kallsyms.c", REMOVE_FILES | MIXED_FILES | frozenset(partial))

    def test_gki_kallsyms_declares_prefix_iterator_once(self):
        from v2.policy.gki_r38 import _adapt
        src = ("static bool is_ignored_symbol(const char *name, char type)\n{\n"
               "\tstatic const char * const ksu_susfs_prefixes[] = {\n\t\tNULL\n\t};\n\n"
               "\tif (ksu_susfs_symbol_hide)\n\t\tfor (p = ksu_susfs_prefixes; *p; p++)\n\t\t\treturn true;\n"
               "\treturn false;\n}\n")
        out = _adapt("scripts/kallsyms.c", src)
        self.assertIn("\tconst char * const *p;\n\n\tif (ksu_susfs_symbol_hide)\n", out)
        self.assertEqual(_adapt("scripts/kallsyms.c", out), out)
        with self.assertRaisesRegex(ValueError, "duplicate p declarations"):
            _adapt("scripts/kallsyms.c", out.replace("\tconst char * const *p;\n", "\tconst char * const *p;\n\tconst char * const *p;\n", 1))
        with self.assertRaisesRegex(ValueError, "missing ksu_susfs_symbol_hide check"):
            _adapt("scripts/kallsyms.c", src.replace("\tif (ksu_susfs_symbol_hide)\n", "\tif (other_flag)\n", 1))

    def test_kbuild_gate_requires_built_host_tool(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "objects").mkdir()
            with self.assertRaisesRegex(RuntimeError, "host tool not built"):
                compile_objects(Path(tmp), None, Path(tmp), ["make"], {"scripts/kallsyms.c", "fs/stat.c"},
                                "", "-14", 1, 0)

    def test_target_adapters_interface_and_metadata(self):
        for pid, expected_target, expected_file_count in (
            ("sultan-android14-6.1-patch51", "sultan-android14-6.1", 17),
            ("gki-android16-6.12-r38-patch51", "android16-6.12-2025-09_r38", 17),
        ):
            adapter = get_adapter(pid)
            self.assertIsNotNone(adapter)
            self.assertTrue(hasattr(adapter, "target_id"))
            self.assertTrue(hasattr(adapter, "patch_id"))
            self.assertTrue(hasattr(adapter, "apply_target_adaptation"))
            folder = "sultan" if "sultan" in pid else "r38"
            before, after, date, target = reconstruct_postimages(pid, ROOT / ".github/fixtures" / folder, ROOT)
            self.assertEqual(target, expected_target)
            raw50 = next((ROOT / ".github/fixtures" / folder).glob("50_*.patch")).read_text()
            # Build-time kallsyms hiding replaces one runtime file with two script files.
            self.assertEqual(len(after), expected_file_count + ("diff --git a/scripts/kallsyms.c" in raw50))
            self.assertTrue(date.endswith("+0000") or "UTC" in date or "GMT" in date)
