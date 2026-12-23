namespace AudioTranscriber.Core.Models;

/// <summary>
/// 音声ファイル検証の結果。
/// </summary>
/// <param name="IsValid">文字起こし処理へ進める有効なファイルかどうか。</param>
/// <param name="RequiresTranscoding">WAV 形式への一時変換が必要かどうか。</param>
/// <param name="NormalizedExtension">小文字正規化された拡張子（例: ".wav"）。</param>
/// <param name="ErrorMessage">無効な場合の日本語エラーメッセージ。</param>
public sealed record AudioFileValidationResult(
    bool IsValid,
    bool RequiresTranscoding,
    string NormalizedExtension,
    string? ErrorMessage = null);
