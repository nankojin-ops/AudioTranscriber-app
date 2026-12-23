namespace AudioTranscriber.Core.Models;

/// <summary>
/// Windows AI 音声認識モデルの準備状態を表します。
/// </summary>
public enum ModelReadinessStatus
{
    /// <summary>モデルはインストール済みで利用可能です。</summary>
    Ready,

    /// <summary>デバイスは対応していますが、モデルのダウンロード・準備が必要です。</summary>
    NotReady,

    /// <summary>ユーザーにより AI コンポーネントが無効化されています。</summary>
    DisabledByUser,

    /// <summary>現在のシステムはこの API に対応していません。</summary>
    NotSupportedOnCurrentSystem,

    /// <summary>準備状態の確認中に予期しないエラーが発生しました。</summary>
    UnknownError
}
