using AudioTranscriber.Core.Models;

namespace AudioTranscriber.Core.Services;

/// <summary>
/// ファイルシステムの存在・サイズ確認を抽象化するプローブインターフェース。
/// </summary>
public interface IFileSystemProbe
{
    bool DirectoryExists(string path);
    bool FileExists(string path);
    long GetFileLength(string path);
}

/// <summary>
/// 既定のファイルシステムプローブ実装。
/// </summary>
public sealed class SystemFileSystemProbe : IFileSystemProbe
{
    public static SystemFileSystemProbe Instance { get; } = new();

    private SystemFileSystemProbe() { }

    public bool DirectoryExists(string path) => Directory.Exists(path);
    public bool FileExists(string path) => File.Exists(path);
    public long GetFileLength(string path) => new FileInfo(path).Length;
}

/// <summary>
/// ドロップまたは選択された音声ファイルの妥当性と変換要否を判定します。
/// </summary>
public sealed class AudioFileValidator
{
    /// <summary>直接 Windows AI API に渡せる拡張子。</summary>
    public static IReadOnlySet<string> DirectExtensions { get; } =
        new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            ".wav"
        };

    /// <summary>一時的に WAV 形式へ変換することで対応する拡張子。</summary>
    public static IReadOnlySet<string> TranscodeExtensions { get; } =
        new HashSet<string>(StringComparer.OrdinalIgnoreCase)
        {
            ".mp3",
            ".m4a",
            ".flac",
            ".wma",
            ".aac",
            ".ogg",
            ".mp4",
            ".mov",
            ".webm"
        };

    /// <summary>全対応拡張子の一覧（表示用）。</summary>
    public static IReadOnlyList<string> AllSupportedExtensions { get; } =
        DirectExtensions.Concat(TranscodeExtensions).OrderBy(x => x, StringComparer.OrdinalIgnoreCase).ToArray();

    private readonly IFileSystemProbe _probe;

    public AudioFileValidator(IFileSystemProbe? probe = null)
    {
        _probe = probe ?? SystemFileSystemProbe.Instance;
    }

    /// <summary>
    /// 指定されたファイルパスを検証します。
    /// </summary>
    public AudioFileValidationResult Validate(string? filePath)
    {
        if (string.IsNullOrWhiteSpace(filePath))
        {
            return new AudioFileValidationResult(
                IsValid: false,
                RequiresTranscoding: false,
                NormalizedExtension: string.Empty,
                ErrorMessage: "ファイルパスが指定されていません。");
        }

        if (_probe.DirectoryExists(filePath))
        {
            return new AudioFileValidationResult(
                IsValid: false,
                RequiresTranscoding: false,
                NormalizedExtension: string.Empty,
                ErrorMessage: "フォルダーには対応していません。音声ファイルをドラッグ＆ドロップしてください。");
        }

        if (!_probe.FileExists(filePath))
        {
            return new AudioFileValidationResult(
                IsValid: false,
                RequiresTranscoding: false,
                NormalizedExtension: string.Empty,
                ErrorMessage: "指定されたファイルが見つかりません。");
        }

        var extension = Path.GetExtension(filePath).ToLowerInvariant();
        if (string.IsNullOrEmpty(extension))
        {
            return new AudioFileValidationResult(
                IsValid: false,
                RequiresTranscoding: false,
                NormalizedExtension: string.Empty,
                ErrorMessage: "拡張子のないファイルには対応していません。WAV・MP3・M4A・FLAC 等の音声ファイルを指定してください。");
        }

        bool requiresTranscoding;
        if (DirectExtensions.Contains(extension))
        {
            requiresTranscoding = false;
        }
        else if (TranscodeExtensions.Contains(extension))
        {
            requiresTranscoding = true;
        }
        else
        {
            return new AudioFileValidationResult(
                IsValid: false,
                RequiresTranscoding: false,
                NormalizedExtension: extension,
                ErrorMessage: $"非対応のファイル形式です（{extension}）。対応形式: WAV / MP3 / M4A / FLAC / WMA / AAC / OGG / MP4 / MOV / WEBM");
        }

        long length;
        try
        {
            length = _probe.GetFileLength(filePath);
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException)
        {
            return new AudioFileValidationResult(
                IsValid: false,
                RequiresTranscoding: requiresTranscoding,
                NormalizedExtension: extension,
                ErrorMessage: $"ファイル情報を読み取れませんでした: {ex.Message}");
        }

        if (length <= 0)
        {
            return new AudioFileValidationResult(
                IsValid: false,
                RequiresTranscoding: requiresTranscoding,
                NormalizedExtension: extension,
                ErrorMessage: "ファイルが空（0 バイト）のため文字起こしできません。");
        }

        return new AudioFileValidationResult(
            IsValid: true,
            RequiresTranscoding: requiresTranscoding,
            NormalizedExtension: extension);
    }
}
