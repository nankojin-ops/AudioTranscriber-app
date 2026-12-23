using AudioTranscriber.Core.Models;

namespace AudioTranscriber.Core.Services;

/// <summary>
/// Windows AI API 音声認識モデルへのアクセスを抽象化するインターフェース。
/// </summary>
public interface ISpeechModelClient : IDisposable
{
    /// <summary>
    /// 現在のデバイスにおける音声認識モデルの準備状態を取得します。
    /// </summary>
    ModelReadinessStatus GetReadyState();

    /// <summary>
    /// 音声認識モデルをダウンロード・準備します。
    /// </summary>
    Task<(bool Success, string? ErrorMessage)> EnsureReadyAsync(
        IProgress<double>? progress,
        CancellationToken cancellationToken);

    /// <summary>
    /// WAV ファイルをオンデバイスで文字起こしします。
    /// </summary>
    Task<string> TranscribeWavFileAsync(
        string wavFilePath,
        CancellationToken cancellationToken);
}
