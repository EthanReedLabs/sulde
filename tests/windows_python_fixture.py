"""Local PE launcher for reviewed Python fake providers; never a real model CLI."""
from io import BytesIO
from pathlib import Path
import sys
import zipfile


def launcher(source: Path, target: Path) -> Path:
    # Reuse pip's bundled, architecture-correct Windows launcher, no compiler or
    # download. This is a disposable fixture executable, not production code.
    from pip._vendor.distlib.scripts import ScriptMaker
    maker = ScriptMaker(None, str(target.parent))
    archive = BytesIO()
    prefix = "import sys\nfor stream in (sys.stdin,sys.stdout,sys.stderr): stream.reconfigure(encoding='utf-8')\n"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("__main__.py", prefix + source.read_text(encoding="utf-8"))
    payload = maker._get_launcher("t") + f'#!"{sys.executable}"\n'.encode("utf-8") + archive.getvalue()
    with target.open("xb") as stream:
        stream.write(payload)
    return target
