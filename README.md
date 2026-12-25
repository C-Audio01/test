# Android-AutoBuilder

`Source.zip` をリポジトリ直下にアップロードするだけで、展開・解析・ビルド・署名・検証・GitHub Releases 登録までを自動化する GitHub Actions ビルドシステムです。

## 1. 初回のGitHubリポジトリ設定

1. GitHubで新しいリポジトリを作成します（Private 推奨）。
2. このZIPの中身をそのままリポジトリ直下へコミット＆プッシュします。
3. **Settings → Actions → General** を開き、以下を確認します。
   - **Actions permissions**: `Allow all actions and reusable workflows`
   - **Workflow permissions**: `Read repository contents and packages permissions`（Releasesへの書き込み権限は署名・公開ジョブのみに付与されています）

## 2. 初回の署名鍵設定

毎回同じ署名鍵でAPKに署名するため、署名鍵を1度だけ作成して GitHub Secrets に登録します。

### 署名鍵の作成とBase64化

ローカルPC（JDKインストール済み）で以下を実行します。

```bash
keytool -genkeypair -v \
  -keystore release-signing.jks \
  -alias android-app \
  -keyalg RSA -keysize 2048 -validity 10000
```

作成した `release-signing.jks` をBase64文字列へ変換します。

- **Linux / macOS**:
  ```bash
  base64 -w 0 release-signing.jks > keystore.b64   # macOSは base64 -i release-signing.jks -o keystore.b64
  ```
- **Windows (PowerShell)**:
  ```powershell
  [Convert]::ToBase64String([IO.File]::ReadAllBytes("release-signing.jks")) | Set-Content keystore.b64
  ```

> `release-signing.jks` と `keystore.b64` は絶対にリポジトリへアップロードしないでください。安全な場所へバックアップしてください。

### GitHub Secretsへの登録

**Settings → Secrets and variables → Actions → New repository secret** で以下の4つを登録します。

| Secret名 | 値 |
| --- | --- |
| `ANDROID_KEYSTORE_BASE64` | `keystore.b64` の中身（全文） |
| `ANDROID_KEYSTORE_PASSWORD` | キーストアのパスワード |
| `ANDROID_KEY_ALIAS` | キーのエイリアス（上記例では `android-app`） |
| `ANDROID_KEY_PASSWORD` | キーのパスワード |

## 3. Source.zipのアップロード方法

1. Androidアプリのソースコード一式を `Source.zip` という名前でZIP化します（フォルダ階層は問いません）。
2. GitHubリポジトリ直下に `Source.zip` をアップロード（**Add file → Upload files**）または `git push` します。
3. 自動で GitHub Actions が起動します。

手動で再実行したい場合は **Actions → Android AutoBuilder → Run workflow** をクリックします。

## 4. APKのダウンロード方法

- **GitHub Releases（推奨）**: リポジトリの **Releases** 画面から最新ビルド（`Latest`）または過去のビルドを開き、`.apk` をダウンロードします。各リリース本文にビルド日時・コミットID・パッケージ名・バージョン・SHA-256ハッシュが記載され、`SHA256SUMS.txt` も添付されます。
- **GitHub Actions Artifacts**: **Actions** の該当実行を開き、`signed-apks-<run_id>-<attempt>` をダウンロードします。

## 5. ビルドエラーログの取得方法

1. **Actions** タブから失敗した実行を開きます。
2. 画面下部の **Artifacts** から `build-logs-<run_id>-<attempt>`（署名段階のエラーは `sign-logs-<run_id>-<attempt>`）をダウンロードして展開します。
3. 主な確認ファイル:
   - `error-summary.txt`: 抽出されたエラー行と `build.log` 末尾
   - `build.log`: Gradle / Kotlin / Java / C++ / SDK の全ログ
   - `build-info.txt`: 検出されたプロジェクトルート、JDK/SDK/NDK/Gradle設定、実行コマンド
   - `analysis.json` / `extract.json`: 自動解析結果

## 6. 自動判定できないビルド設定の指定方法

次の2通りの方法で明示指定できます（両方指定した場合は手動実行の入力が優先されます）。

### 方法A: 手動実行時に入力する

**Actions → Android AutoBuilder → Run workflow** の入力欄から、必要な項目のみ入力して実行します。

- `project_root`（ZIP内の相対パス）
- `target_module`（例: `:app`）
- `gradle_task`（既定: `assembleDebug`）
- `jdk_version` / `compile_sdk` / `build_tools_version` / `ndk_version` / `cmake_version` / `gradle_version`
- `extra_gradle_args`（追加のGradle引数）

### 方法B: `autobuilder.env` をリポジトリ直下に置く

常時固定したい設定がある場合は、リポジトリ直下に `autobuilder.env` を作成します。

```env
TARGET_MODULE=:app
GRADLE_TASK=assembleDebug
JDK_VERSION=17
COMPILE_SDK=35
BUILD_TOOLS_VERSION=35.0.0
NDK_VERSION=26.1.10909125
CMAKE_VERSION=3.22.1
GRADLE_VERSION=8.7
EXTRA_GRADLE_ARGS=
```
