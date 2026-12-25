#!/usr/bin/env bash
set -euo pipefail

# Sign and verify Android APKs in an isolated job with NO untrusted Gradle execution.
#
# Required env vars:
#   IN_DIR            Directory containing unsigned/debug-built .apk files
#   OUT_DIR           Directory to output signed APKs, SHA256SUMS.txt, release-notes.md
#   LOG_DIR           Directory to write signing & verification logs
#   KEYSTORE_PATH     Path to decoded keystore file (inside $RUNNER_TEMP)
#   KEYSTORE_PASSWORD Keystore password (from GitHub Secrets)
#   KEY_ALIAS         Key alias (from GitHub Secrets)
#   KEY_PASSWORD      Key password (from GitHub Secrets)
#
# Optional env vars:
#   COMMIT_SHA        Git commit SHA
#   BUILD_TIME_UTC    Build timestamp string
#   RUN_ID            GitHub Actions run ID
#   RUN_ATTEMPT       GitHub Actions run attempt

IN_DIR="${IN_DIR:?IN_DIR is required}"
OUT_DIR="${OUT_DIR:?OUT_DIR is required}"
LOG_DIR="${LOG_DIR:?LOG_DIR is required}"
KEYSTORE_PATH="${KEYSTORE_PATH:?KEYSTORE_PATH is required}"
KEYSTORE_PASSWORD="${KEYSTORE_PASSWORD:?KEYSTORE_PASSWORD is required}"
KEY_ALIAS="${KEY_ALIAS:?KEY_ALIAS is required}"
KEY_PASSWORD="${KEY_PASSWORD:?KEY_PASSWORD is required}"

mkdir -p "$OUT_DIR" "$LOG_DIR"
SIGN_LOG="$LOG_DIR/sign.log"
SUMS_FILE="$OUT_DIR/SHA256SUMS.txt"
NOTES_FILE="$OUT_DIR/release-notes.md"

: > "$SIGN_LOG"
: > "$SUMS_FILE"

if [[ ! -f "$KEYSTORE_PATH" ]]; then
  echo "[sign][ERROR] Keystore file does not exist: $KEYSTORE_PATH" | tee -a "$SIGN_LOG" >&2
  exit 1
fi

SDK_ROOT="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
if [[ -z "$SDK_ROOT" || ! -d "$SDK_ROOT/build-tools" ]]; then
  echo "[sign][ERROR] Android SDK build-tools not found under ANDROID_HOME=${SDK_ROOT}." | tee -a "$SIGN_LOG" >&2
  exit 1
fi

# Pick the highest installed build-tools version
LATEST_BT="$(find "$SDK_ROOT/build-tools" -mindepth 1 -maxdepth 1 -type d | sort -V | tail -n 1)"
if [[ -z "$LATEST_BT" ]]; then
  echo "[sign][ERROR] No build-tools versions installed under $SDK_ROOT/build-tools." | tee -a "$SIGN_LOG" >&2
  exit 1
fi

APKSIGNER="$LATEST_BT/apksigner"
ZIPALIGN="$LATEST_BT/zipalign"
AAPT2="$LATEST_BT/aapt2"

if [[ ! -x "$APKSIGNER" ]]; then
  echo "[sign][ERROR] apksigner not found or not executable: $APKSIGNER" | tee -a "$SIGN_LOG" >&2
  exit 1
fi

echo "[sign] Using Android build-tools: $LATEST_BT" | tee -a "$SIGN_LOG"

SIGNED_COUNT=0
METADATA_ROWS=""

while IFS= read -r -d '' src_apk; do
  base_name="$(basename "$src_apk")"
  # Rename *-unsigned.apk -> *-signed.apk; otherwise keep clear filename
  out_name="${base_name/-unsigned.apk/-signed.apk}"
  if [[ "$out_name" == "$base_name" && "$out_name" != *"-signed.apk" ]]; then
    out_name="${base_name%.apk}-signed.apk"
  fi
  signed_apk="$OUT_DIR/$out_name"
  aligned_apk="$(mktemp "${RUNNER_TEMP:-/tmp}/aligned-XXXXXX.apk")"

  echo "[sign] Processing: $base_name -> $out_name" | tee -a "$SIGN_LOG"

  # Ensure 4-byte alignment if zipalign is available
  if [[ -x "$ZIPALIGN" ]]; then
    if "$ZIPALIGN" -c 4 "$src_apk" >/dev/null 2>&1; then
      cp -f "$src_apk" "$aligned_apk"
    else
      "$ZIPALIGN" -f 4 "$src_apk" "$aligned_apk" >>"$SIGN_LOG" 2>&1
    fi
  else
    cp -f "$src_apk" "$aligned_apk"
  fi

  # Sign APK with consistent user keystore (passwords passed via env to avoid process list exposure)
  if ! KS_PASS="$KEYSTORE_PASSWORD" KEY_PASS="$KEY_PASSWORD" \
    "$APKSIGNER" sign \
    --ks "$KEYSTORE_PATH" \
    --ks-key-alias "$KEY_ALIAS" \
    --ks-pass env:KS_PASS \
    --key-pass env:KEY_PASS \
    --out "$signed_apk" \
    "$aligned_apk" >>"$SIGN_LOG" 2>&1; then
    rm -f "$aligned_apk"
    echo "[sign][ERROR] apksigner failed for $base_name. Check sign.log for details." | tee -a "$SIGN_LOG" >&2
    exit 1
  fi
  rm -f "$aligned_apk"

  # Verify signature strictly
  echo "[sign] Verifying signature for $out_name..." | tee -a "$SIGN_LOG"
  if ! "$APKSIGNER" verify --verbose --print-certs "$signed_apk" >>"$SIGN_LOG" 2>&1; then
    echo "[sign][ERROR] Signature verification FAILED for $out_name." | tee -a "$SIGN_LOG" >&2
    exit 1
  fi

  # Extract package info (read-only)
  PKG_NAME="unknown"
  VER_CODE="unknown"
  VER_NAME="unknown"
  if [[ -x "$AAPT2" ]]; then
    BADGING="$("$AAPT2" dump badging "$signed_apk" 2>/dev/null | head -n 5 || true)"
    if [[ "$BADGING" =~ name=\'([^\']+)\' ]]; then
      PKG_NAME="${BASH_REMATCH[1]}"
    fi
    if [[ "$BADGING" =~ versionCode=\'([^\']+)\' ]]; then
      VER_CODE="${BASH_REMATCH[1]}"
    fi
    if [[ "$BADGING" =~ versionName=\'([^\']+)\' ]]; then
      VER_NAME="${BASH_REMATCH[1]}"
    fi
  fi

  # Compute SHA-256 checksum
  SHA256="$(sha256sum "$signed_apk" | awk '{print $1}')"
  echo "$SHA256  $out_name" >> "$SUMS_FILE"

  FILE_SIZE="$(du -h "$signed_apk" | awk '{print $1}')"
  METADATA_ROWS+="| \`$out_name\` | \`$PKG_NAME\` | \`$VER_NAME\` (\`$VER_CODE\`) | $FILE_SIZE | \`$SHA256\` |"$'\n'

  SIGNED_COUNT=$((SIGNED_COUNT + 1))
  echo "[sign] Verified OK: $out_name (pkg=$PKG_NAME, version=$VER_NAME ($VER_CODE), sha256=$SHA256)" | tee -a "$SIGN_LOG"
done < <(find "$IN_DIR" -type f -name "*.apk" -print0 | sort -z)

if [[ "$SIGNED_COUNT" -eq 0 ]]; then
  echo "[sign][ERROR] No APK files found to sign in $IN_DIR." | tee -a "$SIGN_LOG" >&2
  exit 1
fi

# Generate Markdown release notes
{
  echo "## Android AutoBuilder Release"
  echo ""
  echo "- **Build Time (UTC):** \`${BUILD_TIME_UTC:-$(date -u '+%Y-%m-%dT%H:%M:%SZ')}\`"
  echo "- **Commit:** \`${COMMIT_SHA:-unknown}\`"
  echo "- **Run:** \`${RUN_ID:-local}\` (attempt \`${RUN_ATTEMPT:-1}\`)"
  echo "- **Signature Check:** Verified via \`apksigner verify\`"
  echo ""
  echo "### Signed APKs"
  echo ""
  echo "| File | Package | Version (Code) | Size | SHA-256 |"
  echo "| --- | --- | --- | --- | --- |"
  printf "%s" "$METADATA_ROWS"
} > "$NOTES_FILE"

echo "[sign] Successfully signed and verified $SIGNED_COUNT APK(s)." | tee -a "$SIGN_LOG"
