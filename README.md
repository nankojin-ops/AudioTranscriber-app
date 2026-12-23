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

## 動作前提要件

> **重要（試験段階 API に関する注意）**：
> Windows AI の音声認識 API（`Microsoft.Windows.AI.Speech`）は現在 **Experimental（試験段階）** であり、本番環境での使用はサポートされていません。本 API を試すアプリは Microsoft Store へ公開しないでください。

- **OS**：Windows 11 バージョン 24H2（ビルド 26100）以降
- **SDK**：Windows App SDK `2.7.1-experimental`（NuGet 経由で自動復元）
- **ハードウェア**：
  - Copilot+ PC（NPU 搭載）：モデルがプレインストールされており最適に動作します。
  - 一般的な Windows 11 PC（CPU）：初回利用時にオプションの音声認識モデルを Windows Update 経由でオンデマンドダウンロードします（推奨：4物理コア以上、ベースクロック 3GHz 以上、L3 キャッシュ 32MB 以上）。
  - GPU での音声認識は非対応です。
- **パッケージ形式**：`systemAIModels` 機能宣言が必要なため、必ず **MSIX パッケージ（Packaged）** として実行してください。

## プロジェクト構成

```text
AudioTranscriber-app/
├── AudioTranscriber.sln
├── .github/workflows/build.yml        # Windows ランナー CI（テスト + x64 / ARM64 ビルド）
└── src/
    ├── AudioTranscriber.Core/         # プラットフォーム非依存のコアロジック（net8.0）
    ├── AudioTranscriber.Core.Tests/   # xUnit 単体テスト
    └── AudioTranscriber.App/          # WinUI 3 Packaged MSIX アプリ
```

## ビルド・実行手順（Visual Studio）

1. Visual Studio（Windows アプリケーション開発ワークロード導入済み）で `AudioTranscriber.sln` を開きます。
2. Windows の「設定 > システム > 開発者向け」で**開発者モード**を有効にします。
3. ツールバーでプラットフォームを **x64** または **ARM64**（お使いの PC に合わせた構成）に切り替え、起動プロファイルが **Packaged（`AudioTranscriber.App (Package)`）** であることを確認します。
4. `F5` を押してビルド・実行します。

## コマンドラインでのビルド・テスト

```powershell
# コアライブラリの単体テスト実行
dotnet test src/AudioTranscriber.Core.Tests/AudioTranscriber.Core.Tests.csproj --configuration Release

# WinUI 3 アプリのビルド（x64 / ARM64）
dotnet build src/AudioTranscriber.App/AudioTranscriber.App.csproj --configuration Release -p:Platform=x64
dotnet build src/AudioTranscriber.App/AudioTranscriber.App.csproj --configuration Release -p:Platform=ARM64
```

## 音声認識モデルの管理

- **ダウンロード**：CPU 環境で初めて文字起こしを行う際に確認ダイアログが表示されます。同意すると Windows Update 経由でバックグラウンドダウンロードされます。進行状況は「設定 > Windows Update」で確認できます。
- **削除**：不要になった音声認識モデルは「設定 > システム > AI コンポーネント」から削除できます。

## 複数ファイルがドロップされた場合

現在のバージョンは単一ファイル処理です。複数ファイルを同時にドロップした場合は先頭の 1 ファイルを処理し、その旨を通知バーで案内します。

## サードパーティ通知

Microsoft Learn の公式ドキュメントに記載の通り、Windows AI の音声認識 API は OpenAI Whisper モデルのコンポーネント（MIT License）を使用しています。詳細は [Speech Recognition with Windows AI APIs (Microsoft Learn)](https://learn.microsoft.com/ja-jp/windows/ai/apis/speech-recognition) をご参照ください。
