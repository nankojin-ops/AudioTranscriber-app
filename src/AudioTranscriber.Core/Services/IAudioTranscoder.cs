using AudioTranscriber.Core.Utils;

namespace AudioTranscriber.Core.Services;

/// <summary>
/// 音声ファイルを文字起こし用の一時 WAV ファイルへ変換するインターフェース。
/// </summary>
public interface IAudioTranscoder
{
    /// <summary>
    /// 元ファイルを一時 WAV ファイルへ変換し、自動削除ハンドルを返します。
    /// </summary>
    Task<TempAudioFileHandle> TranscodeToTempWavAsync(
        string sourceFilePath,
        IProgress<double>? progress,
        CancellationToken cancellationToken);
}
