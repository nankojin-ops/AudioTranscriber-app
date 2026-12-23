using AudioTranscriber.Core.Services;
using AudioTranscriber.Core.Utils;
using Windows.Media.MediaProperties;
using Windows.Media.Transcoding;
using Windows.Storage;

namespace AudioTranscriber.App.Services;

/// <summary>
/// Windows.Media.Transcoding を利用して非 WAV 音声ファイルを一時 WAV ファイルへ変換します。
/// </summary>
public sealed class WindowsMediaAudioTranscoder : IAudioTranscoder
{
    public async Task<TempAudioFileHandle> TranscodeToTempWavAsync(
        string sourceFilePath,
        IProgress<double>? progress,
        CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();

        var tempDir = Path.Combine(Path.GetTempPath(), "AudioTranscriber");
        Directory.CreateDirectory(tempDir);

        var tempFileName = $"{Guid.NewGuid():N}.wav";
        var tempFilePath = Path.Combine(tempDir, tempFileName);

        var sourceFile = await StorageFile.GetFileFromPathAsync(sourceFilePath)
            .AsTask(cancellationToken)
            .ConfigureAwait(false);
        var tempFolder = await StorageFolder.GetFolderFromPathAsync(tempDir)
            .AsTask(cancellationToken)
            .ConfigureAwait(false);
        var destinationFile = await tempFolder
            .CreateFileAsync(tempFileName, CreationCollisionOption.ReplaceExisting)
            .AsTask(cancellationToken)
            .ConfigureAwait(false);

        var handle = new TempAudioFileHandle(tempFilePath);
        try
        {
            var transcoder = new MediaTranscoder();

            // 音声認識に適した 16kHz / モノラル / 16bit PCM WAV を優先試行
            var profile = MediaEncodingProfile.CreateWav(AudioEncodingQuality.Auto);
            profile.Audio = AudioEncodingProperties.CreatePcm(16000, 1, 16);

            var prepareResult = await transcoder
                .PrepareFileTranscodeAsync(sourceFile, destinationFile, profile)
                .AsTask(cancellationToken)
                .ConfigureAwait(false);

            if (!prepareResult.CanTranscode && prepareResult.FailureReason == TranscodeFailureReason.InvalidProfile)
            {
                var fallbackProfile = MediaEncodingProfile.CreateWav(AudioEncodingQuality.Medium);
                prepareResult = await transcoder
                    .PrepareFileTranscodeAsync(sourceFile, destinationFile, fallbackProfile)
                    .AsTask(cancellationToken)
                    .ConfigureAwait(false);
            }

            if (!prepareResult.CanTranscode)
            {
                var reasonMessage = prepareResult.FailureReason switch
                {
                    TranscodeFailureReason.CodecNotFound =>
                        "この音声形式を読み取るためのコーデックが見つかりません。Microsoft Store から該当コーデックを導入するか、WAV 形式に変換してお試しください。",
                    TranscodeFailureReason.InvalidProfile =>
                        "一時 WAV 変換プロファイルの構成に失敗しました。",
                    _ =>
                        $"音声ファイルの変換を開始できませんでした（理由: {prepareResult.FailureReason}）。"
                };
                throw new InvalidOperationException(reasonMessage);
            }

            var transcodeOp = prepareResult.TranscodeAsync();
            transcodeOp.Progress = (_, percent) =>
            {
                progress?.Report(Math.Clamp(percent, 0.0, 100.0));
            };

            await transcodeOp.AsTask(cancellationToken).ConfigureAwait(false);
            return handle;
        }
        catch
        {
            handle.Dispose();
            throw;
        }
    }
}
