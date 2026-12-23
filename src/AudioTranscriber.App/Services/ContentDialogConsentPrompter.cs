using AudioTranscriber.Core.Services;
using Microsoft.UI.Dispatching;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;

namespace AudioTranscriber.App.Services;

/// <summary>
/// Microsoft Learn 推奨 UX パターンに沿って、モデルダウンロードの同意確認ダイアログを表示します。
/// </summary>
public sealed class ContentDialogConsentPrompter : IUserConsentPrompter
{
    private readonly DispatcherQueue _dispatcherQueue;
    private readonly Func<XamlRoot?> _xamlRootProvider;

    public ContentDialogConsentPrompter(
        DispatcherQueue dispatcherQueue,
        Func<XamlRoot?> xamlRootProvider)
    {
        _dispatcherQueue = dispatcherQueue ?? throw new ArgumentNullException(nameof(dispatcherQueue));
        _xamlRootProvider = xamlRootProvider ?? throw new ArgumentNullException(nameof(xamlRootProvider));
    }

    public Task<bool> ConfirmModelDownloadAsync(CancellationToken cancellationToken)
    {
        if (cancellationToken.IsCancellationRequested)
        {
            return Task.FromCanceled<bool>(cancellationToken);
        }

        var tcs = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);

        bool enqueued = _dispatcherQueue.TryEnqueue(async () =>
        {
            try
            {
                if (cancellationToken.IsCancellationRequested)
                {
                    tcs.TrySetCanceled(cancellationToken);
                    return;
                }

                var xamlRoot = _xamlRootProvider();
                if (xamlRoot is null)
                {
                    tcs.TrySetResult(false);
                    return;
                }

                var dialog = new ContentDialog
                {
                    Title = "音声認識モデルのダウンロード",
                    Content =
                        "オンデバイスで音声を文字起こしするには、オプションの音声認識モデルをダウンロードする必要があります。\n\n" +
                        "・ダウンロードは Windows Update を通じてバックグラウンドで行われます。\n" +
                        "・進行状況は「設定 > Windows Update」で確認できます。\n" +
                        "・不要になった場合は「設定 > システム > AI コンポーネント」からいつでも削除できます。\n\n" +
                        "ダウンロードを開始して文字起こしを続行しますか？",
                    PrimaryButtonText = "ダウンロードして続行",
                    CloseButtonText = "キャンセル",
                    DefaultButton = ContentDialogButton.Primary,
                    XamlRoot = xamlRoot
                };

                var result = await dialog.ShowAsync();
                tcs.TrySetResult(result == ContentDialogResult.Primary);
            }
            catch (Exception ex)
            {
                tcs.TrySetException(ex);
            }
        });

        if (!enqueued)
        {
            tcs.TrySetResult(false);
        }

        return tcs.Task;
    }
}
