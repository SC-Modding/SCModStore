"""Install the built package and migrate the legacy SCModManager folder safely."""
from pathlib import Path
from datetime import datetime
import os, shutil, tempfile
import build

def install():
    root=build.ROOT.resolve();mods=root/'mods';target=mods/'SCModStore'
    if not (root/'SaintlyCorruption.py').is_file() or not (root/'game').is_dir():
        raise RuntimeError('Set RENPY_GAME_ROOT to the intended game directory')
    package=build.WORK/'build/SCModStore'
    assert root == Path(os.environ.get('RENPY_GAME_ROOT',str(build.ROOT))).resolve()
    if not (package/'scmodstore_core.py').is_file():raise RuntimeError('Run python build.py first')
    backup=(root/'scmodstore-install-backups')/datetime.now().strftime('installed-%Y%m%d-%H%M%S')
    backup.mkdir(parents=True)
    selection=mods/'enabled.json'
    if selection.is_file():shutil.copy2(selection,backup/'enabled.json')
    for name in ('SCModManager','SCModStore'):
        folder=mods/name
        if folder.exists():
            if folder.resolve()!=folder.absolute():raise RuntimeError('Linked mod folder rejected')
            shutil.move(str(folder),str(backup/name))
    try:
        shutil.copytree(package,target)
        import runpy
        core=runpy.run_path(str(target/'scmodstore_core.py'))
        manager=core['Manager'](str(root),project='',token='')
        previous=manager.read_enabled()
        renamed=[]
        for name in previous:
            name='SCModStore' if name.casefold() in ('scmodmanager','vn_content_store','scmodstore') else name
            if name not in renamed:renamed.append(name)
        manager._save_enabled(renamed)
        manager._ensure_payload_filter(bool(renamed))
    except Exception:
        # Preserve the failed new package for diagnosis; restore previous folders.
        if target.exists():shutil.move(str(target),str(backup/'failed-new-package'))
        for name in ('SCModManager','SCModStore'):
            if (backup/name).exists():shutil.move(str(backup/name),str(mods/name))
        if (backup/'enabled.json').exists():shutil.copy2(backup/'enabled.json',selection)
        raise
    print('Installed:',target)
    print('Previous package backup:',backup)

if __name__=='__main__':install()
