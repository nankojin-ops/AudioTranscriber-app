namespace AudioTranscriber.Core.Services;

/// <summary>
/// 音声認識モデルのダウンロード前にユーザーへ同意確認を行うインターフェース。
/// </summary>
public interface IUserConsentPrompter
{
    /// <summary>
    /// オプションの音声認識モデルのダウンロードに同意するかどうかをユーザーに尋ねます。
    /// </summary>
    Task<bool> ConfirmModelDownloadAsync(CancellationToken cancellationToken);
}
