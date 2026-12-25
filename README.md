# 音声文字起こし (AudioTranscriber)

音声ファイルをブラウザにドラッグ＆ドロップするだけで、**faster-whisper**（CTranslate2 ベースの高速 Whisper 推論エンジン）を使って自分のパソコンの中だけで安全に文字起こしできるローカル Web アプリです。

Visual Studio や Node.js のビルドは不要です。Windows では `start.bat` をダブルクリックするだけで起動できます。

## 主な特徴

- **完全ローカル処理**：音声データをクラウド API へ送信しません。待ち受けアドレスも既定で `127.0.0.1`（自分の PC 専用）に制限されます。
- **ドラッグ＆ドロップで簡単操作**：`.wav`, `.mp3`, `.m4a`, `.flac`, `.ogg`, `.wma`, `.aac`, `.mp4`, `.mov`, `.webm` に対応しています。
- **高速・柔軟な設定**：モデルサイズ（`tiny`〜`large-v3-turbo`）、デバイス（`auto` / `cpu` / `cuda`）、計算精度（`auto` / `int8` / `float16` / `float32`）、言語（自動検出 / 日本語 / 英語など）、`beam_size` を画面から選べます。
- **使いやすい出力機能**：タイムスタンプ表示の ON/OFF 切替、ワンクリックコピー、`.txt` 保存、`.srt` 字幕ファイル保存に対応しています。
- **ローカル LLM による文章校正（任意）**：文字起こし完了後、`llama.cpp` ポータブル版と GGUF モデルをアプリフォルダ内（`.runtime/`・`.cache/llm/`）に自動配置し、外部へ送信せずに読みやすい文章へ整形できます。
- **安心のキャンセルと自動後片付け**：処理中のキャンセルに対応し、成功・失敗・キャンセルいずれの場合も一時アップロードファイルは自動削除されます。

---

## はじめての方へ：起動と使い方（Windows）

### 準備 1：Python 3.10〜3.12 が入っているか確認する

1. スタートメニューから **「コマンド プロンプト」** または **「PowerShell」** を開きます。
2. 次のコマンドを入力して Enter を押します。

```powershell
py --version
```

`Python 3.10.x`、`3.11.x`、`3.12.x` のいずれかが表示されれば準備 OK です。

※表示されない・エラーになる場合は、[Python 公式サイト](https://www.python.org/downloads/windows/) から Python 3.12 をダウンロードしてインストールしてください。**インストールの最初の画面で「Add python.exe to PATH」にチェックを入れる** のがポイントです。

> **すでに Python 3.13 / 3.14 が入っている場合**
> アンインストールする必要はありません。Windows では複数バージョンを共存でき、Python Install Manager が使える環境ならコマンドプロンプトで `py install 3.12` を実行するか、[Python 公式サイト](https://www.python.org/downloads/windows/) から Python 3.12（64-bit）を追加インストールするだけで、`start.bat` が自動的に Python 3.12 を優先して使用します。

### 準備 2：アプリをダウンロードして解凍する

1. このリポジトリページ右上付近の **`<> Code`** → **`Download ZIP`** をクリックします。
2. ダウンロードした ZIP ファイルを右クリック → **「すべて展開」** を選び、分かりやすいフォルダ（例：`C:\work\AudioTranscriber-app`）に解凍します。

### 起動手順：`start.bat` をダブルクリックする

1. 解凍したフォルダの中にある **`start.bat`** をダブルクリックします。
2. 初回だけ、専用環境（`.venv`）の作成と必要な部品（`faster-whisper` など）のインストールが自動で行われるため、**数分かかることがあります**（黒い画面は閉じずにそのままお待ちください）。
3. 準備が終わると自動でブラウザが開き、`http://127.0.0.1:8000` に文字起こし画面が表示されます。
4. 2 回目以降は依存パッケージに変更がなければすぐに起動します。終了するときは黒い画面を閉じてください。

> **保存先について（完全ポータブル構成）**
> 仮想環境（`.venv/`）、ダウンロードした文字起こしモデル・`pip` キャッシュ・処理中の一時ファイル（`.cache/`）、ローカル LLM の実行バイナリ（`.runtime/llama.cpp/`）とモデル（`.cache/llm/`）は、**すべてアプリの実行フォルダ内**に保存されます。不要になったらアプリフォルダごと削除するだけで PC に残りません。

### macOS / Linux の場合

ターミナルでリポジトリフォルダに移動して、以下を実行します。

```bash
chmod +x start.sh
./start.sh
```

※Debian / Ubuntu 系 Linux で `venv` や `ensurepip` が不足している場合は、`sudo apt install python3-venv` などを先に実行してください。

---

## ブラウザ画面での使い方

1. 枠内に音声ファイルを **ドラッグ＆ドロップ** するか、**「ファイルを選択...」** ボタンから選びます（上限 500 MB）。
2. 必要に応じて設定（モデルサイズ・デバイス・計算精度・言語・`beam_size`）を選びます。
   - **迷ったときの既定値**：モデル `small` / デバイス `自動判定` / 計算精度 `自動選択` / 言語 `自動検出` / `beam_size` `5`
3. **「文字起こし開始」** ボタンを押します。
   - **初回のみ**：選んだモデルを Hugging Face Hub から自動ダウンロードします（数分かかる場合があります）。
4. 処理状況と経過時間が表示され、途中経過が順次出力エリアに追加されます。止めたい場合は **「キャンセル」** ボタンを押します。
5. 完了したら、**「タイムスタンプ表示」** の切替、**「コピー」**、**「.txt 保存」**、**「.srt 保存」** が使えます。
6. **（任意）ローカル LLM で文章校正**：**「4. ローカル LLM で文章校正（任意）」** カードで校正モデル・校正モードを選び、**「ローカル LLM で校正する」** を押します。
   - **初回のみ**：`llama.cpp` 実行バイナリ（約 30 MB）と選んだ GGUF モデルをアプリフォルダ内へ自動ダウンロードします（2 回目以降はオフラインでも動作します）。
   - 完了後、**「校正後の文章」／「元の文字起こし」** タブの切替、**「コピー」**、**「.txt 保存」**（`<元ファイル名>_proofread.txt`）が使えます。処理中は **「校正をキャンセル」** ボタンで停止できます。
   - ※校正済みデータの `.srt` 保存には対応していません。

---

## モデルの選び方

| モデルサイズ | 特徴 | 目安の用途 |
| --- | --- | --- |
| `tiny` | 最速・最軽量 | 動作確認、メモ程度の短い音声 |
| `base` | 高速・軽量 | 会議の雰囲気確認、軽作業 |
| `small` | 標準・バランス良好（既定・推奨） | 一般的な日本語文字起こし |
| `medium` | 高精度（やや重い） | 丁寧な議事録作成 |
| `large-v3` | 最高精度・重量 | 専門用語が多い重要な音声（GPU 推奨） |
| `large-v3-turbo` | 高精度・高速 | GPU がある環境で精度と速度を両立したいとき |

※モデルファイルは初回のみ実行フォルダ内の `.cache/huggingface/hub/` へダウンロードされ、以降はキャッシュが再利用されます。

## 文章校正用ローカル LLM モデルの選び方

PC の搭載メモリに合わせて選択できます。選択可能なモデルはすべて商用利用可能な **Apache 2.0 License** の公開 GGUF モデルです。校正開始前には Whisper モデルを自動解放し、文字起こし開始前には `llama-server` を自動停止してメモリを節約します。

| モデル ID | 表示名・特徴 | 容量目安 | おすすめ環境 |
| --- | --- | --- | --- |
| `qwen2.5-1.5b` | Qwen2.5 1.5B（既定・軽量） | 約 1.1 GB | **メモリ 8GB 推奨** |
| `qwen3-4b` | Qwen3 4B（高精度・思考モード自動オフ） | 約 2.5 GB | **メモリ 16GB 推奨** |
| `qwen2.5-7b` | Qwen2.5 7B（最高精度・重め・2 分割 GGUF） | 約 4.7 GB | メモリ 16GB 以上（処理時間・空き容量に余裕があるとき） |
| `gemma-4-e2b` | Gemma 4 E2B（最新・高性能・思考モード自動オフ） | 約 3.1 GB | メモリ 8GB〜16GB 向け |
| `gemma-4-e4b` | Gemma 4 E4B（最新・最高精度・思考モード自動オフ） | 約 5.0 GB | メモリ 16GB 以上（処理時間・空き容量に余裕があるとき） |

校正モードは以下から選べます。

- **読みやすく整形**（既定）：誤字・脱字の修正、句読点の補完、フィラー（「えーと」等）除去、段落分けを行います。
- **軽い校正**：元の発言や口調をなるべく残しつつ、明らかな誤字・句読点のみ整えます。
- **要点整理**：重要な話題や決定事項を箇条書き（`- `）で整理します。

※`llama.cpp` 実行バイナリ（`b13678`）は初回のみ実行フォルダ内の `.runtime/llama.cpp/b13678/` へ、GGUF モデルは `.cache/llm/<モデル ID>/` へダウンロードされます。

## GPU（NVIDIA CUDA）利用時の補足

- デバイスを **「自動判定」** にしておくと、CUDA が使える環境では自動的に GPU（`float16`）を使用し、使えない環境や実行時エラー発生時は **CPU（`int8`）へ自動フォールバック** します。
- Windows 環境で GPU を使うには、対応する NVIDIA ドライバおよび CUDA / cuDNN ランタイムが必要になる場合があります。
- **「CPU」** を選んだ場合、`float16` は非対応のため UI で選択不可になり、API に直接指定した場合はエラーを返します。

## 音声形式（`.wma` 等）に関する注意

- 音声デコードは `faster-whisper` に同梱される PyAV（`av`）経由で行うため、通常は別途 FFmpeg を手動インストールする必要はありません。
- ただし、特殊なコーデック（一部の `.wma` バリアント等）は環境によってデコードできない場合があります。その際は `.wav` や `.mp3` に変換してお試しください。

---

## トラブルシューティング

- **`start.bat` の実行時にエラーが出る／ログを確認したい場合**
  - エクスプローラーで `start.bat` があるフォルダを開き、上部のアドレスバーに `cmd` と入力して Enter を押し、開いた黒い画面で `start.bat` と入力して Enter を押すと、ウィンドウが閉じずにエラー内容を確認できます。
  - Python 3.13 / 3.14 環境で依存パッケージのインストールに失敗した場合は、`py install 3.12`（または公式サイトから Python 3.12 を追加インストール）したあと、フォルダ内の `.venv` フォルダを削除してから `start.bat` を再実行してください。
- **`Python 3.10 以上が見つかりません` と表示される**
  - Python 3.10〜3.12 をインストールし、`py --version` で認識されることを確認してください。
- **ポート `8000` がすでに使われている**
  - 明示的に `--port` を指定していない場合、アプリは自動的に `8001`〜`8010` の空きポートを探して起動します。
- **モデル読み込みで止まっているように見える**
  - 初回はモデルサイズのダウンロードに時間がかかります。インターネット接続と空きディスク容量（数百 MB〜数 GB）を確認してください。
- **CUDA エラーが出る / GPU が使われない**
  - デバイスを「自動判定」または「CPU」、計算精度を「自動選択」または「`int8`」にして再実行してください。
- **アップロードが失敗する / 409 エラーが出る**
  - 同時に実行できる文字起こしは 1 件までです。実行中の処理が終わるかキャンセルしてから再度お試しください。
- **起動に失敗して依存パッケージがおかしくなった**
  - フォルダ内の `.venv` フォルダを削除してから、もう一度 `start.bat`（または `start.sh`）を実行してください。

---

## 開発者向け情報

### プロジェクト構成

```text
AudioTranscriber-app/
├── .gitattributes                # 改行コード固定（*.bat=crlf, *.sh/*.py=lf）
├── .github/workflows/build.yml   # Python CI（Python 3.10 / 3.12）
├── LICENSE                       # 本アプリのライセンス（MIT License）
├── pyproject.toml                # ruff・pytest 設定
├── requirements.txt              # 本番依存（fastapi, uvicorn, python-multipart, faster-whisper）
├── requirements-dev.txt          # 開発・テスト用軽量依存（faster-whisper 非含有）
├── run.py                        # 起動エントリポイント（ループバック検証・ソケット事前bind）
├── start.bat                     # Windows 向け起動スクリプト
├── start.sh                      # macOS / Linux 向け起動スクリプト
├── app/
│   ├── config.py                 # AppConfig・定数・環境変数ロード
│   ├── models.py                 # Enum・Pydantic モデル・例外階層
│   ├── validator.py              # ストリーミング受信・入力検証・Host/Origin 検証
│   ├── engine.py                 # WhisperEngine 抽象化・CUDA フォールバック・キャッシュ
│   ├── llm_runtime.py            # llama.cpp ポータブル版・GGUF モデルの自動取得と安全展開
│   ├── llm_engine.py             # LlamaCppProofreadEngine（127.0.0.1 専用・思考タグ除去・分割校正）
│   ├── formatter.py              # TXT / SRT 整形
│   ├── job_manager.py            # 非同期予約ガード・単一排他・daemon 実行・シャットダウン
│   ├── main.py                   # FastAPI アプリ・純 ASGI SecurityMiddleware・API ルーター
│   └── static/                   # 単一ページ静的 UI（HTML / CSS / Vanilla JS）
└── tests/                        # 単体・API・セキュリティ・スクリプトテスト
```

### テスト・Lint・構文確認

`faster-whisper` 未導入の軽量環境でも、モックエンジンにより決定論的テストをすべて実行できます。

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m compileall -q app tests run.py
.venv/bin/ruff check app tests run.py
bash -n start.sh
.venv/bin/pytest -q
```

### 主な環境変数

| 環境変数 | 既定値 | 説明 |
| --- | --- | --- |
| `AUDIOTRANSCRIBER_HOST` | `127.0.0.1` | ループバックアドレスのみ許可（`127.0.0.1` / `localhost` / `::1`） |
| `AUDIOTRANSCRIBER_PORT` | `8000` | 待ち受けポート |
| `AUDIOTRANSCRIBER_MAX_UPLOAD_BYTES` | `524288000` | アップロード上限バイト数（既定 500 MiB） |
| `AUDIOTRANSCRIBER_DEFAULT_MODEL` | `small` | 既定モデルサイズ |
| `AUDIOTRANSCRIBER_DEFAULT_DEVICE` | `auto` | 既定デバイス |
| `AUDIOTRANSCRIBER_DEFAULT_COMPUTE_TYPE` | `auto` | 既定計算精度 |
| `AUDIOTRANSCRIBER_DEFAULT_BEAM_SIZE` | `5` | 既定 `beam_size` |
| `AUDIOTRANSCRIBER_DEFAULT_LLM_MODEL` | `qwen2.5-1.5b` | 既定の校正用ローカル LLM モデル |
| `AUDIOTRANSCRIBER_DEFAULT_PROOFREAD_MODE` | `readable` | 既定の校正モード（`readable` / `light` / `summary`） |
| `AUDIOTRANSCRIBER_LLAMA_SERVER_BIN` | （未設定） | 既存の `llama-server` 実行ファイルを直接指定する場合に使用 |
| `AUDIOTRANSCRIBER_NO_BROWSER` | （未設定） | `1` でブラウザ自動オープンを抑止 |

## ライセンスとサードパーティ通知

- **本アプリ本体のソースコード**：**MIT License**（リポジトリ直下の [LICENSE](LICENSE) を参照）
- **主要コンポーネント**：**faster-whisper**、**OpenAI Whisper** モデル、および文章校正エンジン **llama.cpp** は **MIT License** の下で提供されています。
  - faster-whisper: https://github.com/SYSTRAN/faster-whisper
  - OpenAI Whisper (MIT License): https://github.com/openai/whisper
  - llama.cpp (MIT License): https://github.com/ggml-org/llama.cpp
- **文章校正用ローカル LLM モデル**：選択可能な 5 モデル（`Qwen2.5 1.5B` / `Qwen3 4B` / `Qwen2.5 7B` / `Gemma 4 E2B` / `Gemma 4 E4B`）はすべて **Apache 2.0 License**（https://www.apache.org/licenses/LICENSE-2.0）で公開されています。

※依存パッケージ・実行バイナリ・モデル重みファイルは本リポジトリには同梱しておらず、利用者の環境で各公式配布元から取得されます。バイナリ一式をまとめて再配布する場合は、`PyAV (av)` に同梱される FFmpeg 等のライセンス条件もあわせてご確認ください。
