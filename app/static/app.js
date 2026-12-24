(() => {
  "use strict";

  const POLL_INTERVAL_MS = 1000;
  const MAX_POLL_RETRIES = 3;

  const state = {
    options: null,
    selectedFile: null,
    activeJobId: null,
    currentStatus: null,
    segments: [],
    pollTimerId: null,
    pollRetryCount: 0,
    isSubmitting: false,
    proofreadStatus: null,
    proofreadText: "",
    proofreadView: "proofread",
    proofreadPollTimerId: null,
    proofreadPollRetryCount: 0,
    isProofreadSubmitting: false,
  };

  const els = {
    errorBanner: document.getElementById("error-banner"),
    infoBanner: document.getElementById("info-banner"),
    dropZone: document.getElementById("drop-zone"),
    selectFileBtn: document.getElementById("select-file-btn"),
    fileInput: document.getElementById("file-input"),
    selectedFileLabel: document.getElementById("selected-file-label"),
    formatNote: document.getElementById("format-note"),
    modelSelect: document.getElementById("model-select"),
    deviceSelect: document.getElementById("device-select"),
    computeSelect: document.getElementById("compute-select"),
    languageSelect: document.getElementById("language-select"),
    beamInput: document.getElementById("beam-input"),
    startBtn: document.getElementById("start-btn"),
    cancelBtn: document.getElementById("cancel-btn"),
    statusCard: document.getElementById("status-card"),
    statusBadge: document.getElementById("status-badge"),
    elapsedLabel: document.getElementById("elapsed-label"),
    stageMessage: document.getElementById("stage-message"),
    runtimeInfo: document.getElementById("runtime-info"),
    timestampToggle: document.getElementById("timestamp-toggle"),
    copyBtn: document.getElementById("copy-btn"),
    downloadTxtBtn: document.getElementById("download-txt-btn"),
    downloadSrtBtn: document.getElementById("download-srt-btn"),
    detectedMeta: document.getElementById("detected-meta"),
    resultOutput: document.getElementById("result-output"),
    llmModelSelect: document.getElementById("llm-model-select"),
    proofreadModeSelect: document.getElementById("proofread-mode-select"),
    proofreadBtn: document.getElementById("proofread-btn"),
    proofreadCancelBtn: document.getElementById("proofread-cancel-btn"),
    proofreadStatusRow: document.getElementById("proofread-status-row"),
    proofreadBadge: document.getElementById("proofread-badge"),
    proofreadElapsed: document.getElementById("proofread-elapsed"),
    proofreadStageMessage: document.getElementById("proofread-stage-message"),
    viewProofreadBtn: document.getElementById("view-proofread-btn"),
    viewOriginalBtn: document.getElementById("view-original-btn"),
    proofreadCopyBtn: document.getElementById("proofread-copy-btn"),
    proofreadDownloadTxtBtn: document.getElementById("proofread-download-txt-btn"),
    proofreadOutput: document.getElementById("proofread-output"),
  };

  function showError(message) {
    els.errorBanner.textContent = message;
    els.errorBanner.classList.remove("hidden");
  }

  function clearError() {
    els.errorBanner.textContent = "";
    els.errorBanner.classList.add("hidden");
  }

  function showInfo(message) {
    els.infoBanner.textContent = message;
    els.infoBanner.classList.remove("hidden");
  }

  function clearInfo() {
    els.infoBanner.textContent = "";
    els.infoBanner.classList.add("hidden");
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) {
      return "0 B";
    }
    const units = ["B", "KB", "MB", "GB"];
    let value = bytes;
    let idx = 0;
    while (value >= 1024 && idx < units.length - 1) {
      value /= 1024;
      idx += 1;
    }
    return idx === 0 ? `${value} ${units[idx]}` : `${value.toFixed(1)} ${units[idx]}`;
  }

  function formatTimestamp(seconds) {
    const safe = Number.isFinite(seconds) && seconds >= 0 ? seconds : 0;
    const totalMs = Math.round(safe * 1000);
    const totalSeconds = Math.floor(totalMs / 1000);
    const ms = totalMs % 1000;
    const totalMinutes = Math.floor(totalSeconds / 60);
    const sec = totalSeconds % 60;
    const hours = Math.floor(totalMinutes / 60);
    const minute = totalMinutes % 60;
    const pad2 = (n) => String(n).padStart(2, "0");
    const pad3 = (n) => String(n).padStart(3, "0");
    return `${pad2(hours)}:${pad2(minute)}:${pad2(sec)},${pad3(ms)}`;
  }

  function populateSelect(selectEl, items, defaultValue) {
    selectEl.textContent = "";
    for (const item of items) {
      const option = document.createElement("option");
      option.value = item.value;
      option.textContent = item.label;
      if (item.value === defaultValue) {
        option.selected = true;
      }
      selectEl.appendChild(option);
    }
  }

  function syncComputeTypeForDevice() {
    const isCpu = els.deviceSelect.value === "cpu";
    for (const opt of els.computeSelect.options) {
      if (opt.value === "float16") {
        opt.disabled = isCpu;
      }
    }
    if (isCpu && els.computeSelect.value === "float16") {
      els.computeSelect.value = "int8";
    }
  }

  function isProofreadBusy() {
    return (
      state.isProofreadSubmitting ||
      state.proofreadStatus === "queued" ||
      state.proofreadStatus === "running" ||
      state.proofreadStatus === "canceling"
    );
  }

  function isBusy() {
    return (
      state.isSubmitting ||
      state.currentStatus === "queued" ||
      state.currentStatus === "running" ||
      state.currentStatus === "canceling" ||
      isProofreadBusy()
    );
  }

  function updateButtons() {
    els.startBtn.disabled = !state.selectedFile || isBusy();
    const cancelable =
      state.currentStatus === "queued" ||
      state.currentStatus === "running" ||
      state.currentStatus === "canceling";
    els.cancelBtn.classList.toggle("hidden", !cancelable);
    els.cancelBtn.disabled = state.currentStatus === "canceling" || !state.activeJobId;

    const completed = state.currentStatus === "completed" && Boolean(state.activeJobId);
    els.downloadTxtBtn.disabled = !completed;
    els.downloadSrtBtn.disabled = !completed;
    els.copyBtn.disabled = state.segments.length === 0;

    const canProofread = completed && state.segments.length > 0 && !isBusy();
    els.proofreadBtn.disabled = !canProofread;
    const proofreadCancelable =
      state.proofreadStatus === "queued" ||
      state.proofreadStatus === "running" ||
      state.proofreadStatus === "canceling";
    els.proofreadCancelBtn.classList.toggle("hidden", !proofreadCancelable);
    els.proofreadCancelBtn.disabled =
      state.proofreadStatus === "canceling" || !state.activeJobId;

    const proofreadCompleted =
      state.proofreadStatus === "completed" && Boolean(state.activeJobId);
    els.proofreadDownloadTxtBtn.disabled = !proofreadCompleted;
    const currentViewText =
      state.proofreadView === "original" ? getOriginalPlainText() : state.proofreadText;
    els.proofreadCopyBtn.disabled = !currentViewText;
  }

  function getFileExtension(name) {
    const dotIdx = name.lastIndexOf(".");
    if (dotIdx <= 0) {
      return "";
    }
    return name.slice(dotIdx).toLowerCase();
  }

  function validateSelectedFile(file) {
    if (!file) {
      return "音声ファイルを選択してください。";
    }
    const allowed = state.options ? state.options.allowed_extensions : [];
    const ext = getFileExtension(file.name);
    if (allowed.length > 0 && !allowed.includes(ext)) {
      return `非対応のファイル形式です（${ext || "拡張子なし"}）。対応形式のファイルを選択してください。`;
    }
    if (file.size === 0) {
      return "空のファイル（0 バイト）は文字起こしできません。";
    }
    const maxBytes = state.options ? state.options.max_upload_bytes : 0;
    if (maxBytes > 0 && file.size > maxBytes) {
      return `ファイルサイズが上限（${formatBytes(maxBytes)}）を超えています。`;
    }
    return null;
  }

  function setSelectedFile(file) {
    clearError();
    const errorMsg = validateSelectedFile(file);
    if (errorMsg) {
      state.selectedFile = null;
      els.selectedFileLabel.textContent = "未選択";
      showError(errorMsg);
      updateButtons();
      return;
    }
    state.selectedFile = file;
    els.selectedFileLabel.textContent = `${file.name}（${formatBytes(file.size)}）`;
    updateButtons();
  }

  function statusLabel(status) {
    switch (status) {
      case "queued":
        return "待機中";
      case "running":
        return "処理中";
      case "canceling":
        return "停止中…";
      case "completed":
        return "完了";
      case "failed":
        return "失敗";
      case "canceled":
        return "キャンセル済み";
      default:
        return "待機中";
    }
  }

  function stageDescription(stage) {
    switch (stage) {
      case "queued":
        return "文字起こしの開始を待っています…";
      case "loading_model":
        return "モデルを読み込んでいます…（初回利用時はダウンロードに数分かかる場合があります）";
      case "transcribing":
        return "音声を文字起こししています…";
      case "canceling":
        return "停止処理中です…現在の処理区間が終わり次第停止します。";
      case "completed":
        return "文字起こしが完了しました。";
      case "failed":
        return "文字起こしに失敗しました。";
      case "canceled":
        return "文字起こしをキャンセルしました。";
      default:
        return "";
    }
  }

  function updateStatusUI(job) {
    els.statusCard.classList.remove("hidden");
    els.statusBadge.textContent = statusLabel(job.status);
    els.statusBadge.className = "badge";
    if (job.status === "running" || job.status === "queued" || job.status === "canceling") {
      els.statusBadge.classList.add("badge-running");
    } else if (job.status === "completed") {
      els.statusBadge.classList.add("badge-completed");
    } else if (job.status === "failed") {
      els.statusBadge.classList.add("badge-failed");
    } else if (job.status === "canceled") {
      els.statusBadge.classList.add("badge-canceled");
    }

    const elapsed = Number.isFinite(job.elapsed_seconds) ? job.elapsed_seconds : 0;
    els.elapsedLabel.textContent = `経過時間: ${elapsed.toFixed(1)} 秒`;
    if (job.status === "failed" && job.error && job.error.message) {
      els.stageMessage.textContent = job.error.message;
    } else {
      els.stageMessage.textContent = stageDescription(job.stage);
    }

    if (job.runtime) {
      let text = `実行環境: ${job.runtime.resolved_device} / ${job.runtime.resolved_compute_type}`;
      if (job.runtime.fallback_used && job.runtime.fallback_reason) {
        text += `（${job.runtime.fallback_reason}）`;
      }
      els.runtimeInfo.textContent = text;
    } else {
      els.runtimeInfo.textContent = "";
    }

    if (job.detected_language) {
      const probText =
        typeof job.language_probability === "number"
          ? `（信頼度 ${(job.language_probability * 100).toFixed(1)}%）`
          : "";
      els.detectedMeta.textContent = `検出言語: ${job.detected_language}${probText}`;
    } else {
      els.detectedMeta.textContent = "";
    }
  }

  function createSegmentElement(seg, includeTimestamps) {
    const line = document.createElement("p");
    line.className = "segment-line";
    if (includeTimestamps) {
      const timeSpan = document.createElement("span");
      timeSpan.className = "segment-time";
      timeSpan.textContent = `[${formatTimestamp(seg.start)} --> ${formatTimestamp(seg.end)}]`;
      line.appendChild(timeSpan);
    }
    const textSpan = document.createElement("span");
    textSpan.textContent = seg.text;
    line.appendChild(textSpan);
    return line;
  }

  function renderAllSegments() {
    els.resultOutput.textContent = "";
    if (state.segments.length === 0) {
      const empty = document.createElement("p");
      empty.className = "empty-placeholder";
      if (state.currentStatus === "completed") {
        empty.textContent = "音声からテキストが検出されませんでした。";
      } else {
        empty.textContent = "文字起こし結果がここに表示されます。";
      }
      els.resultOutput.appendChild(empty);
      return;
    }
    const includeTimestamps = els.timestampToggle.checked;
    const fragment = document.createDocumentFragment();
    for (const seg of state.segments) {
      fragment.appendChild(createSegmentElement(seg, includeTimestamps));
    }
    els.resultOutput.appendChild(fragment);
  }

  function appendSegmentsToDOM(newSegments) {
    if (newSegments.length === 0) {
      return;
    }
    const placeholder = els.resultOutput.querySelector(".empty-placeholder");
    if (placeholder) {
      els.resultOutput.textContent = "";
    }
    const includeTimestamps = els.timestampToggle.checked;
    const fragment = document.createDocumentFragment();
    for (const seg of newSegments) {
      fragment.appendChild(createSegmentElement(seg, includeTimestamps));
    }
    els.resultOutput.appendChild(fragment);
  }

  function stopPolling() {
    if (state.pollTimerId !== null) {
      window.clearTimeout(state.pollTimerId);
      state.pollTimerId = null;
    }
  }

  function scheduleNextPoll() {
    stopPolling();
    state.pollTimerId = window.setTimeout(pollJobStatus, POLL_INTERVAL_MS);
  }

  async function extractErrorMessage(response, fallback) {
    try {
      const data = await response.json();
      if (data && data.error && typeof data.error.message === "string") {
        return data.error.message;
      }
    } catch (_) {
      // JSON パース不可時はフォールバックメッセージを返す
    }
    return fallback;
  }

  async function pollJobStatus() {
    if (!state.activeJobId) {
      return;
    }
    const sinceIndex = state.segments.length;
    try {
      const response = await fetch(
        `/api/jobs/${encodeURIComponent(state.activeJobId)}?since_index=${sinceIndex}`,
        { cache: "no-store" }
      );
      if (response.status === 404) {
        stopPolling();
        state.currentStatus = null;
        state.activeJobId = null;
        showError("ジョブが見つかりませんでした（期限切れまたは再起動された可能性があります）。");
        updateButtons();
        return;
      }
      if (!response.ok) {
        throw new Error(await extractErrorMessage(response, "状態取得に失敗しました。"));
      }
      const job = await response.json();
      state.pollRetryCount = 0;
      state.currentStatus = job.status;
      updateStatusUI(job);

      if (job.status === "failed" || job.status === "canceled") {
        clearInfo();
        state.segments = [];
        renderAllSegments();
        if (job.status === "failed" && job.error && job.error.message) {
          showError(job.error.message);
        }
        stopPolling();
        updateButtons();
        return;
      }

      if (Array.isArray(job.segments) && job.segments.length > 0) {
        for (const seg of job.segments) {
          state.segments.push(seg);
        }
        appendSegmentsToDOM(job.segments);
      } else if (job.status === "completed" && state.segments.length === 0) {
        renderAllSegments();
      }

      if (job.status === "completed") {
        stopPolling();
        clearInfo();
        updateButtons();
        return;
      }

      updateButtons();
      scheduleNextPoll();
    } catch (err) {
      state.pollRetryCount += 1;
      if (state.pollRetryCount >= MAX_POLL_RETRIES) {
        stopPolling();
        showError(
          err instanceof Error && err.message
            ? `状態取得を中断しました: ${err.message}`
            : "サーバとの通信に失敗したため状態取得を中断しました。"
        );
        state.currentStatus = null;
        updateButtons();
        return;
      }
      scheduleNextPoll();
    }
  }

  async function startTranscription() {
    clearError();
    clearInfo();
    const errorMsg = validateSelectedFile(state.selectedFile);
    if (errorMsg) {
      showError(errorMsg);
      return;
    }

    const beamRaw = els.beamInput.value.trim();
    if (!/^[0-9]+$/.test(beamRaw)) {
      showError("beam_size は 1〜10 の整数で指定してください。");
      return;
    }
    const beamSize = Number(beamRaw);
    if (beamSize < 1 || beamSize > 10) {
      showError("beam_size は 1〜10 の範囲で指定してください。");
      return;
    }

    const formData = new FormData();
    formData.append("file", state.selectedFile);
    formData.append("model_size", els.modelSelect.value);
    formData.append("device", els.deviceSelect.value);
    formData.append("compute_type", els.computeSelect.value);
    formData.append("language", els.languageSelect.value);
    formData.append("beam_size", String(beamSize));

    state.isSubmitting = true;
    state.segments = [];
    resetProofreadUI();
    renderAllSegments();
    updateButtons();

    try {
      const response = await fetch("/api/transcribe", {
        method: "POST",
        body: formData,
      });
      if (!response.ok) {
        const msg = await extractErrorMessage(response, "文字起こしの開始に失敗しました。");
        showError(msg);
        return;
      }
      const job = await response.json();
      state.activeJobId = job.job_id;
      state.currentStatus = job.status;
      state.pollRetryCount = 0;
      updateStatusUI(job);
      showInfo("アップロードを受け付けました。文字起こしを進めています…");
      scheduleNextPoll();
    } catch (_) {
      showError("サーバとの通信に失敗しました。起動状態を確認してください。");
    } finally {
      state.isSubmitting = false;
      updateButtons();
    }
  }

  async function cancelTranscription() {
    if (!state.activeJobId) {
      return;
    }
    clearError();
    try {
      const response = await fetch(`/api/jobs/${encodeURIComponent(state.activeJobId)}/cancel`, {
        method: "POST",
      });
      if (!response.ok) {
        const msg = await extractErrorMessage(response, "キャンセル要求に失敗しました。");
        showError(msg);
        return;
      }
      const job = await response.json();
      state.currentStatus = job.status;
      updateStatusUI(job);
      if (job.status === "canceled") {
        stopPolling();
        state.segments = [];
        renderAllSegments();
        showInfo("文字起こしをキャンセルしました。");
      } else {
        showInfo("キャンセルを受け付けました。停止処理中です…");
        scheduleNextPoll();
      }
    } catch (_) {
      showError("キャンセル要求の送信に失敗しました。");
    } finally {
      updateButtons();
    }
  }

  async function copyResultText() {
    if (state.segments.length === 0) {
      return;
    }
    const includeTimestamps = els.timestampToggle.checked;
    const text = state.segments
      .map((seg) =>
        includeTimestamps
          ? `[${formatTimestamp(seg.start)} --> ${formatTimestamp(seg.end)}] ${seg.text}`
          : seg.text
      )
      .join("\n");
    try {
      await navigator.clipboard.writeText(text);
      showInfo("文字起こし結果をクリップボードにコピーしました。");
    } catch (_) {
      showError("クリップボードへのコピーに失敗しました。ブラウザの権限設定を確認してください。");
    }
  }

  function downloadResult(fmt) {
    if (!state.activeJobId || state.currentStatus !== "completed") {
      return;
    }
    const includeTs = els.timestampToggle.checked ? "true" : "false";
    const url = `/api/jobs/${encodeURIComponent(state.activeJobId)}/download?format=${encodeURIComponent(fmt)}&timestamps=${includeTs}`;
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.rel = "noopener";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  function getOriginalPlainText() {
    return state.segments.map((seg) => seg.text).join("\n");
  }

  function stopProofreadPolling() {
    if (state.proofreadPollTimerId !== null) {
      window.clearTimeout(state.proofreadPollTimerId);
      state.proofreadPollTimerId = null;
    }
  }

  function scheduleNextProofreadPoll() {
    stopProofreadPolling();
    state.proofreadPollTimerId = window.setTimeout(pollProofreadStatus, POLL_INTERVAL_MS);
  }

  function proofreadStageDescription(data) {
    switch (data.stage) {
      case "queued":
        return "文章校正の開始を待っています…";
      case "preparing_runtime":
        return "ローカル LLM 実行エンジン（llama.cpp）を準備しています…（初回のみ自動ダウンロード）";
      case "downloading_model":
        return "ローカル LLM モデルを確認／ダウンロードしています…（初回は数分かかります）";
      case "loading_model":
        return "Whisper モデルを解放し、ローカル LLM を読み込んでいます…";
      case "proofreading":
        if (data.total_chunks > 0) {
          return `文章を校正しています…（${data.completed_chunks} / ${data.total_chunks} パート完了）`;
        }
        return "文章を校正しています…";
      case "canceling":
        return "校正の停止処理中です…";
      case "completed":
        return "文章校正が完了しました。";
      case "failed":
        return data.error && data.error.message
          ? data.error.message
          : "文章校正に失敗しました。";
      case "canceled":
        return "文章校正をキャンセルしました。";
      default:
        return "";
    }
  }

  function updateProofreadStatusUI(data) {
    els.proofreadStatusRow.classList.remove("hidden");
    els.proofreadBadge.textContent = statusLabel(data.status);
    els.proofreadBadge.className = "badge";
    if (data.status === "running" || data.status === "queued" || data.status === "canceling") {
      els.proofreadBadge.classList.add("badge-running");
    } else if (data.status === "completed") {
      els.proofreadBadge.classList.add("badge-completed");
    } else if (data.status === "failed") {
      els.proofreadBadge.classList.add("badge-failed");
    } else if (data.status === "canceled") {
      els.proofreadBadge.classList.add("badge-canceled");
    }

    const elapsed = Number.isFinite(data.elapsed_seconds) ? data.elapsed_seconds : 0;
    els.proofreadElapsed.textContent = `経過時間: ${elapsed.toFixed(1)} 秒`;
    els.proofreadStageMessage.textContent = proofreadStageDescription(data);
  }

  function renderProofreadOutput() {
    const isOriginal = state.proofreadView === "original";
    els.viewProofreadBtn.classList.toggle("active", !isOriginal);
    els.viewProofreadBtn.setAttribute("aria-selected", isOriginal ? "false" : "true");
    els.viewOriginalBtn.classList.toggle("active", isOriginal);
    els.viewOriginalBtn.setAttribute("aria-selected", isOriginal ? "true" : "false");

    els.proofreadOutput.textContent = "";
    const text = isOriginal ? getOriginalPlainText() : state.proofreadText;
    if (!text) {
      const empty = document.createElement("p");
      empty.className = "empty-placeholder";
      empty.textContent = isOriginal
        ? "元の文字起こしテキストはまだありません。"
        : "文字起こし完了後に「ローカル LLM で校正する」を押すと、ここに読みやすく整形された文章が表示されます。";
      els.proofreadOutput.appendChild(empty);
      return;
    }
    const content = document.createElement("div");
    content.textContent = text;
    els.proofreadOutput.appendChild(content);
  }

  function resetProofreadUI() {
    stopProofreadPolling();
    state.proofreadStatus = null;
    state.proofreadText = "";
    state.proofreadView = "proofread";
    state.proofreadPollRetryCount = 0;
    state.isProofreadSubmitting = false;
    els.proofreadStatusRow.classList.add("hidden");
    els.proofreadStageMessage.textContent = "";
    els.proofreadElapsed.textContent = "経過時間: 0.0 秒";
    renderProofreadOutput();
  }

  function setProofreadView(view) {
    state.proofreadView = view;
    renderProofreadOutput();
    updateButtons();
  }

  async function pollProofreadStatus() {
    if (!state.activeJobId) {
      return;
    }
    try {
      const response = await fetch(
        `/api/jobs/${encodeURIComponent(state.activeJobId)}/proofread`,
        { cache: "no-store" }
      );
      if (response.status === 404) {
        stopProofreadPolling();
        state.proofreadStatus = null;
        updateButtons();
        return;
      }
      if (!response.ok) {
        throw new Error(await extractErrorMessage(response, "校正状態の取得に失敗しました。"));
      }
      const data = await response.json();
      state.proofreadPollRetryCount = 0;
      state.proofreadStatus = data.status;
      if (typeof data.text === "string" && data.text.length > 0) {
        state.proofreadText = data.text;
      }
      updateProofreadStatusUI(data);
      renderProofreadOutput();

      if (data.status === "failed" || data.status === "canceled") {
        clearInfo();
        state.proofreadText = "";
        renderProofreadOutput();
        if (data.status === "failed" && data.error && data.error.message) {
          showError(data.error.message);
        }
        stopProofreadPolling();
        updateButtons();
        return;
      }

      if (data.status === "completed") {
        clearInfo();
        stopProofreadPolling();
        updateButtons();
        return;
      }

      updateButtons();
      scheduleNextProofreadPoll();
    } catch (err) {
      state.proofreadPollRetryCount += 1;
      if (state.proofreadPollRetryCount >= MAX_POLL_RETRIES) {
        stopProofreadPolling();
        showError(
          err instanceof Error && err.message
            ? `校正状態の取得を中断しました: ${err.message}`
            : "サーバとの通信に失敗したため校正状態の取得を中断しました。"
        );
        state.proofreadStatus = null;
        updateButtons();
        return;
      }
      scheduleNextProofreadPoll();
    }
  }

  async function startProofread() {
    if (!state.activeJobId || state.currentStatus !== "completed") {
      return;
    }
    clearError();
    clearInfo();
    state.isProofreadSubmitting = true;
    state.proofreadText = "";
    state.proofreadView = "proofread";
    state.proofreadPollRetryCount = 0;
    renderProofreadOutput();
    updateButtons();

    try {
      const response = await fetch(
        `/api/jobs/${encodeURIComponent(state.activeJobId)}/proofread`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            llm_model: els.llmModelSelect.value,
            mode: els.proofreadModeSelect.value,
          }),
        }
      );
      if (!response.ok) {
        const msg = await extractErrorMessage(response, "文章校正の開始に失敗しました。");
        showError(msg);
        return;
      }
      const data = await response.json();
      state.proofreadStatus = data.status;
      updateProofreadStatusUI(data);
      showInfo("ローカル LLM による文章校正を開始しました…");
      scheduleNextProofreadPoll();
    } catch (_) {
      showError("サーバとの通信に失敗しました。起動状態を確認してください。");
    } finally {
      state.isProofreadSubmitting = false;
      updateButtons();
    }
  }

  async function cancelProofread() {
    if (!state.activeJobId) {
      return;
    }
    clearError();
    try {
      const response = await fetch(
        `/api/jobs/${encodeURIComponent(state.activeJobId)}/proofread/cancel`,
        { method: "POST" }
      );
      if (!response.ok) {
        const msg = await extractErrorMessage(response, "校正キャンセル要求に失敗しました。");
        showError(msg);
        return;
      }
      const data = await response.json();
      state.proofreadStatus = data.status;
      updateProofreadStatusUI(data);
      if (data.status === "canceled") {
        stopProofreadPolling();
        state.proofreadText = "";
        renderProofreadOutput();
        showInfo("文章校正をキャンセルしました。");
      } else {
        showInfo("文章校正のキャンセルを受け付けました。停止処理中です…");
        scheduleNextProofreadPoll();
      }
    } catch (_) {
      showError("校正キャンセル要求の送信に失敗しました。");
    } finally {
      updateButtons();
    }
  }

  async function copyProofreadText() {
    const text =
      state.proofreadView === "original" ? getOriginalPlainText() : state.proofreadText;
    if (!text) {
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      showInfo(
        state.proofreadView === "original"
          ? "元の文字起こしテキストをクリップボードにコピーしました。"
          : "校正後の文章をクリップボードにコピーしました。"
      );
    } catch (_) {
      showError("クリップボードへのコピーに失敗しました。ブラウザの権限設定を確認してください。");
    }
  }

  function downloadProofreadResult() {
    if (!state.activeJobId || state.proofreadStatus !== "completed") {
      return;
    }
    const url = `/api/jobs/${encodeURIComponent(state.activeJobId)}/download?format=txt&source=proofread`;
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.rel = "noopener";
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  }

  function bindEvents() {
    els.selectFileBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      els.fileInput.click();
    });

    els.dropZone.addEventListener("click", () => {
      els.fileInput.click();
    });

    els.dropZone.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        els.fileInput.click();
      }
    });

    els.fileInput.addEventListener("change", () => {
      if (els.fileInput.files && els.fileInput.files.length > 0) {
        setSelectedFile(els.fileInput.files[0]);
      }
    });

    for (const evName of ["dragenter", "dragover"]) {
      els.dropZone.addEventListener(evName, (event) => {
        event.preventDefault();
        els.dropZone.classList.add("drag-over");
      });
    }

    for (const evName of ["dragleave", "drop"]) {
      els.dropZone.addEventListener(evName, (event) => {
        event.preventDefault();
        els.dropZone.classList.remove("drag-over");
      });
    }

    els.dropZone.addEventListener("drop", (event) => {
      const files = event.dataTransfer ? event.dataTransfer.files : null;
      if (!files || files.length === 0) {
        return;
      }
      if (files.length > 1) {
        showInfo("複数ファイルがドロップされたため、先頭の 1 ファイルを選択しました。");
      }
      setSelectedFile(files[0]);
    });

    els.deviceSelect.addEventListener("change", syncComputeTypeForDevice);
    els.startBtn.addEventListener("click", startTranscription);
    els.cancelBtn.addEventListener("click", cancelTranscription);
    els.timestampToggle.addEventListener("change", renderAllSegments);
    els.copyBtn.addEventListener("click", copyResultText);
    els.downloadTxtBtn.addEventListener("click", () => downloadResult("txt"));
    els.downloadSrtBtn.addEventListener("click", () => downloadResult("srt"));

    els.proofreadBtn.addEventListener("click", startProofread);
    els.proofreadCancelBtn.addEventListener("click", cancelProofread);
    els.viewProofreadBtn.addEventListener("click", () => setProofreadView("proofread"));
    els.viewOriginalBtn.addEventListener("click", () => setProofreadView("original"));
    els.proofreadCopyBtn.addEventListener("click", copyProofreadText);
    els.proofreadDownloadTxtBtn.addEventListener("click", downloadProofreadResult);
  }

  async function init() {
    bindEvents();
    try {
      const optionsRes = await fetch("/api/options", { cache: "no-store" });
      if (!optionsRes.ok) {
        throw new Error("設定情報の取得に失敗しました。");
      }
      const options = await optionsRes.json();
      state.options = options;

      populateSelect(els.modelSelect, options.models, options.defaults.model_size);
      populateSelect(els.deviceSelect, options.devices, options.defaults.device);
      populateSelect(els.computeSelect, options.compute_types, options.defaults.compute_type);
      populateSelect(els.languageSelect, options.languages, options.defaults.language);
      if (options.proofread) {
        populateSelect(
          els.llmModelSelect,
          options.proofread.models,
          options.proofread.defaults.llm_model
        );
        populateSelect(
          els.proofreadModeSelect,
          options.proofread.modes,
          options.proofread.defaults.mode
        );
      }
      els.beamInput.min = String(options.beam_size.min);
      els.beamInput.max = String(options.beam_size.max);
      els.beamInput.value = String(options.defaults.beam_size);
      els.formatNote.textContent =
        `対応形式: ${options.allowed_extensions.join(" / ")}（上限 ${formatBytes(options.max_upload_bytes)}）`;
      if (Array.isArray(options.allowed_extensions)) {
        els.fileInput.accept = options.allowed_extensions.join(",");
      }
      syncComputeTypeForDevice();

      const healthRes = await fetch("/api/health", { cache: "no-store" });
      if (healthRes.ok) {
        const health = await healthRes.json();
        if (health && health.active_job_id) {
          state.activeJobId = health.active_job_id;
          state.currentStatus = "running";
          showInfo("実行中の文字起こしジョブに再接続しました。");
          updateButtons();
          pollJobStatus();
        }
      }
    } catch (_) {
      showError("初期設定の読み込みに失敗しました。サーバの起動状態を確認して再読み込みしてください。");
    }
    updateButtons();
  }

  init();
})();
