import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import zipfile

from catalog_updater import Client, config_at, load_catalog, probe


def payload(id, version, needs=None):
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as archive:
        archive.writestr(f"{id}/mod.json", json.dumps({
            "schema_version": 1, "id": id, "name": id, "version": version,
            "author": "fixture", "game": ">=0.15", "needs": needs or {},
        }))
        archive.writestr(f"{id}/main.rpy", "pass")
    return f.getvalue()


class Fake:
    def __init__(self):
        self.pages, self.files, self.calls = {}, {}, []
    def json(self, url):
        self.calls.append(("json", url))
        return self.pages[url]
    def file(self, url, dest, limit):
        self.calls.append(("zip", url))
        data = self.files[url]
        if len(data) > limit:
            raise ValueError("fixture exceeds limit")
        Path(dest).write_bytes(data)


class StageTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.root = Path(self.d.name)
        self.base = self.root / "catalog.json"
        self.base.write_text('{"schema_version":1,"mods":[]}')
        self.out = self.root / "stage"
        self.cfg = {"game_version": "0.15", "sources": []}
        self.web = Fake()

    def source(self, id, v, needs=None, **options):
        asset = f"https://mods.example/{id}-{v}.zip"
        blob = payload(id, v, needs)
        self.web.files[asset] = blob
        return dict(id=id, provider="zip", version=v, url=asset,
                    sha256=hashlib.sha256(blob).hexdigest(), **options)

    def sync(self, *sources, base=None, check=False):
        cfg = dict(self.cfg, sources=list(sources))
        return probe(cfg, base or self.base, self.out, self.web, check=check, log=lambda _: None)

    def read(self, index):
        return json.loads(index.read_text())

    def test_check_is_read_only(self):
        self.assertIsNone(self.sync(self.source("Kit", "1.0"), check=True))
        self.assertEqual(self.web.calls, [])
        self.assertFalse(self.out.exists())

    def test_append_then_promote_without_replacing_files(self):
        base_before = self.base.read_bytes()
        first = self.sync(self.source("Kit", "1.0"))
        before = first.read_bytes()
        a = self.out / self.read(first)["mods"][0]["archive"]
        a_stat = a.stat()
        second = self.sync(self.source("Kit", "2.0"), base=first)
        x = self.read(second)
        self.assertEqual(x["mods"][0]["manifest"]["version"], "1.0")
        self.assertEqual(x["releases"][0]["manifest"]["version"], "2.0")
        calls = len(self.web.calls)
        third = self.sync(self.source("Kit", "2.0", promote=True), base=second)
        self.assertEqual(len(self.web.calls), calls)
        self.assertEqual(first.read_bytes(), before)
        self.assertEqual(self.base.read_bytes(), base_before)
        self.assertEqual((a.stat().st_ino, a.stat().st_mtime_ns), (a_stat.st_ino, a_stat.st_mtime_ns))
        if os.name == 'posix':
            self.assertEqual(a.stat().st_mode & 0o777, 0o644)
        self.assertEqual(self.read(third)["mods"][0]["manifest"]["version"], "2.0")
        self.assertEqual(self.read(third)["releases"][0]["manifest"]["version"], "1.0")
        self.assertIsNone(self.sync(self.source("Kit", "2.0"), base=third))
        self.assertIsNone(self.sync(self.source("Kit", "1.0"), base=third))

    def test_repeated_build_same_snapshot(self):
        source = self.source("Kit", "1.0")
        one = self.sync(source)
        mtime = one.stat().st_mtime_ns
        self.assertEqual(self.sync(source), one)
        self.assertEqual(one.stat().st_mtime_ns, mtime)
        self.assertEqual(len(list((self.out / "mods").glob("*.zip"))), 1)

    def test_dependency_can_select_alternate(self):
        first = self.sync(self.source("Kit", "1.0"))
        second = self.sync(self.source("Motion", "1.0", {"Kit": ">=2.0"}),
                           self.source("Kit", "2.0"), base=first)
        self.assertEqual(len(self.read(second)["releases"]), 1)

    def test_bad_dependency_never_publishes_any_candidate_or_zip(self):
        with self.assertRaisesRegex(ValueError, "no compatible"):
            self.sync(self.source("Kit", "1.0"), self.source("Motion", "1.0", {"Kit": ">=2.0"}))
        self.assertEqual(list(self.out.glob("catalog-*.json")), [])
        self.assertEqual(list((self.out / "mods").glob("*.zip")), [])

    def test_failure_after_another_package_no_partial_index(self):
        good = self.source("Kit", "1.0")
        bad = self.source("Motion", "1.0")
        bad["sha256"] = "0"*64
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.sync(good, bad)
        self.assertFalse(list(self.out.glob("catalog-*.json")))
        self.assertFalse(list((self.out / "mods").glob("*.zip")))

    def test_existing_pool_mismatch_is_not_replaced(self):
        source = self.source("Kit", "1.0")
        first = self.sync(source)
        archive = self.out / self.read(first)["mods"][0]["archive"]
        archive.write_bytes(b"fixture of damaged disk data")
        with self.assertRaisesRegex(ValueError, "differs from index"):
            self.sync(source)
        self.assertEqual(archive.read_bytes(), b"fixture of damaged disk data")

    def test_github_and_gitlab_release_assets(self):
        k = self.source("Kit", "1.0")
        self.web.pages["https://api.github.com/repos/example/Kit/releases/latest"] = {
            "tag_name":"v1.0", "assets":[
                {"name":"Kit-source.zip","browser_download_url":"https://unused.example/source.zip"},
                {"name":"Kit-1.0.zip","browser_download_url":k["url"],"digest":"sha256:"+k["sha256"]},
            ]}
        m = self.source("Motion", "2.0", {"Kit":">=1.0"})
        api = "https://git.example/api/v4/projects/group%2FMotion"
        self.web.pages[api+"/releases?per_page=20"] = [{
            "tag_name":"v2.0","description":"[ZIP](/uploads/"+"a"*32+"/Motion-2.0.zip)"}]
        self.web.pages[api] = {"id": 25}
        generated = "https://git.example/-/project/25/uploads/"+"a"*32+"/Motion-2.0.zip"
        self.web.files[generated] = self.web.files[m["url"]]
        index = self.sync(dict(id="Kit",provider="github",repo="example/Kit",asset="Kit-{version}.zip"),
                          dict(id="Motion",provider="gitlab",project="https://git.example/group/Motion",asset="Motion-{version}.zip"))
        self.assertEqual(len(self.read(index)["mods"]),2)
        self.assertIn(("zip",generated),self.web.calls)

    def test_feed_and_config(self):
        m = self.source("Motion","1.0")
        url = "https://mods.example/latest.json"
        self.web.pages[url] = {"version":"1.0","url":m["url"],"sha256":m["sha256"]}
        cfg_path = self.root / "sources.json"
        src = dict(id="Motion",provider="feed",feed_url=url)
        cfg_path.write_text(json.dumps(dict(schema_version=1,game_version="0.15",sources=[src])))
        self.assertEqual(config_at(cfg_path)["sources"],[src])
        self.assertEqual(self.read(self.sync(src))["mods"][0]["manifest"]["version"],"1.0")

    def test_local_baseline_copies_legacy_package_urls_without_overwriting(self):
        first = self.sync(self.source("Kit","1.0"))
        orig = self.read(first)["mods"][0]
        legacy = self.root / "legacy"
        (legacy/"packages").mkdir(parents=True)
        old_file = self.out / orig["archive"]
        package = legacy / "packages" / old_file.name
        package.write_bytes(old_file.read_bytes())
        orig["archive"] = "packages/" + old_file.name
        local = legacy / "catalog.json"
        local.write_text(json.dumps({"schema_version":1,"mods":[orig]}))
        self.out = self.root / "second"
        next_index = self.sync(self.source("Motion","1.0",{"Kit":">=1.0"}),base=local)
        self.assertTrue(all(x["archive"].startswith("mods/") for x in self.read(next_index)["mods"]))
        self.assertTrue(package.exists())
        self.assertIn("packages/",local.read_text())


if __name__ == "__main__":
    unittest.main()
