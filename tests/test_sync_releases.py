"""Tests for sync_releases.py, offline: release pages and files come from a stand-in for the web.

    python -m unittest discover tests
"""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sync_releases  # noqa: E402
from scmodstore_packages import load_catalog  # noqa: E402


def mod_zip(folder, manifest, extra=None, top=True):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as bundle:
        prefix = folder + "/" if top else ""
        bundle.writestr(prefix + "mod.json", json.dumps(manifest))
        bundle.writestr(prefix + "README.txt", folder + " readme")
        for name, text in (extra or {}).items():
            bundle.writestr(name, text)
    return data.getvalue()


def manifest(mod_id, version, needs=None):
    return dict(schema_version=1, id=mod_id, name=mod_id, version=version, author="someone", game=">=0.15",
                needs=needs or {})


class FakeWeb:
    def __init__(self, pages, files):
        self.pages, self.files, self.downloads = pages, files, []

    def json(self, url):
        if url not in self.pages:
            raise ValueError("HTTP 404: " + url)
        return self.pages[url]

    def file(self, url, destination, limit):
        self.downloads.append(url)
        Path(destination).write_bytes(self.files[url])
        return len(self.files[url])


GH_KIT = "https://api.github.com/repos/SC-Modding/SCModKit/releases/latest"
GL_API = "https://gitgud.io/api/v4/projects/gAmb1t%2Fscmotion"


def github_page(version, names):
    return dict(tag_name="v" + version, assets=[dict(name=n, browser_download_url="https://github.com/dl/" + n) for n in names])


class StubManager:
    """Just enough of the Store's manager for load_catalog."""

    def __init__(self, mods_dir):
        self.mods_dir, self.installed = str(mods_dir), {}

    def _folder(self, name):
        return name


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.catalog = self.root / "site"
        self.catalog.mkdir()
        (self.root / "mods").mkdir()
        self.log = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_sync(self, sources, web, **kw):
        return sync_releases.sync(self.catalog, sources, web, log=self.log.append, **kw)

    def read(self):
        return json.loads((self.catalog / "catalog.json").read_text(encoding="utf-8"))

    def store_rows(self):
        return load_catalog(StubManager(self.root / "mods"), str(self.catalog / "catalog.json"))

    def kit_web(self, version, extra_names=()):
        names = ["SCModKit-{}-modder.zip".format(version), "SCModKit-{}.zip".format(version)] + list(extra_names)
        return FakeWeb({GH_KIT: github_page(version, names)},
                       {"https://github.com/dl/SCModKit-{}.zip".format(version): mod_zip("SCModKit", manifest("SCModKit", version)),
                        "https://github.com/dl/SCModKit-{}-modder.zip".format(version): b"not this one"})

    KIT = dict(id="SCModKit", github="SC-Modding/SCModKit", asset="SCModKit-{version}.zip", channel="recommended")

    def test_github_release_takes_the_named_asset_not_the_modder_zip(self):
        web = self.kit_web("1.2.0")
        updated, failed = self.run_sync([self.KIT], web)
        self.assertEqual((updated, failed), (["SCModKit"], []))
        self.assertEqual(web.downloads, ["https://github.com/dl/SCModKit-1.2.0.zip"])
        rows = self.store_rows()
        self.assertEqual([(r["id"], r["version"], r["channel"], r["folder_name"]) for r in rows],
                         [("scmodkit", "1.2.0", "recommended", "SCModKit")])
        self.assertTrue((self.catalog / rows[0]["archive"]).is_file())

    def test_the_package_holds_the_mod_folder_contents_without_the_top_folder(self):
        self.run_sync([self.KIT], self.kit_web("1.2.0"))
        archive = self.catalog / self.read()["mods"][0]["archive"]
        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(sorted(bundle.namelist()), ["README.txt", "mod.json"])

    def test_same_version_downloads_nothing_and_leaves_the_catalog_alone(self):
        self.run_sync([self.KIT], self.kit_web("1.2.0"))
        before = (self.catalog / "catalog.json").read_bytes()
        web = self.kit_web("1.2.0")
        self.assertEqual(self.run_sync([self.KIT], web), ([], []))
        self.assertEqual(web.downloads, [])
        self.assertEqual((self.catalog / "catalog.json").read_bytes(), before)

    def test_a_newer_release_replaces_the_entry_and_keeps_the_other_mods(self):
        other = dict(folder="RaiseArms", manifest=dict(name="RaiseArms", version="1.0.0", author=""),
                     description="", install_mode="standard", archive="mods/raisearms-" + "a" * 64 + ".zip",
                     bytes=10, sha256="a" * 64, file_count=1)
        old_kit = dict(folder="SCModKit", manifest=manifest("SCModKit", "0.8.5"), description="", channel="recommended",
                       install_mode="standard", archive="mods/scmodkit-" + "b" * 64 + ".zip", bytes=10, sha256="b" * 64,
                       file_count=1)
        legacy = dict(old_kit, manifest=manifest("SCModKit", "0.5.3"), channel="legacy",
                      archive="mods/scmodkit-" + "c" * 64 + ".zip", sha256="c" * 64)
        (self.catalog / "catalog.json").write_text(json.dumps(dict(schema_version=1, mods=[old_kit, other], releases=[legacy])))
        self.run_sync([dict(self.KIT, channel="normal")], self.kit_web("1.2.0"))
        doc = self.read()
        self.assertEqual([m["folder"] for m in doc["mods"]], ["SCModKit", "RaiseArms"])
        self.assertEqual(doc["mods"][0]["manifest"]["version"], "1.2.0")
        self.assertEqual(doc["mods"][0]["channel"], "recommended")       # the catalog's own channel wins
        self.assertEqual(doc["mods"][1], other)
        self.assertEqual(doc["releases"], [legacy])

    def test_an_old_gallery_motion_without_an_id_is_replaced_by_the_new_one(self):
        old = dict(folder="GalleryMotion", manifest=dict(name="GalleryMotion", version="1.2.2", author=""),
                   description="", install_mode="standard", archive="mods/gallerymotion-" + "d" * 64 + ".zip",
                   bytes=10, sha256="d" * 64, file_count=1)
        (self.catalog / "catalog.json").write_text(json.dumps(dict(schema_version=1, mods=[old])))
        source = dict(id="GalleryMotion", github="x/GalleryMotion", asset="GalleryMotionv{version}.zip")
        web = FakeWeb({"https://api.github.com/repos/x/GalleryMotion/releases/latest": github_page("1.7.0", ["GalleryMotionv1.7.0.zip"])},
                      {"https://github.com/dl/GalleryMotionv1.7.0.zip": mod_zip("GalleryMotion", manifest("GalleryMotion", "1.7.0"))})
        self.assertEqual(self.run_sync([source], web), (["GalleryMotion"], []))
        self.assertEqual([(r["id"], r["version"]) for r in self.store_rows()], [("gallerymotion", "1.7.0")])

    def test_gitlab_upload_in_the_release_notes_is_found_and_needs_are_kept(self):
        source = dict(id="SCMotion", gitlab="https://gitgud.io/gAmb1t/scmotion", asset="SCMotionv{version}-packed.zip")
        notes = "**Download** [SCMotionv0.4.0-packed.zip](/uploads/" + "e" * 32 + "/SCMotionv0.4.0-packed.zip)"
        url = "https://gitgud.io/-/project/53/uploads/" + "e" * 32 + "/SCMotionv0.4.0-packed.zip"
        web = FakeWeb({GL_API + "/releases?per_page=20": [dict(tag_name="v0.4.0", description=notes, assets=dict(links=[])),
                                                         dict(tag_name="v0.3.1", description="", assets=dict(links=[]))],
                       GL_API: dict(id=53)},
                      {url: mod_zip("SCMotion", manifest("SCMotion", "0.4.0", {"SCModKit": ">=1.2.0"}),
                                    {"SCMotion/scm_img.rpa": "packed pictures"})})
        self.assertEqual(self.run_sync([source], web), (["SCMotion"], []))
        self.assertEqual(web.downloads, [url])
        self.assertEqual(self.read()["mods"][0]["manifest"]["needs"], {"SCModKit": ">=1.2.0"})

    def test_gitlab_asset_link_and_upcoming_releases(self):
        source = dict(id="SCMotion", gitlab="https://gitgud.io/gAmb1t/scmotion", asset="SCMotionv{version}-packed.zip")
        link = "https://files.example/SCMotionv0.4.0-packed.zip"
        web = FakeWeb({GL_API + "/releases?per_page=20": [dict(tag_name="v0.5.0", upcoming_release=True, assets=dict(links=[])),
                                                         dict(tag_name="v0.4.0", description="",
                                                              assets=dict(links=[dict(name="download", url=link)]))]},
                      {link: mod_zip("SCMotion", manifest("SCMotion", "0.4.0"))})
        self.assertEqual(self.run_sync([source], web), (["SCMotion"], []))
        self.assertEqual(self.read()["mods"][0]["manifest"]["version"], "0.4.0")

    def test_a_release_whose_mod_json_has_another_version_is_refused(self):
        # Battle Motion 1.2: the v0.5.0 tag on the 0.4.1 commit gave a zip whose mod.json said 0.4.1.
        source = dict(id="BattleMotion", github="x/BattleMotion", asset="BattleMotionv{version}.zip")
        web = FakeWeb({"https://api.github.com/repos/x/BattleMotion/releases/latest": github_page("0.5.0", ["BattleMotionv0.5.0.zip"])},
                      {"https://github.com/dl/BattleMotionv0.5.0.zip": mod_zip("BattleMotion", manifest("BattleMotion", "0.4.1"))})
        self.assertEqual(self.run_sync([source], web), ([], ["BattleMotion"]))
        self.assertIn("version 0.4.1, the release 0.5.0", self.log[-1])
        self.assertFalse((self.catalog / "catalog.json").exists())
        self.assertFalse(any((self.catalog / "packages").glob("*.zip")) if (self.catalog / "packages").exists() else False)

    def test_a_release_with_another_mod_id_is_refused(self):
        source = dict(self.KIT)
        web = FakeWeb({GH_KIT: github_page("1.2.0", ["SCModKit-1.2.0.zip"])},
                      {"https://github.com/dl/SCModKit-1.2.0.zip": mod_zip("SCModKit", manifest("SomethingElse", "1.2.0"))})
        self.assertEqual(self.run_sync([source], web), ([], ["SCModKit"]))

    def test_unsafe_paths_in_the_release_file_are_refused(self):
        web = self.kit_web("1.2.0")
        web.files["https://github.com/dl/SCModKit-1.2.0.zip"] = mod_zip("SCModKit", manifest("SCModKit", "1.2.0"),
                                                                        {"../evil.txt": "x"})
        self.assertEqual(self.run_sync([self.KIT], web), ([], ["SCModKit"]))
        self.assertIn("unsafe path", self.log[-1])
        self.assertFalse((self.root / "evil.txt").exists())

    def test_a_missing_asset_fails_that_mod_and_the_others_still_update(self):
        broken = dict(id="BattleMotion", github="x/BattleMotion", asset="BattleMotionv{version}.zip")
        web = self.kit_web("1.2.0")
        web.pages["https://api.github.com/repos/x/BattleMotion/releases/latest"] = github_page("0.5.0", ["Other.zip"])
        self.assertEqual(self.run_sync([broken, self.KIT], web), (["SCModKit"], ["BattleMotion"]))
        self.assertIn("has no BattleMotionv0.5.0.zip", self.log[0])
        self.assertEqual([r["id"] for r in self.store_rows()], ["scmodkit"])

    def test_mod_json_at_the_top_of_the_release_file(self):
        web = self.kit_web("1.2.0")
        web.files["https://github.com/dl/SCModKit-1.2.0.zip"] = mod_zip("SCModKit", manifest("SCModKit", "1.2.0"), top=False)
        self.assertEqual(self.run_sync([self.KIT], web), (["SCModKit"], []))
        self.assertEqual(self.read()["mods"][0]["folder"], "SCModKit")

    def test_dry_run_downloads_and_writes_nothing(self):
        web = self.kit_web("1.2.0")
        self.assertEqual(self.run_sync([self.KIT], web, dry_run=True), (["SCModKit"], []))
        self.assertEqual(web.downloads, [])
        self.assertFalse((self.catalog / "catalog.json").exists())


class SourcesTest(unittest.TestCase):
    def write(self, document):
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        with handle:
            json.dump(document, handle)
        self.addCleanup(Path(handle.name).unlink)
        return handle.name

    def test_the_shipped_sources_file_reads(self):
        sources = sync_releases.read_sources(Path(__file__).resolve().parents[1] / "sources.json")
        self.assertTrue(all("{version}" in s["asset"] for s in sources))

    def test_bad_sources_are_refused(self):
        good = dict(id="A", github="o/a", asset="A-{version}.zip")
        for bad in (dict(good, asset="A.zip"), dict(good, gitlab="https://x/y"), dict(id="A", asset="A-{version}.zip"),
                    dict(good, channel="sometimes"), dict(good, id="a b")):
            with self.assertRaises(ValueError):
                sync_releases.read_sources(self.write(dict(schema_version=1, sources=[bad])))
        with self.assertRaises(ValueError):
            sync_releases.read_sources(self.write(dict(schema_version=1, sources=[good, dict(good)])))


if __name__ == "__main__":
    unittest.main()
