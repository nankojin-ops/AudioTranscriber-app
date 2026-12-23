# 音声文字起こし (AudioTranscriber)

音声ファイルをウィンドウにドラッグ＆ドロップするだけで、**Windows AI API（`Microsoft.Windows.AI.Speech`）** を使用してオンデバイスで文字起こしを行う WinUI 3 デスクトップアプリです。

## 主な特徴

- **ドラッグ＆ドロップで簡単文字起こし**：音声ファイルをドロップゾーンに落とすだけで文字起こしを開始できます（補助の「ファイルを選択...」ボタンも利用可能）。
- **完全オンデバイス処理**：音声データをクラウドへ送信せず、デバイス上の Windows AI 音声認識モデルで文字起こしを行います。
- **WAV 以外の音声形式にも対応**：
  - 直接認識：`.wav`
  - 自動一時 WAV 変換：`.mp3`, `.m4a`, `.flac`, `.wma`, `.aac`, `.ogg`, `.mp4`, `.mov`, `.webm`
  - 変換に使用した一時ファイルは処理完了後・エラー発生後・キャンセル後のいずれでも自動的に削除されます。
- **公式推奨 UX パターン準拠**：`GetReadyState()` による実行時サポート確認、モデル未導入時のダウンロード同意ダイアログ、進捗表示、キャンセル操作、結果のクリップボードコピーに対応しています。

---

## はじめての方へ：起動と使い方

パソコンへの準備から起動・文字起こしまで、順番に進めるだけで動かせます。

### 準備 0：お使いのパソコンが対応しているか確認

このアプリは **Windows 11（バージョン 24H2 以降）** 専用です（Mac や Windows 10 では動きません）。

1. キーボードの **Windows キー + `R`** を押します。
2. 出てきた小さな枠に `winver` と入力して **Enter** を押します。
3. **「バージョン 24H2」**（またはそれ以降）で、**「OS ビルド 26100」** 以上になっていれば OK です。

### 準備 1：Windows の「開発者モード」をオンにする

アプリを Windows に一時インストールして動かすために必要です。

1. Windows の **スタートメニュー** → **設定**（歯車マーク）を開きます。
2. 左メニューの **「システム」** → **「開発者向け」** をクリックします。
3. **「開発者モード」** のスイッチを **オン** にします（確認画面が出たら「はい」）。

### 準備 2：Visual Studio（無料版）を入れる

※すでに Visual Studio が入っている場合は、Visual Studio Installer の「変更」から以下のワークロードが入っているか確認してください。

1. [Visual Studio Community（無料版）](https://visualstudio.microsoft.com/ja/vs/community/) をダウンロードして起動します。
2. インストールする機能（「ワークロード」）を選ぶ画面が出たら、以下の 1 つにチェックを入れてインストールします：
   - **WinUI アプリケーション開発**（または **Windows アプリケーション開発**）
3. インストールが終わったらパソコンを再起動します（求められた場合）。

### 手順 1：アプリ一式をダウンロードして解凍する

Git コマンドを使わなくても、ブラウザから ZIP でダウンロードできます。

1. このリポジトリページ（https://github.com/nankojin-ops/AudioTranscriber-app）を開きます。
2. ページ右上あたりの緑色のボタン **`<> Code`** をクリックし、**`Download ZIP`** をクリックします。
3. ダウンロードした ZIP ファイルを右クリック → **「すべて展開」** を選び、分かりやすい場所（例：`C:\work\AudioTranscriber-app`）に解凍します。

### 手順 2：Visual Studio で開く

1. 解凍したフォルダの中にある **`AudioTranscriber.sln`** をダブルクリックして Visual Studio で開きます。
2. 「ソリューション エクスプローラー」で **`AudioTranscriber.App`** を右クリックし、**「スタートアップ プロジェクトに設定」** をクリックします（文字が太字になります）。

### 手順 3：上部の設定を「2 か所」合わせて起動する（重要）

Visual Studio 画面の上側にあるツールバーを確認してください。

1. **パソコンの種類（プラットフォーム）を選ぶ**
   - `Any CPU` になっている場合はクリックして、お使いの PC に合わせて変更します：
     - Intel / AMD の一般的な Windows PC → **`x64`**
     - Snapdragon 搭載の Copilot+ PC など → **`ARM64`**
   - *分からない場合*：「設定」→「システム」→「バージョン情報」→「システムの種類」を見て、`x64 ベース` なら `x64`、`ARM ベース` なら `ARM64` を選びます。
2. **緑色の再生ボタン（▶）を押す**
   - ボタンの文字が **`AudioTranscriber.App (Package)`** になっていることを確認してクリックします（または **`F5`** キー）。
   - ※初回は必要な部品のダウンロードと組み立て（ビルド）を行うため、**1〜3 分ほど**かかります。

### 手順 4：アプリの使い方

「音声文字起こし」ウィンドウが開いたら準備完了です。

1. 文字起こししたい音声ファイル（`.wav`, `.mp3`, `.m4a`, `.flac` など）を、アプリの枠内に **ドラッグ＆ドロップ** します（「ファイルを選択...」ボタンでも選べます）。
2. **初回のみ（Copilot+ PC 以外の PC の場合）**：
   - 「音声認識モデルのダウンロード」という案内画面が出ます。
   - **「ダウンロードして続行」** を押すと、Windows Update 経由で音声認識モデルが自動ダウンロードされます（初回だけ数分かかります）。
3. 処理が終わると下の枠に文字起こし結果が表示されます。**「コピー」** ボタンで全文をクリップボードにコピーできます。

### うまく動かないとき

- **パッケージ関連のエラーが出た場合**：ソリューション エクスプローラーの一番上にある `ソリューション 'AudioTranscriber'` を右クリック → **「NuGet パッケージの復元」** を実行してから、もう一度 ▶ を押してください。
- **「非対応デバイス」と表示された場合**：準備 0 の `winver` で Windows 11 24H2（ビルド 26100 以上）になっているか確認してください。
- **モデルのダウンロードが進んでいるか見たい場合**：Windows の **「設定」→「Windows Update」** で進捗を確認できます。
- **複数ファイルを同時にドロップした場合**：現在のバージョンは単一ファイル処理のため、先頭の 1 ファイルを処理してその旨を通知バーで案内します。

---

## 動作前提要件・注意事項

> **重要（試験段階 API に関する注意）**：
> Windows AI の音声認識 API（`Microsoft.Windows.AI.Speech`）は現在 **Experimental（試験段階）** であり、本番環境での使用はサポートされていません。本 API を試すアプリは Microsoft Store へ公開しないでください。

- **OS**：Windows 11 バージョン 24H2（ビルド 26100）以降
- **SDK**：Windows App SDK `2.7.1-experimental`（NuGet 経由で自動復元）
- **ハードウェア**：
  - Copilot+ PC（NPU 搭載）：モデルがプレインストールされており最適に動作します。
  - 一般的な Windows 11 PC（CPU）：初回利用時にオプションの音声認識モデルを Windows Update 経由でオンデマンドダウンロードします（推奨：4物理コア以上、ベースクロック 3GHz 以上、L3 キャッシュ 32MB 以上）。
  - GPU での音声認識は非対応です。
- **パッケージ形式**：`systemAIModels` 機能宣言が必要なため、必ず **MSIX パッケージ（Packaged）** として実行してください。

## 音声認識モデルの管理

- **ダウンロード**：CPU 環境で初めて文字起こしを行う際に確認ダイアログが表示されます。同意すると Windows Update 経由でバックグラウンドダウンロードされます。進行状況は「設定 > Windows Update」で確認できます。
- **削除**：不要になった音声認識モデルは「設定 > システム > AI コンポーネント」から削除できます。

---

## 開発者向け情報

### プロジェクト構成

```text
AudioTranscriber-app/
├── AudioTranscriber.sln
├── .github/workflows/build.yml        # Windows ランナー CI（テスト + x64 / ARM64 ビルド）
└── src/
    ├── AudioTranscriber.Core/         # プラットフォーム非依存のコアロジック（net8.0）
    ├── AudioTranscriber.Core.Tests/   # xUnit 単体テスト
    └── AudioTranscriber.App/          # WinUI 3 Packaged MSIX アプリ
```

### コマンドラインでのビルド・テスト

```powershell
# コアライブラリの単体テスト実行
dotnet test src/AudioTranscriber.Core.Tests/AudioTranscriber.Core.Tests.csproj --configuration Release

# WinUI 3 アプリのビルド（x64 / ARM64）
dotnet build src/AudioTranscriber.App/AudioTranscriber.App.csproj --configuration Release -p:Platform=x64
dotnet build src/AudioTranscriber.App/AudioTranscriber.App.csproj --configuration Release -p:Platform=ARM64
```

## サードパーティ通知

Microsoft Learn の公式ドキュメントに記載の通り、Windows AI の音声認識 API は OpenAI Whisper モデルのコンポーネント（MIT License）を使用しています。詳細は [Speech Recognition with Windows AI APIs (Microsoft Learn)](https://learn.microsoft.com/ja-jp/windows/ai/apis/speech-recognition) をご参照ください。
