(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  let currentState = window.__INITIAL_STATE__ || null;
  let toastTimer = null;

  function fileValue() {
    return ($("log-name").value || "app.log").trim() || "app.log";
  }

  function showToast(message, kind = "") {
    const toast = $("toast");
    toast.textContent = message;
    toast.className = `toast show ${kind}`.trim();
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toast.className = "toast";
    }, 4200);
  }

  async function api(path, options = {}) {
    const url = new URL(path, window.location.origin);
    url.searchParams.set("file", fileValue());

    const opts = { method: options.method || "GET", headers: {} };
    if (options.body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(options.body);
    }

    const response = await fetch(url, opts);
    let data = null;
    try {
      data = await response.json();
    } catch (error) {
      throw new Error(`服务返回了无法解析的响应（HTTP ${response.status}）`);
    }
    if (!response.ok || data.ok === false) {
      const err = new Error(data.error || data.message || `请求失败（HTTP ${response.status}）`);
      err.data = data;
      err.status = response.status;
      throw err;
    }
    return data;
  }

  function badge(text, kind = "") {
    return `<span class="badge ${kind}">${text}</span>`;
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function renderState(state) {
    currentState = state;
    if (!state) return;

    const summary = $("state-summary");
    const previous = state.previous_generation_id;
    const oldOpen = state.old_writer_open;
    const items = [
      badge(`当前代：${state.current_generation_id} · ${state.file}`, "info"),
      previous
        ? badge(
            oldOpen ? `上一代：${previous} · 旧写端开启` : `上一代：${previous} · 旧写端已关闭`,
            oldOpen ? "warn" : "ok"
          )
        : badge("无上一代", ""),
      state.can_rotate
        ? badge("允许轮转", "ok")
        : badge("轮转将被拒绝：旧写端未关闭", "bad"),
      badge(`保留文件：${state.retained_files.length}/2`, ""),
    ];
    summary.innerHTML = items.join("");

    const body = $("generations-body");
    if (!state.generations || state.generations.length === 0) {
      body.innerHTML = `<tr><td colspan="7" class="muted">暂无代际。</td></tr>`;
    } else {
      body.innerHTML = state.generations
        .slice()
        .reverse()
        .map((gen) => {
          const role = gen.role === "current" ? "当前 / 新写端" : "上一代 / 旧写端";
          const writer = gen.writer_open
            ? `<span class="badge ${gen.role === "current" ? "ok" : "warn"}">开启</span>`
            : `<span class="badge">已关闭</span>`;
          return `
            <tr>
              <td><strong>${escapeHtml(gen.label)}</strong></td>
              <td>${role}</td>
              <td><code>${escapeHtml(gen.file)}</code></td>
              <td>${writer}</td>
              <td>${escapeHtml(gen.line_count ?? 0)}</td>
              <td>${escapeHtml(gen.last_codename || "—")}</td>
              <td>${escapeHtml(gen.closed_at || "—")}</td>
            </tr>`;
        })
        .join("");
    }

    $("reclaimed").textContent = JSON.stringify(state.reclaimed || [], null, 2);

    const oldOption = document.querySelector('#target option[value="old"]');
    const oldAppendButton = $("append-old-btn");
    if (oldOption) {
      oldOption.disabled = !previous;
      oldOption.textContent = previous
        ? oldOpen
          ? `上一代 ${previous} / 旧写端补写`
          : `上一代 ${previous} / 已关闭，追加将被拒绝`
        : "上一代 / 暂无";
    }
    if (oldAppendButton) {
      oldAppendButton.disabled = !previous;
      oldAppendButton.textContent = !previous
        ? "旧写端当前不可补写"
        : oldOpen
          ? `向旧写端 ${previous} 补写一行`
          : `尝试写入已关闭的 ${previous}（应被拒绝）`;
    }
  }

  function renderRead(data) {
    if (!data) return;
    if (data.next_cursor) $("cursor").value = data.next_cursor;

    const metas = [];
    metas.push(badge(`代际 ${data.generation_id}`, "info"));
    metas.push(badge(`文件 ${data.file}`, ""));
    metas.push(badge(`本批 ${data.count}/${data.limit} 行`, data.count ? "ok" : ""));
    if (data.crossed) metas.push(badge("本次已跨到新一代", "info"));
    if (data.gap) metas.push(badge("可能有缺口", "bad"));
    if (data.waiting_for_close) metas.push(badge("已到旧文件末尾，等待关闭旧写端", "warn"));
    if (data.can_cross) metas.push(badge("旧代已读完且已关闭，下次续读跨代", "ok"));
    metas.push(badge(data.has_more ? "还有更多行" : "已到文件尾", ""));
    $("read-meta").innerHTML = metas.join("");

    const warning = $("read-warning");
    if (data.warning) {
      warning.hidden = false;
      warning.textContent = `⚠️ ${data.warning}`;
    } else {
      warning.hidden = true;
      warning.textContent = "";
    }

    const lines = $("lines");
    $("line-count").textContent = `${data.count} 行`;
    if (!data.items || data.items.length === 0) {
      let emptyText = "本批没有读到新行。";
      if (data.waiting_for_close) {
        emptyText = "旧文件已读完，但旧写端仍开启；读者在此等待，不会跨代。关闭旧写端后再次续读。";
      } else if (data.crossed) {
        emptyText = "已跨到新一代，但新文件暂时还没有行；可继续凭游标轮询。";
      }
      lines.innerHTML = `<div class="empty">${escapeHtml(emptyText)}</div>`;
      return;
    }

    lines.innerHTML = data.items
      .map((item) => {
        const number = String(item.number).padStart(4, " ");
        return `
          <div class="log-line" data-generation="${escapeHtml(item.generation_id)}" data-role="${escapeHtml(
          data.generation_id === item.generation_id ? data.role || "" : ""
        )}">
            <span class="line-no">${escapeHtml(number)}</span>
            <span class="line-gen">${escapeHtml(item.generation_id)}</span>
            <span class="line-text">${escapeHtml(item.text)}</span>
          </div>`;
      })
      .join("");
  }

  async function refreshState() {
    try {
      const state = await api("/api/state");
      renderState(state);
      $("health").textContent = "服务正常";
      $("health").className = "health ok";
      return state;
    } catch (error) {
      $("health").textContent = "服务异常";
      $("health").className = "health bad";
      showToast(error.message, "error");
      return null;
    }
  }

  async function submitAppend(event) {
    event.preventDefault();
    const codename = $("codename").value.trim();
    if (!codename) {
      showToast("请先填写代号。", "error");
      $("codename").focus();
      return;
    }
    const body = {
      file: fileValue(),
      codename,
      message: $("message").value,
      target: $("target").value,
    };
    try {
      const data = await api("/api/append", { method: "POST", body });
      showToast(`已向 ${data.generation_id} / ${data.file} 追加：${data.line}`, "success");
      $("message").value = "";
      renderState(data.state);
    } catch (error) {
      showToast(error.message, "error");
      if (error.data?.state) renderState(error.data.state);
    }
  }

  async function rotateFile() {
    try {
      const data = await api("/api/rotate", { method: "POST", body: { file: fileValue() } });
      showToast(`已轮转：${data.old_generation_id} → ${data.new_generation_id}，新文件立即可写。`, "success");
      renderState(data.state);
    } catch (error) {
      showToast(`轮转被拒绝：${error.message}`, "error");
      if (error.data?.state) renderState(error.data.state);
      await refreshState();
    }
  }

  async function closeOldWriter() {
    try {
      const data = await api("/api/close-old-writer", {
        method: "POST",
        body: { file: fileValue() },
      });
      showToast(data.message || "旧写端已处理。", data.changed ? "success" : "");
      renderState(data.state);
    } catch (error) {
      showToast(error.message, "error");
      if (error.data?.state) renderState(error.data.state);
    }
  }

  async function readWithCursor(event) {
    if (event) event.preventDefault();
    const params = new URLSearchParams();
    params.set("file", fileValue());
    const cursor = $("cursor").value.trim();
    if (cursor) params.set("cursor", cursor);
    let limit = Number.parseInt($("limit").value || "20", 10);
    if (!Number.isFinite(limit)) limit = 20;
    params.set("limit", String(limit));

    try {
      const response = await fetch(`/api/read?${params.toString()}`);
      const data = await response.json();
      if (!response.ok || data.ok === false) {
        throw new Error(data.error || data.message || "读取失败");
      }
      if (data.limit_clamped) {
        $("limit").value = data.limit;
        showToast("请求行数超过 100，已按最多 100 行读取。", "");
      }
      renderRead(data);
      if (data.state) renderState(data.state);
    } catch (error) {
      showToast(error.message, "error");
    }
  }

  async function loadFile() {
    const state = await refreshState();
    if (state) {
      $("cursor").value = state.start_cursor || "";
      $("lines").innerHTML = '<div class="empty">已切换日志文件；点击“凭游标续读”从最早保留文件读取。</div>';
      $("read-meta").innerHTML = "";
      $("read-warning").hidden = true;
      refreshSealStatus();
    }
  }

  // ---------- sealing / evidence preservation ----------

  function sealDownloadUrl() {
    const url = new URL("/api/seal/download", window.location.origin);
    url.searchParams.set("file", fileValue());
    return url.toString();
  }

  function formatBytes(value) {
    const bytes = Number(value) || 0;
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
  }

  function renderSealStatus(data) {
    const box = $("seal-status");
    const message = $("seal-message");
    if (!data) {
      box.innerHTML = "";
      return;
    }

    const parts = [];
    if (data.in_progress) {
      parts.push(badge("封存处理中：同一日志的新封存请求会被拒绝", "warn"));
    }
    if (data.last_error) {
      const err = data.last_error;
      message.className = "action-message error";
      message.textContent = `封存失败（${err.code || "ERROR"}）：${err.message || err}`;
      parts.push(badge(`上次失败：${err.code || "错误"}`, "bad"));
    } else {
      message.className = "action-message";
      message.textContent = "";
    }

    const latest = data.latest;
    if (!latest) {
      box.innerHTML =
        parts.join("") +
        `<div class="empty-seal">还没有成功封存的片段。提交标记后，这里只保留最近一次成功封存；失败时旧片段仍可下载。</div>`;
      return;
    }

    const scope = (latest.scope || [])
      .map((item) => `${item.generation_id}（${item.line_count} 行）`)
      .join("、");
    const entries = Array.isArray(latest.entries) ? latest.entries : [];
    const rows = entries
      .slice(0, 200)
      .map(
        (entry) => `
          <div class="seal-line">
            <span class="line-gen">${escapeHtml(entry.generation_id)}</span>
            <span class="line-no">${escapeHtml(entry.line_number)}</span>
            <span class="line-text">${escapeHtml(entry.text)}</span>
          </div>`
      )
      .join("");
    const more =
      entries.length > 200
        ? `<div class="empty-seal">仅预览前 200 行，完整片段请下载查看（共 ${entries.length} 行）。</div>`
        : "";

    box.innerHTML = `
      <div class="seal-meta badges">
        ${parts.join("")}
        ${badge(`封存编号：${escapeHtml(latest.seal_id)}`, "info")}
        ${badge(`标记：${escapeHtml(latest.marker)}`, "info")}
        ${badge(`匹配 ${escapeHtml(latest.count)} 行`, "ok")}
        ${badge(`片段大小：${formatBytes(latest.size_bytes)} / 4 MiB`, latest.size_bytes > window.__SEAL_MAX_BYTES__ ? "bad" : "")}
        ${badge(`时间：${escapeHtml(latest.created_at)}`, "")}
        ${badge(`受理范围：${escapeHtml(scope || "—")}`, "")}
      </div>
      <div class="seal-lines">${rows || '<div class="empty-seal">片段为空。</div>'}</div>
      ${more}
      <div class="seal-actions">
        <a class="btn primary" href="${sealDownloadUrl()}" download>下载最近一次成功封存片段</a>
      </div>`;
  }

  async function refreshSealStatus() {
    try {
      const data = await api("/api/seal/status");
      renderSealStatus(data);
      return data;
    } catch (error) {
      showToast(error.message, "error");
      return null;
    }
  }

  async function submitSeal(event) {
    event.preventDefault();
    const marker = $("seal-marker").value.trim();
    if (!marker) {
      showToast("请先填写故障请求标记。", "error");
      $("seal-marker").focus();
      return;
    }
    const button = $("seal-btn");
    button.disabled = true;
    try {
      const data = await api("/api/seal", {
        method: "POST",
        body: { file: fileValue(), marker },
      });
      renderSealStatus(data);
      showToast(`封存完成：匹配 ${data.count} 行，片段 ${formatBytes(data.size_bytes)}，开始下载。`, "success");
      // Hand the full fragment to the operator immediately.
      const anchor = document.createElement("a");
      anchor.href = sealDownloadUrl();
      anchor.download = "";
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
    } catch (error) {
      showToast(error.message, "error");
      await refreshSealStatus();
    } finally {
      button.disabled = false;
    }
  }

  $("seal-form").addEventListener("submit", submitSeal);
  $("seal-refresh-btn").addEventListener("click", refreshSealStatus);
  if (window.__INITIAL_SEAL__) renderSealStatus(window.__INITIAL_SEAL__);
  refreshSealStatus();

  $("append-form").addEventListener("submit", submitAppend);
  $("append-old-btn").addEventListener("click", () => {
    $("target").value = "old";
    $("append-form").requestSubmit();
  });
  $("rotate-btn").addEventListener("click", rotateFile);
  $("close-btn").addEventListener("click", closeOldWriter);
  $("read-form").addEventListener("submit", readWithCursor);
  $("refresh-btn").addEventListener("click", refreshState);
  $("load-file-btn").addEventListener("click", loadFile);
  $("log-name").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      loadFile();
    }
  });
  $("reset-cursor-btn").addEventListener("click", () => {
    $("cursor").value = currentState?.start_cursor || "";
    readWithCursor();
  });

  if (window.__INITIAL_STATE__) renderState(window.__INITIAL_STATE__);
  if (window.__INITIAL_READ__) renderRead(window.__INITIAL_READ__);
  refreshState();
})();
