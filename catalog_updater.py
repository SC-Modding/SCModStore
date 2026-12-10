"""Build an immutable SCModStore catalog candidate outside the live webroot."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import threading
import urllib.parse
import urllib.request
import zipfile

from publish_catalog import make_entry
from scmodstore_packages import (INDEX_LIMIT, LIMIT, VERSION, download, load_catalog,
                                 plan_install, read_manifest, version_tuple)
from sync_releases import CHANNELS, entry_key, latest_release, mod_folder, safe_extract

ID = re.compile(r"[A-Za-z0-9_-]+")
ARCHIVE = re.compile(r"(?:mods|packages)/[a-z0-9_-]+-[0-9a-f]{64}\.zip")
DIGEST = re.compile(r"[0-9a-f]{64}")
GAME_VERSION = re.compile(VERSION)
SOURCES = {
    "github": {"repo", "asset"},
    "gitlab": {"project", "asset"},
    "zip": {"url", "version", "sha256"},
    "feed": {"feed_url"},
}


def https(url):
    if not isinstance(url, str):
        raise ValueError("Expected an HTTPS URL")
    p = urllib.parse.urlsplit(url)
    if p.scheme != "https" or not p.hostname or p.username or p.password or p.fragment:
        raise ValueError("Expected an HTTPS URL without embedded credentials or fragment")
    return url


class HttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, https(newurl))


class Web:
    def __init__(self):
        self.opener = urllib.request.build_opener(HttpsRedirect())

    def open(self, url):
        req = urllib.request.Request(https(url), headers={"User-Agent": "SCModStore-candidate/1"})
        return self.opener.open(req, timeout=30)

    def json(self, url):
        with self.open(url) as stream:
            return document(stream)

    def file(self, url, dest, limit):
        with self.open(url) as stream, Path(dest).open("wb") as target:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                limit -= len(chunk)
                if limit < 0:
                    raise ValueError("Download exceeded size limit")
                target.write(chunk)


def document(stream):
    data = stream.read(INDEX_LIMIT + 1)
    if len(data) > INDEX_LIMIT:
        raise ValueError("JSON too large")
    obj = json.loads(data.decode("utf-8-sig"))
    if not isinstance(obj, dict) and not isinstance(obj, list):
        raise ValueError("Expected JSON object or array")
    return obj


def config_at(path):
    with Path(path).open("rb") as f:
        cfg = document(f)
    if (not isinstance(cfg, dict) or type(cfg.get("schema_version")) is not int
            or cfg["schema_version"] != 1
            or set(cfg) - {"schema_version", "base_catalog", "game_version", "sources"}):
        raise ValueError("Invalid config schema")
    game = cfg.get("game_version")
    if not isinstance(game, str) or not GAME_VERSION.fullmatch(game):
        raise ValueError("Set game_version to the game version to validate")
    if not isinstance(cfg.get("sources"), list) or not cfg["sources"]:
        raise ValueError("sources must be a non-empty list")
    seen = set()
    for s in cfg["sources"]:
        if not isinstance(s, dict):
            raise ValueError("Invalid source")
        identifier = s.get("id")
        provider = s.get("provider")
        if not isinstance(identifier, str) or not ID.fullmatch(identifier) or provider not in SOURCES:
            raise ValueError("Invalid source ID or provider")
        key = identifier.casefold()
        specific = SOURCES[provider]
        if (key in seen or not specific <= s.keys()
                or set(s) - specific - {"id", "provider", "channel", "promote", "expected_version"}):
            raise ValueError("Duplicate or invalid source fields: " + identifier)
        seen.add(key)
        if s.get("channel", "normal") not in CHANNELS or type(s.get("promote", False)) is not bool:
            raise ValueError("Invalid channel or promote: " + identifier)
        if s.get("promote", False) and s.get("channel") == "preview":
            raise ValueError("A preview cannot be promoted to default: " + identifier)
        if "expected_version" in s:
            version_tuple(s["expected_version"])
        if provider == "zip":
            https(s["url"])
            version_tuple(s["version"])
            if not isinstance(s["sha256"], str) or not DIGEST.fullmatch(s["sha256"]):
                raise ValueError("Direct ZIP requires a lowercase SHA-256")
        elif provider == "feed":
            https(s["feed_url"])
        else:
            asset = s["asset"]
            if (not isinstance(asset, str) or asset.count("{version}") != 1
                    or not re.fullmatch(r"[A-Za-z0-9._-]+", asset.replace("{version}", "0"))
                    or not asset.lower().endswith(".zip")):
                raise ValueError("asset must be a ZIP basename containing {version}")
            if provider == "gitlab":
                https(s["project"])
            elif not isinstance(s["repo"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", s["repo"]):
                raise ValueError("GitHub repository must be owner/name")
    return cfg


def resolve(source, web):
    provider = source["provider"]
    if provider == "zip":
        version, url, expected_sha = source["version"], source["url"], source["sha256"]
    elif provider == "feed":
        latest = web.json(source["feed_url"])
        version, url, expected_sha = latest["version"], latest["url"], latest["sha256"]
        version_tuple(version)
        if not isinstance(expected_sha, str) or not DIGEST.fullmatch(expected_sha):
            raise ValueError("JSON feed requires a lowercase SHA-256")
    elif provider == "github":
        from sync_releases import release_version
        release = web.json("https://api.github.com/repos/" + source["repo"] + "/releases/latest")
        version = release_version(release.get("tag_name"))
        name = source["asset"].replace("{version}", version)
        matches = [a for a in release.get("assets", []) if a.get("name") == name]
        if len(matches) != 1:
            raise ValueError("Expected one GitHub release asset named " + name)
        url = matches[0]["browser_download_url"]
        expected_sha = matches[0].get("digest")
        if expected_sha:
            if not isinstance(expected_sha, str) or not expected_sha.startswith("sha256:") or not DIGEST.fullmatch(expected_sha[7:]):
                raise ValueError("Unexpected GitHub asset digest")
            expected_sha = expected_sha[7:]
    else:
        version, url = latest_release(web, {"gitlab": source["project"], "asset": source["asset"]})
        expected_sha = None
    if "expected_version" in source and version_tuple(source["expected_version"]) != version_tuple(version):
        raise ValueError("Upstream version differs from expected_version")
    return version, https(url), expected_sha


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify_blob(path, row):
    if (path.is_symlink() or not path.is_file() or path.stat().st_size != row["bytes"]
            or sha(path) != row["sha256"]):
        raise ValueError("Archive differs from index: " + path.name)


def inspect_zip(path):
    with zipfile.ZipFile(path) as z:
        seen = set()
        for item in z.infolist():
            normalized = item.filename.replace(chr(92), "/")
            key = "/".join(PurePosixPath(normalized).parts).casefold()
            kind = stat.S_IFMT(item.external_attr >> 16)
            if (key in seen or kind not in (0, stat.S_IFREG, stat.S_IFDIR)
                    or item.flag_bits & 1):
                raise ValueError("Unsupported or duplicate ZIP entry")
            seen.add(key)


def install_immutable(src, dest, expected):
    if dest.is_symlink():
        raise ValueError("Unexpected link: " + dest.name)
    try:
        # Source is on the same filesystem and complete; link never replaces an existing name.
        src.chmod(0o644)
        os.link(src, dest)
    except FileExistsError:
        if dest.is_symlink() or not dest.is_file() or sha(dest) != expected:
            raise ValueError("Existing file differs; not overwritten: " + dest.name)
        return
    if sha(dest) != expected:
        raise ValueError("Copied artifact verification failed: " + dest.name)


class Client:
    installed = {}
    _active_folders = set()
    _cancel = threading.Event()

    def __init__(self, base, game):
        self.mods_dir = str(base)
        self.game_version = game

    def _folder(self, name):
        if not isinstance(name, str) or not name or name.startswith(".") or any(c in name for c in "/\\:"):
            raise ValueError("Invalid catalog folder")
        return name

    def _safe_parts(self, name):
        p = PurePosixPath(name)
        if p.is_absolute() or not p.parts or ".." in p.parts or "\\" in name or ":" in name:
            raise ValueError("Invalid ZIP member")
        return p.parts

    def _download_files(self, row, destination, files, opener):
        for name in files:
            with opener(name) as contents:
                for _ in iter(lambda: contents.read(1024 * 1024), b""):
                    pass

    def read_enabled(self):
        return []


def row_version(row):
    return version_tuple(row["manifest"].get("version", "0"))


def probe(cfg, base, out, web=None, check=False, log=print):
    web = web or Web()
    remote = isinstance(base, str) and base.startswith("https://")
    basepath = None if remote else Path(base).resolve()
    if remote:
        base_doc = web.json(https(base))
    else:
        with basepath.open("rb") as f:
            base_doc = document(f)
    if not isinstance(base_doc, dict) or type(base_doc.get("schema_version")) is not int or base_doc["schema_version"] != 1:
        raise ValueError("Expected SCModStore schema_version 1 baseline")
    import copy
    doc = copy.deepcopy(base_doc)
    primary = doc.get("mods")
    alternate = doc.setdefault("releases", [])
    if not isinstance(primary, list) or not isinstance(alternate, list):
        raise ValueError("Expected arrays mods and releases")
    baseline = {}
    for row in primary + alternate:
        name = row["archive"]
        if not isinstance(name, str) or not ARCHIVE.fullmatch(name):
            raise ValueError("Invalid baseline archive path")
        row["archive"] = "mods/" + name.split("/", 1)[1]
        baseline[row["archive"]] = name

    plans = []
    for s in cfg["sources"]:
        key = s["id"].casefold()
        main = next((r for r in primary if entry_key(r) == key), None)
        existing = [r for r in primary + alternate if entry_key(r) == key]
        try:
            v, url, digest = resolve(s, web)
            target = version_tuple(v)
            previous = max((row_version(r) for r in existing), default=None)
            saved = next((r for r in existing if row_version(r) == target), None)
            if previous is not None and target < previous:
                log(f"same {s['id']}: upstream {v} is older than a saved version")
                continue
            if saved is not None and not (s.get("promote") and saved is not main):
                log(f"same {s['id']} {v}")
                continue
        except Exception as exc:
            raise ValueError(f"{s['id']}: {exc}") from exc
        plans.append((s, main, saved, v, url, digest))
        log(f"{'promote' if saved is not None else 'new'} {s['id']} {v}")
    if check or not plans:
        return None

    out = Path(out).absolute()
    if basepath is not None and basepath.name == "catalog.json" and out.resolve() == basepath.parent:
        raise ValueError("Use a staging directory separate from the live catalog directory")
    if out.is_symlink():
        raise ValueError("Staging directory cannot be a symbolic link")
    out.mkdir(parents=True, exist_ok=True)
    mods = out / "mods"
    if mods.is_symlink():
        raise ValueError("Staging mods cannot be a symbolic link")
    mods.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".build-", dir=out) as tmp:
        tmp = Path(tmp)
        stage_mods = tmp / "mods"
        stage_mods.mkdir()
        (tmp / "inventory").mkdir()
        changed = set()
        for s, main, saved, version, url, expected_digest in plans:
            key = s["id"].casefold()
            entry = saved
            if saved is None:
                with tempfile.TemporaryDirectory(dir=tmp) as folder:
                    folder = Path(folder)
                    zipped = folder / "release.zip"
                    web.file(url, zipped, LIMIT)
                    if expected_digest and sha(zipped) != expected_digest:
                        raise ValueError(f"{s['id']}: upstream SHA-256 mismatch")
                    inspect_zip(zipped)
                    unpacked = folder / "unpacked"
                    unpacked.mkdir()
                    safe_extract(zipped, unpacked)
                    source_dir = mod_folder(unpacked, s)
                    with (source_dir / "mod.json").open("rb") as f:
                        manifest = document(f)
                    meta = read_manifest(manifest, source_dir.name)
                    if (meta["schema_version"] != 1 or meta["id"].casefold() != key
                            or version_tuple(meta["version"]) != version_tuple(version)):
                        raise ValueError(f"{s['id']}: manifest ID or version differs from release")
                    if main is not None and source_dir.name != main["folder"]:
                        # Fix casing/wrapper names, not the manifest or any payload contents.
                        renamed = folder / "canonical"
                        renamed.mkdir()
                        source_dir = source_dir.rename(renamed / Client(tmp, "")._folder(main["folder"]))
                    got, entry = make_entry(source_dir, stage_mods)
                    if got != key:
                        raise ValueError("Packaged ID differs from source ID")
                    entry["archive"] = "mods/" + entry["archive"].split("/", 1)[1]
            channel = s.get("channel", entry.get("channel", "normal"))
            if saved is not None:
                alternate.remove(saved)
                entry = dict(saved)
            if channel != "normal":
                entry["channel"] = channel
            else:
                entry.pop("channel", None)
            if main is None:
                primary.append(entry)
            elif s.get("promote", False):
                if main["manifest"].get("schema_version") != 1:
                    raise ValueError(f"{s['id']}: legacy default cannot be retained as an alternate without migration")
                primary[primary.index(main)] = entry
                alternate.append(main)
            else:
                alternate.append(entry)
            changed.add((key, version_tuple(version)))
        if not alternate and "releases" not in base_doc:
            doc.pop("releases")
        payload = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(payload) > INDEX_LIMIT:
            raise ValueError("Catalog too large")
        index = tmp / "catalog.json"
        index.write_bytes(payload)
        runner = Client(tmp / "inventory", cfg["game_version"])
        runner.catalog = load_catalog(runner, str(index))
        changed_ids = {key for key, _ in changed}
        for row in runner.catalog:
            if row["manifest"]["schema_version"] and row["id"] in changed_ids and (row["id"], version_tuple(row["version"])) in changed:
                dep = plan_install(runner, row, {})
                log("plan " + row["id"] + ": " + ", ".join(f"{r['id']}@{r['version']}" for r in dep))
        for row in primary + alternate:
            dest = tmp / row["archive"]
            if not dest.exists():
                reused = mods / dest.name
                if reused.is_symlink() or reused.exists():
                    verify_blob(reused, row)
                    os.link(reused, dest)
                elif basepath is not None:
                    src = basepath.parent.joinpath(*baseline[row["archive"]].split("/"))
                    verify_blob(src, row)
                    shutil.copyfile(src, dest)
                else:
                    web.file(urllib.parse.urljoin(base, baseline[row["archive"]]), dest, row["bytes"])
            verify_blob(dest, row)
        for row in runner.catalog:
            if row["manifest"]["schema_version"] and row["id"] in changed_ids and (row["id"], version_tuple(row["version"])) in changed:
                download(runner, row, tmp / "unused")
        # No candidate index is visible before *all* available archives are complete.
        for row in primary + alternate:
            src = tmp / row["archive"]
            dest = out / row["archive"]
            if dest.is_symlink() or dest.exists():
                verify_blob(dest, row)
            else:
                install_immutable(src, dest, row["sha256"])
        version = hashlib.sha256(payload).hexdigest()
        result = out / f"catalog-{version}.json"
        install_immutable(index, result, version)
    log("candidate " + str(result))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--base", help="Override the local or HTTPS baseline index")
    parser.add_argument("--out", type=Path, required=True, help="Private staging directory")
    parser.add_argument("--check", action="store_true", help="Discover releases only, no ZIP downloads or writes")
    args = parser.parse_args()
    try:
        cfg = config_at(args.config)
        base = args.base or cfg.get("base_catalog")
        if not isinstance(base, str) or not base:
            raise ValueError("Set base_catalog or pass --base")
        if not args.base and not base.startswith("https://"):
            base = str(args.config.resolve().parent / base)
        probe(cfg, base, args.out, check=args.check)
    except Exception as exc:
        import sys
        print("FAIL:", exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
