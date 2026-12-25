#!/usr/bin/env python3
"""
Safely extract Source.zip into an isolated temporary directory and auto-detect
the Android project root directory without relying on ZIP internal layout.

Security protections:
- Rejects path traversal (../, absolute paths, drive letters)
- Rejects symbolic links and special file types
- Enforces reasonable decompression size and ratio limits (zip-bomb guard)
- Extracts only into the specified destination directory outside the repo
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import shutil
import stat
import sys
import zipfile
from pathlib import Path

IGNORED_DIR_NAMES = {
    "__MACOSX",
    ".git",
    ".gradle",
    ".idea",
    ".cxx",
    ".externalNativeBuild",
    "build",
    "node_modules",
}

SETTINGS_FILES = ("settings.gradle.kts", "settings.gradle")
BUILD_FILES = ("build.gradle.kts", "build.gradle")

MAX_TOTAL_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
MAX_FILE_COUNT = 100_000
MAX_COMPRESSION_RATIO = 200


class ExtractError(RuntimeError):
    """Raised when ZIP extraction or root detection fails."""


def normalize_member_name(name: str) -> str:
    """Validate and normalize a ZIP member path using POSIX rules."""
    if "\x00" in name:
        raise ExtractError(f"ZIP entry contains NUL byte: {name!r}")

    # Convert Windows backslashes to forward slashes for uniform checking
    normalized = name.replace("\\", "/")

    # Reject Windows drive letters (e.g., C:/...)
    if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
        raise ExtractError(f"Absolute Windows path rejected in ZIP: {name}")

    if normalized.startswith("/"):
        raise ExtractError(f"Absolute path rejected in ZIP: {name}")

    parts = normalized.split("/")
    for part in parts:
        if part == "..":
            raise ExtractError(f"Path traversal ('..') rejected in ZIP: {name}")

    cleaned = posixpath.normpath(normalized)
    if cleaned == ".." or cleaned.startswith("../") or cleaned.startswith("/"):
        raise ExtractError(f"Unsafe path rejected in ZIP: {name}")

    return cleaned


def is_symlink_or_special(info: zipfile.ZipInfo) -> bool:
    """Detect POSIX symlinks or special device files stored in external_attr."""
    unix_mode = info.external_attr >> 16
    if unix_mode == 0:
        return False
    file_type = stat.S_IFMT(unix_mode)
    if file_type == 0:
        return False
    # Allow only regular files and directories
    return file_type not in (stat.S_IFREG, stat.S_IFDIR)


def safe_extract(zip_path: Path, dest_dir: Path) -> int:
    """Safely extract zip_path into dest_dir. Returns number of extracted files."""
    if not zip_path.is_file():
        raise ExtractError(f"ZIP file not found: {zip_path}")

    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()

    extracted_files = 0
    total_uncompressed = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_FILE_COUNT:
                raise ExtractError(
                    f"ZIP contains too many entries ({len(infos)} > {MAX_FILE_COUNT})."
                )

            for info in infos:
                # Skip macOS metadata noise safely
                raw_norm = info.filename.replace("\\", "/")
                if raw_norm.startswith("__MACOSX/") or raw_norm == "__MACOSX":
                    continue

                if is_symlink_or_special(info):
                    raise ExtractError(
                        f"Symlink or special file rejected in ZIP: {info.filename}"
                    )

                cleaned = normalize_member_name(info.filename)
                if cleaned == ".":
                    continue

                # Zip-bomb checks
                if info.file_size < 0 or info.compress_size < 0:
                    raise ExtractError(f"Invalid size metadata in ZIP: {info.filename}")
                total_uncompressed += info.file_size
                if total_uncompressed > MAX_TOTAL_UNCOMPRESSED_BYTES:
                    raise ExtractError(
                        f"Total uncompressed size exceeds limit "
                        f"({MAX_TOTAL_UNCOMPRESSED_BYTES} bytes)."
                    )
                if (
                    info.file_size > 10 * 1024 * 1024
                    and info.compress_size > 0
                    and (info.file_size / info.compress_size) > MAX_COMPRESSION_RATIO
                ):
                    raise ExtractError(
                        f"Suspicious compression ratio detected (possible zip bomb): "
                        f"{info.filename}"
                    )

                target_path = (dest_resolved / cleaned).resolve()
                try:
                    target_path.relative_to(dest_resolved)
                except ValueError as exc:
                    raise ExtractError(
                        f"Target path escapes extraction root: {info.filename}"
                    ) from exc

                if info.is_dir():
                    target_path.mkdir(parents=True, exist_ok=True)
                    continue

                target_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target_path, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)

                # Restore safe executable bit (e.g., gradlew) without setuid/setgid/sticky
                unix_mode = info.external_attr >> 16
                if unix_mode & 0o111:
                    os.chmod(target_path, 0o755)
                else:
                    os.chmod(target_path, 0o644)

                extracted_files += 1
    except zipfile.BadZipFile as exc:
        raise ExtractError(f"Invalid or corrupted ZIP archive: {exc}") from exc

    return extracted_files


def has_android_markers(directory: Path) -> bool:
    """Return True if a directory tree under `directory` looks like an Android project."""
    # Check direct build files first
    for build_name in BUILD_FILES:
        bf = directory / build_name
        if bf.is_file():
            try:
                text = bf.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if any(
                token in text
                for token in (
                    "com.android.application",
                    "com.android.library",
                    "com.android.tools.build:gradle",
                    "android {",
                    "android{",
                )
            ):
                return True

    # Check common module subdirectories (depth <= 2) for Android plugins/manifests
    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIR_NAMES]
        rel_depth = len(Path(root).relative_to(directory).parts)
        if rel_depth > 3:
            dirs[:] = []
            continue
        if "AndroidManifest.xml" in files:
            return True
        for build_name in BUILD_FILES:
            if build_name in files:
                bf = Path(root) / build_name
                try:
                    text = bf.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if any(
                    token in text
                    for token in (
                        "com.android.application",
                        "com.android.library",
                        "com.android.tools.build:gradle",
                    )
                ):
                    return True
    return False


def has_app_module(directory: Path) -> bool:
    """Return True if an Android application module exists under `directory`."""
    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if d not in IGNORED_DIR_NAMES]
        rel_depth = len(Path(root).relative_to(directory).parts)
        if rel_depth > 3:
            dirs[:] = []
            continue
        for build_name in BUILD_FILES:
            if build_name in files:
                bf = Path(root) / build_name
                try:
                    text = bf.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if "com.android.application" in text or "id(\"com.android.application\")" in text or "id 'com.android.application'" in text or 'id "com.android.application"' in text:
                    return True
    return False


def find_project_roots(dest_dir: Path) -> list[Path]:
    """
    Find candidate Android Gradle project roots inside dest_dir.
    Prefers directories containing settings.gradle(.kts).
    Falls back to directories containing root build.gradle(.kts) with Android markers.
    """
    dest_resolved = dest_dir.resolve()
    settings_candidates: list[Path] = []

    for root, dirs, files in os.walk(dest_resolved):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIR_NAMES)
        root_path = Path(root)
        if any(sf in files for sf in SETTINGS_FILES):
            if has_android_markers(root_path):
                settings_candidates.append(root_path)

    # Filter out nested subprojects whose ancestor is already a settings root
    # unless the child looks like an independent app build (e.g., includeBuild or separate sample).
    top_level_settings: list[Path] = []
    for cand in sorted(settings_candidates, key=lambda p: len(p.parts)):
        if any(parent in cand.parents for parent in top_level_settings):
            continue
        top_level_settings.append(cand)

    if top_level_settings:
        return top_level_settings

    # Fallback: no settings.gradle(.kts), look for build.gradle(.kts) roots
    build_candidates: list[Path] = []
    for root, dirs, files in os.walk(dest_resolved):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIR_NAMES)
        root_path = Path(root)
        if any(bf in files for bf in BUILD_FILES) and has_android_markers(root_path):
            build_candidates.append(root_path)

    top_level_build: list[Path] = []
    for cand in sorted(build_candidates, key=lambda p: len(p.parts)):
        if any(parent in cand.parents for parent in top_level_build):
            continue
        top_level_build.append(cand)

    return top_level_build


def write_github_output(output_file: str | None, data: dict[str, str]) -> None:
    if not output_file:
        return
    with open(output_file, "a", encoding="utf-8") as f:
        for k, v in data.items():
            f.write(f"{k}={v}\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Safely extract Source.zip and detect the Android project root."
    )
    parser.add_argument("--zip", required=True, help="Path to Source.zip")
    parser.add_argument(
        "--dest",
        required=True,
        help="Destination temporary directory outside the repository",
    )
    parser.add_argument(
        "--project-root-override",
        default="",
        help="Optional relative path inside the extracted ZIP to use as project root",
    )
    parser.add_argument(
        "--json-out",
        default="",
        help="Optional path to write extraction metadata JSON",
    )
    parser.add_argument(
        "--github-output",
        default=os.environ.get("GITHUB_OUTPUT", ""),
        help="Optional path to GitHub Actions GITHUB_OUTPUT file",
    )
    args = parser.parse_args()

    zip_path = Path(args.zip).resolve()
    dest_dir = Path(args.dest).resolve()

    print(f"[extract] Extracting: {zip_path}")
    print(f"[extract] Target dir: {dest_dir}")

    try:
        file_count = safe_extract(zip_path, dest_dir)
        print(f"[extract] Extracted {file_count} files safely.")

        if args.project_root_override.strip():
            rel = normalize_member_name(args.project_root_override.strip())
            selected = (dest_dir / rel).resolve()
            try:
                selected.relative_to(dest_dir)
            except ValueError as exc:
                raise ExtractError(
                    f"Override project_root escapes extraction directory: {rel}"
                ) from exc
            if not selected.is_dir():
                raise ExtractError(
                    f"Specified project_root override directory does not exist: {rel}"
                )
            candidates = [selected]
            print(f"[extract] Using explicit project_root override: {rel}")
        else:
            candidates = find_project_roots(dest_dir)

        if len(candidates) == 0:
            raise ExtractError(
                "No Android Gradle project root found in Source.zip. "
                "Ensure settings.gradle(.kts) or build.gradle(.kts) with Android configuration exists."
            )

        if len(candidates) > 1:
            # Prefer a single candidate with an application module only if all others lack one
            app_candidates = [c for c in candidates if has_app_module(c)]
            if len(app_candidates) == 1:
                selected = app_candidates[0]
                rel_selected = selected.relative_to(dest_dir).as_posix()
                print(
                    "[extract] Multiple Gradle roots found; "
                    f"uniquely selected the only root containing an Android app module: {rel_selected}"
                )
            else:
                rel_list = [c.relative_to(dest_dir).as_posix() for c in candidates]
                raise ExtractError(
                    "Multiple Android projects detected and target could not be uniquely determined:\n"
                    + "\n".join(f"  - {item}" for item in rel_list)
                    + "\nSpecify the target directory explicitly using 'project_root' "
                    "(workflow_dispatch input or autobuilder.env)."
                )
        else:
            selected = candidates[0]

        rel_root = selected.relative_to(dest_dir).as_posix()
        if rel_root == ".":
            display_root = "./ (ZIP root)"
        else:
            display_root = rel_root

        print(f"[extract] Detected Android project root: {display_root}")

        result = {
            "project_root": str(selected),
            "project_root_rel": rel_root,
            "extracted_dir": str(dest_dir),
            "file_count": str(file_count),
            "candidate_count": str(len(candidates)),
        }

        if args.json_out:
            out_path = Path(args.json_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")

        write_github_output(
            args.github_output or None,
            {
                "project_root": str(selected),
                "project_root_rel": rel_root,
            },
        )
        return 0

    except ExtractError as exc:
        print(f"[extract][ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
