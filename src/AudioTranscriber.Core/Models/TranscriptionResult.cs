namespace AudioTranscriber.Core.Models;

/// <summary>
/// 文字起こしの完了結果。
/// </summary>
/// <param name="Text">文字起こしされたテキスト。</param>
/// <param name="SourceFilePath">元の音声ファイルパス。</param>
/// <param name="WasTranscoded">処理時に WAV への一時変換を行ったかどうか。</param>
/// <param name="Elapsed">文字起こし処理全体の所要時間。</param>
public sealed record TranscriptionResult(
    string Text,
    string SourceFilePath,
    bool WasTranscoded,
    TimeSpan Elapsed);
