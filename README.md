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
