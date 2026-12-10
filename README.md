# SCModStore

SCModStore is an in-game mod catalog and installer for **Saintly Corruption 0.15 on PC**.

[Download SCModStore 0.4.0](https://github.com/SC-Modding/SCModStore/releases/tag/v0.4.0)

## Install

1. Close the game.
2. Extract the release ZIP into the game's `mods` folder. You should have `mods/SCModStore/mod.json`.
3. Start the game, enable **SCModStore** in **Modifications**, then select **Apply and Restart**.
4. Open **Modifications → SCModStore**. After downloading a mod, select it in Modifications and apply to load it.

The Store reads the [public catalog](https://scmodding.ru/catalog.json) and needs no GitLab account or access token. SC Mod Kit is only needed by mods that declare it as a dependency.

This repository contains the Store source and release downloads. The game and other mods are not included.

## Build from source

Use Python 3.11 or later and your own copy of Saintly Corruption 0.15 on Windows.

```powershell
$env:RENPY_GAME_ROOT = 'D:\path\to\SaintlyCorruption'
python -B build.py
```

The build produces `build/SCModStore.zip`. Edit `SCModStore.rpy` rather than the generated `scmodstore_core.py`.

The first source commit is the pre-fix 0.4.0 test build. The next commit contains the code behind the published 0.4.0 ZIP.

## Keep the catalog up to date from release pages

`sync_releases.py` updates an existing catalog from the mods' own release pages, so a new version reaches the Store
without anyone repacking it by hand. `sources.json` lists, per mod ID, where its author releases it (a GitHub repo or
a GitLab project such as gitgud.io) and the release file to take (`{version}` is the release tag without its `v`).

```powershell
python -B sync_releases.py <catalog folder> sources.json --dry-run
python -B sync_releases.py <catalog folder> sources.json
```

The catalog folder holds `catalog.json` and `packages/`. For each mod whose latest release is newer than its entry,
it downloads the release file, checks that its `mod.json` has the same ID and the release's version, packs it with
`publish_catalog.py`'s `make_entry` and puts it in place of the old entry, keeping that entry's channel. Mods not in
`sources.json`, and the alternate `releases`, are left as they are. A mod that fails is reported and keeps its old
entry; the exit code is 1 then. Old package files are not deleted. It can run from cron on the server that serves
the catalog. Only GitHub's and GitLab's public APIs are used, no account; set `GITHUB_TOKEN` past GitHub's rate limit.

Adding a mod is one line in `sources.json`, so add only authors you trust: their releases go into the catalog
without review. Tests: `python -B -m unittest discover tests`.

## Stage catalog updates for review

For VPS deployments, use `catalog_updater.py` with `config.example.json`.
It builds a candidate in a separate directory, keeps previous releases
available, and uses the live `mods/` layout. It does not publish to the live site.
See [Catalog updater setup and publishing workflow](CATALOG_UPDATER.md).
