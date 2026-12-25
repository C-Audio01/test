#!/usr/bin/env bash
set -euo pipefail

# Build an extracted Android Gradle project using its detected/overridden environment.
# Does NOT modify application source code or dependency versions.
#
# Required env vars:
#   PROJECT_ROOT   Path to the extracted Android project root (in temp workspace)
#   ENV_FILE       Path to build-env.env produced by analyze.py
#   OUT_DIR        Output directory for collected unsigned APKs
#   LOG_DIR        Output directory for build logs and diagnostics

PROJECT_ROOT="${PROJECT_ROOT:?PROJECT_ROOT is required}"
ENV_FILE="${ENV_FILE:?ENV_FILE is required}"
OUT_DIR="${OUT_DIR:?OUT_DIR is required}"
LOG_DIR="${LOG_DIR:?LOG_DIR is required}"

mkdir -p "$OUT_DIR" "$LOG_DIR"

BUILD_LOG="$LOG_DIR/build.log"
BUILD_INFO="$LOG_DIR/build-info.txt"
ERROR_SUMMARY="$LOG_DIR/error-summary.txt"

# shellcheck disable=SC1090
source "$ENV_FILE"

SDK_ROOT="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
if [[ -z "$SDK_ROOT" || ! -d "$SDK_ROOT" ]]; then
  echo "[build][ERROR] ANDROID_HOME / ANDROID_SDK_ROOT is not set or directory does not exist." >&2
  exit 1
fi

# Locate sdkmanager
SDKMANAGER=""
for candidate in \
  "$SDK_ROOT/cmdline-tools/latest/bin/sdkmanager" \
  "$SDK_ROOT/cmdline-tools/bin/sdkmanager" \
  "$SDK_ROOT/tools/bin/sdkmanager"; do
  if [[ -x "$candidate" ]]; then
    SDKMANAGER="$candidate"
    break
  fi
done
if [[ -z "$SDKMANAGER" ]] && command -v sdkmanager >/dev/null 2>&1; then
  SDKMANAGER="$(command -v sdkmanager)"
fi
if [[ -z "$SDKMANAGER" ]]; then
  echo "[build][ERROR] sdkmanager not found under $SDK_ROOT." >&2
  exit 1
fi

# Record environment snapshot
{
  echo "=== Build Environment Summary ==="
  echo "Timestamp (UTC): $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  echo "Project Root: $PROJECT_ROOT"
  echo "ANDROID_HOME: $SDK_ROOT"
  echo "sdkmanager: $SDKMANAGER"
  echo "Java Version:"
  java -version 2>&1 | sed 's/^/  /'
  echo "Detected/Selected Settings:"
  echo "  HAS_GRADLEW=${HAS_GRADLEW:-}"
  echo "  GRADLE_INSTALL_SOURCE=${GRADLE_INSTALL_SOURCE:-}"
  echo "  GRADLE_VERSION=${GRADLE_VERSION:-}"
  echo "  AGP_VERSION=${AGP_VERSION:-}"
  echo "  KOTLIN_VERSION=${KOTLIN_VERSION:-}"
  echo "  JDK_VERSION=${JDK_VERSION:-}"
  echo "  COMPILE_SDK=${COMPILE_SDK:-}"
  echo "  MIN_SDK=${MIN_SDK:-}"
  echo "  TARGET_SDK=${TARGET_SDK:-}"
  echo "  BUILD_TOOLS_VERSION=${BUILD_TOOLS_VERSION:-}"
  echo "  NDK_VERSION=${NDK_VERSION:-}"
  echo "  CMAKE_VERSION=${CMAKE_VERSION:-}"
  echo "  HAS_NATIVE=${HAS_NATIVE:-}"
  echo "  HAS_COMPOSE=${HAS_COMPOSE:-}"
  echo "  GRADLE_TASK=${GRADLE_TASK:-assembleDebug}"
  echo "  EXTRA_GRADLE_ARGS=${EXTRA_GRADLE_ARGS:-}"
} | tee "$BUILD_INFO"

# Install required Android SDK packages (only those explicitly detected or overridden)
SDK_PACKAGES=()
if [[ -n "${COMPILE_SDK:-}" ]]; then
  SDK_PACKAGES+=("platforms;android-${COMPILE_SDK}")
fi
if [[ -n "${BUILD_TOOLS_VERSION:-}" ]]; then
  SDK_PACKAGES+=("build-tools;${BUILD_TOOLS_VERSION}")
fi
if [[ -n "${NDK_VERSION:-}" ]]; then
  SDK_PACKAGES+=("ndk;${NDK_VERSION}")
fi
if [[ -n "${CMAKE_VERSION:-}" ]]; then
  SDK_PACKAGES+=("cmake;${CMAKE_VERSION}")
fi

if (( ${#SDK_PACKAGES[@]} > 0 )); then
  echo "[build] Ensuring Android SDK licenses are accepted..."
  set +o pipefail
  yes | "$SDKMANAGER" --sdk_root="$SDK_ROOT" --licenses >/dev/null 2>&1 || true
  set -o pipefail

  echo "[build] Installing required Android SDK packages: ${SDK_PACKAGES[*]}"
  if ! "$SDKMANAGER" --sdk_root="$SDK_ROOT" "${SDK_PACKAGES[@]}" >>"$BUILD_LOG" 2>&1; then
    echo "[build][ERROR] Failed to install Android SDK packages: ${SDK_PACKAGES[*]}" | tee -a "$ERROR_SUMMARY" >&2
    tail -n 60 "$BUILD_LOG" | tee -a "$ERROR_SUMMARY" >&2 || true
    exit 1
  fi
else
  echo "[build] No explicit SDK package versions detected; using runner preinstalled SDK and Gradle auto-provisioning if available."
fi

# Configure local.properties in the TEMPORARY extracted build dir so runner SDK path is used
# (User's local Windows/macOS path in Source.zip will never exist on Linux runners.)
echo "sdk.dir=$SDK_ROOT" > "$PROJECT_ROOT/local.properties"

# Determine Gradle executable
GRADLE_CMD=""
if [[ "${HAS_GRADLEW:-false}" == "true" && -f "$PROJECT_ROOT/gradlew" ]]; then
  # Strip CRLF if zipped on Windows (only inside temporary extracted dir)
  sed -i 's/\r$//' "$PROJECT_ROOT/gradlew"
  chmod +x "$PROJECT_ROOT/gradlew"
  GRADLE_CMD="$PROJECT_ROOT/gradlew"
  echo "[build] Using project Gradle Wrapper: $GRADLE_CMD" | tee -a "$BUILD_INFO"
else
  if [[ -z "${GRADLE_VERSION:-}" ]]; then
    echo "[build][ERROR] Gradle Wrapper (gradlew) not found and Gradle version could not be determined automatically." | tee -a "$ERROR_SUMMARY" >&2
    echo "[build][ERROR] Specify 'gradle_version' via workflow_dispatch input or autobuilder.env." | tee -a "$ERROR_SUMMARY" >&2
    exit 1
  fi

  GRADLE_BASE_DIR="${RUNNER_TEMP:-/tmp}/android-autobuilder-gradle"
  GRADLE_HOME_DIR="$GRADLE_BASE_DIR/gradle-${GRADLE_VERSION}"
  if [[ ! -x "$GRADLE_HOME_DIR/bin/gradle" ]]; then
    mkdir -p "$GRADLE_BASE_DIR"
    GRADLE_ZIP="$GRADLE_BASE_DIR/gradle-${GRADLE_VERSION}-bin.zip"
    GRADLE_URL="https://services.gradle.org/distributions/gradle-${GRADLE_VERSION}-bin.zip"
    echo "[build] Downloading Gradle ${GRADLE_VERSION} from ${GRADLE_URL}..." | tee -a "$BUILD_INFO"
    if ! curl -fsSL -o "$GRADLE_ZIP" "$GRADLE_URL"; then
      echo "[build][ERROR] Failed to download Gradle ${GRADLE_VERSION} from ${GRADLE_URL}." | tee -a "$ERROR_SUMMARY" >&2
      exit 1
    fi
    unzip -q -o "$GRADLE_ZIP" -d "$GRADLE_BASE_DIR"
    rm -f "$GRADLE_ZIP"
  fi
  GRADLE_CMD="$GRADLE_HOME_DIR/bin/gradle"
  echo "[build] Using installed Gradle: $("$GRADLE_CMD" --version | head -n 3 | tr '\n' ' ')" | tee -a "$BUILD_INFO"
fi

# Build command arguments
GRADLE_TASK="${GRADLE_TASK:-assembleDebug}"
CMD=("$GRADLE_CMD" "$GRADLE_TASK" "--no-daemon" "--stacktrace")

if [[ -n "${EXTRA_GRADLE_ARGS:-}" ]]; then
  # shellcheck disable=SC2206
  EXTRA_ARR=($EXTRA_GRADLE_ARGS)
  CMD+=("${EXTRA_ARR[@]}")
fi

echo "[build] Executing command: ${CMD[*]}" | tee -a "$BUILD_INFO"
echo "[build] Working directory: $PROJECT_ROOT" | tee -a "$BUILD_INFO"

cd "$PROJECT_ROOT"

BUILD_EXIT=0
"${CMD[@]}" 2>&1 | tee -a "$BUILD_LOG" || BUILD_EXIT="${PIPESTATUS[0]}"

if [[ "$BUILD_EXIT" -ne 0 ]]; then
  echo "[build][ERROR] Gradle build failed with exit code $BUILD_EXIT." | tee -a "$ERROR_SUMMARY" >&2
  {
    echo "=== Extracted Error Summary (exit code: $BUILD_EXIT) ==="
    echo "Command: ${CMD[*]}"
    echo "Project Root: $PROJECT_ROOT"
    echo ""
    echo "--- Matching Error Lines ---"
    grep -nE "(^FAILURE:|^> |\be:\s|error:|ERROR:|Could not resolve|Could not find|Unresolved reference|Execution failed for task|Caused by:|CMAKE Error|clang\+\+:|ld\.lld:|FATAL)" "$BUILD_LOG" | head -n 120 || true
    echo ""
    echo "--- Last 80 Lines of build.log ---"
    tail -n 80 "$BUILD_LOG" || true
  } > "$ERROR_SUMMARY"
  exit "$BUILD_EXIT"
fi

# Collect generated APKs (exclude androidTest APKs)
echo "[build] Collecting generated APK files..."
APK_COUNT=0
mkdir -p "$OUT_DIR/apks"

while IFS= read -r -d '' apk_path; do
  rel_path="${apk_path#"$PROJECT_ROOT"/}"

  # Skip instrumentation test APKs
  if [[ "$rel_path" == *"/androidTest/"* || "$(basename "$apk_path")" == *"-androidTest"* ]]; then
    continue
  fi

  # Create a clear, collision-safe filename incorporating module path when multiple modules exist
  base_name="$(basename "$apk_path")"
  # Extract module name from path: <module>/build/outputs/apk/...
  module_part="${rel_path%%/build/outputs/apk/*}"
  module_safe="${module_part//\//-}"
  if [[ -z "$module_safe" || "$module_safe" == "$rel_path" ]]; then
    dest_name="$base_name"
  else
    # Avoid duplicating module name if already prefixed
    if [[ "$base_name" == "${module_safe}-"* ]]; then
      dest_name="$base_name"
    else
      dest_name="${module_safe}-${base_name}"
    fi
  fi

  dest_path="$OUT_DIR/apks/$dest_name"
  if [[ -e "$dest_path" ]]; then
    APK_COUNT=$((APK_COUNT + 1))
    dest_path="$OUT_DIR/apks/${APK_COUNT}-${dest_name}"
  else
    APK_COUNT=$((APK_COUNT + 1))
  fi

  cp -f "$apk_path" "$dest_path"
  echo "  Found APK: $rel_path -> $(basename "$dest_path")" | tee -a "$BUILD_INFO"
done < <(find "$PROJECT_ROOT" -type f -path "*/build/outputs/apk/*.apk" -print0 | sort -z)

if [[ "$APK_COUNT" -eq 0 ]]; then
  echo "[build][ERROR] Gradle build succeeded, but no APK files were found under */build/outputs/apk/*.apk." | tee -a "$ERROR_SUMMARY" >&2
  exit 1
fi

echo "[build] Collected $APK_COUNT APK(s) into $OUT_DIR/apks" | tee -a "$BUILD_INFO"
