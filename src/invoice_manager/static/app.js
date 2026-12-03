(() => {
  const $ = (id) => document.getElementById(id);
  let token = "",
    rows = [],
    selected = new Set(),
    previewId = null,
    batchPreview = null,
    batchId = null,
    knownBatches = [],
    timer,
    changeRoot = false,
    submitting = false;
  const states = {
      pending_review: "待核对",
      reimbursable: "可报销",
      pending_reimbursement: "待报销",
      reimbursed: "已报销",
    },
    eventLabels = {
      register_file: "登记原件",
      confirm_metadata: "核对字段",
      update_notes: "修改备注",
      relocate: "归类移动",
      batch_generated: "生成批次",
      reimbursement_confirmed: "确认报销",
      batch_confirmed: "确认批次",
      batch_artifact_prepared: "登记批次 PDF",
      batch_generation_compensated: "批次校验回滚",
    },
    money = (n) => (n == null ? "—" : "¥" + (n / 100).toFixed(2));
  async function api(url, opt = {}) {
    const headers = new Headers(opt.headers || {});
    if (opt.write) {
      headers.set("X-Invoice-Token", token);
      headers.set("X-Requested-With", "InvoiceManager");
    }
    if (opt.body && !(opt.body instanceof FormData))
      headers.set("Content-Type", "application/json");
    const r = await fetch(url, { ...opt, headers }),
      isJson = (r.headers.get("content-type") || "").includes("json"),
      data = isJson ? await r.json() : await r.text();
    if (!r.ok)
      throw new Error(data.detail || data || "请求失败 (" + r.status + ")");
    return data;
  }
  function write(url, data, method = "POST") {
    return api(url, { method, write: true, body: JSON.stringify(data) });
  }
  function invalidateBatch() {
    batchPreview = null;
    $("batch-options").hidden = true;
    $("generate-batch").hidden = true;
    $("generate-batch").disabled = true;
    $("cancel-batch-preview").hidden = true;
  }
  function toast(text) {
    const el = $("toast");
    el.textContent = text;
    el.classList.add("show");
    clearTimeout(timer);
    timer = setTimeout(() => el.classList.remove("show"), 3200);
  }
  function esc(v) {
    return String(v).replace(
      /[&<>"]/g,
      (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c],
    );
  }
  function dollars(n) {
    if (n == null || n === "") return null;
    const v = Number(n);
    return Number.isFinite(v) ? Math.round(v * 100) : NaN;
  }
  function decimal(n) {
    return n == null ? "" : (n / 100).toFixed(2);
  }
  async function status() {
    const s = await api("/api/health"),
      pill = $("monitor-pill"),
      counts = s.invoices_by_state || {};
    pill.textContent = s.monitor_running
      ? "目录监控正常"
      : s.status === "setup_required"
        ? "尚未设置"
        : "监控未运行";
    pill.classList.toggle("warn", !s.monitor_running);
    $("last-scan").textContent = s.last_scan_at
      ? "最近扫描 " +
        new Date(s.last_scan_at).toLocaleTimeString("zh-CN", {
          hour: "2-digit",
          minute: "2-digit",
          timeZone: "Asia/Shanghai",
        })
      : "尚无扫描记录";
    $("count-total").textContent = Object.values(counts).reduce(
      (a, b) => a + b,
      0,
    );
    Object.keys(states).forEach(
      (k) => ($("count-" + k).textContent = counts[k] || 0),
    );
    return s;
  }
  function query() {
    const p = new URLSearchParams();
    [
      ["q", "search-invoices"],
      ["state", "filter-state"],
      ["from", "date-from"],
      ["to", "date-to"],
      ["sort", "sort-invoices"],
    ].forEach(([k, id]) => {
      if ($(id).value) p.set(k, $(id).value);
    });
    const min = dollars($("amount-min").value),
      max = dollars($("amount-max").value);
    if (min != null) p.set("min_cents", String(min));
    if (max != null) p.set("max_cents", String(max));
    p.set("direction", "desc");
    return p;
  }
  function row(item) {
    const tr = document.createElement("tr"),
      check = document.createElement("input");
    check.type = "checkbox";
    check.className = "row-select";
    check.setAttribute("aria-label", "选择发票");
    check.dataset.id = item.id;
    check.checked = selected.has(item.id);
    check.disabled = item.state !== "reimbursable";
    const cell = (html) => {
      const td = document.createElement("td");
      td.innerHTML = html;
      tr.append(td);
    };
    const c0 = document.createElement("td");
    c0.append(check);
    tr.append(c0);
    cell(
      '<button class="invoice-title invoice-link reveal-action" data-id="' +
        item.id +
        '" type="button" title="在文件夹中显示">' +
        esc(item.invoice_number || item.original_name) +
        '</button><div class="invoice-sub">' +
        esc(item.original_name) +
        " · " +
        esc(item.issue_date || "日期待核") +
        "</div>" +
        (item.file_available === false
          ? '<span class="missing-tag">文件缺失</span>'
          : ""),
    );
    cell(
      '<span class="seller" title="' +
        esc(item.seller || "") +
        '">' +
        esc(item.seller || "待核对") +
        "</span>",
    );
    cell(esc(item.issue_date || "—"));
    cell('<span class="number">' + money(item.total_cents) + "</span>");
    cell(
      '<span class="state-tag ' +
        item.state +
        '">' +
        (states[item.state] || item.state) +
        "</span>",
    );
    cell(
      item.notes
        ? '<span class="invoice-notes" title="' +
          esc(item.notes) +
          '">' +
          esc(item.notes) +
          "</span>"
        : '<span class="muted">—</span>',
    );
    cell(
      '<button class="small-action preview-action" data-id="' +
        item.id +
        '" type="button">预览 / 核对</button> <button class="small-action events-action" data-id="' +
        item.id +
        '" type="button">留痕</button>',
    );
    return tr;
  }
  async function list() {
    const data = await api("/api/invoices?" + query());
    rows = data.items;
    for (const id of [...selected]) {
      const item = rows.find((x) => x.id === id);
      if (item && item.state !== "reimbursable") selected.delete(id);
    }
    $("invoice-list").replaceChildren(...rows.map(row));
    $("empty-state").hidden = rows.length > 0;
    $("result-count").textContent = data.total + " 条记录";
    $("selection-count").textContent = "已选 " + selected.size + " 张";
    $("batch-count").textContent = selected.size + " 张";
    $("batch-total").textContent = money(
      rows
        .filter((x) => selected.has(x.id))
        .reduce((a, x) => a + (x.total_cents || 0), 0),
    );
    $("batch-preview").disabled = selected.size === 0;
  }
  async function loadBatches() {
    const result = await api("/api/batches"),
      select = $("pending-batches");
    knownBatches = result.items.filter((x) => x.state === "generated");
    select.replaceChildren(
      new Option("选择已生成批次", ""),
      ...knownBatches.map((x) => {
        const date = new Date(x.created_at).toLocaleDateString("zh-CN", {
          timeZone: "Asia/Shanghai",
        });
        return new Option(
          x.id.slice(0, 8) +
            " · " +
            date +
            " · 待报销 · " +
            money(x.total_cents),
          x.id,
        );
      }),
    );
    if (batchId && knownBatches.some((x) => x.id === batchId))
      select.value = batchId;
    else if (!knownBatches.some((x) => x.id === batchId)) batchId = null;
    selectSavedBatch();
  }
  function selectSavedBatch() {
    batchId = $("pending-batches").value || null;
    const batch = knownBatches.find((x) => x.id === batchId);
    const show = !!batch;
    $("batch-pdf").hidden = !show;
    $("confirm-batch").hidden = !show;
    $("pending-batch-detail").hidden = !show;
    if (show) {
      $("batch-pdf").href = "/api/batches/" + batchId + "/pdf";
      $("pending-batch-detail").textContent =
        "批次 " +
        batch.id +
        " · 发票 " +
        (batch.invoice_numbers || "—") +
        " · " +
        batch.invoice_count +
        " 张 / " +
        batch.page_count +
        " 页 · 合计 " +
        money(batch.total_cents) +
        " · " +
        new Date(batch.created_at).toLocaleString("zh-CN", {
          timeZone: "Asia/Shanghai",
        }) +
        " · 待报销";
    } else {
      $("pending-batch-detail").textContent = "";
    }
  }
  async function refresh() {
    try {
      const s = await status();
      if (s.status !== "ok") {
        $("setup-panel").hidden = false;
        $("app-content").hidden = true;
        if (s.root_dir) $("root-dir").value = s.root_dir;
        if (s.last_error) $("setup-error").textContent = s.last_error;
      } else {
        $("setup-panel").hidden = true;
        $("app-content").hidden = false;
        $("root-label").textContent = s.root_dir || "";
        await list();
        await loadBatches();
      }
    } catch (e) {
      toast(e.message);
    }
  }
  $("setup-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await write("/api/setup/preview", {
        root_dir: $("root-dir").value,
      });
      previewId = r.preview_id;
      $("candidate-count").textContent = r.count + " 个文件";
      $("candidate-list").replaceChildren(
        ...r.candidates.map((path) => {
          const d = document.createElement("div");
          d.className = "candidate-row";
          d.textContent = path;
          return d;
        }),
      );
      $("setup-preview").hidden = false;
      $("confirm-setup").disabled = false;
      toast("预览完成；确认后登记全部候选文件。");
    } catch (e) {
      toast(e.message);
    }
  });
  $("cancel-setup").addEventListener("click", () => {
    previewId = null;
    $("setup-preview").hidden = true;
    $("candidate-list").replaceChildren();
    if (changeRoot) {
      changeRoot = false;
      $("setup-panel").hidden = true;
      $("app-content").hidden = false;
    }
  });
  $("change-root").addEventListener("click", () => {
    invalidateBatch();
    changeRoot = true;
    $("root-dir").value = $("root-label").textContent;
    $("setup-panel").hidden = false;
    $("app-content").hidden = true;
    $("setup-title").textContent = "更换发票管理目录";
    $("setup-error").textContent =
      "请先预览新目录，确认后切换；原目录电子发票台账保留。";
  });
  $("refresh-status").addEventListener("click", () => refresh());
  $("pending-batches").addEventListener("change", selectSavedBatch);
  $("confirm-setup").addEventListener("click", async () => {
    if (!previewId || !confirm("确认目录及全部候选文件？原件不会移动或覆盖。"))
      return;
    try {
      await write("/api/setup/confirm", { preview_id: previewId });
      previewId = null;
      changeRoot = false;
      toast("目录初始化完成");
      await refresh();
    } catch (e) {
      toast(e.message);
    }
  });
  async function uploadFile(file) {
    const form = new FormData();
    form.append("file", file, file.name);
    try {
      const r = await api("/api/uploads", {
        method: "POST",
        write: true,
        body: form,
      });
      toast(
        r.created === false
          ? "内容已登记，识别为重复文件"
          : "上传完成，已加入待核对",
      );
      await refresh();
    } catch (err) {
      toast(err.message);
    }
  }
  $("upload-file").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (file) await uploadFile(file);
    e.target.value = "";
  });
  const drop = $("drop-zone");
  ["dragenter", "dragover"].forEach((type) =>
    drop.addEventListener(type, (e) => {
      e.preventDefault();
      drop.classList.add("active");
    }),
  );
  ["dragleave", "drop"].forEach((type) =>
    drop.addEventListener(type, (e) => {
      e.preventDefault();
      drop.classList.remove("active");
    }),
  );
  drop.addEventListener("drop", async (e) => {
    for (const file of e.dataTransfer.files) await uploadFile(file);
  });
  drop.addEventListener("click", () => $("upload-file").click());
  drop.addEventListener("keydown", (e) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      $("upload-file").click();
    }
  });
  $("scan-now").addEventListener("click", async () => {
    try {
      const r = await write("/api/scan", {});
      toast(
        "扫描完成：新增 " +
          r.registered.filter((x) => x.created).length +
          "，等待 " +
          r.waiting.length +
          "，异常 " +
          r.issues.length,
      );
      await refresh();
    } catch (e) {
      toast(e.message);
    }
  });
  [
    "search-invoices",
    "filter-state",
    "date-from",
    "date-to",
    "amount-min",
    "amount-max",
    "sort-invoices",
  ].forEach((id) =>
    $(id).addEventListener(id === "search-invoices" ? "input" : "change", () =>
      list().catch((e) => toast(e.message)),
    ),
  );
  $("invoice-list").addEventListener("change", (e) => {
    if (!e.target.matches(".row-select")) return;
    if (e.target.checked) selected.add(e.target.dataset.id);
    else selected.delete(e.target.dataset.id);
    invalidateBatch();
    list().catch((err) => toast(err.message));
  });
  async function detail(id, onlyEvents = false) {
    try {
      const payload = await api("/api/invoices/" + id);
      const item = payload.invoice;
      const candidate = payload.candidates || {};
      $("detail-title").textContent =
        item.invoice_number || candidate.invoice_number || item.original_name;
      $("invoice-preview").src = "/api/invoices/" + id + "/file";
      $("metadata-id").value = id;
      $("meta-number").value =
        item.invoice_number || candidate.invoice_number || "";
      $("meta-date").value = item.issue_date || candidate.issue_date || "";
      $("meta-seller").value = item.seller || candidate.seller || "";
      const netCents =
        item.amount_cents != null ? item.amount_cents : candidate.amount_cents;
      const taxCents =
        item.tax_cents != null ? item.tax_cents : candidate.tax_cents;
      $("meta-amount").value = decimal(netCents);
      $("meta-tax").value = decimal(taxCents);
      $("meta-total").value = decimal(
        netCents == null ? null : netCents + (taxCents || 0),
      );
      $("meta-notes").value = item.notes || "";
      if (item.file_available === false)
        toast("原件文件已不在磁盘上；请放回原位置或重新上传同一文件恢复。");
      const reimbursed = item.state === "reimbursed";
      for (const field of [
        "meta-number",
        "meta-date",
        "meta-seller",
        "meta-amount",
        "meta-tax",
      ]) {
        $(field).disabled = reimbursed;
      }
      $("metadata-form").dataset.state = item.state;
      $("save-metadata").textContent = reimbursed
        ? "保存备注"
        : "保存并标记可报销";
      const events = (await api("/api/invoices/" + id + "/events")).items;
      $("event-list").replaceChildren(
        ...events.map((ev) => {
          const d = document.createElement("div");
          d.className = "event-line";
          d.textContent =
            new Date(ev.occurred_at).toLocaleString("zh-CN", {
              timeZone: "Asia/Shanghai",
            }) +
            " · " +
            (eventLabels[ev.action] || ev.action) +
            " · " +
            (ev.result === "success" ? "成功" : ev.result);
          return d;
        }),
      );
      $("metadata-form").hidden = onlyEvents;
      $("invoice-dialog").showModal();
    } catch (e) {
      toast(e.message);
    }
  }
  $("invoice-list").addEventListener("click", async (e) => {
    const reveal = e.target.closest(".reveal-action");
    if (reveal) {
      e.preventDefault();
      try {
        await write("/api/invoices/" + reveal.dataset.id + "/reveal", {});
      } catch (err) {
        toast(err.message);
      }
      return;
    }
    const b = e.target.closest("button[data-id]");
    if (b) detail(b.dataset.id, b.classList.contains("events-action"));
  });
  $("close-detail").addEventListener("click", () =>
    $("invoice-dialog").close(),
  );
  function syncTotal() {
    const net = dollars($("meta-amount").value),
      tax = dollars($("meta-tax").value);
    if (Number.isNaN(net) || net == null) {
      $("meta-total").value = "";
      return;
    }
    $("meta-total").value = decimal(
      net + (Number.isNaN(tax) || tax == null ? 0 : tax),
    );
  }
  $("meta-amount").addEventListener("input", syncTotal);
  $("meta-tax").addEventListener("input", syncTotal);
  $("metadata-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const reimbursed = $("metadata-form").dataset.state === "reimbursed";
    let body;
    if (reimbursed) {
      body = { notes: $("meta-notes").value };
    } else {
      const amount = dollars($("meta-amount").value),
        tax = dollars($("meta-tax").value);
      if (Number.isNaN(amount) || Number.isNaN(tax)) {
        toast("金额格式不正确");
        return;
      }
      body = {
        invoice_number: $("meta-number").value,
        issue_date: $("meta-date").value,
        seller: $("meta-seller").value,
        amount_cents: amount,
        tax_cents: tax,
        notes: $("meta-notes").value,
      };
    }
    try {
      await api("/api/invoices/" + $("metadata-id").value, {
        method: "PATCH",
        write: true,
        body: JSON.stringify(body),
      });
      $("invoice-dialog").close();
      toast(reimbursed ? "备注已保存" : "核对信息已保存并留痕");
      await refresh();
    } catch (err) {
      toast(err.message);
    }
  });
  $("batch-preview").addEventListener("click", async () => {
    invalidateBatch();
    try {
      batchPreview = await write("/api/batches/preview", {
        invoice_ids: [...selected],
      });
      const root = $("batch-options");
      root.replaceChildren();
      const summary = document.createElement("p");
      summary.textContent =
        batchPreview.invoice_count +
        " 张发票 · " +
        batchPreview.page_count +
        " 页 · 总计 " +
        money(batchPreview.total_cents);
      root.append(summary);
      for (const source of batchPreview.sources) {
        const block = document.createElement("div");
        block.className = "source-choice";
        const title = document.createElement("strong");
        title.textContent = source.name + " · " + source.page_count + " 页";
        block.append(title);
        if (source.requires_page_choice) {
          const label = document.createElement("label"),
            check = document.createElement("input");
          check.type = "checkbox";
          check.dataset.choice = source.invoice_id;
          label.append(
            check,
            document.createTextNode("将此文件全部页面纳入批次"),
          );
          block.append(label);
        }
        const label = document.createElement("label"),
          select = document.createElement("select");
        label.append(document.createTextNode("手动旋转（顺时针）"));
        select.dataset.rotation = source.invoice_id;
        for (const [value, text] of [
          ["", "使用自动方向"],
          ["0", "0°"],
          ["90", "90°"],
          ["180", "180°"],
          ["270", "270°"],
        ]) {
          const option = document.createElement("option");
          option.value = value;
          option.textContent = text;
          select.append(option);
        }
        label.append(select);
        block.append(label);
        root.append(block);
      }
      root.hidden = false;
      $("generate-batch").hidden = false;
      $("generate-batch").disabled = false;
      $("cancel-batch-preview").hidden = false;
    } catch (e) {
      toast(e.message);
    }
  });
  $("cancel-batch-preview").addEventListener("click", invalidateBatch);
  $("generate-batch").addEventListener("click", async () => {
    if (!batchPreview || submitting) return;
    const sameIds =
      [...selected].sort().join(",") ===
      batchPreview.invoice_ids.slice().sort().join(",");
    if (!sameIds) {
      invalidateBatch();
      toast("所选发票已变化，请重新预览批次。");
      return;
    }
    const choices = {},
      rotations = {};
    for (const source of batchPreview.sources) {
      if (source.requires_page_choice) {
        const check = document.querySelector(
          '[data-choice="' + source.invoice_id + '"]',
        );
        if (!check.checked) {
          toast("多页发票须明确选择全部页面，或取消整个批次。");
          check.focus();
          return;
        }
        choices[source.invoice_id] = "all";
      }
      const value = document.querySelector(
        '[data-rotation="' + source.invoice_id + '"]',
      );
      if (value.value !== "")
        rotations[source.invoice_id] = Number(value.value);
    }
    if (
      !confirm(
        "确认生成 " +
          batchPreview.invoice_count +
          " 张发票、" +
          batchPreview.page_count +
          " 页，总计 " +
          money(batchPreview.total_cents) +
          "？",
      )
    )
      return;
    submitting = true;
    $("generate-batch").disabled = true;
    try {
      const result = await write("/api/batches", {
        preview_id: batchPreview.preview_id,
        invoice_ids: batchPreview.invoice_ids,
        request_id: crypto.randomUUID().replaceAll("-", ""),
        page_choices: choices,
        page_rotations: rotations,
      });
      batchId = result.id;
      await loadBatches();
      $("pending-batches").value = result.id;
      selectSavedBatch();
      $("batch-result-text").textContent =
        "批次已生成：" +
        result.invoice_count +
        " 张 · " +
        result.page_count +
        " 页 · " +
        money(result.total_cents) +
        "；尚未标记已报销。";
      $("batch-pdf").href = "/api/batches/" + result.id + "/pdf";
      $("batch-pdf-area").hidden = false;
      $("batch-options").hidden = true;
      $("generate-batch").hidden = true;
      selected.clear();
      toast("PDF 已生成；请自行核对、打印和提交报销。");
      await refresh();
    } catch (e) {
      invalidateBatch();
      toast(e.message);
    } finally {
      submitting = false;
      $("generate-batch").disabled = false;
    }
  });
  $("confirm-batch").addEventListener("click", async () => {
    if (!batchId || !confirm("确认此批次已完成报销？此操作会更新电子发票台账状态。"))
      return;
    try {
      await write("/api/batches/" + batchId + "/confirm", {});
      toast("已记录报销完成");
      $("batch-pdf-area").hidden = true;
      batchId = null;
      $("pending-batches").value = "";
      await refresh();
    } catch (e) {
      toast(e.message);
    }
  });
  (async () => {
    try {
      token = (await api("/api/session-token")).token;
      await refresh();
      setInterval(() => {
        status()
          .then((s) => {
            if (s.status === "ok") {
              list();
              loadBatches();
            }
          })
          .catch(() => {});
      }, 2500);
    } catch (e) {
      toast(e.message);
    }
  })();
})();
