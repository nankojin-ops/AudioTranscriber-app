namespace AudioTranscriber.Core.Utils;

/// <summary>
/// 一時生成された WAV 音声ファイルのライフタイムを管理し、破棄時に確実に削除するハンドル。
/// </summary>
public sealed class TempAudioFileHandle : IDisposable
{
    private int _disposed;

    /// <summary>
    /// 一時ファイルの絶対パス。
    /// </summary>
    public string FilePath { get; }

    /// <summary>
    /// 新しい一時ファイルハンドルを初期化します。
    /// </summary>
    /// <param name="filePath">管理対象の一時ファイルパス。</param>
    public TempAudioFileHandle(string filePath)
    {
        if (string.IsNullOrWhiteSpace(filePath))
        {
            throw new ArgumentException("一時ファイルパスは空にできません。", nameof(filePath));
        }

        FilePath = filePath;
    }

    /// <summary>
    /// 一時ファイルを削除します。複数回呼び出しても安全です。
    /// </summary>
    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0)
        {
            return;
        }

        try
        {
            if (File.Exists(FilePath))
            {
                File.Delete(FilePath);
            }
        }
        catch (IOException)
        {
            // OS がまだファイルを掴んでいる場合でも後続のアプリ動作を妨げない
        }
        catch (UnauthorizedAccessException)
        {
            // 権限不足による削除失敗は握りつぶしてクラッシュを防ぐ
        }
    }
}
