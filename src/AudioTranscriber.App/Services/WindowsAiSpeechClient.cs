// Microsoft.Windows.AI.Speech は現在 Experimental API のため、評価・検証目的での利用に伴う CS8305 警告を明示的に抑制
#pragma warning disable CS8305

using AudioTranscriber.Core.Models;
using AudioTranscriber.Core.Services;
using Microsoft.Windows.AI;
using Microsoft.Windows.AI.Speech;

namespace AudioTranscriber.App.Services;

/// <summary>
/// Windows AI API (Microsoft.Windows.AI.Speech) を利用した音声認識クライアント。
/// </summary>
public sealed class WindowsAiSpeechClient : ISpeechModelClient
{
    private readonly SemaphoreSlim _modelLock = new(1, 1);
    private SpeechRecognitionModel? _cachedModel;
    private bool _disposed;

    public ModelReadinessStatus GetReadyState()
    {
        try
        {
            var factory = SpeechRecognitionModelFactory.Default;
            return factory.GetReadyState() switch
            {
                AIFeatureReadyState.Ready => ModelReadinessStatus.Ready,
                AIFeatureReadyState.NotReady => ModelReadinessStatus.NotReady,
                AIFeatureReadyState.DisabledByUser => ModelReadinessStatus.DisabledByUser,
                AIFeatureReadyState.NotSupportedOnCurrentSystem => ModelReadinessStatus.NotSupportedOnCurrentSystem,
                _ => ModelReadinessStatus.UnknownError
            };
        }
        catch
        {
            return ModelReadinessStatus.UnknownError;
        }
    }

    public async Task<(bool Success, string? ErrorMessage)> EnsureReadyAsync(
        IProgress<double>? progress,
        CancellationToken cancellationToken)
    {
        var factory = SpeechRecognitionModelFactory.Default;
        var op = factory.EnsureReadyAsync();
        op.Progress = (_, rawProgress) =>
        {
            var value = rawProgress.Progress;
            var percent = value <= 1.0 ? value * 100.0 : value;
            progress?.Report(Math.Clamp(percent, 0.0, 100.0));
        };

        var readyResult = await op.AsTask(cancellationToken).ConfigureAwait(false);
        if (readyResult.Status == AIFeatureReadyResultState.Success)
        {
            return (true, null);
        }

        var errorMessage = readyResult.ExtendedError?.Message ?? readyResult.Status.ToString();
        return (false, errorMessage);
    }

    public async Task<string> TranscribeWavFileAsync(
        string wavFilePath,
        CancellationToken cancellationToken)
    {
        ObjectDisposedException.ThrowIf(_disposed, this);

        var model = await GetOrCreateModelAsync(cancellationToken).ConfigureAwait(false);
        using var batchRecognition = new BatchRecognition(model);
        var transcription = await batchRecognition
            .RecognizeFromFile(wavFilePath)
            .AsTask(cancellationToken)
            .ConfigureAwait(false);

        return transcription ?? string.Empty;
    }

    private async Task<SpeechRecognitionModel> GetOrCreateModelAsync(CancellationToken cancellationToken)
    {
        await _modelLock.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            var factory = SpeechRecognitionModelFactory.Default;
            if (factory.GetReadyState() != AIFeatureReadyState.Ready)
            {
                DisposeCachedModel();
                throw new InvalidOperationException("音声認識モデルの準備ができていません。モデル状態を確認して再度お試しください。");
            }

            if (_cachedModel is null)
            {
                _cachedModel = await factory.CreateAsync().AsTask(cancellationToken).ConfigureAwait(false);
            }

            return _cachedModel;
        }
        finally
        {
            _modelLock.Release();
        }
    }

    private void DisposeCachedModel()
    {
        (_cachedModel as IDisposable)?.Dispose();
        _cachedModel = null;
    }

    public void Dispose()
    {
        if (_disposed)
        {
            return;
        }

        _disposed = true;
        _modelLock.Wait();
        try
        {
            DisposeCachedModel();
        }
        finally
        {
            _modelLock.Release();
            _modelLock.Dispose();
        }
    }
}
