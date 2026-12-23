using AudioTranscriber.Core.Services;
using Xunit;

namespace AudioTranscriber.Core.Tests;

public sealed class AudioFileValidatorTests
{
    private sealed class FakeFileSystemProbe : IFileSystemProbe
    {
        public HashSet<string> Directories { get; } = new(StringComparer.OrdinalIgnoreCase);
        public Dictionary<string, long> Files { get; } = new(StringComparer.OrdinalIgnoreCase);

        public bool DirectoryExists(string path) => Directories.Contains(path);
        public bool FileExists(string path) => Files.ContainsKey(path);
        public long GetFileLength(string path) => Files[path];
    }

    [Theory]
    [InlineData(@"C:\audio\sample.wav")]
    [InlineData(@"C:\audio\SAMPLE.WAV")]
    public void Validate_WavFile_IsValidWithoutTranscoding(string path)
    {
        var probe = new FakeFileSystemProbe();
        probe.Files[path] = 1024;
        var validator = new AudioFileValidator(probe);

        var result = validator.Validate(path);

        Assert.True(result.IsValid);
        Assert.False(result.RequiresTranscoding);
        Assert.Equal(".wav", result.NormalizedExtension);
        Assert.Null(result.ErrorMessage);
    }

    [Theory]
    [InlineData(@"C:\audio\voice.mp3", ".mp3")]
    [InlineData(@"C:\audio\VOICE.MP3", ".mp3")]
    [InlineData(@"C:\audio\meeting.m4a", ".m4a")]
    [InlineData(@"C:\audio\music.FLAC", ".flac")]
    [InlineData(@"C:\audio\note.wma", ".wma")]
    [InlineData(@"C:\audio\clip.aac", ".aac")]
    [InlineData(@"C:\audio\podcast.ogg", ".ogg")]
    [InlineData(@"C:\audio\video.mp4", ".mp4")]
    [InlineData(@"C:\audio\video.mov", ".mov")]
    [InlineData(@"C:\audio\stream.webm", ".webm")]
    public void Validate_NonWavSupportedFile_RequiresTranscoding(string path, string expectedExt)
    {
        var probe = new FakeFileSystemProbe();
        probe.Files[path] = 2048;
        var validator = new AudioFileValidator(probe);

        var result = validator.Validate(path);

        Assert.True(result.IsValid);
        Assert.True(result.RequiresTranscoding);
        Assert.Equal(expectedExt, result.NormalizedExtension);
        Assert.Null(result.ErrorMessage);
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("   ")]
    public void Validate_EmptyPath_IsInvalid(string? path)
    {
        var validator = new AudioFileValidator(new FakeFileSystemProbe());

        var result = validator.Validate(path);

        Assert.False(result.IsValid);
        Assert.NotNull(result.ErrorMessage);
    }

    [Fact]
    public void Validate_DirectoryPath_IsInvalid()
    {
        const string dirPath = @"C:\audio\folder";
        var probe = new FakeFileSystemProbe();
        probe.Directories.Add(dirPath);
        var validator = new AudioFileValidator(probe);

        var result = validator.Validate(dirPath);

        Assert.False(result.IsValid);
        Assert.Contains("フォルダー", result.ErrorMessage);
    }

    [Fact]
    public void Validate_MissingFile_IsInvalid()
    {
        var validator = new AudioFileValidator(new FakeFileSystemProbe());

        var result = validator.Validate(@"C:\audio\notfound.wav");

        Assert.False(result.IsValid);
        Assert.Contains("見つかりません", result.ErrorMessage);
    }

    [Theory]
    [InlineData(@"C:\audio\document.txt")]
    [InlineData(@"C:\audio\report.pdf")]
    [InlineData(@"C:\audio\noext")]
    public void Validate_UnsupportedOrNoExtension_IsInvalid(string path)
    {
        var probe = new FakeFileSystemProbe();
        probe.Files[path] = 512;
        var validator = new AudioFileValidator(probe);

        var result = validator.Validate(path);

        Assert.False(result.IsValid);
        Assert.NotNull(result.ErrorMessage);
    }

    [Fact]
    public void Validate_ZeroByteFile_IsInvalid()
    {
        const string path = @"C:\audio\empty.wav";
        var probe = new FakeFileSystemProbe();
        probe.Files[path] = 0;
        var validator = new AudioFileValidator(probe);

        var result = validator.Validate(path);

        Assert.False(result.IsValid);
        Assert.Contains("0 バイト", result.ErrorMessage);
    }
}
