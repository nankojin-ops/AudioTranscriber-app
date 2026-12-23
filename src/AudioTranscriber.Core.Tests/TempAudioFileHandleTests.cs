using AudioTranscriber.Core.Utils;
using Xunit;

namespace AudioTranscriber.Core.Tests;

public sealed class TempAudioFileHandleTests
{
    [Fact]
    public void Dispose_DeletesExistingFile()
    {
        var tempPath = Path.Combine(Path.GetTempPath(), $"at-test-{Guid.NewGuid():N}.wav");
        File.WriteAllBytes(tempPath, [1, 2, 3, 4]);
        Assert.True(File.Exists(tempPath));

        using (var handle = new TempAudioFileHandle(tempPath))
        {
            Assert.Equal(tempPath, handle.FilePath);
            Assert.True(File.Exists(tempPath));
        }

        Assert.False(File.Exists(tempPath));
    }

    [Fact]
    public void Dispose_MissingFile_DoesNotThrow()
    {
        var tempPath = Path.Combine(Path.GetTempPath(), $"at-missing-{Guid.NewGuid():N}.wav");
        Assert.False(File.Exists(tempPath));

        var handle = new TempAudioFileHandle(tempPath);
        var ex = Record.Exception(() => handle.Dispose());

        Assert.Null(ex);
    }

    [Fact]
    public void Dispose_CalledTwice_IsIdempotent()
    {
        var tempPath = Path.Combine(Path.GetTempPath(), $"at-twice-{Guid.NewGuid():N}.wav");
        File.WriteAllBytes(tempPath, [1, 2]);

        var handle = new TempAudioFileHandle(tempPath);
        handle.Dispose();
        var ex = Record.Exception(() => handle.Dispose());

        Assert.Null(ex);
        Assert.False(File.Exists(tempPath));
    }

    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public void Constructor_EmptyPath_ThrowsArgumentException(string invalidPath)
    {
        Assert.Throws<ArgumentException>(() => new TempAudioFileHandle(invalidPath));
    }
}
