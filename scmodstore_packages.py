"""SCModStore static catalog, package reader, and manifest compatibility."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import urllib.parse
import zipfile

LIMIT = 1024 ** 3
INDEX_LIMIT = 2 * 1024 ** 2
MAX_FILES = 5000
VERSION = r"[0-9]+(?:\.[0-9]+)*"
ID = r"[A-Za-z0-9_-]+"
RESERVED = {".scmodstore.json", "conflict_index.json", "override_manifest.json"}


def version_tuple(value):
    if not isinstance(value, str) or not re.fullmatch(VERSION, value):
        raise ValueError("Expected a numeric dotted version")
    numbers = [int(part) for part in value.split(".")]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)


def range_terms(spec):
    if not isinstance(spec, str):
        raise ValueError("Version range must be text")
    for term in spec.split(",") if spec.strip() else ():
        match = re.fullmatch(r"(>=|<=|==|!=|>|<)?\s*(" + VERSION + ")", term.strip())
        if not match:
            raise ValueError("Invalid version range: " + spec)
        yield match[1] or ">=", version_tuple(match[2])


def satisfies(value, spec):
    terms = list(range_terms(spec))
    if not terms:
        return True
    try:
        actual = version_tuple(value)
    except ValueError:
        return False
    for op, bound in terms:
        if not {">=": actual >= bound, "<=": actual <= bound, "==": actual == bound,
                "!=": actual != bound, ">": actual > bound, "<": actual < bound}[op]:
            return False
    return True


def read_manifest(data, folder):
    if not isinstance(data, dict):
        raise ValueError("Expected a mod.json object")
    schema = data.get("schema_version", 0)
    if type(schema) is not int or schema not in (0, 1):
        raise ValueError("Unsupported mod.json schema")
    fields = {key: data.get(key, "") for key in ("name", "author", "version")}
    if schema == 0:
        fields = {k: v if isinstance(v, str) else "" for k, v in fields.items()}
        return dict(fields, schema_version=0, id=folder, game="", needs={})
    identifier = data.get("id")
    if not isinstance(identifier, str) or not re.fullmatch(ID, identifier):
        raise ValueError("Invalid mod.json id")
    if any(not isinstance(v, str) or not v.strip() for v in fields.values()):
        raise ValueError("Missing mod.json name, version or author")
    version_tuple(fields["version"])
    needs, game = data.get("needs", {}), data.get("game", "")
    list(range_terms(game))
    if not isinstance(needs, dict):
        raise ValueError("needs must map mod IDs to version ranges")
    seen = set()
    for key, spec in needs.items():
        if not re.fullmatch(ID, key) or key.casefold() in seen:
            raise ValueError("Invalid or repeated dependency ID")
        seen.add(key.casefold())
        list(range_terms(spec))
    return dict(fields, id=identifier, schema_version=1, game=game, needs=needs)


def open_asset(manager, source, leaf=None):
    if not isinstance(source, str) or not source:
        raise ValueError("Missing catalog location")
    if leaf and not re.fullmatch(r"(?:packages|mods)/[a-z0-9_-]+-[0-9a-f]{64}\.zip", leaf):
        raise ValueError("Invalid catalog package path")
    if source.lower().startswith(("https://", "http://")):
        parts = urllib.parse.urlsplit(source)
        if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "::1"):
            raise ValueError("Public catalogs require HTTPS")
        if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError("Expected a public HTTPS catalog URL")
        return manager._opener.open(urllib.parse.urljoin(source, leaf) if leaf else source, timeout=30)
    path = Path(source)
    if not path.is_absolute() or str(path).startswith(("\\\\", "//")):
        raise ValueError("Choose an absolute local catalog path or HTTPS")
    return (path.parent.joinpath(*leaf.split("/")) if leaf else path).open("rb")


def load_catalog(manager, source):
    with open_asset(manager, source) as stream:
        data = stream.read(INDEX_LIMIT + 1)
    if len(data) > INDEX_LIMIT:
        raise ValueError("Catalog exceeds size limit")
    document = json.loads(data.decode("utf-8-sig"))
    if not isinstance(document, dict) or type(document.get("schema_version")) is not int or document["schema_version"] != 1:
        raise ValueError("Unknown catalog format")
    items = document.get("mods")
    if not isinstance(items, list) or len(items) > 5000:
        raise ValueError("Invalid catalog list")
    rows, seen, folders = [], set(), set()
    primary = items
    additional = document.get("releases", [])
    if not isinstance(additional, list) or len(primary) + len(additional) > 5000:
        raise ValueError("Invalid alternate releases")
    items = [(raw, True) for raw in primary] + [(raw, False) for raw in additional]
    primaries, versions = {}, set()
    for raw, preferred in items:
        folder = raw["folder"]
        manager._folder(folder)
        meta = read_manifest(raw["manifest"], folder)
        key = meta["id"].lower() if meta["schema_version"] else state_id(meta["id"])
        digest = raw["sha256"]
        version_key = (key, version_tuple(meta["version"]) if meta["schema_version"] else meta["version"])
        channel = raw.get("channel", "normal")
        if channel not in ("normal", "recommended", "preview", "legacy") or version_key in versions:
            raise ValueError("Invalid channel or repeated release version")
        if preferred:
            if key in seen or folder.casefold() in folders:
                raise ValueError("Repeated catalog ID or folder")
            primaries[key] = folder
        elif not meta["schema_version"] or primaries.get(key) != folder:
            raise ValueError("An alternate release must match its primary ID and folder")
        versions.add(version_key)
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Invalid ZIP digest")
        filename = key + "-" + digest + ".zip"
        leaf = raw["archive"]
        if leaf not in ("packages/" + filename, "mods/" + filename) or raw["install_mode"] not in ("standard", "override"):
            raise ValueError("Invalid ZIP descriptor")
        for name, limit in (("bytes", LIMIT), ("file_count", MAX_FILES)):
            if type(raw[name]) is not int or not 0 < raw[name] <= limit:
                raise ValueError("Invalid ZIP " + name)
        seen.add(key)
        folders.add(folder.casefold())
        rows.append(dict(id=key, name=meta["name"] or folder, version=meta["version"] or "0",
                         folder_name=folder, source_folder=folder, manifest=meta, archive=leaf, revision=digest,
                         bytes=raw["bytes"], file_count=raw["file_count"], description=str(raw.get("description", "")),
                         install_mode=raw["install_mode"], source=source, preferred=preferred, channel=channel))
    bind_folders(manager, rows)
    return rows


def state_id(name):
    # Match the legacy repository reader when only a folder name identifies a mod.
    key = re.sub(r"[^a-z0-9_-]", "_", name.lower()).strip("_-") or "mod"
    if key != name.lower():
        key = key[:80] + "_" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    return key


def installed_manifests(manager):
    records = {}
    for folder in Path(manager.mods_dir).iterdir():
        if folder.name.startswith(".") or not folder.is_dir() or folder.resolve() != folder.absolute():
            continue
        path = folder / "mod.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > INDEX_LIMIT:
            continue
        try:
            meta = read_manifest(json.loads(path.read_text(encoding="utf-8-sig")), folder.name)
        except (OSError, ValueError):
            continue
        records.setdefault(meta["id"].casefold(), []).append((folder.name, meta))
    return records


def bind_folders(manager, rows):
    existing = installed_manifests(manager)
    booked = {}
    for row in rows:
        key = row["manifest"]["id"].casefold()
        matches = existing.get(key, [])
        if len(matches) > 1:
            raise ValueError("Multiple installed folders claim " + key)
        folder = matches[0][0] if matches else row["folder_name"]
        for previous_id, entry in manager.installed.items():
            if previous_id.casefold() == row["id"] or entry["install_dir"].casefold() == folder.casefold():
                row["id"], folder = previous_id, entry["install_dir"]
                break
        owner = booked.get(folder.casefold())
        if owner is not None and owner != key:
            raise ValueError("Multiple packages target " + folder)
        booked[folder.casefold()] = key
        row["folder_name"] = folder


def requirements(manager, row, inventory=None, russian=False):
    meta = row["manifest"]
    warnings, blockers = [], []
    if meta["schema_version"] and row["folder_name"].casefold() != meta["id"].casefold():
        warnings.append(("Папка {} объявляет ID {}" if russian else "Folder {} declares ID {}").format(row["folder_name"], meta["id"]))
    if meta["game"] and not satisfies(manager.game_version, meta["game"]):
        warnings.append(("Игра {} / требуется {}" if russian else "Game {} / required {}").format(manager.game_version or "?", meta["game"]))
    if meta["needs"]:
        active = {f.casefold() for f in manager.read_enabled()}
        existing = inventory if inventory is not None else installed_manifests(manager)
        for key, spec in meta["needs"].items():
            matches = existing.get(key.casefold(), [])
            if (len(matches) != 1 or matches[0][0].casefold() not in active
                    or not satisfies(matches[0][1]["version"], spec)):
                blockers.append(("Установите и включите " if russian else "Install and enable ") + key + (" " + spec if spec else ""))
    return warnings, blockers


def download(manager, row, destination):
    expected = row["bytes"]
    with tempfile.TemporaryFile(dir=Path(destination).parent) as spool:
        sha = hashlib.sha256()
        size = 0
        with open_asset(manager, row["source"], row["archive"]) as response:
            while True:
                if manager._cancel.is_set():
                    raise ValueError("Download cancelled")
                chunk = response.read(128 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > expected:
                    raise ValueError("ZIP exceeds catalog size")
                sha.update(chunk)
                spool.write(chunk)
        if size != expected or sha.hexdigest() != row["revision"]:
            raise ValueError("ZIP size or SHA-256 does not match catalog")
        with zipfile.ZipFile(spool) as bundle:
            files, seen = [], set()
            expanded = 0
            for member in bundle.infolist():
                parts = manager._safe_parts(member.filename)
                kind = stat.S_IFMT(member.external_attr >> 16)
                if (member.is_dir() or kind not in (0, stat.S_IFREG) or member.flag_bits & 1
                        or any(part.startswith(".") for part in parts)
                        or member.filename.casefold() in RESERVED or member.filename.casefold() in seen):
                    raise ValueError("Unexpected or duplicate package member")
                seen.add(member.filename.casefold())
                expanded += member.file_size
                files.append(member.filename)
                if expanded > LIMIT or len(files) > MAX_FILES:
                    raise ValueError("ZIP expansion limit exceeded")
            if len(files) != row["file_count"] or "mod.json" not in files:
                raise ValueError("ZIP file count or manifest mismatch")
            if bundle.getinfo("mod.json").file_size > INDEX_LIMIT:
                raise ValueError("Manifest exceeds size limit")
            actual = read_manifest(json.loads(bundle.read("mod.json").decode("utf-8-sig")), row["source_folder"])
            if actual != row["manifest"]:
                raise ValueError("ZIP manifest differs from catalog")
            is_override = any(path.casefold().startswith("game/") for path in files)
            if is_override != (row["install_mode"] == "override"):
                raise ValueError("ZIP install mode differs from catalog")
            manager._download_files(row, destination, files, bundle.open)


def installed_candidate(key, pair):
    folder, meta = pair
    return dict(id=key, folder_name=folder, manifest=meta, version=meta["version"])


def release_order(row):
    # The catalog operator's default beats a higher preview or legacy version.
    try:
        version = version_tuple(row["version"])
    except ValueError:
        version = ()
    return (row.get("channel") != "preview", row.get("preferred", True), version)


def plan_install(manager, target, inventory=None):
    """Resolve the entire graph, then return missing archives in dependency order."""
    inventory = installed_manifests(manager) if inventory is None else inventory
    primary = target["manifest"]["id"].casefold()
    active = {name.casefold() for name in manager.read_enabled()} | {x.casefold() for x in manager._active_folders}
    for matches in inventory.values():
        for folder, meta in matches:
            if folder.casefold() in active and folder.casefold() != target["folder_name"].casefold():
                for key, spec in meta["needs"].items():
                    if key.casefold() == primary and not satisfies(target["version"], spec):
                        raise ValueError("{} requires {} {}".format(folder, key, spec))
    available = {}
    for row in manager.catalog:
        if "archive" in row:
            available.setdefault(row["manifest"]["id"].casefold(), []).append(row)
    for choices in available.values():
        choices.sort(key=release_order, reverse=True)
    budget = [500]
    def compatible(row):
        spec = row["manifest"]["game"]
        return not spec or satisfies(manager.game_version, spec)
    if not compatible(target):
        raise ValueError("Game {} / required {}".format(manager.game_version or "?", target["manifest"]["game"]))
    def solve(chosen, pending):
        if not pending:
            return chosen
        budget[0] -= 1
        if budget[0] < 0:
            raise RuntimeError("Dependency graph too large")
        key, label, spec, trail = pending[0]
        if key in trail or len(trail) >= 48:
            raise ValueError("Circular or too deep dependency: " + label)
        if key in chosen:
            if not satisfies(chosen[key]["version"], spec):
                raise ValueError("Conflicting dependency: {} {}".format(label, spec))
            return solve(chosen, pending[1:])
        already = inventory.get(key, [])
        if already:
            if len(already) != 1:
                raise ValueError("Multiple installed copies of " + label)
            # Do not silently downgrade, overwrite, or replace a player's mods.
            choices = [installed_candidate(key, already[0])]
        else:
            choices = [row for row in available.get(key, []) if row.get("channel") != "preview"]
        last = None
        for row in choices:
            if not compatible(row) or not satisfies(row["version"], spec):
                continue
            requirements = [(name.casefold(), name, rule, trail + (key,))
                            for name, rule in row["manifest"]["needs"].items()]
            try:
                return solve({**chosen, key: row}, requirements + pending[1:])
            except ValueError as error:
                last = error
        if last:
            raise last
        if already:
            raise ValueError("Installed {} {} does not meet {}; choose a compatible version".format(
                label, already[0][1]["version"], spec))
        raise ValueError("Install and enable {} {}; no compatible non-preview release in the catalog".format(label, spec))
    requirements = [(key.casefold(), key, spec, (primary,)) for key,spec in target["manifest"]["needs"].items()]
    resolved = solve({primary: target}, requirements)
    order, seen, walking = [], set(), set()
    def visit(key):
        if key in walking:
            raise ValueError("Circular dependency: " + key)
        if key in seen:
            return
        walking.add(key)
        row = resolved[key]
        for dep in row["manifest"]["needs"]:
            visit(dep.casefold())
        walking.remove(key)
        seen.add(key)
        if "archive" in row:
            order.append(row)
    visit(primary)
    return order


def expand_selection(manager, selected):
    """Enable compatible installed dependencies together when the user applies changes."""
    installed = installed_manifests(manager)
    records = {folder.casefold(): (folder, meta) for copies in installed.values() for folder, meta in copies}
    chosen = set(selected)
    done, visiting = set(), set()
    def visit(folder):
        key = folder.casefold()
        if key in visiting or len(visiting) >= 48:
            raise ValueError("Circular or too deep dependency: " + folder)
        if key in done or key not in records:
            return
        visiting.add(key)
        for label, spec in records[key][1]["needs"].items():
            matches = installed.get(label.casefold(), [])
            if len(matches) != 1 or not satisfies(matches[0][1]["version"], spec):
                raise ValueError("{} requires {} {}".format(folder, label, spec))
            dependency, meta = matches[0]
            if meta["game"] and not satisfies(manager.game_version, meta["game"]):
                raise ValueError("{} is not compatible with this game version".format(label))
            chosen.add(dependency)
            visit(dependency)
        visiting.remove(key)
        done.add(key)
    managed = {entry["install_dir"].casefold() for entry in manager.installed.values()}
    for folder in selected:
        if folder.casefold() in managed:
            visit(folder)
    return chosen


def selection_problems(manager, selected):
    # Preview only: no files or selections are changed by the confirmation dialog.
    valid, removed = set(selected), {}
    managed = {entry["install_dir"].casefold() for entry in manager.installed.values()}
    for folder in sorted(selected, key=str.casefold):
        if folder.casefold() not in managed:
            continue
        try:
            expand_selection(manager, {folder})
        except ValueError as error:
            valid.discard(folder)
            removed[folder] = str(error)
    return valid, removed
