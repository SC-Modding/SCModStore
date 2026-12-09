"""Bring catalog.json up to date with the mods' own release pages. Uses only Python's standard library.

Each mod in sources.json names where its author releases it (a GitHub repo or a GitLab project such as gitgud.io)
and the release file to take. For every mod whose latest release is newer than its catalog entry, this downloads
that file, checks it (a mod.json with the same ID and the release's version), packs it with publish_catalog's
make_entry and puts it in the catalog in place of the old entry. Everything else in the catalog stays as it is.
A mod that fails is reported and left as it was; the others still update.

    python sync_releases.py <catalog folder> sources.json [--dry-run]

The catalog folder holds catalog.json and packages/. Run it by hand, or from cron on the server that serves the
catalog. GITHUB_TOKEN, if set, is sent to GitHub's API (only needed past its anonymous rate limit).
"""
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile

from publish_catalog import make_entry
from scmodstore_packages import INDEX_LIMIT, LIMIT, MAX_FILES, VERSION, read_manifest, state_id, version_tuple

AGENT = "SCModStore-catalog-sync"
CHANNELS = ("normal", "recommended", "preview", "legacy")


class Web:
    """Reads release pages and downloads files over HTTPS (replaced by a stand-in in the tests)."""

    def _open(self, url):
        if urllib.parse.urlsplit(url).scheme != "https":
            raise ValueError("Only HTTPS: " + url)
        headers = {"User-Agent": AGENT}
        token = os.environ.get("GITHUB_TOKEN")
        if token and urllib.parse.urlsplit(url).hostname == "api.github.com":
            headers["Authorization"] = "Bearer " + token
        return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60)

    def json(self, url):
        with self._open(url) as response:
            data = response.read(INDEX_LIMIT + 1)
        if len(data) > INDEX_LIMIT:
            raise ValueError("Release page too large: " + url)
        return json.loads(data.decode("utf-8"))

    def file(self, url, destination, limit):
        size = 0
        with self._open(url) as response, open(destination, "wb") as out:
            for block in iter(lambda: response.read(1024 * 1024), b""):
                size += len(block)
                if size > limit:
                    raise ValueError("Release file too large")
                out.write(block)
        return size


def read_sources(path):
    document = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(document, dict) or document.get("schema_version") != 1 or not isinstance(document.get("sources"), list):
        raise ValueError("sources.json: expected schema_version 1 and a sources list")
    sources, seen = [], set()
    for raw in document["sources"]:
        if not isinstance(raw, dict) or not re.fullmatch(r"[A-Za-z0-9_-]+", str(raw.get("id", ""))):
            raise ValueError("sources.json: every source needs a mod id")
        if raw["id"].casefold() in seen:
            raise ValueError("sources.json: " + raw["id"] + " is listed twice")
        seen.add(raw["id"].casefold())
        if ("github" in raw) == ("gitlab" in raw):
            raise ValueError("sources.json: " + raw["id"] + " needs exactly one of github or gitlab")
        asset = raw.get("asset")
        if not isinstance(asset, str) or "{version}" not in asset or "/" in asset:
            raise ValueError("sources.json: " + raw["id"] + " needs an asset file name with {version} in it")
        if raw.get("channel", "normal") not in CHANNELS:
            raise ValueError("sources.json: " + raw["id"] + " has an unknown channel")
        sources.append(raw)
    return sources


def latest_release(web, source):
    """The newest published release as (version, download URL of the source's asset)."""
    if "github" in source:
        repo = source["github"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("github must be owner/repo")
        release = web.json("https://api.github.com/repos/" + repo + "/releases/latest")
        version = release_version(release.get("tag_name"))
        name = source["asset"].format(version=version)
        for asset in release.get("assets", []):
            if asset.get("name") == name:
                return version, asset["browser_download_url"]
        raise ValueError("release " + release.get("tag_name", "?") + " has no " + name)
    parts = urllib.parse.urlsplit(source["gitlab"])
    project = parts.path.strip("/")
    if parts.scheme != "https" or not parts.hostname or not project:
        raise ValueError("gitlab must be the project's https address")
    base = "https://" + parts.netloc
    api = base + "/api/v4/projects/" + urllib.parse.quote(project, safe="")
    releases = [r for r in web.json(api + "/releases?per_page=20") if not r.get("upcoming_release")]
    if not releases:
        raise ValueError("no releases")
    release = releases[0]
    version = release_version(release.get("tag_name"))
    name = source["asset"].format(version=version)
    for link in release.get("assets", {}).get("links", []):
        url = link.get("direct_asset_url") or link.get("url") or ""
        if link.get("name") == name or PurePosixPath(urllib.parse.urlsplit(url).path).name == name:
            return version, url
    # A file dragged into the release notes is an upload: /uploads/<hash>/<name> in the description,
    # downloadable without an account at /-/project/<project id>/uploads/<hash>/<name>.
    match = re.search(r"\(/uploads/([0-9a-f]{32})/" + re.escape(name) + r"\)", release.get("description") or "")
    if match:
        project_id = web.json(api)["id"]
        return version, "{}/-/project/{}/uploads/{}/{}".format(base, int(project_id), match[1], urllib.parse.quote(name))
    raise ValueError("release " + release.get("tag_name", "?") + " has no " + name)


def release_version(tag):
    version = tag[1:] if isinstance(tag, str) and tag[:1] in "vV" else tag
    if not isinstance(version, str) or not re.fullmatch(VERSION, version):
        raise ValueError("the release tag is not a version: " + repr(tag))
    return version


def safe_extract(archive, target):
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        if len(members) > MAX_FILES or sum(m.file_size for m in members) > LIMIT:
            raise ValueError("the release file has too many or too large files")
        for member in members:
            name = member.filename.replace("\\", "/")
            parts = PurePosixPath(name).parts
            if (not parts or name.startswith("/") or re.match(r"[A-Za-z]:", name) or ".." in parts
                    or stat.S_ISLNK(member.external_attr >> 16)):
                raise ValueError("unsafe path in the release file: " + member.filename)
            path = target.joinpath(*parts)
            if member.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(member) as source, open(path, "wb") as out:
                shutil.copyfileobj(source, out)


def mod_folder(unpacked, source):
    """The folder in the release file that holds the mod: its mod.json at the top or one folder down."""
    if (unpacked / "mod.json").is_file():
        folder = unpacked.parent / source["id"]
        unpacked.rename(folder)
        return folder
    found = [p.parent for p in unpacked.glob("*/mod.json")]
    if len(found) != 1:
        raise ValueError("the release file should hold one mod folder with a mod.json, found {}".format(len(found)))
    return found[0]


def entry_key(raw):
    meta = read_manifest(raw["manifest"], raw["folder"])
    return meta["id"].lower() if meta["schema_version"] else state_id(meta["id"])


def sync(catalog_dir, sources, web, dry_run=False, log=print):
    """Updates catalog_dir/catalog.json; returns (updated ids, failed ids)."""
    catalog_dir = Path(catalog_dir).absolute()
    path = catalog_dir / "catalog.json"
    catalog = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else dict(schema_version=1, mods=[])
    if catalog.get("schema_version") != 1 or not isinstance(catalog.get("mods"), list):
        raise ValueError("Unknown catalog format")
    packages = catalog_dir / "packages"
    updated, failed = [], []
    for source in sources:
        key = source["id"].lower()
        try:
            current = next((raw for raw in catalog["mods"] if entry_key(raw) == key), None)
            version, url = latest_release(web, source)
            if current and version_tuple(current["manifest"].get("version", "0")) >= version_tuple(version):
                log("same  {} {}".format(source["id"], current["manifest"].get("version")))
                continue
            if dry_run:
                log("new   {} {} -> {} ({})".format(source["id"], current["manifest"].get("version") if current else "-", version, url))
                updated.append(source["id"])
                continue
            packages.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory() as work:
                work = Path(work)
                download = work / "release.zip"
                web.file(url, download, LIMIT)
                unpacked = work / "unpacked"
                unpacked.mkdir()
                safe_extract(download, unpacked)
                folder = mod_folder(unpacked, source)
                manifest = json.loads((folder / "mod.json").read_text(encoding="utf-8-sig"))
                meta = read_manifest(manifest, folder.name)
                if meta["id"].casefold() != source["id"].casefold():
                    raise ValueError("its mod.json says id {}, not {}".format(meta["id"], source["id"]))
                if version_tuple(meta["version"]) != version_tuple(version):
                    raise ValueError("its mod.json says version {}, the release {}".format(meta["version"], version))
                identifier, entry = make_entry(folder, packages)
            if identifier != key:
                raise ValueError("packed as " + identifier)
            channel = (current or {}).get("channel") or source.get("channel")
            if channel and channel != "normal":
                entry["channel"] = channel
            if current:
                catalog["mods"][catalog["mods"].index(current)] = entry
            else:
                catalog["mods"].append(entry)
            new = version_tuple(version)
            catalog["releases"] = [raw for raw in catalog.get("releases", [])
                                   if not (entry_key(raw) == key and version_tuple(raw["manifest"].get("version", "0")) == new)]
            if not catalog["releases"]:
                catalog.pop("releases")
            updated.append(source["id"])
            log("new   {} {} -> {}".format(source["id"], current["manifest"].get("version") if current else "-", version))
        except Exception as error:  # one mod's problem must not stop the others
            failed.append(source["id"])
            log("FAIL  {}: {}".format(source["id"], error))
    if updated and not dry_run:
        payload = json.dumps(catalog, ensure_ascii=False, indent=2).encode("utf-8") + b"\n"
        if len(payload) > INDEX_LIMIT:
            raise ValueError("Catalog too large")
        with tempfile.NamedTemporaryFile(dir=catalog_dir, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
        try:
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    return updated, failed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("catalog", type=Path, help="folder with catalog.json and packages/")
    parser.add_argument("sources", type=Path, help="sources.json")
    parser.add_argument("--dry-run", action="store_true", help="only say what would change")
    args = parser.parse_args()
    done, bad = sync(args.catalog, read_sources(args.sources), Web(), args.dry_run)
    print("{} updated, {} failed".format(len(done), len(bad)))
    sys.exit(1 if bad else 0)
