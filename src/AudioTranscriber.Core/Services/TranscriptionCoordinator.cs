using System.Diagnostics;
using AudioTranscriber.Core.Models;
using AudioTranscriber.Core.Utils;

namespace AudioTranscriber.Core.Services;

/// <summary>
/// ファイル検証・モデル準備・同意確認・一時変換・文字起こしを一連のフローとして調停します。
/// </summary>
public sealed class TranscriptionCoordinator
{
    private readonly AudioFileValidator _validator;
    private readonly ISpeechModelClient _speechClient;
    private readonly IAudioTranscoder _transcoder;
    private readonly IUserConsentPrompter _consentPrompter;
    private readonly SemaphoreSlim _executionLock = new(1, 1);

    public TranscriptionCoordinator(
        AudioFileValidator validator,
        ISpeechModelClient speechClient,
        IAudioTranscoder transcoder,
        IUserConsentPrompter consentPrompter)
    {
        _validator = validator ?? throw new ArgumentNullException(nameof(validator));
        _speechClient = speechClient ?? throw new ArgumentNullException(nameof(speechClient));
        _transcoder = transcoder ?? throw new ArgumentNullException(nameof(transcoder));
        _consentPrompter = consentPrompter ?? throw new ArgumentNullException(nameof(consentPrompter));
    }

    /// <summary>
    /// 指定された音声ファイルの文字起こしを実行します。同時に複数の処理は実行できません。
    /// </summary>
    public async Task<TranscriptionResult> TranscribeAsync(
        string filePath,
        IProgress<TranscriptionProgressInfo>? progress = null,
        CancellationToken cancellationToken = default)
    {
        if (!await _executionLock.WaitAsync(0, cancellationToken).ConfigureAwait(false))
        {
            throw new InvalidOperationException("別の文字起こし処理が実行中です。完了またはキャンセルをお待ちください。");
        }

        var stopwatch = Stopwatch.StartNew();
        try
        {
            cancellationToken.ThrowIfCancellationRequested();

            progress?.Report(new TranscriptionProgressInfo(
                TranscriptionPhase.ValidatingFile,
                "音声ファイルを確認しています..."));

            var validation = _validator.Validate(filePath);
            if (!validation.IsValid)
            {
                throw new InvalidOperationException(validation.ErrorMessage ?? "無効な音声ファイルです。");
            }

            cancellationToken.ThrowIfCancellationRequested();

            progress?.Report(new TranscriptionProgressInfo(
                TranscriptionPhase.CheckingModel,
                "音声認識モデルの準備状態を確認しています..."));

            var readyState = _speechClient.GetReadyState();
            switch (readyState)
            {
                case ModelReadinessStatus.NotSupportedOnCurrentSystem:
                    throw new NotSupportedException(
                        "このデバイスは Windows AI 音声認識 API に対応していません。" +
                        "Windows 11 バージョン 24H2 (ビルド 26100) 以降、および Copilot+ PC (NPU) または推奨仕様を満たす CPU 環境でご確認ください。");

                case ModelReadinessStatus.DisabledByUser:
                    throw new InvalidOperationException(
                        "音声認識モデルがユーザー設定で無効化されています。" +
                        "Windows の「設定 > システム > AI コンポーネント」から有効にしてください。");

                case ModelReadinessStatus.UnknownError:
                    throw new InvalidOperationException(
                        "音声認識モデルの状態を確認できませんでした。Windows のバージョンやアプリパッケージ構成を確認してください。");

                case ModelReadinessStatus.NotReady:
                    progress?.Report(new TranscriptionProgressInfo(
                        TranscriptionPhase.AwaitingModelConsent,
                        "音声認識モデルのダウンロード確認を待機しています..."));

                    var consented = await _consentPrompter
                        .ConfirmModelDownloadAsync(cancellationToken)
                        .ConfigureAwait(false);

                    if (!consented)
                    {
                        throw new OperationCanceledException("音声認識モデルのダウンロードがキャンセルされました。", cancellationToken);
                    }

                    progress?.Report(new TranscriptionProgressInfo(
                        TranscriptionPhase.DownloadingModel,
                        "音声認識モデルをダウンロード・準備しています..."));

                    var downloadProgress = new Progress<double>(percent =>
                    {
                        var clamped = Math.Clamp(percent, 0.0, 100.0);
                        progress?.Report(new TranscriptionProgressInfo(
                            TranscriptionPhase.DownloadingModel,
                            $"音声認識モデルを準備しています... ({clamped:0}%)",
                            clamped));
                    });

                    var (success, errorMessage) = await _speechClient
                        .EnsureReadyAsync(downloadProgress, cancellationToken)
                        .ConfigureAwait(false);

                    if (!success)
                    {
                        throw new InvalidOperationException(
                            string.IsNullOrWhiteSpace(errorMessage)
                                ? "音声認識モデルの準備に失敗しました。Windows Update の状態を確認してください。"
                                : $"音声認識モデルの準備に失敗しました: {errorMessage}");
                    }
                    break;

                case ModelReadinessStatus.Ready:
                    break;

                default:
                    throw new InvalidOperationException($"未知のモデル状態です: {readyState}");
            }

            cancellationToken.ThrowIfCancellationRequested();

            using TempAudioFileHandle? tempWavHandle = validation.RequiresTranscoding
                ? await TranscodeWithProgressAsync(filePath, progress, cancellationToken).ConfigureAwait(false)
                : null;

            var targetWavPath = tempWavHandle?.FilePath ?? filePath;

            cancellationToken.ThrowIfCancellationRequested();

            progress?.Report(new TranscriptionProgressInfo(
                TranscriptionPhase.Transcribing,
                "オンデバイスで文字起こしを実行しています..."));

            var text = await _speechClient
                .TranscribeWavFileAsync(targetWavPath, cancellationToken)
                .ConfigureAwait(false);

            stopwatch.Stop();

            progress?.Report(new TranscriptionProgressInfo(
                TranscriptionPhase.Completed,
                $"文字起こしが完了しました（所要時間: {stopwatch.Elapsed.TotalSeconds:0.1} 秒）。",
                100.0));

            return new TranscriptionResult(
                Text: text ?? string.Empty,
                SourceFilePath: filePath,
                WasTranscoded: validation.RequiresTranscoding,
                Elapsed: stopwatch.Elapsed);
        }
        finally
        {
            _executionLock.Release();
        }
    }

    private async Task<TempAudioFileHandle> TranscodeWithProgressAsync(
        string sourceFilePath,
        IProgress<TranscriptionProgressInfo>? progress,
        CancellationToken cancellationToken)
    {
        progress?.Report(new TranscriptionProgressInfo(
            TranscriptionPhase.ConvertingAudio,
            "音声ファイルを一時 WAV 形式へ変換しています... (0%)",
            0.0));

        var transcodeProgress = new Progress<double>(percent =>
        {
            var clamped = Math.Clamp(percent, 0.0, 100.0);
            progress?.Report(new TranscriptionProgressInfo(
                TranscriptionPhase.ConvertingAudio,
                $"音声ファイルを一時 WAV 形式へ変換しています... ({clamped:0}%)",
                clamped));
        });

        return await _transcoder
            .TranscodeToTempWavAsync(sourceFilePath, transcodeProgress, cancellationToken)
            .ConfigureAwait(false);
    }
}
