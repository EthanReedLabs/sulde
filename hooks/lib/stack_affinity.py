"""Workspace tech-stack affinity and cross-stack KB noise suppression."""

from __future__ import annotations

import os
from pathlib import Path
import re
import stat
from typing import Any, Mapping, Sequence

try:
    from sulde.platform.path_guard import (
        is_reparse_or_symlink as _is_reparse_or_symlink,
        read_bounded_regular_bytes as _read_bounded_regular_bytes,
    )
except ImportError:
    _is_reparse_or_symlink = None  # type: ignore[assignment]
    _read_bounded_regular_bytes = None  # type: ignore[assignment]


MOBILE_PLATFORMS = frozenset({"harmonyos", "ios", "android", "flutter"})
MOBILE_CANDIDATE_PLATFORMS = MOBILE_PLATFORMS | frozenset({"mobile_generic"})
NON_MOBILE_STACKS = frozenset({"python", "node", "web", "taro", "rust", "go"})
_MONOREPO_SUBDIRS: tuple[str, ...] = (
    "frontend",
    "backend",
    "web",
    "server",
    "client",
    "api",
    "app",
    "packages",
)
MAX_MANIFEST_BYTES = 131_072
MAX_ROOT_ENTRIES = 256
_FILE_ATTR_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

_EXPLICIT_PLATFORM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "harmonyos",
        re.compile(
            r"\b(?:harmonyos|harmony\s*os|harmony|arkui|arkts|hvigor|ohos|abilitystage)\b"
            r"|鸿蒙|方舟\s*ui|元服务",
            re.IGNORECASE,
        ),
    ),
    (
        "ios",
        re.compile(
            r"\b(?:ios|swift|swiftui|xcode|uikit|cocoapods|xcframework|tca|composable\s+architecture)\b"
            r"|苹果\s*ios",
            re.IGNORECASE,
        ),
    ),
    (
        "android",
        re.compile(
            r"\b(?:android|kotlin|jetpack(?:\s+compose)?|gradle|apk|aab|androidx)\b|安卓",
            re.IGNORECASE,
        ),
    ),
    (
        "flutter",
        re.compile(r"\b(?:flutter|dart|pubspec)\b", re.IGNORECASE),
    ),
    (
        "mobile_generic",
        re.compile(
            r"\b(?:wizard[\s-]?viewmodel|viewmodel|uiviewcontroller|navhost)\b",
            re.IGNORECASE,
        ),
    ),
)

_CANDIDATE_PATH_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("mobile_generic", ("platform-kb/mobile-android-ios/", "03-跨端一致性工程/双端进场动画", "04-移动端缓存架构")),
    ("harmonyos", ("platform-kb/harmony/", "/harmonyos/", "/harmony/", "06-harmonyos", "harmonyos-arkui")),
    ("ios", ("platform-kb/ios/", "02-ios-tca", "/ios/", "/ios媒体", "-ios-")),
    ("android", ("platform-kb/android/", "/android/", "01-android", "/android构建", "-android-")),
    ("flutter", ("platform-kb/flutter/", "/flutter/", "-flutter-")),
)

_CANDIDATE_MARKER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("harmonyos", re.compile(r"\b(?:arkui|arkts|hvigor|harmonyos|ohos)\b|鸿蒙", re.IGNORECASE)),
    (
        "ios",
        re.compile(
            r"\b(?:swiftui|uikit|xcode|cocoapods|02-ios-tca|iphoneos)\b"
            r"|(?:^|[\s/_\-])ios(?=$|[\s/_\-\u4e00-\u9fff])",
            re.IGNORECASE,
        ),
    ),
    (
        "android",
        re.compile(
            r"\b(?:jetpack\s+compose|androidmanifest|androidx|exoplayer|recyclerview|viewpager2|"
            r"bottomnavigationview|linearlayout)\b"
            r"|(?:^|[\s/_\-])android(?=$|[\s/_\-\u4e00-\u9fff])",
            re.IGNORECASE,
        ),
    ),
    ("flutter", re.compile(r"\b(?:flutter\s+widget|pubspec\.yaml|dart\s+flutter)\b", re.IGNORECASE)),
    ("mobile_generic", re.compile(r"\b(?:wizard[\s-]?viewmodel|viewmodel)\b", re.IGNORECASE)),
)


def _unsafe_path(path: Path) -> bool:
    if _is_reparse_or_symlink is not None:
        return bool(_is_reparse_or_symlink(path))
    try:
        is_junc = getattr(os.path, "isjunction", None)
        if path.is_symlink() or (callable(is_junc) and is_junc(path)):
            return True
        st = os.lstat(path)
        return stat.S_ISLNK(st.st_mode) or bool(
            getattr(st, "st_file_attributes", 0) & _FILE_ATTR_REPARSE
        )
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, ValueError):
        return True


def _safe_regular_file(path: Path) -> bool:
    if _unsafe_path(path):
        return False
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _safe_dir(path: Path) -> bool:
    if _unsafe_path(path):
        return False
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def _is_existing_safe_dir(cwd: str | Path | None) -> bool:
    raw = str(cwd or "").strip()
    if not raw:
        return False
    return _safe_dir(Path(raw))


def _read_bounded_text(path: Path, root: Path) -> str:
    if not _safe_regular_file(path):
        return ""
    try:
        if _read_bounded_regular_bytes is not None:
            raw = _read_bounded_regular_bytes(path, limit=MAX_MANIFEST_BYTES, stop_at=root)
        else:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
            fd = os.open(str(path), flags)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MANIFEST_BYTES:
                    return ""
                raw = os.read(fd, MAX_MANIFEST_BYTES)
            finally:
                os.close(fd)
        return raw.decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return ""


def _has_xcode_project(root: Path) -> bool:
    try:
        with os.scandir(root) as entries:
            for idx, entry in enumerate(entries):
                if idx >= MAX_ROOT_ENTRIES:
                    break
                if entry.name.endswith(".xcodeproj") and not _unsafe_path(Path(entry.path)):
                    return True
    except OSError:
        return False
    return False


def _collect_dir_stacks(
    directory: Path, root: Path, stacks: set[str], *, is_root: bool = False
) -> None:
    if any(_safe_regular_file(directory / name) for name in ("pyproject.toml", "requirements.txt", "setup.py")):
        stacks.add("python")
    pkg_json = directory / "package.json"
    if _safe_regular_file(pkg_json):
        stacks.update({"node", "web"})
        if "@tarojs" in _read_bounded_text(pkg_json, root).lower():
            stacks.add("taro")
    if _safe_regular_file(directory / "Cargo.toml"):
        stacks.add("rust")
    if _safe_regular_file(directory / "go.mod"):
        stacks.add("go")
    android_rels = ("build.gradle", "build.gradle.kts", "AndroidManifest.xml")
    if any(_safe_regular_file(directory / rel) for rel in android_rels) or (
        is_root
        and _safe_dir(directory / "app")
        and _safe_dir(directory / "app" / "src")
        and _safe_dir(directory / "app" / "src" / "main")
        and _safe_regular_file(directory / "app" / "src" / "main" / "AndroidManifest.xml")
    ):
        stacks.add("android")
    if (
        _safe_regular_file(directory / "Podfile")
        or _safe_regular_file(directory / "Package.swift")
        or ("ios" not in stacks and _has_xcode_project(directory))
    ):
        stacks.add("ios")
    if _safe_regular_file(directory / "pubspec.yaml"):
        stacks.add("flutter")
    if _safe_regular_file(directory / "module.json5") or _safe_regular_file(directory / "oh-package.json5"):
        stacks.add("harmonyos")


def detect_workspace_stacks(cwd: str | Path | None) -> frozenset[str]:
    """Detect workspace tech stacks from bounded, symlink-safe root and 1-level monorepo manifests."""
    raw = str(cwd or "").strip()
    if not raw:
        return frozenset()
    root = Path(raw)
    if not _safe_dir(root):
        return frozenset()

    stacks: set[str] = set()
    _collect_dir_stacks(root, root, stacks, is_root=True)
    for subdir in _MONOREPO_SUBDIRS:
        sub = root / subdir
        if _safe_dir(sub):
            _collect_dir_stacks(sub, root, stacks)
    return frozenset(stacks)


def extract_explicit_platforms(prompt: Any) -> frozenset[str]:
    """Extract mobile platforms explicitly requested in the user prompt."""
    text = str(prompt or "")[:4096]
    if not text:
        return frozenset()
    return frozenset(name for name, pat in _EXPLICIT_PLATFORM_PATTERNS if pat.search(text))


def candidate_mobile_platform(item: Mapping[str, Any]) -> str | None:
    """Classify a KB candidate's mobile platform (or mobile_generic) from metadata and markers."""
    raw_platform = str(item.get("platform") or "").strip().lower()
    if raw_platform == "harmony":
        return "harmonyos"
    if raw_platform in MOBILE_PLATFORMS:
        return raw_platform

    source_path = str(item.get("source_path") or "").replace("\\", "/").lower()
    path_hits: list[str] = []
    for plat, needles in _CANDIDATE_PATH_HINTS:
        if any(needle in source_path for needle in needles):
            if plat == "mobile_generic":
                return "mobile_generic"
            path_hits.append(plat)
    if len(set(path_hits)) >= 2:
        return "mobile_generic"
    if path_hits:
        return path_hits[0]

    meta = f"{item.get('doc_id', '')} {source_path} {item.get('title', '')}"
    marker_hits: list[str] = []
    for plat, pat in _CANDIDATE_MARKER_PATTERNS:
        if pat.search(meta):
            if plat == "mobile_generic":
                return "mobile_generic"
            marker_hits.append(plat)
    if len(set(marker_hits)) >= 2:
        return "mobile_generic"
    if marker_hits:
        return marker_hits[0]
    return None


def filter_cross_stack_candidates(
    items: Sequence[dict[str, Any]],
    *,
    cwd: str | Path | None = None,
    prompt: Any = "",
    detected_platform: str | None = None,
    exclude_unknown_platform_kb: bool = False,
) -> tuple[list[dict[str, Any]], int]:
    """Filter out mobile cross-stack KB noise unless explicitly mentioned in prompt."""
    stacks = set(detect_workspace_stacks(cwd))
    norm_det = str(detected_platform or "").strip().lower()
    if norm_det == "harmony":
        norm_det = "harmonyos"
    if norm_det in MOBILE_PLATFORMS:
        stacks.add(norm_det)

    explicit = extract_explicit_platforms(prompt)
    # Preserve synthetic/missing-path unit tests unless caller explicitly opts in,
    # while filtering single-platform mobile KB noise on real manifest-less workspaces.
    if not stacks:
        if not (exclude_unknown_platform_kb or _is_existing_safe_dir(cwd)):
            return list(items), 0
        kept_unknown: list[dict[str, Any]] = []
        dropped_unknown = 0
        for item in items:
            cand_plat = candidate_mobile_platform(item)
            if cand_plat in MOBILE_PLATFORMS and cand_plat not in explicit:
                dropped_unknown += 1
            else:
                kept_unknown.append(item)
        return kept_unknown, dropped_unknown

    workspace_mobile = stacks & MOBILE_PLATFORMS
    is_non_mobile = bool(stacks & NON_MOBILE_STACKS) and not workspace_mobile

    kept: list[dict[str, Any]] = []
    dropped = 0
    for item in items:
        cand_plat = candidate_mobile_platform(item)
        if cand_plat is None:
            kept.append(item)
        elif is_non_mobile:
            if cand_plat in explicit or (cand_plat == "mobile_generic" and bool(explicit & MOBILE_CANDIDATE_PLATFORMS)):
                kept.append(item)
            else:
                dropped += 1
        elif workspace_mobile:
            if cand_plat == "mobile_generic" or cand_plat in workspace_mobile or cand_plat in explicit:
                kept.append(item)
            else:
                dropped += 1
        else:
            kept.append(item)
    return kept, dropped
