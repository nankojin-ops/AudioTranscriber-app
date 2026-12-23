namespace AudioTranscriber.Core.Models;

/// <summary>
/// 文字起こし処理の進捗情報。
/// </summary>
/// <param name="Phase">現在の処理フェーズ。</param>
/// <param name="Message">UI 表示用の日本語ステータスメッセージ。</param>
/// <param name="Percentage">確定進捗率（0〜100）。不定進捗の場合は null。</param>
public sealed record TranscriptionProgressInfo(
    TranscriptionPhase Phase,
    string Message,
    double? Percentage = null);
