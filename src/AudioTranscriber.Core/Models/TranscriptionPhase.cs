namespace AudioTranscriber.Core.Models;

/// <summary>
/// 文字起こし処理の現在のフェーズを表します。
/// </summary>
public enum TranscriptionPhase
{
    /// <summary>待機中。</summary>
    Idle,

    /// <summary>入力ファイルの検証中。</summary>
    ValidatingFile,

    /// <summary>音声認識モデルの準備状態を確認中。</summary>
    CheckingModel,

    /// <summary>モデルダウンロードに関するユーザー同意を待機中。</summary>
    AwaitingModelConsent,

    /// <summary>音声認識モデルをダウンロード・準備中。</summary>
    DownloadingModel,

    /// <summary>音声ファイルを一時 WAV 形式へ変換中。</summary>
    ConvertingAudio,

    /// <summary>オンデバイスで文字起こしを実行中。</summary>
    Transcribing,

    /// <summary>文字起こしが正常に完了。</summary>
    Completed,

    /// <summary>処理がエラーで失敗。</summary>
    Failed,

    /// <summary>ユーザーによりキャンセルされた。</summary>
    Canceled
}
