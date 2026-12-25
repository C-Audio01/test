#!/usr/bin/env python3
"""
Analyze an extracted Android Gradle project (read-only) to determine compatible
build tools and versions without modifying any source or dependency files.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

IGNORED_DIRS = {
    ".git",
    ".gradle",
    ".idea",
    ".cxx",
    ".externalNativeBuild",
    "build",
    "node_modules",
    "__MACOSX",
}


def read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def parse_version_tuple(version: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", version)
    return tuple(int(n) for n in nums[:4]) if nums else ()


def parse_simple_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE override file (autobuilder.env) safely without executing shell."""
    overrides: dict[str, str] = {}
    if not path.is_file():
        return overrides
    for raw_line in read_text_safe(path).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and v:
            overrides[k] = v
    return overrides


def parse_libs_versions_toml(project_root: Path) -> dict[str, str]:
    """Extract [versions] entries from gradle/libs.versions.toml (if present)."""
    versions: dict[str, str] = {}
    toml_path = project_root / "gradle" / "libs.versions.toml"
    if not toml_path.is_file():
        return versions

    in_versions = False
    for raw_line in read_text_safe(toml_path).splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            in_versions = line == "[versions]"
            continue
        if in_versions and "=" in line:
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val:
                versions[key] = val
    return versions


def find_toml_plugins(project_root: Path) -> tuple[str, str]:
    """Return (agp_version, kotlin_version) from libs.versions.toml if resolvable."""
    toml_path = project_root / "gradle" / "libs.versions.toml"
    if not toml_path.is_file():
        return "", ""

    versions = parse_libs_versions_toml(project_root)
    text = read_text_safe(toml_path)

    agp = ""
    kotlin = ""

    for line in text.splitlines():
        s = line.split("#", 1)[0].strip()
        if "com.android.application" in s or "com.android.library" in s or "com.android.tools.build:gradle" in s:
            m_ref = re.search(r'version\.ref\s*=\s*["\']([^"\']+)["\']', s)
            if m_ref and m_ref.group(1) in versions:
                agp = agp or versions[m_ref.group(1)]
            m_ver = re.search(r'version\s*=\s*["\']([0-9][^"\']+)["\']', s)
            if m_ver:
                agp = agp or m_ver.group(1)
        if "org.jetbrains.kotlin.android" in s or "org.jetbrains.kotlin.jvm" in s or "kotlin-gradle-plugin" in s:
            m_ref = re.search(r'version\.ref\s*=\s*["\']([^"\']+)["\']', s)
            if m_ref and m_ref.group(1) in versions:
                kotlin = kotlin or versions[m_ref.group(1)]
            m_ver = re.search(r'version\s*=\s*["\']([0-9][^"\']+)["\']', s)
            if m_ver:
                kotlin = kotlin or m_ver.group(1)

    if not agp:
        for k in ("agp", "androidGradlePlugin", "android_gradle_plugin"):
            if k in versions:
                agp = versions[k]
                break
    if not kotlin:
        for k in ("kotlin", "kotlinVersion", "kotlin_version"):
            if k in versions:
                kotlin = versions[k]
                break

    return agp, kotlin


def extract_gradle_wrapper_version(project_root: Path) -> str:
    prop_file = project_root / "gradle" / "wrapper" / "gradle-wrapper.properties"
    if not prop_file.is_file():
        return ""
    text = read_text_safe(prop_file)
    m = re.search(r"distributionUrl\s*=.*gradle-([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?)-(?:bin|all)\.zip", text)
    return m.group(1) if m else ""


def extract_modules(project_root: Path) -> list[str]:
    """Parse included module paths from settings.gradle(.kts)."""
    modules: list[str] = []
    for name in ("settings.gradle.kts", "settings.gradle"):
        sf = project_root / name
        if not sf.is_file():
            continue
        text = read_text_safe(sf)
        # Match include(":app", ":core") or include ':app', ':core'
        for m in re.finditer(r"include\s*\(?([^\n\)]+)\)?", text):
            chunk = m.group(1)
            for q in re.findall(r'["\'](:?[A-Za-z0-9_.\-:]+)["\']', chunk):
                norm = q if q.startswith(":") else f":{q}"
                if norm not in modules:
                    modules.append(norm)
        break
    return modules


def collect_gradle_files(project_root: Path) -> list[Path]:
    files: list[Path] = []
    for root, dirs, filenames in os.walk(project_root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORED_DIRS)
        rel_depth = len(Path(root).relative_to(project_root).parts)
        if rel_depth > 4:
            dirs[:] = []
            continue
        for fn in filenames:
            if fn in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts", "gradle.properties"):
                files.append(Path(root) / fn)
    return files


def extract_first(patterns: list[str], texts: list[str]) -> str:
    for text in texts:
        for pat in patterns:
            m = re.search(pat, text)
            if m:
                return m.group(1).strip()
    return ""


def recommend_jdk_from_agp_gradle(agp: str, gradle: str) -> str:
    """
    Determine a compatible JDK major version from AGP and Gradle versions
    based on official Android / Gradle compatibility ranges.
    Returns "" if neither is known (caller may default to 17).
    """
    agp_t = parse_version_tuple(agp)
    gr_t = parse_version_tuple(gradle)

    if agp_t:
        major_minor = agp_t[:2]
        if major_minor >= (8, 0):
            return "17"
        if major_minor >= (7, 0):
            return "11"
        return "8"

    if gr_t:
        if gr_t >= (8, 5):
            return "17"
        if gr_t >= (7, 3):
            return "17"
        if gr_t >= (7, 0):
            return "11"
        return "8"

    return "17"


def recommend_gradle_from_agp(agp: str) -> str:
    """
    Conservative fallback Gradle version ONLY when gradlew is absent and
    AGP version is explicitly declared.
    """
    t = parse_version_tuple(agp)
    if not t:
        return ""
    mm = t[:2]
    mapping = {
        (8, 9): "8.11.1",
        (8, 8): "8.10.2",
        (8, 7): "8.9",
        (8, 6): "8.7",
        (8, 5): "8.7",
        (8, 4): "8.6",
        (8, 3): "8.4",
        (8, 2): "8.2",
        (8, 1): "8.0",
        (8, 0): "8.0",
        (7, 4): "7.5",
        (7, 3): "7.4",
        (7, 2): "7.3.3",
        (7, 1): "7.2",
        (7, 0): "7.0.2",
    }
    return mapping.get(mm, "")


def resolve_int_sdk(value: str, props: dict[str, str], toml_versions: dict[str, str]) -> str:
    if not value:
        return ""
    if value.isdigit():
        return value
    if value in props and props[value].isdigit():
        return props[value]
    if value in toml_versions and toml_versions[value].isdigit():
        return toml_versions[value]
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze Android Gradle project settings.")
    parser.add_argument("--project-root", required=True, help="Path to Android project root")
    parser.add_argument("--config-file", default="", help="Optional autobuilder.env override file")
    parser.add_argument("--json-out", default="", help="Path to write JSON analysis output")
    parser.add_argument("--env-out", default="", help="Path to write shell-safe KEY=VALUE file")
    parser.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT", ""))
    args = parser.parse_args()

    project_root = Path(args.project_root).resolve()
    if not project_root.is_dir():
        print(f"[analyze][ERROR] Project root directory not found: {project_root}", file=sys.stderr)
        return 1

    overrides: dict[str, str] = {}
    if args.config_file:
        overrides.update(parse_simple_env_file(Path(args.config_file)))

    # Environment / workflow_dispatch overrides take precedence over config file
    env_override_keys = [
        "TARGET_MODULE",
        "GRADLE_TASK",
        "JDK_VERSION",
        "COMPILE_SDK",
        "BUILD_TOOLS_VERSION",
        "NDK_VERSION",
        "CMAKE_VERSION",
        "GRADLE_VERSION",
        "EXTRA_GRADLE_ARGS",
    ]
    for k in env_override_keys:
        val = os.environ.get(f"OVERRIDE_{k}", "").strip()
        if val:
            overrides[k] = val

    toml_versions = parse_libs_versions_toml(project_root)
    toml_agp, toml_kotlin = find_toml_plugins(project_root)

    gradle_files = collect_gradle_files(project_root)
    gradle_texts = [read_text_safe(p) for p in gradle_files if p.name.startswith(("build.gradle", "settings.gradle"))]
    props_text = read_text_safe(project_root / "gradle.properties")

    # Simple gradle.properties map
    props: dict[str, str] = {}
    for line in props_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        props[k.strip()] = v.strip()

    # Detect application modules
    app_modules: list[str] = []
    for gf in gradle_files:
        if gf.name not in ("build.gradle", "build.gradle.kts"):
            continue
        text = read_text_safe(gf)
        if re.search(r"""(?:id\s*\(?\s*["']com\.android\.application["']|alias\s*\(\s*libs\.plugins\.android\.?application\s*\)|apply\s+plugin\s*:\s*["']com\.android\.application["'])""", text):
            rel_dir = gf.parent.relative_to(project_root)
            if str(rel_dir) == ".":
                app_modules.append(":")
            else:
                app_modules.append(":" + ":".join(rel_dir.parts))

    # Versions
    gradlew_path = project_root / "gradlew"
    has_gradlew = gradlew_path.is_file()
    gradle_version = extract_gradle_wrapper_version(project_root)

    agp_version = toml_agp or extract_first(
        [
            r"""com\.android\.tools\.build:gradle:([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?)""",
            r"""id\s*\(?\s*["']com\.android\.application["']\s*\)?\s+version\s+["']([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?)["']""",
            r"""id\s*\(?\s*["']com\.android\.library["']\s*\)?\s+version\s+["']([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?)["']""",
        ],
        gradle_texts,
    )

    kotlin_version = toml_kotlin or extract_first(
        [
            r"""org\.jetbrains\.kotlin:kotlin-gradle-plugin:([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?)""",
            r"""id\s*\(?\s*["']org\.jetbrains\.kotlin\.android["']\s*\)?\s+version\s+["']([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?)["']""",
            r"""kotlin\s*\(\s*["']android["']\s*\)\s+version\s+["']([0-9]+\.[0-9]+(?:\.[0-9]+)?(?:-[A-Za-z0-9.]+)?)["']""",
            r"""ext\.kotlin_version\s*=\s*["']([0-9][^"']+)["']""",
        ],
        gradle_texts,
    )

    compile_sdk_raw = extract_first(
        [
            r"""compileSdkVersion\s*(?:=|\s)\s*(\d+)""",
            r"""compileSdk\s*(?:=|\s)\s*(\d+)""",
            r"""compileSdk\s*\{\s*version\s*=\s*release\((\d+)\)""",
        ],
        gradle_texts,
    )
    compile_sdk = resolve_int_sdk(compile_sdk_raw, props, toml_versions)

    min_sdk_raw = extract_first(
        [
            r"""minSdkVersion\s*(?:=|\s)\s*(\d+)""",
            r"""minSdk\s*(?:=|\s)\s*(\d+)""",
        ],
        gradle_texts,
    )
    min_sdk = resolve_int_sdk(min_sdk_raw, props, toml_versions)

    target_sdk_raw = extract_first(
        [
            r"""targetSdkVersion\s*(?:=|\s)\s*(\d+)""",
            r"""targetSdk\s*(?:=|\s)\s*(\d+)""",
        ],
        gradle_texts,
    )
    target_sdk = resolve_int_sdk(target_sdk_raw, props, toml_versions)

    build_tools_version = extract_first(
        [
            r"""buildToolsVersion\s*(?:=|\s)\s*["']([0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.]+)?)["']""",
        ],
        gradle_texts,
    )

    ndk_version = extract_first(
        [
            r"""ndkVersion\s*(?:=|\s)\s*["']([0-9]+\.[0-9]+\.[0-9]+)["']""",
        ],
        gradle_texts,
    )

    cmake_version = extract_first(
        [
            r"""cmake\s*\{[^}]*version\s*(?:=|\s)\s*["']([0-9]+\.[0-9]+\.[0-9]+)["']""",
            r"""cmake_minimum_required\s*\(\s*VERSION\s+([0-9]+\.[0-9]+(?:\.[0-9]+)?)""",
        ],
        gradle_texts,
    )

    # Detect native C++/JNI usage
    has_native = False
    for text in gradle_texts:
        if re.search(r"""\b(externalNativeBuild|ndkBuild|cmake|ndk\s*\{|abiFilters)\b""", text):
            has_native = True
            break
    if not has_native:
        for root, dirs, filenames in os.walk(project_root):
            dirs[:] = [d for d in dirs if d not in IGNORED_DIRS]
            if any(fn in ("CMakeLists.txt", "Android.mk", "Application.mk") for fn in filenames):
                has_native = True
                break

    # Detect Jetpack Compose
    has_compose = any(
        re.search(r"""(compose\s*(?:=|\s)\s*true|org\.jetbrains\.kotlin\.plugin\.compose|androidx\.compose)""", t)
        for t in gradle_texts
    )

    # Determine JDK version (prefer explicit JavaVersion / jvmToolchain only if Java 17/21/11)
    detected_jdk = ""
    toolchain_match = extract_first(
        [
            r"""jvmToolchain\s*\(\s*(\d+)\s*\)""",
            r"""JavaLanguageVersion\.of\s*\(\s*(\d+)\s*\)""",
        ],
        gradle_texts,
    )
    if toolchain_match in ("8", "11", "17", "21"):
        detected_jdk = toolchain_match
    else:
        detected_jdk = recommend_jdk_from_agp_gradle(agp_version, gradle_version)

    # Apply explicit overrides
    compile_sdk = overrides.get("COMPILE_SDK", compile_sdk)
    build_tools_version = overrides.get("BUILD_TOOLS_VERSION", build_tools_version)
    ndk_version = overrides.get("NDK_VERSION", ndk_version)
    cmake_version = overrides.get("CMAKE_VERSION", cmake_version)
    gradle_version = overrides.get("GRADLE_VERSION", gradle_version)
    jdk_version = overrides.get("JDK_VERSION", detected_jdk or "17")
    target_module = overrides.get("TARGET_MODULE", "")
    gradle_task = overrides.get("GRADLE_TASK", "")
    extra_gradle_args = overrides.get("EXTRA_GRADLE_ARGS", "")

    if not gradle_task:
        if target_module:
            mod = target_module if target_module.startswith(":") else f":{target_module}"
            gradle_task = f"{mod}:assembleDebug"
        else:
            gradle_task = "assembleDebug"

    # If gradlew is missing and no Gradle version specified, try conservative AGP mapping
    gradle_install_source = "wrapper" if has_gradlew else "missing"
    if not has_gradlew and not gradle_version and agp_version:
        gradle_version = recommend_gradle_from_agp(agp_version)
        if gradle_version:
            gradle_install_source = "inferred-from-agp"
    elif not has_gradlew and gradle_version:
        gradle_install_source = "explicit"

    info: dict[str, Any] = {
        "project_root": str(project_root),
        "has_gradlew": has_gradlew,
        "gradle_install_source": gradle_install_source,
        "gradle_version": gradle_version,
        "agp_version": agp_version,
        "kotlin_version": kotlin_version,
        "jdk_version": jdk_version,
        "compile_sdk": compile_sdk,
        "min_sdk": min_sdk,
        "target_sdk": target_sdk,
        "build_tools_version": build_tools_version,
        "ndk_version": ndk_version,
        "cmake_version": cmake_version,
        "has_native": has_native,
        "has_compose": has_compose,
        "modules": extract_modules(project_root),
        "app_modules": sorted(set(app_modules)),
        "target_module": target_module,
        "gradle_task": gradle_task,
        "extra_gradle_args": extra_gradle_args,
    }

    print("=== Android Project Analysis ===")
    for k, v in info.items():
        print(f"  {k}: {v}")

    if args.json_out:
        out = Path(args.json_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding="utf-8")

    # Simple flat KEY=VALUE export for shell scripts (safe characters only)
    flat_env = {
        "HAS_GRADLEW": "true" if has_gradlew else "false",
        "GRADLE_INSTALL_SOURCE": gradle_install_source,
        "GRADLE_VERSION": gradle_version,
        "AGP_VERSION": agp_version,
        "KOTLIN_VERSION": kotlin_version,
        "JDK_VERSION": jdk_version,
        "COMPILE_SDK": compile_sdk,
        "MIN_SDK": min_sdk,
        "TARGET_SDK": target_sdk,
        "BUILD_TOOLS_VERSION": build_tools_version,
        "NDK_VERSION": ndk_version,
        "CMAKE_VERSION": cmake_version,
        "HAS_NATIVE": "true" if has_native else "false",
        "HAS_COMPOSE": "true" if has_compose else "false",
        "TARGET_MODULE": target_module,
        "GRADLE_TASK": gradle_task,
        "EXTRA_GRADLE_ARGS": extra_gradle_args,
    }

    if args.env_out:
        env_path = Path(args.env_out)
        env_path.parent.mkdir(parents=True, exist_ok=True)
        with open(env_path, "w", encoding="utf-8") as f:
            for k, v in flat_env.items():
                # Double-quote safely for bash source-ing? Better to read via python/grep or escape
                escaped = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
                f.write(f'{k}="{escaped}"\n')

    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as f:
            for k, v in flat_env.items():
                f.write(f"{k.lower()}={v}\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
