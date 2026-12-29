"""Every automatic listing check: the pass case, each failure, and the flag case."""
from __future__ import annotations

import copy
import json
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

from fakes import (SHA_A, SHA_B, SHA_C, FakeGitHub, archive_url, entry, index_text,
                   module_files, module_zip, repo_routes)
import check_submission
from check_submission import comment, review
from github_api import ApiError, TooLarge

OFFICIAL = {"id": "celerp-inventory", "name": "Inventory", "description": "Stock.",
            "tier": "official", "author": "Celerp", "license": "Proprietary"}
EXISTING = entry("beta-tools", name="Beta Tools", repo="https://github.com/beta/tools",
                 commit=SHA_B, author="Beta")
CHECK_RUNS = f"/repos/acme/widgets/commits/{SHA_A}/check-runs?per_page=100"


def files_for(*entries: dict) -> dict[str, str]:
    """index-v2.json in catalog order. A listing pull request changes nothing else."""
    rank = {"official": 0, "verified": 1, "community": 2}
    return {"index-v2.json": index_text(*sorted(entries, key=lambda e: (rank[e["tier"]], e["id"])))}


BASE = files_for(OFFICIAL, EXISTING)
NEW = entry()


def no_lint(folder):
    return []


class Case(unittest.TestCase):
    """A healthy submission of NEW by its owner; each test breaks one thing."""

    def setUp(self):
        self.gh = FakeGitHub(repo_routes(), {archive_url(): module_zip(module_files())})
        self.head = files_for(OFFICIAL, NEW, EXISTING)
        self.changed = ["index-v2.json"]
        self.author = "acme"
        self.association = "NONE"
        self.lint = no_lint

    def run_review(self):
        return review(base=BASE, head=self.head, changed=self.changed, author=self.author,
                      association=self.association, gh=self.gh, lint=self.lint)

    def assertFails(self, needle: str):
        result = self.run_review()
        self.assertEqual(result.status, "fail", result)
        self.assertTrue(any(needle in p for p in result.problems),
                        f"{needle!r} not in {result.problems}")
        return result

    def with_entry(self, *entries: dict):
        self.head = files_for(*entries)


class Passes(Case):
    def test_new_listing_passes(self):
        result = self.run_review()
        self.assertEqual((result.status, result.problems, result.flags), ("pass", [], []))
        self.assertEqual(result.entry_id, "acme-widgets")

    def test_update_by_same_owner_with_new_commit_passes(self):
        self.gh.routes.update(repo_routes(sha=SHA_C))
        self.gh.downloads[archive_url(sha=SHA_C)] = module_zip(module_files(), sha=SHA_C)
        base = files_for(OFFICIAL, NEW, EXISTING)
        head = files_for(OFFICIAL, dict(NEW, commit=SHA_C, description="Tracks widgets well."),
                         EXISTING)
        result = review(base=base, head=head, changed=self.changed, author="acme",
                        association="NONE", gh=self.gh, lint=no_lint)
        self.assertEqual(result.status, "pass", result)

    def test_owner_login_is_case_insensitive(self):
        self.author = "ACME"
        self.assertEqual(self.run_review().status, "pass")


class Maintainer(Case):
    def test_maintainer_pull_request_is_left_for_review(self):
        self.association = "OWNER"
        self.changed = ["index-v2.json", "scripts/validate_index.py"]
        result = self.run_review()
        self.assertEqual(result.status, "maintainer")

    def test_code_owner_is_left_for_review(self):
        result = review(base=BASE, head=self.head, changed=self.changed, author="Lead",
                        association="CONTRIBUTOR", gh=self.gh, lint=no_lint,
                        maintainers={"lead"})
        self.assertEqual(result.status, "maintainer")


class Scope(Case):
    def test_other_file_changed(self):
        self.changed = ["index-v2.json", "scripts/validate_index.py"]
        self.assertFails("scripts/validate_index.py")

    def test_index_not_changed(self):
        self.changed = ["README.md"]
        self.assertFails("index-v2.json")

    def test_listing_may_change_only_index_v2(self):
        self.changed = ["index-v2.json", "index.json"]
        result = self.assertFails("`index.json`")
        self.assertTrue(any("may change only index-v2.json" in p for p in result.problems),
                        result.problems)

    def test_change_to_index_json_alone_is_not_a_listing(self):
        self.changed = ["index.json"]
        result = self.assertFails("`index.json`")
        self.assertTrue(any("does not change index-v2.json" in p for p in result.problems),
                        result.problems)

    def test_readme_change_is_out_of_scope(self):
        # README.md is rebuilt from index-v2.json after the merge, so a listing leaves it alone.
        self.changed = ["index-v2.json", "README.md"]
        result = self.assertFails("README.md")
        self.assertTrue(any("after" in p and "merge" in p for p in result.problems),
                        result.problems)
        self.assertFalse(any("gen_readme" in p for p in result.problems), result.problems)

    def test_invalid_index(self):
        self.head = {"index-v2.json": index_text(
            OFFICIAL, {k: v for k, v in NEW.items() if k != "commit"}, EXISTING)}
        self.assertFails("commit")

    def test_two_entries_added(self):
        second = entry("acme-gadgets", name="Acme Gadgets")
        self.with_entry(OFFICIAL, second, NEW, EXISTING)
        self.assertFails("exactly one")

    def test_entry_removed(self):
        self.with_entry(OFFICIAL, NEW)
        self.assertFails("beta-tools")

    def test_edit_of_another_entry(self):
        self.with_entry(OFFICIAL, NEW, dict(EXISTING, description="Changed by someone else."))
        self.assertFails("exactly one")

    def test_update_of_another_owners_entry(self):
        self.gh.routes.update(repo_routes("beta", "tools", SHA_C))
        self.gh.downloads[archive_url("beta", "tools", SHA_C)] = module_zip(
            module_files("beta-tools", display="Beta Tools"), repo="tools", sha=SHA_C)
        self.with_entry(OFFICIAL, dict(EXISTING, commit=SHA_C))
        self.assertFails("beta")

    def test_update_moving_another_owners_entry_to_own_repo(self):
        self.gh.downloads[archive_url()] = module_zip(
            module_files("beta-tools", display="Beta Tools"))
        self.with_entry(OFFICIAL, dict(EXISTING, repo="https://github.com/acme/widgets",
                                       commit=SHA_A, author="Acme"))
        self.assertFails("listed by `beta`")

    def test_update_without_new_commit(self):
        base = files_for(OFFICIAL, NEW, EXISTING)
        head = files_for(OFFICIAL, dict(NEW, description="Tracks widgets well."), EXISTING)
        result = review(base=base, head=head, changed=self.changed, author="acme",
                        association="NONE", gh=self.gh, lint=no_lint)
        self.assertEqual(result.status, "fail")
        self.assertTrue(any("new commit" in p for p in result.problems), result.problems)

    def test_official_tier_attempt(self):
        self.with_entry(dict(NEW, tier="official"), OFFICIAL, EXISTING)
        self.assertFails("community")

    def test_verified_tier_attempt(self):
        self.with_entry(OFFICIAL, dict(NEW, tier="verified", sha256="d" * 64), EXISTING)
        self.assertFails("community")

    def test_edit_of_official_entry(self):
        self.with_entry(dict(OFFICIAL, description="Edited."), EXISTING)
        self.assertFails("community")


class Ownership(Case):
    def test_submitter_does_not_own_repo(self):
        self.author = "mallory"
        self.assertFails("acme")

    def test_non_github_repo(self):
        self.with_entry(OFFICIAL, dict(NEW, repo="https://gitlab.com/acme/widgets"), EXISTING)
        self.assertFails("GitHub")

    def test_repo_url_with_extra_path(self):
        self.with_entry(OFFICIAL, dict(NEW, repo="https://github.com/acme/widgets/tree/dev"),
                        EXISTING)
        self.assertFails("https://github.com/<owner>/<repository>")

    def test_author_must_be_the_repository_owner(self):
        self.with_entry(OFFICIAL, dict(NEW, author="Microsoft"), EXISTING)
        result = self.assertFails("Microsoft")
        self.assertTrue(any("acme" in p for p in result.problems), result.problems)

    def test_author_spoof_by_the_repository_owner_is_rejected(self):
        # The submitter owns the repository, so only the author field is wrong.
        self.with_entry(OFFICIAL, dict(NEW, author="Celerp Team"), EXISTING)
        self.assertFails("author")

    def test_author_matches_owner_in_any_case(self):
        self.with_entry(OFFICIAL, dict(NEW, author="ACME"), EXISTING)
        self.assertEqual(self.run_review().status, "pass")

    def test_repo_moved_or_renamed(self):
        self.gh.routes["/repos/acme/widgets"] = dict(
            self.gh.routes["/repos/acme/widgets"], full_name="other/widgets",
            owner={"login": "other"})
        self.assertFails("repo")


class Naming(Case):
    def rename(self, **over):
        self.gh.downloads[archive_url()] = module_zip(module_files(
            over.get("id", "acme-widgets"), display=over.get("name", "Acme Widgets")))
        self.with_entry(OFFICIAL, dict(NEW, **over), EXISTING)

    def test_reserved_prefix(self):
        self.rename(id="celerp-widgets")
        self.assertFails("celerp-")

    def test_name_mentions_celerp(self):
        self.rename(name="Celerp Widgets")
        self.assertFails("Celerp")

    def test_name_lookalike(self):
        self.rename(name="C3l-erp Widgets")
        self.assertFails("Celerp")

    def test_name_of_official_module(self):
        self.rename(name="Inventory")
        self.assertFails("Inventory")

    def test_id_of_official_module_without_prefix(self):
        self.rename(id="inventory")
        self.assertFails("inventory")

    def test_name_already_taken(self):
        self.rename(name="Beta  tools")
        self.assertFails("Beta Tools")

    def test_id_already_taken_names_the_id(self):
        self.with_entry(OFFICIAL, dict(NEW, name="Fleet"), dict(EXISTING, id="acmewidgets"))
        problems = check_submission._taken_name_problems(
            dict(NEW, name="Fleet"), {"modules": [dict(EXISTING, id="acmewidgets")]})
        self.assertEqual(len(problems), 1)
        self.assertIn("Choose another id", problems[0])

    def test_manifest_display_name_mentions_celerp(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(display="Celerp Widgets"))
        self.assertFails("Celerp")


    def test_celerp_written_with_lookalike_strokes(self):
        for name in ("CeIerp Payroll", "Ce|erp Pro", "C.e.l.e.r.p", "My Cel-ERP", "MyCe1erp"):
            with self.subTest(name=name):
                self.with_entry(OFFICIAL, dict(NEW, name=name), EXISTING)
                self.assertFails("Celerp")

    def test_names_that_only_run_into_erp_pass(self):
        for name in ("Excel ERP Import", "Parcel-ERP", "Finance | ERP", "Invoice I ERP",
                     "Finance! ERP"):
            with self.subTest(name=name):
                self.with_entry(OFFICIAL, dict(NEW, name=name), EXISTING)
                self.assertEqual(self.run_review().status, "pass")

    def test_names_in_other_scripts_are_compared_by_their_own_letters(self):
        for listed, name in (("\u5e93\u5b58", "\u85aa\u8d44"),
                             ("\u5e93\u5b58 A", "\u85aa\u8d44 A"),
                             ("\u092e\u0932", "\u092e\u093e\u0932")):
            with self.subTest(name=name):
                self.with_entry(OFFICIAL, dict(NEW, name=name), dict(EXISTING, name=listed))
                base = files_for(OFFICIAL, dict(EXISTING, name=listed))
                result = review(base=base, head=self.head, changed=self.changed, author="acme",
                                association="NONE", gh=self.gh, lint=no_lint)
                self.assertEqual((result.status, result.problems), ("flag", []))
                self.with_entry(OFFICIAL, dict(NEW, name=f"{listed}!"),
                                dict(EXISTING, name=listed))
                result = review(base=base, head=self.head, changed=self.changed, author="acme",
                                association="NONE", gh=self.gh, lint=no_lint)
                self.assertTrue(any("too close" in p for p in result.problems), result)


class EntryText(Case):
    def test_text_nobody_can_read_fails(self):
        for field in ("name", "description", "data_access", "network_calls", "license"):
            for text in (" ", "!!!", "\u2800", "\u200b", "\u202eenon"):
                with self.subTest(field=field, text=text):
                    self.with_entry(OFFICIAL, dict(NEW, **{field: text}), EXISTING)
                    self.assertFails(f"The entry's {field} is blank or cannot be read")

    def test_name_in_symbols_goes_to_review(self):
        base = dict(EXISTING, name="\U0001f527")
        for name in ("\U0001f4ca", "\u283a\u280a"):
            with self.subTest(name=name):
                self.with_entry(OFFICIAL, dict(NEW, name=name), base)
                result = review(base=files_for(OFFICIAL, base), head=self.head,
                                changed=self.changed, author="acme", association="NONE",
                                gh=self.gh, lint=no_lint)
                self.assertEqual((result.status, result.problems), ("flag", []))

    def test_text_in_any_language_passes(self):
        self.with_entry(OFFICIAL, dict(NEW, description="\u0645\u062e\u0632\u0648\u0646 \u5e93\u5b58",
                                       data_access="Donn\u00e9es \U0001f600"), EXISTING)
        self.assertEqual(self.run_review().status, "pass")


class CatalogText(Case):
    def test_field_written_twice(self):
        text = self.head["index-v2.json"]
        for old, new in (('"name": "Beta Tools"', '"name": "Other", "name": "Beta Tools"'),
                         ('"modules":', '"modules": [], "modules":')):
            with self.subTest(new=new):
                self.assertEqual(text.count(old), 1)
                self.head = {"index-v2.json": text.replace(old, new)}
                self.assertFails("written twice")

    def test_one_listing_cannot_fill_the_catalog(self):
        text = self.head["index-v2.json"]
        for pad, needle in ((" " * 2 * len(text), "blank space"),
                            ("\r\n" * len(text), "blank space"),
                            (" " * 600 * 1024, "larger than 512 KB")):
            with self.subTest(needle=needle):
                self.head = {"index-v2.json": text + pad}
                self.assertFails(needle)

    def test_blank_space_in_the_catalog_leaves_room_for_the_next_author(self):
        def padded(text):
            return text + " " * (2 * len(json.dumps(json.loads(text), indent=2)) - len(text))
        before = padded(BASE["index-v2.json"])
        self.assertEqual(check_submission.read_catalog(before), json.loads(before))
        added = self.head["index-v2.json"]
        added += " " * (len(before) - len(BASE["index-v2.json"]))
        result = review(base={"index-v2.json": before}, head={"index-v2.json": added},
                        changed=self.changed, author="acme", association="NONE", gh=self.gh,
                        lint=no_lint)
        self.assertEqual(result.status, "pass", result)

    def test_any_editors_formatting_passes(self):
        catalog = json.loads(self.head["index-v2.json"])
        for text in (json.dumps(catalog), json.dumps(catalog, indent=8),
                     json.dumps(catalog, indent="\t"),
                     json.dumps(catalog, indent=4).replace("\n", "\r\n")):
            with self.subTest(text=text[:20]):
                self.head = {"index-v2.json": text}
                self.assertEqual(self.run_review().status, "pass")

    def test_byte_order_mark_says_what_to_do(self):
        self.head = {"index-v2.json": "\ufeff" + self.head["index-v2.json"]}
        self.assertFails("byte order mark")

    def test_longest_entry_fits_in_one_listing(self):
        self.with_entry(OFFICIAL, dict(NEW, description="\U0001f600" * 299 + "a",
                                       data_access="\U0001f600" * 499 + "a",
                                       network_calls="None. " + "\U0001f600" * 494,
                                       tags=["\U0001f600" * 24] * 6,
                                       homepage="https://example.com/" + "a" * 280), EXISTING)
        self.assertEqual(self.run_review().status, "pass")

    def test_deep_nesting_says_what_to_do(self):
        self.head = {"index-v2.json": "[" * 200000 + "]" * 200000}
        self.assertFails("nested too deeply. Follow the form of the other entries")


class NonAsciiNames(Case):
    """Names outside ASCII are welcome, and a maintainer reviews them before listing."""

    def test_non_ascii_entry_name_goes_to_review(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(display="Acme Widgets"))
        self.with_entry(OFFICIAL, dict(NEW, name="Acme Wid\u0261ets"), EXISTING)
        result = self.run_review()
        self.assertEqual((result.status, result.problems), ("flag", []), result)
        self.assertTrue(any("name" in f for f in result.flags), result.flags)

    def test_non_ascii_manifest_display_name_goes_to_review(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(display="\u0410cme Widgets"))
        result = self.run_review()
        self.assertEqual((result.status, result.problems), ("flag", []), result)
        self.assertTrue(any("display_name" in f for f in result.flags), result.flags)

    def test_international_name_is_not_rejected(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(display="Gestion d'\u00e9quipement"))
        self.with_entry(OFFICIAL, dict(NEW, name="Gestion d'\u00e9quipement"), EXISTING)
        result = self.run_review()
        self.assertEqual(result.status, "flag", result)

    def test_non_ascii_name_with_a_problem_still_fails(self):
        self.with_entry(OFFICIAL, dict(NEW, name="Acme Wid\u0261ets", author="Other"), EXISTING)
        self.assertFails("author")


class RepoChecks(Case):
    def test_private_repo(self):
        self.gh.routes.update(repo_routes(private=True))
        self.assertFails("public")

    def test_repo_not_found(self):
        del self.gh.routes["/repos/acme/widgets"]
        self.assertFails("public")

    def test_commit_not_on_default_branch(self):
        self.gh.routes.update(repo_routes(compare="diverged"))
        self.assertFails("default branch")

    def test_commit_unknown(self):
        del self.gh.routes[f"/repos/acme/widgets/compare/main...{SHA_A}"]
        self.assertFails("default branch")

    def test_no_license(self):
        del self.gh.routes[f"/repos/acme/widgets/license?ref={SHA_A}"]
        self.assertFails("license")

    def test_license_differs_from_entry(self):
        self.gh.routes.update(repo_routes(spdx="Apache-2.0"))
        self.assertFails("Apache-2.0")

    def test_recognized_matching_license_passes(self):
        self.gh.routes.update(repo_routes(spdx="Apache-2.0"))
        self.gh.downloads[archive_url()] = module_zip(module_files(license="Apache-2.0"))
        self.with_entry(OFFICIAL, dict(NEW, license="Apache-2.0"), EXISTING)
        result = self.run_review()
        self.assertEqual((result.status, result.problems, result.flags), ("pass", [], []))

    def custom_license(self, spdx, license="Free to use, no resale"):
        self.gh.routes[f"/repos/acme/widgets/license?ref={SHA_A}"] = {"license": {"spdx_id": spdx}}
        self.gh.downloads[archive_url()] = module_zip(module_files(license=license))
        self.with_entry(OFFICIAL, dict(NEW, license=license), EXISTING)
        return self.run_review()

    def test_license_of_the_authors_own_passes(self):
        for spdx in ("NOASSERTION", None):
            with self.subTest(spdx=spdx):
                result = self.custom_license(spdx)
                self.assertEqual((result.status, result.problems, result.flags),
                                 ("pass", [], []))

    def test_blank_license_name_fails(self):
        for name in (" ", "\u200b", "\u2800", "\u3164", "\u115f", "...", "\u202eTIM", "\u2067TIM"):
            with self.subTest(name=name):
                result = self.custom_license("NOASSERTION", license=name)
                self.assertEqual(result.status, "fail", result)
                self.assertTrue(any("license is blank" in p for p in result.problems),
                                result.problems)

    def test_license_name_in_any_language_passes(self):
        for name in ("Licence propri\u00e9t\u00e9", "\u5c08\u6709\u6388\u6b0a", "\u0e2a\u0e34\u0e17\u0e18\u0e34\u0e4c",
                     "\u0645\u06cc\u200c\u0634\u0648\u062f"):
            with self.subTest(name=name):
                self.assertEqual(self.custom_license("NOASSERTION", license=name).status, "pass")

    def test_license_file_github_cannot_name_passes(self):
        self.gh.routes[f"/repos/acme/widgets/license?ref={SHA_A}"] = {"license": None}
        result = self.run_review()
        self.assertEqual((result.status, result.problems, result.flags), ("pass", [], []))

    def test_custom_license_that_differs_from_the_manifest_fails(self):
        self.gh.routes.update(repo_routes(spdx="NOASSERTION"))
        self.gh.downloads[archive_url()] = module_zip(module_files(license="Other terms"))
        self.with_entry(OFFICIAL, dict(NEW, license="Free to use, no resale"), EXISTING)
        self.assertFails("Other terms")

    def test_manifest_license_differs_from_entry(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(license="GPL-3.0"))
        self.assertFails("GPL-3.0")

    def test_api_error_fails_closed(self):
        self.gh.routes["/repos/acme/widgets"] = ApiError("503")
        result = self.assertFails("could not finish")
        self.assertTrue(any("Close and reopen" in p for p in result.problems), result.problems)
        self.assertFalse(any("push" in p.lower() for p in result.problems), result.problems)


class ModuleChecks(Case):
    """The module repository's own checks at the pinned commit are noted, never required."""

    def runs(self, *runs: tuple[str, str, str | None]):
        self.gh.routes[CHECK_RUNS] = {"check_runs": [
            {"name": n, "status": st, "conclusion": c} for n, st, c in runs]}

    def test_failed_check_is_noted_and_does_not_block(self):
        self.runs(("Structure", "completed", "success"), ("Module tests", "completed", "failure"))
        result = self.run_review()
        self.assertEqual(result.status, "pass", result)
        self.assertEqual(len(result.notes), 1, result.notes)
        self.assertIn("Module tests", result.notes[0])
        self.assertNotIn("Structure", result.notes[0])
        self.assertIn("Module tests", comment(result))

    def test_unfinished_check_is_noted(self):
        self.runs(("Module tests", "in_progress", None))
        result = self.run_review()
        self.assertEqual(result.status, "pass", result)
        self.assertIn("not finished", " ".join(result.notes))

    def test_note_is_kept_on_a_flagged_listing(self):
        self.runs(("Module tests", "completed", "failure"))
        self.gh.downloads[archive_url()] = module_zip(module_files(extra={
            "acme-widgets/acme_widgets/sync.py": "import socket\n"}))
        result = self.run_review()
        self.assertEqual(result.status, "flag", result)
        self.assertIn("Module tests", comment(result))

    def test_passing_checks_add_no_note(self):
        self.runs(("Module tests", "completed", "success"), ("Lint", "completed", "skipped"))
        result = self.run_review()
        self.assertEqual((result.status, result.notes), ("pass", []))

    def test_unreadable_checks_add_no_note(self):
        self.gh.routes[CHECK_RUNS] = ApiError("503")
        result = self.run_review()
        self.assertEqual((result.status, result.notes), ("pass", []))


class ArchiveChecks(Case):
    def test_archive_too_large(self):
        self.gh.downloads[archive_url()] = TooLarge("big")
        self.assertFails("50 MB")

    def test_unpacked_too_large(self):
        with mock.patch.object(check_submission, "MAX_UNPACKED_BYTES", 100):
            self.assertFails("200 MB")

    def test_module_folder_missing(self):
        files = module_files()
        files = {k.replace("acme-widgets/", "other/", 1): v for k, v in files.items()}
        self.gh.downloads[archive_url()] = module_zip(files)
        self.assertFails("acme-widgets")

    def test_module_at_repository_root(self):
        files = {k.replace("acme-widgets/", "", 1): v for k, v in module_files().items()}
        self.gh.downloads[archive_url()] = module_zip(files)
        self.assertEqual(self.run_review().status, "pass")

    def test_manifest_name_differs_from_id(self):
        files = module_files()
        files["acme-widgets/__init__.py"] = files["acme-widgets/__init__.py"].replace(
            '"name": "acme-widgets"', '"name": "acme-other"')
        self.gh.downloads[archive_url()] = module_zip(files)
        self.assertFails("acme-other")

    def test_symlink_in_module(self):
        self.gh.downloads[archive_url()] = module_zip(
            module_files(), symlinks=("acme-widgets/link",))
        self.assertFails("link")

    def test_lint_problems(self):
        self.lint = lambda folder: ["manifest has no ui_routes"]
        self.assertFails("manifest has no ui_routes")

    def test_lint_sees_folder_named_after_id(self):
        seen = []
        self.lint = lambda folder: seen.append(folder.name) or []
        self.run_review()
        self.assertEqual(seen, ["acme-widgets"])


class Flags(Case):
    def test_undeclared_network_call_is_flagged(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(extra={
            "acme-widgets/acme_widgets/sync.py": "import requests\n"}))
        result = self.run_review()
        self.assertEqual((result.status, result.problems), ("flag", []))
        self.assertTrue(any("acme_widgets/sync.py" in f and "network_calls" in f
                            for f in result.flags), result.flags)

    def test_declared_network_call_is_still_flagged(self):
        # network_calls is the author's disclosure; it never lets a network call pass.
        self.gh.downloads[archive_url()] = module_zip(module_files(extra={
            "acme-widgets/acme_widgets/sync.py": "import requests\n"}))
        self.with_entry(OFFICIAL, dict(NEW, network_calls="Sends orders to api.acme.example."),
                        EXISTING)
        result = self.run_review()
        self.assertEqual((result.status, result.problems), ("flag", []))
        self.assertTrue(any("acme_widgets/sync.py" in f for f in result.flags), result.flags)
        self.assertFalse(any("network_calls" in f for f in result.flags), result.flags)

    def test_browser_fetch_built_in_python_is_flagged(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(extra={
            "acme-widgets/acme_widgets/page.py":
                "from fasthtml.common import Script\n"
                "def page(u):\n    return Script(f\"fetch('//' + {u})\")\n"}))
        result = self.run_review()
        self.assertEqual((result.status, result.problems), ("flag", []))
        self.assertTrue(any("acme_widgets/page.py" in f for f in result.flags), result.flags)

    def test_process_spawn_is_flagged_even_with_network_declared(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(extra={
            "acme-widgets/acme_widgets/run.py": "import subprocess\n"}))
        self.with_entry(OFFICIAL, dict(NEW, network_calls="Calls api.acme.example."), EXISTING)
        self.assertEqual(self.run_review().status, "flag")

    def test_failures_win_over_flags(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(license="GPL-3.0", extra={
            "acme-widgets/acme_widgets/run.py": "import subprocess\n"}))
        self.assertEqual(self.run_review().status, "fail")


class Comments(Case):
    def test_fail_comment_says_what_to_change(self):
        self.author = "mallory"
        text = comment(self.run_review())
        self.assertIn("changes needed", text.lower())
        self.assertIn("`commit` in this pull request's index-v2.json", text)
        self.assertNotIn("push", text.lower())
        self.assertNotIn("\u2014", text)

    def test_flag_comment_never_asks_for_a_push(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(extra={
            "acme-widgets/acme_widgets/sync.py": "import socket\n"}))
        self.assertNotIn("push", comment(self.run_review()).lower())

    def test_flag_comment_lists_findings(self):
        self.gh.downloads[archive_url()] = module_zip(module_files(extra={
            "acme-widgets/acme_widgets/sync.py": "\nimport socket\n"}))
        text = comment(self.run_review())
        self.assertIn("acme_widgets/sync.py", text)
        self.assertIn("line 2", text)
        self.assertIn("maintainer", text.lower())

    def test_pass_comment(self):
        self.assertIn("passed", comment(self.run_review()).lower())

    def test_untrusted_text_cannot_mention_people(self):
        self.lint = lambda folder: ["bad thing @someone"]
        self.assertNotIn("@someone", comment(self.run_review()))


class SameModuleAsTheApp(Case):
    """The check reads the module folder Celerp's importer installs."""

    def with_root_manifest(self):
        files = module_files()
        files["__init__.py"] = (b"# -*- coding: latin-1 -*-\n# \xe9\n"
                                + files["acme-widgets/__init__.py"].encode())
        self.gh.downloads[archive_url()] = module_zip(files)
        return files

    def test_root_manifest_not_strict_utf8_is_the_module(self):
        located = check_submission._module_files(module_zip(self.with_root_manifest()),
                                                 "acme-widgets")
        self.assertIn("__init__.py", located)
        self.assertIn("acme-widgets/__init__.py", located)

    def test_root_manifest_not_strict_utf8_does_not_pass(self):
        self.with_root_manifest()
        self.assertNotEqual(self.run_review().status, "pass")

    def test_lint_text_stays_on_one_line(self):
        self.lint = lambda folder: ["x.py\n## Listing check: passed"]
        result = self.assertFails("Template lint: x.py ## Listing check: passed")
        self.assertTrue(all("\n" not in p for p in result.problems), result.problems)


def git(cwd, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
                           "-c", "init.defaultBranch=main", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


class PullRequestReadAsData(unittest.TestCase):
    """The check runs on the default branch and reads the pull request with git show."""

    def setUp(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        up = tmp / "upstream"
        up.mkdir()
        git(up, "init", "-q")
        (up / ".github").mkdir()
        (up / ".github/CODEOWNERS").write_text("* @keeper\n")
        (up / "index-v2.json").write_text("base\n")
        git(up, "add", "-A")
        git(up, "commit", "-qm", "base")
        self.base = git(up, "rev-parse", "HEAD")
        git(up, "checkout", "-qb", "listing")
        (up / "index-v2.json").write_text("head\n")
        git(up, "commit", "-qam", "listing")
        self.head = git(up, "rev-parse", "HEAD")
        git(up, "checkout", "-q", "main")
        (up / "other.txt").write_text("x\n")
        git(up, "add", "-A")
        git(up, "commit", "-qm", "main moves on")
        self.main = git(up, "rev-parse", "HEAD")
        git(up, "merge", "-q", "--no-ff", "-m", "merge", "listing")
        git(up, "update-ref", "refs/pull/7/merge", "HEAD")
        git(up, "reset", "-q", "--hard", self.main)
        git(up, "checkout", "-qb", "elsewhere", self.base)
        git(up, "commit", "-q", "--allow-empty", "-m", "not on main")
        git(up, "merge", "-q", "--no-ff", "-m", "merge", "listing")
        git(up, "update-ref", "refs/pull/8/merge", "HEAD")
        git(up, "checkout", "-q", "-f", "main")
        self.up = up
        self.work = tmp / "work"
        git(tmp, "clone", "-q", str(up), str(self.work))
        self.enterContext(mock.patch.object(check_submission, "ROOT", self.work))

    def merge_onto_main(self, number: int, change) -> str:
        """Commit `change(upstream)` on a branch from the base, merge it onto upstream main
        as refs/pull/N/merge, and return the head sha."""
        git(self.up, "checkout", "-qb", f"pr{number}", self.base)
        change(self.up)
        git(self.up, "add", "-A")
        git(self.up, "commit", "-qm", "listing")
        head = git(self.up, "rev-parse", "HEAD")
        git(self.up, "checkout", "-q", "--detach", "main")
        git(self.up, "merge", "-q", "--no-ff", "-m", "merge", head)
        git(self.up, "update-ref", f"refs/pull/{number}/merge", "HEAD")
        git(self.up, "checkout", "-q", "-f", "main")
        return head

    def test_reads_github_merge_without_touching_the_checkout(self):
        base_sha, changed, base, head, owners = check_submission.pull_request_data(7, self.head)
        self.assertEqual(base_sha, self.main)
        self.assertEqual(changed, ["index-v2.json"])
        self.assertEqual(base["index-v2.json"], "base\n")
        self.assertEqual(head["index-v2.json"], "head\n")
        self.assertEqual(owners, {"keeper"})
        self.assertEqual(git(self.work, "rev-parse", "HEAD"), self.main)
        self.assertEqual(git(self.work, "status", "--porcelain"), "")
        self.assertEqual((self.work / "index-v2.json").read_text(), "base\n")

    def test_merge_of_another_head_is_refused(self):
        with self.assertRaises(check_submission._Stop):
            check_submission.pull_request_data(7, "f" * 40)

    def test_merge_onto_a_branch_other_than_the_default_is_refused(self):
        with self.assertRaises(check_submission._Stop) as stop:
            check_submission.pull_request_data(8, self.head)
        self.assertIn("default branch", " ".join(stop.exception.args[0]))

    def test_a_name_with_a_space_is_one_file(self):
        def change(up):
            (up / "index-v2.json").write_text("head\n")
            (up / "README.md index-v2.json").write_text("anything\n")
        head = self.merge_onto_main(9, change)
        _, changed, *_ = check_submission.pull_request_data(9, head)
        self.assertEqual(sorted(changed), ["README.md index-v2.json", "index-v2.json"])
        self.assertTrue(check_submission._scope_problems(changed))

    def test_merge_github_has_not_prepared_says_what_to_do(self):
        with self.assertRaises(check_submission._Stop) as stop:
            check_submission.pull_request_data(99, self.head)
        self.assertIn("Resolve conflicts", " ".join(stop.exception.args[0]))

    def test_catalog_replaced_by_a_link_is_refused(self):
        def change(up):
            (up / "index-v2.json").unlink()
            (up / "index-v2.json").symlink_to('{"schema_version": 2, "modules": []}')
        self.assertStops(11, change, "regular file")

    def test_removed_catalog_is_refused(self):
        self.assertStops(12, lambda up: (up / "index-v2.json").unlink(), "regular file")

    def test_catalog_that_is_not_utf8_says_so(self):
        self.assertStops(13, lambda up: (up / "index-v2.json").write_bytes(b"caf\xe9\n"), "UTF-8")

    def test_line_endings_are_read_as_they_are(self):
        head = self.merge_onto_main(14, lambda up: (up / "index-v2.json").write_bytes(b"a\r\n"))
        self.assertEqual(check_submission.pull_request_data(14, head)[3]["index-v2.json"], "a\r\n")

    def assertStops(self, number, change, needle):
        head = self.merge_onto_main(number, change)
        with self.assertRaises(check_submission._Stop) as stop:
            check_submission.pull_request_data(number, head)
        self.assertIn(needle, " ".join(stop.exception.args[0]))

    def test_catalog_that_moved_after_the_checkout_asks_to_run_again(self):
        (self.up / "later.txt").write_text("x\n")
        git(self.up, "add", "-A")
        git(self.up, "commit", "-qm", "main moves after the checkout")
        head = self.merge_onto_main(10, lambda up: (up / "index-v2.json").write_text("head\n"))
        with self.assertRaises(check_submission._Stop) as stop:
            check_submission.pull_request_data(10, head)
        text = " ".join(stop.exception.args[0])
        self.assertIn("catalog changed", text)
        self.assertIn("Close and reopen", text)
        self.assertNotIn("default branch", text)


if __name__ == "__main__":
    unittest.main()
