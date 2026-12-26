"""Minimal setuptools build_py hook to package sulde_no_bytecode.pth into site-packages."""

from __future__ import annotations

from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py

_PTH_FILENAME = "sulde_no_bytecode.pth"
_PTH_FALLBACK_LINE = (
    'import os, sys; (setattr(sys, "dont_write_bytecode", True), '
    'os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1") or '
    'os.environ.__setitem__("PYTHONDONTWRITEBYTECODE", "1")) '
    'if os.environ.get("SULDE_ALLOW_BYTECODE") != "1" and '
    'os.path.basename(sys.argv[0] if sys.argv else "").lower().startswith("sulde") '
    "else None\n"
)


class _BuildPyWithNoBytecodePth(_build_py):
    """Install scoped sulde_no_bytecode.pth at wheel root (site-packages)."""

    def run(self) -> None:
        super().run()
        if self.dry_run:
            return
        build_dir = Path(self.build_lib)
        build_dir.mkdir(parents=True, exist_ok=True)
        source = Path(__file__).resolve().with_name(_PTH_FILENAME)
        content = source.read_text(encoding="utf-8") if source.is_file() else _PTH_FALLBACK_LINE
        (build_dir / _PTH_FILENAME).write_bytes(content.replace("\r\n", "\n").encode("utf-8"))

    def get_outputs(self, include_bytecode: bool = True) -> list[str]:
        outputs = list(super().get_outputs(include_bytecode=include_bytecode))
        pth_output = str(Path(self.build_lib) / _PTH_FILENAME)
        if pth_output not in outputs:
            outputs.append(pth_output)
        return outputs


if __name__ == "__main__":
    setup(
        license="MIT",
        url="https://github.com/EthanReedLabs/sulde",
        cmdclass={"build_py": _BuildPyWithNoBytecodePth},
    )
