"use strict";
const $ = (s) => document.querySelector(s);
const all = (s) => Array.from(document.querySelectorAll(s));
const esc = (x) =>
  String(x ?? "—")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
const size = (n) =>
  n >= 2 ** 30
    ? (n / 2 ** 30).toFixed(2) + " GiB"
    : (n / 2 ** 20).toFixed(2) + " MiB";
const date = (t) => new Date(t * 1000).toLocaleString();
const dialog = $("dialog"),
  panel = $("#panel"),
  list = $("#list");
let db,
  tab = "library",
  timer,
  jobRows,
  jobRequest = 0,
  modelRequest = 0;
function notify(text) {
  const box = $("#toast");
  (dialog.open ? dialog : document.body).append(box);
  box.textContent = text;
  box.hidden = false;
  clearTimeout(timer);
  timer = setTimeout(() => (box.hidden = true), 4000);
}
window.onunhandledrejection = (e) => notify(e.reason.message);
async function api(path, body) {
  const r = await fetch(
    "/api/" + path,
    body === undefined
      ? {}
      : {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-AyaHub": "1" },
          body: JSON.stringify(body),
        },
  );
  if (!r.ok) {
    const err = await r.json().catch(() => ({}));
    throw Error(
      typeof err.detail === "string"
        ? err.detail
        : "操作失败，请检查输入或服务状态 (" + r.status + ")",
    );
  }
  return r.json();
}
function modal(title, html) {
  $("#title").textContent = title;
  panel.innerHTML = html;
  dialog.showModal();
  dialog.scrollTop = 0;
}
$("#close").onclick = () => dialog.close();
async function load(refresh = false) {
  const request = ++modelRequest;
  const result = await api("models?refresh=" + refresh);
  if (request !== modelRequest) return;
  db = result;
  const main = db.items.filter((m) => m.role === "主模型").length;
  $("#summary").innerHTML =
    "<div><h1>私有模型库</h1><p>只读扫描 · " +
    main +
    " 个主模型 · " +
    (db.items.length - main) +
    " 个辅助文件组</p></div>" +
    [
      ["权重总量", size(db.items.reduce((n, m) => n + m.size, 0))],
      ["磁盘可用", size(db.free)],
      ["元数据提示", db.items.filter((m) => m.issues.length).length + " 项"],
    ]
      .map(
        ([k, v]) =>
          '<div class="card"><small>' + k + "</small><b>" + v + "</b></div>",
      )
      .join("");
  if (tab !== "jobs") render();
  else if (jobRows) showJobs(jobRows);
}
$("#refresh").onclick = async () => {
  const button = $("#refresh");
  button.disabled = true;
  button.textContent = "扫描中…";
  try {
    await load(true);
    notify("扫描完成");
  } finally {
    button.disabled = false;
    button.textContent = "重新扫描";
  }
};
all("[data-tab]").forEach(
  (b) =>
    (b.onclick = () => {
      tab = b.dataset.tab;
      render();
      if (tab !== "jobs" && !$("#refresh").disabled) load();
    }),
);
$("#filter").oninput = () => render();
const table = (titles, rows) =>
  "<table><thead><tr>" +
  titles
    .split(" ")
    .map((x) => "<th>" + x + "</th>")
    .join("") +
  "</tr></thead><tbody>" +
  rows +
  "</tbody></table>";
const tag = (v, c = "") => '<i class="' + c + '">' + esc(v) + "</i>";
const path = (m) => (m.source === "archive" ? "AyaHub/" : "") + m.folder;
async function updateJobs() {
  const request = ++jobRequest;
  const rows = await api("jobs");
  if (request !== jobRequest) return;
  jobRows = rows;
  if (tab === "jobs") showJobs(rows);
}
function render() {
  all("[data-tab]").forEach((b) =>
    b.classList.toggle("active", b.dataset.tab === tab),
  );
  $("#filter").hidden = tab !== "library";
  if (tab === "jobs") {
    if (jobRows) showJobs(jobRows);
    else list.innerHTML = "<article>正在读取任务…</article>";
    return updateJobs();
  }
  if (!db) {
    list.innerHTML = "<article>正在读取模型目录…</article>";
    return;
  }
  renderModels();
}
function showJobs(rows) {
  list.innerHTML =
    '<article><b>后台任务</b> · <a href="' +
    esc(db?.dagu || "#") +
    '" target="_blank" rel="noopener">打开 Dagu 日志</a><small>任务每 15 秒派发一次。校验任务在文件之间暂停。</small></article>' +
    (rows
      .map((j) => {
        const running = ["queued", "running"].includes(j.state);
        return (
          "<article>" +
          tag(
            {
              done: "完成",
              failed: "失败",
              paused: "已暂停",
              running: "执行中",
              queued: "排队中",
            }[j.state],
          ) +
          " " +
          esc(j.repo || "SHA256 校验") +
          " · " +
          date(j.created) +
          "<small>" +
          esc(j.id) +
          " " +
          esc(j.error || "") +
          "</small>" +
          (j.total
            ? '<progress value="' +
              j.bytes +
              '" max="' +
              j.total +
              '"></progress>' +
              size(j.bytes) +
              " / " +
              size(j.total)
            : "") +
          (j.state === "done"
            ? ""
            : ' <button data-job="' +
              j.id +
              "/" +
              (running ? "pause" : "resume") +
              '">' +
              (running ? "暂停" : "恢复") +
              "</button>") +
          "</article>"
        );
      })
      .join("") || "<article>暂无任务</article>");
  all("[data-job]").forEach(
    (b) =>
      (b.onclick = async () => {
        await api("jobs/" + b.dataset.job, {});
        notify("已提交");
        updateJobs();
      }),
  );
}
function renderModels() {
  if (tab === "dupes") {
    const files = db.items.flatMap((m) => m.files);
    list.innerHTML =
      "<article><h2>相同内容 · " +
      db.duplicates.length +
      " 组</h2><p>已计算 " +
      files.filter((f) => f.sha).length +
      " / " +
      files.length +
      ' 个权重文件的 SHA256。只列出相同摘要，不会删除文件。</p><button id="hash">校验全部权重</button></article>' +
      db.duplicates
        .map((g) => "<article>" + g.map(esc).join("<br>") + "</article>")
        .join("");
    $("#hash").onclick = () =>
      queue(
        "hash",
        db.items.map((m) => m.id),
      );
    return;
  }
  const q = $("#query").value.toLowerCase(),
    role = $("#role").value;
  const rows = db.items.filter(
    (m) =>
      (!$("#format").value || $("#format").value === m.format) &&
      (!role ||
        (role === "有提示"
          ? m.issues.length
          : role === "主模型"
            ? m.role === role
            : m.role !== "主模型")) &&
      [m.name, path(m), m.architecture, m.quant, m.role]
        .join(" ")
        .toLowerCase()
        .includes(q),
  );
  list.innerHTML = rows.length
    ? table(
        "模型 格式与类型 架构与量化 参数量 上下文 权重 状态",
        rows
          .map(
            (m) =>
              '<tr><td><button class="link" data-id="' +
              m.id +
              '">' +
              esc(m.name) +
              "<small>" +
              esc(path(m)) +
              "</small></button></td><td>" +
              tag(m.format === "gguf" ? "GGUF" : "Safetensors", m.format) +
              " " +
              esc(m.role) +
              "</td><td>" +
              esc(m.architecture) +
              "<small>" +
              esc(m.quant) +
              "</small></td><td>" +
              (m.params ? (m.params / 1e9).toFixed(2) + "B" : "—") +
              "</td><td>" +
              (Number(m.context).toLocaleString() === "NaN"
                ? "—"
                : Number(m.context).toLocaleString()) +
              "</td><td>" +
              size(m.size) +
              "</td><td>" +
              (m.issues.length ? tag("有提示", "warn") : tag("已索引")) +
              (m.used.length ? "<small>容器挂载</small>" : "") +
              "</td></tr>",
          )
          .join(""),
      )
    : "<article>未找到匹配的模型</article>";
  all("[data-id]").forEach(
    (b) =>
      (b.onclick = () => detail(db.items.find((m) => m.id === b.dataset.id))),
  );
}
async function queue(endpoint, body) {
  await api(endpoint, body);
  dialog.close();
  tab = "jobs";
  await render();
}
function detail(m) {
  const url = "models/" + m.id + "/";
  const aux = db.items.filter((x) => x.role !== "主模型");
  modal(
    m.name,
    "<p>" +
      esc(path(m)) +
      " · 只读保护 · 挂载容器 " +
      esc(m.used.join(", ") || "无") +
      "</p>" +
      (m.repo
        ? "<small>" + esc(m.repo) + " @ " + esc(m.revision) + "</small>"
        : "") +
      (m.snapshot ? '<button id="deleteSnapshot">删除模型快照</button>' : "") +
      m.issues.map((x) => tag(x, "warn")).join("") +
      "<h3>权重结构</h3>" +
      [
        m.architecture,
        m.quant,
        m.bits && m.bits + " bit",
        m.tensors + " 张量",
        m.params + " 存储元素",
        m.experts && m.experts + " 专家 / 激活 " + (m.active || "未知"),
      ]
        .filter(Boolean)
        .map((x) => tag(x))
        .join("") +
      "<p>" +
      Object.entries(m.types || {})
        .map(([k, n]) => esc(k) + " × " + n)
        .join("　") +
      "</p>" +
      "<details><summary>分片与 SHA256 · " +
      m.files.length +
      " 个文件</summary>" +
      m.files
        .map(
          (f) =>
            "<article>" +
            esc(f.name) +
            " · " +
            size(f.size) +
            "<small>" +
            esc(f.sha || "未复核") +
            "</small>" +
            (f.expected
              ? "<small>归档摘要 " + esc(f.expected) + "</small>"
              : "") +
            "</article>",
        )
        .join("") +
      '<button id="hash">校验此模型</button></details>' +
      (m.role === "主模型"
        ? "<h3>配套文件</h3><p>默认勾选同仓库候选，兼容性需实测确认。</p>" +
          aux
            .map(
              (a) =>
                '<label><input class="aux" type="checkbox" value="' +
                a.id +
                '" ' +
                (m.related.includes(a.id) ? "checked" : "") +
                "> " +
                esc(a.role + " · " + a.name + " · " + path(a)) +
                "</label>",
            )
            .join("") +
          '<button id="save">保存关联</button>'
        : "") +
      '<h3>显存估算</h3><div class="bar">上下文 <input id="ctx" type="number" min="1" value="8192"> 总显存 GiB <input id="gpu" type="number" min="1" value="24"></div><p id="estimate"></p>' +
      "<h3>兼容性与性能记录</h3>" +
      (m.history || [])
        .map(
          (r) =>
            "<article>" +
            tag(r.status) +
            esc([r.engine, r.version, r.gpu, date(r.time)].join(" · ")) +
            "<p>上下文 " +
            r.context +
            " · 并发 " +
            r.concurrency +
            " · Prefill / Decode " +
            r.prefill +
            " / " +
            r.decode +
            " tok/s</p>" +
            esc(r.note) +
            "</article>",
        )
        .join("") +
      '<form id="record"><div class="grid">' +
      [
        ["engine", "引擎", "AyaCore vLLM SGLang Strata llama.cpp"],
        ["status", "兼容性", "待测 兼容 部分兼容 不兼容"],
      ]
        .map(
          ([k, l, v]) =>
            "<label>" +
            l +
            '<select name="' +
            k +
            '">' +
            v
              .split(" ")
              .map((a) => "<option>" + a + "</option>")
              .join("") +
            "</select></label>",
        )
        .join("") +
      ["version", "gpu", "context", "concurrency", "prefill", "decode", "note"]
        .map(
          (k, i) =>
            "<label>" +
            [
              "引擎版本",
              "GPU 与拓扑",
              "上下文",
              "并发",
              "Prefill tok/s",
              "Decode tok/s",
              "测试备注",
            ][i] +
            '<input name="' +
            k +
            '" ' +
            (i >= 2 && i <= 5
              ? 'type="number" required min="0" step="any" value="' +
                (i === 3 ? 1 : 0) +
                '"'
              : "") +
            "></label>",
        )
        .join("") +
      '</div><button class="primary">保存记录</button></form>',
  );
  const selected = () => all(".aux:checked").map((b) => b.value);
  const estimate = () => {
    const weights =
      m.size +
      aux
        .filter((a) => selected().includes(a.id))
        .reduce((n, a) => n + a.size, 0);
    const kv = 4 * m.layers * m.heads * m.dim * Number($("#ctx").value);
    const total = (weights + (kv || 0)) * 1.1;
    $("#estimate").textContent =
      "权重 " +
      size(weights) +
      (kv ? " + FP16 KV " + size(kv) : " · KV 信息不足，仅计权重") +
      "，含 10% 余量约 " +
      size(total) +
      (total > Number($("#gpu").value) * 2 ** 30 ? "，超出预算" : "") +
      "。按单并发全注意力估算，混合架构和运行时开销可能偏差较大。";
  };
  all("#ctx,#gpu,.aux").forEach((b) => (b.oninput = estimate));
  estimate();
  if (m.snapshot) {
    $("#deleteSnapshot").onclick = async () => {
      const names = db.items
        .filter((x) => x.source === "archive" && x.family === m.family)
        .map((x) => x.name);
      if (!confirm(
        `永久删除 AyaHub/${m.family}？\n\n` +
        `涉及模型和辅助权重：${names.join("、")}\n` +
        `将删除快照内全部 ${m.file_count} 个文件（含配置和词表）及相关测试记录。此操作无法撤销。`,
      )) return;
      await api(url + "delete", { snapshot: m.snapshot });
      dialog.close();
      await load(true);
      notify("模型快照已删除");
    };
  }
  $("#hash").onclick = () => queue("hash", [m.id]);
  if ($("#save"))
    $("#save").onclick = async () => {
      await api(url + "links", selected());
      m.related = selected();
      notify("已保存");
    };
  $("#record").onsubmit = async (e) => {
    e.preventDefault();
    await api(url + "record", Object.fromEntries(new FormData(e.target)));
    dialog.close();
    await load();
    notify("已保存记录");
  };
}
$("#add").onclick = () => {
  modal(
    "添加模型",
    '<form class="bar" id="repo"><select name="source"><option value="ms">ModelScope</option><option value="hf">Hugging Face</option></select><input name="repo" placeholder="组织名/仓库名" required><button class="primary">读取文件</button></form><div id="files"><p>仅支持公开仓库。新下载写入 AyaHub 子目录，校验完成后入库。</p></div>',
  );
  $("#repo").onsubmit = async (e) => {
    e.preventDefault();
    const box = $("#files");
    box.textContent = "正在获取文件…";
    const r = await api("preview", Object.fromEntries(new FormData(e.target)));
    box.innerHTML =
      "<h3>" +
      esc(r.repo) +
      "</h3><small>" +
      esc(r.rev) +
      '</small><button id="config">勾选配置与词表</button> <button id="weights">勾选 Safetensors</button><div id="choices">' +
      Object.entries(r.files)
        .map(
          ([k, v]) =>
            '<label><input type="checkbox" value="' +
            esc(k) +
            '">' +
            esc(k) +
            " · " +
            size(v.size) +
            "</label>",
        )
        .join("") +
      '</div><button class="primary" id="submit"></button>';
    const selected = () => all("#choices input:checked").map((b) => b.value);
    const update = () => {
      $("#submit").textContent =
        "提交下载 · " +
        selected().length +
        " 项 · " +
        size(selected().reduce((n, k) => n + r.files[k].size, 0));
      $("#submit").disabled = !selected().length;
    };
    $("#choices").oninput = update;
    for (const [k, re] of [
      ["config", /\.(json|txt|model|jinja|tiktoken)$/],
      ["weights", /\.safetensors$/],
    ])
      $("#" + k).onclick = () => {
        all("#choices input").forEach((b) => {
          if (re.test(b.value)) b.checked = true;
        });
        update();
      };
    update();
    $("#submit").onclick = () =>
      queue("download", {
        source: r.source,
        repo: r.repo,
        rev: r.rev,
        files: selected(),
      });
  };
};
setInterval(() => {
  if (tab === "jobs" && !document.hidden) updateJobs();
}, 4000);
load();
