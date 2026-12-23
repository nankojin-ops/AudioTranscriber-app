using AudioTranscriber.App.Services;
using AudioTranscriber.Core.Models;
using AudioTranscriber.Core.Services;
using Microsoft.UI;
using Microsoft.UI.Xaml;
using Microsoft.UI.Xaml.Controls;
using Microsoft.UI.Xaml.Media;
using Windows.ApplicationModel.DataTransfer;
using Windows.Graphics;
using Windows.Storage;
using Windows.Storage.Pickers;
using WinRT.Interop;

namespace AudioTranscriber.App;

/// <summary>
/// 音声ファイルのドラッグ＆ドロップ文字起こしを行うメインウィンドウ。
/// </summary>
public sealed partial class MainWindow : Window
{
    private readonly WindowsAiSpeechClient _speechClient;
    private readonly TranscriptionCoordinator _coordinator;
    private CancellationTokenSource? _activeCts;
    private bool _isProcessing;

    public MainWindow()
    {
        InitializeComponent();

        // 初期ウィンドウサイズを設定
        AppWindow.Resize(new SizeInt32(840, 680));

        _speechClient = new WindowsAiSpeechClient();
        var validator = new AudioFileValidator();
        var transcoder = new WindowsMediaAudioTranscoder();
        var consentPrompter = new ContentDialogConsentPrompter(
            DispatcherQueue,
            () => Content?.XamlRoot);

        _coordinator = new TranscriptionCoordinator(
            validator,
            _speechClient,
            transcoder,
            consentPrompter);

        Closed += OnWindowClosed;
        UpdateModelStatusBadge();
    }

    private void OnWindowClosed(object sender, WindowEventArgs args)
    {
        _activeCts?.Cancel();
        _activeCts?.Dispose();
        _activeCts = null;
        _speechClient.Dispose();
    }

    private void OnRefreshModelClicked(object sender, RoutedEventArgs e)
    {
        UpdateModelStatusBadge();
    }

    private void UpdateModelStatusBadge()
    {
        var state = _speechClient.GetReadyState();
        switch (state)
        {
            case ModelReadinessStatus.Ready:
                ModelStatusText.Text = "モデル準備完了";
                ModelStatusBadge.BorderBrush = new SolidColorBrush(Colors.MediumSeaGreen);
                break;

            case ModelReadinessStatus.NotReady:
                ModelStatusText.Text = "モデル未インストール";
                ModelStatusBadge.BorderBrush = new SolidColorBrush(Colors.Goldenrod);
                break;

            case ModelReadinessStatus.DisabledByUser:
                ModelStatusText.Text = "設定で無効化";
                ModelStatusBadge.BorderBrush = new SolidColorBrush(Colors.OrangeRed);
                break;

            case ModelReadinessStatus.NotSupportedOnCurrentSystem:
                ModelStatusText.Text = "非対応デバイス";
                ModelStatusBadge.BorderBrush = new SolidColorBrush(Colors.IndianRed);
                break;

            default:
                ModelStatusText.Text = "状態不明";
                ModelStatusBadge.BorderBrush = new SolidColorBrush(Colors.Gray);
                break;
        }
    }

    private void OnDropZoneDragOver(object sender, DragEventArgs e)
    {
        if (_isProcessing)
        {
            e.AcceptedOperation = DataPackageOperation.None;
            return;
        }

        if (e.DataView.Contains(StandardDataFormats.StorageItems))
        {
            e.AcceptedOperation = DataPackageOperation.Copy;
            e.DragUIOverride.Caption = "ドロップして文字起こし";
            e.DragUIOverride.IsCaptionVisible = true;
            e.DragUIOverride.IsGlyphVisible = true;
            SetDropZoneHighlight(true);
        }
        else
        {
            e.AcceptedOperation = DataPackageOperation.None;
        }
    }

    private void OnDropZoneDragLeave(object sender, DragEventArgs e)
    {
        SetDropZoneHighlight(false);
    }

    private async void OnDropZoneDrop(object sender, DragEventArgs e)
    {
        SetDropZoneHighlight(false);

        if (_isProcessing || !e.DataView.Contains(StandardDataFormats.StorageItems))
        {
            return;
        }

        IReadOnlyList<IStorageItem> items;
        try
        {
            items = await e.DataView.GetStorageItemsAsync();
        }
        catch (Exception ex)
        {
            ShowInfoBar("エラー", $"ドロップされた項目を読み取れませんでした: {ex.Message}", InfoBarSeverity.Error);
            return;
        }

        if (items.Count == 0)
        {
            return;
        }

        var firstItem = items[0];
        if (items.Count > 1)
        {
            ShowInfoBar(
                "複数ファイルがドロップされました",
                $"先頭のファイル「{firstItem.Name}」を処理します。",
                InfoBarSeverity.Informational);
        }

        await StartTranscriptionAsync(firstItem.Path);
    }

    private async void OnPickFileClicked(object sender, RoutedEventArgs e)
    {
        if (_isProcessing)
        {
            return;
        }

        var picker = new FileOpenPicker();
        var hwnd = WindowNative.GetWindowHandle(this);
        InitializeWithWindow.Initialize(picker, hwnd);

        picker.SuggestedStartLocation = PickerLocationId.MusicLibrary;
        foreach (var ext in AudioFileValidator.AllSupportedExtensions)
        {
            picker.FileTypeFilter.Add(ext);
        }

        var file = await picker.PickSingleFileAsync();
        if (file is null)
        {
            return;
        }

        await StartTranscriptionAsync(file.Path);
    }

    private void OnCancelClicked(object sender, RoutedEventArgs e)
    {
        _activeCts?.Cancel();
        CancelButton.IsEnabled = false;
        ProgressMessageText.Text = "キャンセルしています...";
    }

    private void OnCopyClicked(object sender, RoutedEventArgs e)
    {
        if (string.IsNullOrEmpty(ResultTextBox.Text))
        {
            return;
        }

        var dataPackage = new DataPackage();
        dataPackage.SetText(ResultTextBox.Text);
        Clipboard.SetContent(dataPackage);
        Clipboard.Flush();

        ShowInfoBar("コピーしました", "文字起こし結果をクリップボードにコピーしました。", InfoBarSeverity.Success);
    }

    private void OnClearClicked(object sender, RoutedEventArgs e)
    {
        ResultTextBox.Text = string.Empty;
        ResultMetaText.Text = "まだ文字起こし結果はありません。";
        UpdateResultButtons();
    }

    private async Task StartTranscriptionAsync(string filePath)
    {
        SetProcessingState(true);
        StatusInfoBar.IsOpen = false;

        _activeCts?.Dispose();
        _activeCts = new CancellationTokenSource();
        var token = _activeCts.Token;

        var progress = new Progress<TranscriptionProgressInfo>(info =>
        {
            ProgressMessageText.Text = info.Message;
            if (info.Percentage.HasValue)
            {
                OperationProgressBar.IsIndeterminate = false;
                OperationProgressBar.Value = info.Percentage.Value;
            }
            else
            {
                OperationProgressBar.IsIndeterminate = true;
            }
        });

        try
        {
            var result = await _coordinator.TranscribeAsync(filePath, progress, token);

            ResultTextBox.Text = result.Text;
            var fileName = Path.GetFileName(result.SourceFilePath);
            var convertLabel = result.WasTranscoded ? "一時 WAV 変換あり" : "直接認識";
            ResultMetaText.Text = $"{fileName} ｜ {convertLabel} ｜ 所要時間: {result.Elapsed.TotalSeconds:0.1} 秒";

            ShowInfoBar(
                "文字起こし完了",
                string.IsNullOrWhiteSpace(result.Text)
                    ? "音声は処理されましたが、認識されたテキストはありませんでした。"
                    : $"「{fileName}」の文字起こしが完了しました。",
                string.IsNullOrWhiteSpace(result.Text) ? InfoBarSeverity.Warning : InfoBarSeverity.Success);
        }
        catch (OperationCanceledException)
        {
            ShowInfoBar("キャンセルされました", "文字起こし処理はキャンセルされました。", InfoBarSeverity.Informational);
        }
        catch (Exception ex)
        {
            ShowInfoBar("エラー", ex.Message, InfoBarSeverity.Error);
        }
        finally
        {
            SetProcessingState(false);
            UpdateResultButtons();
            UpdateModelStatusBadge();
            _activeCts?.Dispose();
            _activeCts = null;
        }
    }

    private void SetProcessingState(bool processing)
    {
        _isProcessing = processing;
        PickFileButton.IsEnabled = !processing;
        RefreshModelButton.IsEnabled = !processing;
        ProgressPanel.Visibility = processing ? Visibility.Visible : Visibility.Collapsed;
        CancelButton.IsEnabled = processing;
        OperationProgressBar.IsIndeterminate = true;
        DropZoneHeadline.Text = processing
            ? "文字起こし処理を実行中です..."
            : "音声ファイルをここにドラッグ＆ドロップ";
    }

    private void UpdateResultButtons()
    {
        bool hasText = !string.IsNullOrEmpty(ResultTextBox.Text);
        CopyButton.IsEnabled = hasText;
        ClearButton.IsEnabled = hasText;
    }

    private void SetDropZoneHighlight(bool highlighted)
    {
        if (highlighted)
        {
            DropZoneBorder.BorderBrush = (Brush)Application.Current.Resources["AccentFillColorDefaultBrush"];
            DropZoneBorder.Background = (Brush)Application.Current.Resources["SubtleFillColorSecondaryBrush"];
        }
        else
        {
            DropZoneBorder.BorderBrush = (Brush)Application.Current.Resources["CardStrokeColorDefaultBrush"];
            DropZoneBorder.Background = (Brush)Application.Current.Resources["CardBackgroundFillColorDefaultBrush"];
        }
    }

    private void ShowInfoBar(string title, string message, InfoBarSeverity severity)
    {
        StatusInfoBar.Title = title;
        StatusInfoBar.Message = message;
        StatusInfoBar.Severity = severity;
        StatusInfoBar.IsOpen = true;
    }
}
