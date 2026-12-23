using AudioTranscriber.Core.Models;
using AudioTranscriber.Core.Services;
using AudioTranscriber.Core.Utils;
using Xunit;

namespace AudioTranscriber.Core.Tests;

public sealed class TranscriptionCoordinatorTests
{
    private sealed class FakeFileSystemProbe : IFileSystemProbe
    {
        public Dictionary<string, long> Files { get; } = new(StringComparer.OrdinalIgnoreCase);

        public bool DirectoryExists(string path) => false;
        public bool FileExists(string path) => Files.ContainsKey(path);
        public long GetFileLength(string path) => Files[path];
    }

    private sealed class FakeSpeechModelClient : ISpeechModelClient
    {
        public ModelReadinessStatus ReadyState { get; set; } = ModelReadinessStatus.Ready;
        public (bool Success, string? ErrorMessage) EnsureReadyResult { get; set; } = (true, null);
        public int EnsureReadyCallCount { get; private set; }
        public int TranscribeCallCount { get; private set; }
        public string? LastWavPath { get; private set; }
        public Func<string, CancellationToken, Task<string>> TranscribeHandler { get; set; } =
            (_, _) => Task.FromResult("テスト文字起こし結果");

        public ModelReadinessStatus GetReadyState() => ReadyState;

        public Task<(bool Success, string? ErrorMessage)> EnsureReadyAsync(
            IProgress<double>? progress,
            CancellationToken cancellationToken)
        {
            EnsureReadyCallCount++;
            progress?.Report(50.0);
            progress?.Report(100.0);
            return Task.FromResult(EnsureReadyResult);
        }

        public Task<string> TranscribeWavFileAsync(string wavFilePath, CancellationToken cancellationToken)
        {
            TranscribeCallCount++;
            LastWavPath = wavFilePath;
            return TranscribeHandler(wavFilePath, cancellationToken);
        }

        public void Dispose() { }
    }

    private sealed class FakeAudioTranscoder : IAudioTranscoder
    {
        public int CallCount { get; private set; }
        public string? CreatedTempFilePath { get; private set; }

        public Task<TempAudioFileHandle> TranscodeToTempWavAsync(
            string sourceFilePath,
            IProgress<double>? progress,
            CancellationToken cancellationToken)
        {
            CallCount++;
            progress?.Report(100.0);
            var tempPath = Path.Combine(Path.GetTempPath(), $"at-coord-{Guid.NewGuid():N}.wav");
            File.WriteAllBytes(tempPath, [0x52, 0x49, 0x46, 0x46]);
            CreatedTempFilePath = tempPath;
            return Task.FromResult(new TempAudioFileHandle(tempPath));
        }
    }

    private sealed class FakeConsentPrompter : IUserConsentPrompter
    {
        public bool ConsentResult { get; set; } = true;
        public int CallCount { get; private set; }

        public Task<bool> ConfirmModelDownloadAsync(CancellationToken cancellationToken)
        {
            CallCount++;
            return Task.FromResult(ConsentResult);
        }
    }

    private static (TranscriptionCoordinator Coordinator, FakeSpeechModelClient Speech, FakeAudioTranscoder Transcoder, FakeConsentPrompter Consent, FakeFileSystemProbe Probe)
        CreateSut()
    {
        var probe = new FakeFileSystemProbe();
        var validator = new AudioFileValidator(probe);
        var speech = new FakeSpeechModelClient();
        var transcoder = new FakeAudioTranscoder();
        var consent = new FakeConsentPrompter();
        var coordinator = new TranscriptionCoordinator(validator, speech, transcoder, consent);
        return (coordinator, speech, transcoder, consent, probe);
    }

    [Fact]
    public async Task TranscribeAsync_ReadyAndWav_SkipsTranscoderAndReturnsResult()
    {
        var (coordinator, speech, transcoder, consent, probe) = CreateSut();
        const string wavPath = "/virtual/sample.wav";
        probe.Files[wavPath] = 1024;

        var result = await coordinator.TranscribeAsync(wavPath);

        Assert.Equal("テスト文字起こし結果", result.Text);
        Assert.Equal(wavPath, result.SourceFilePath);
        Assert.False(result.WasTranscoded);
        Assert.Equal(0, transcoder.CallCount);
        Assert.Equal(0, consent.CallCount);
        Assert.Equal(0, speech.EnsureReadyCallCount);
        Assert.Equal(1, speech.TranscribeCallCount);
        Assert.Equal(wavPath, speech.LastWavPath);
    }

    [Fact]
    public async Task TranscribeAsync_ReadyAndMp3_TranscodesAndDeletesTempFile()
    {
        var (coordinator, speech, transcoder, _, probe) = CreateSut();
        const string mp3Path = "/virtual/sample.mp3";
        probe.Files[mp3Path] = 2048;

        var result = await coordinator.TranscribeAsync(mp3Path);

        Assert.True(result.WasTranscoded);
        Assert.Equal(1, transcoder.CallCount);
        Assert.NotNull(transcoder.CreatedTempFilePath);
        Assert.Equal(transcoder.CreatedTempFilePath, speech.LastWavPath);
        Assert.False(File.Exists(transcoder.CreatedTempFilePath));
    }

    [Fact]
    public async Task TranscribeAsync_WhenTranscriptionThrows_StillDeletesTempFile()
    {
        var (coordinator, speech, transcoder, _, probe) = CreateSut();
        const string m4aPath = "/virtual/fail.m4a";
        probe.Files[m4aPath] = 2048;
        speech.TranscribeHandler = (_, _) => throw new InvalidOperationException("モデルエラー");

        await Assert.ThrowsAsync<InvalidOperationException>(() => coordinator.TranscribeAsync(m4aPath));

        Assert.NotNull(transcoder.CreatedTempFilePath);
        Assert.False(File.Exists(transcoder.CreatedTempFilePath));
    }

    [Fact]
    public async Task TranscribeAsync_NotReadyAndUserConsents_EnsuresModelReadyAndTranscribes()
    {
        var (coordinator, speech, _, consent, probe) = CreateSut();
        const string wavPath = "/virtual/sample.wav";
        probe.Files[wavPath] = 512;
        speech.ReadyState = ModelReadinessStatus.NotReady;
        consent.ConsentResult = true;

        var result = await coordinator.TranscribeAsync(wavPath);

        Assert.Equal(1, consent.CallCount);
        Assert.Equal(1, speech.EnsureReadyCallCount);
        Assert.Equal(1, speech.TranscribeCallCount);
        Assert.Equal("テスト文字起こし結果", result.Text);
    }

    [Fact]
    public async Task TranscribeAsync_NotReadyAndUserDeclines_CancelsWithoutCallingEnsureReady()
    {
        var (coordinator, speech, transcoder, consent, probe) = CreateSut();
        const string mp3Path = "/virtual/sample.mp3";
        probe.Files[mp3Path] = 512;
        speech.ReadyState = ModelReadinessStatus.NotReady;
        consent.ConsentResult = false;

        await Assert.ThrowsAsync<OperationCanceledException>(() => coordinator.TranscribeAsync(mp3Path));

        Assert.Equal(1, consent.CallCount);
        Assert.Equal(0, speech.EnsureReadyCallCount);
        Assert.Equal(0, transcoder.CallCount);
        Assert.Equal(0, speech.TranscribeCallCount);
    }

    [Fact]
    public async Task TranscribeAsync_NotReadyAndEnsureReadyFails_ThrowsWithMessage()
    {
        var (coordinator, speech, _, consent, probe) = CreateSut();
        const string wavPath = "/virtual/sample.wav";
        probe.Files[wavPath] = 512;
        speech.ReadyState = ModelReadinessStatus.NotReady;
        consent.ConsentResult = true;
        speech.EnsureReadyResult = (false, "ネットワークエラー");

        var ex = await Assert.ThrowsAsync<InvalidOperationException>(() => coordinator.TranscribeAsync(wavPath));

        Assert.Contains("ネットワークエラー", ex.Message);
        Assert.Equal(0, speech.TranscribeCallCount);
    }

    [Theory]
    [InlineData(ModelReadinessStatus.DisabledByUser)]
    [InlineData(ModelReadinessStatus.NotSupportedOnCurrentSystem)]
    public async Task TranscribeAsync_UnavailableState_NeverCallsEnsureReady(ModelReadinessStatus status)
    {
        var (coordinator, speech, transcoder, consent, probe) = CreateSut();
        const string wavPath = "/virtual/sample.wav";
        probe.Files[wavPath] = 512;
        speech.ReadyState = status;

        await Assert.ThrowsAnyAsync<Exception>(() => coordinator.TranscribeAsync(wavPath));

        Assert.Equal(0, consent.CallCount);
        Assert.Equal(0, speech.EnsureReadyCallCount);
        Assert.Equal(0, transcoder.CallCount);
        Assert.Equal(0, speech.TranscribeCallCount);
    }

    [Fact]
    public async Task TranscribeAsync_CanceledToken_PropagatesOperationCanceledException()
    {
        var (coordinator, speech, _, _, probe) = CreateSut();
        const string wavPath = "/virtual/sample.wav";
        probe.Files[wavPath] = 512;
        using var cts = new CancellationTokenSource();
        cts.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => coordinator.TranscribeAsync(wavPath, cancellationToken: cts.Token));
        Assert.Equal(0, speech.TranscribeCallCount);
    }

    [Fact]
    public async Task TranscribeAsync_ConcurrentCall_IsRejected()
    {
        var (coordinator, speech, _, _, probe) = CreateSut();
        const string wavPath = "/virtual/sample.wav";
        probe.Files[wavPath] = 512;

        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);

        speech.TranscribeHandler = async (_, ct) =>
        {
            started.SetResult();
            await release.Task.WaitAsync(ct);
            return "完了";
        };

        var firstTask = coordinator.TranscribeAsync(wavPath);
        await started.Task;

        await Assert.ThrowsAsync<InvalidOperationException>(() => coordinator.TranscribeAsync(wavPath));

        release.SetResult();
        var result = await firstTask;
        Assert.Equal("完了", result.Text);
    }
}
