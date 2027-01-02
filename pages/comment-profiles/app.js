/* 抖音信息管理：用户画像（只读） + 视频备注 + 发言记录 */
(function () {
  "use strict";

  var NOTE_MAX_CHARS = 500;
  var RESOLVE_DELAY_MS = 300;
  var DELETE_CONFIRM_TEXT = "确定删除这条视频的备注吗？删除后无法恢复。";
  var HISTORY_DELETE_CONFIRM_TEXT = "确定删除这条发言记录吗？删除后无法恢复。";

  // ---------------- 用户画像状态 ----------------
  var users = [];
  var currentSec = null;
  var profilesLoading = false;
  var bridgeReady = false;

  // ---------------- 标签与全局提示 ----------------
  var activeTab = "profiles";
  var notices = { profiles: "", notes: "", history: "" };

  // ---------------- 视频备注列表状态 ----------------
  var notes = [];
  var notesLoaded = false;
  var notesLoading = false;
  var notesLoadError = "";
  var notesLoadPromise = null;
  var notesQueuedPromise = null;
  var deletingId = null;

  // ---------------- 发言记录状态 ----------------
  var historyRecords = [];
  var historyRequested = false;
  var historyLoaded = false;
  var historyLoading = false;
  var historyLoadError = "";
  var historyLoadPromise = null;
  var historyDeletingId = null;

  // ---------------- 视频备注表单状态 ----------------
  var noteForm = {
    resolvedId: null,
    formVideoId: null,
    existing: null,
    hasExisting: false,
    resolving: false,
    saving: false,
    resolveSeq: 0,
    timer: null
  };

  function $(id) { return document.getElementById(id); }

  // 每次取数时现取桥接对象：即使桥接脚本比 app.js 晚到也能用，不在脚本开头把它缓存成 undefined。
  function getBridge() {
    return window.AstrBotPluginPage || window.AstrBotPluginView || null;
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function errorText(e) {
    if (e && e.message !== undefined && e.message !== null && String(e.message) !== "") {
      return String(e.message);
    }
    if (typeof e === "string" && e) return e;
    return "未知错误";
  }

  function fmtTime(ts) {
    var n = Number(ts);
    if (!isFinite(n) || n <= 0) return "—";
    var d = new Date(n * 1000);
    if (isNaN(d.getTime())) return "—";
    function p(v) { return v < 10 ? "0" + v : String(v); }
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " +
      p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  function fmtNoteTime(value) {
    var d = null;
    if (value !== undefined && value !== null && value !== "") {
      var text = String(value).trim();
      if (text) {
        if (typeof value === "number" || /^-?\d+(\.\d+)?$/.test(text)) {
          var n = Number(value);
          if (isFinite(n) && n > 0) {
            if (n < 1e12) n = n * 1000;
            d = new Date(n);
          }
        } else {
          d = new Date(value);
        }
      }
    }
    if (!d || isNaN(d.getTime())) return "—";
    function p(v) { return v < 10 ? "0" + v : String(v); }
    return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) + " " +
      p(d.getHours()) + ":" + p(d.getMinutes()) + ":" + p(d.getSeconds());
  }

  function initialOf(nickname) {
    var chars = Array.from(String(nickname || "").trim());
    return chars.length ? chars[0].toUpperCase() : "路";
  }

  function renderNotice() {
    var box = $("notice");
    var msg = notices[activeTab] || "";
    if (!msg) {
      box.hidden = true;
      box.textContent = "";
      return;
    }
    box.textContent = msg;
    box.hidden = false;
  }

  function setNotice(tab, msg) {
    notices[tab] = msg || "";
    if (activeTab === tab) renderNotice();
  }

  function syncRefreshButton() {
    var btn = $("refresh-btn");
    if (!btn) return;
    var busy = false;
    if (activeTab === "profiles") {
      busy = profilesLoading;
    } else if (activeTab === "notes") {
      busy = notesLoading;
    } else {
      busy = historyLoading || historyDeletingId !== null;
    }
    btn.disabled = busy;
  }

  // ---------------- 桥接：每次现取当前桥接对象 ----------------

  async function waitBridgeReady() {
    if (bridgeReady) return;
    var bridge = getBridge();
    if (!bridge) return;
    if (typeof bridge.ready === "function") {
      try { await bridge.ready(); } catch (e) { /* 不在 iframe 里时下面取数会报错并提示 */ }
    }
    bridgeReady = true;
  }

  async function apiGet(endpoint, params) {
    await waitBridgeReady();
    var bridge = getBridge();
    if (!bridge) throw new Error("请在 AstrBot 面板里打开这个页面");
    if (typeof bridge.apiGet !== "function") {
      throw new Error("当前页面不支持读取数据，请在 AstrBot 面板里打开");
    }
    return bridge.apiGet(endpoint, params || {});
  }

  async function apiPost(endpoint, body) {
    await waitBridgeReady();
    var bridge = getBridge();
    if (!bridge) throw new Error("请在 AstrBot 面板里打开这个页面");
    if (typeof bridge.apiPost !== "function") {
      throw new Error("当前 AstrBot 版本不支持保存备注（缺少 apiPost），请更新 AstrBot 后重试");
    }
    return bridge.apiPost(endpoint, body || {});
  }

  // ---------------- 用户画像：列表 ----------------

  function findUser(sec) {
    for (var i = 0; i < users.length; i++) {
      if (users[i].sec_uid === sec) return users[i];
    }
    return null;
  }

  function renderGrid() {
    var cards = $("cards");
    cards.textContent = "";
    $("summary-line").textContent = users.length ? "共 " + users.length + " 位路人" : "";
    var empty = $("empty");
    if (!users.length) {
      empty.textContent = "";
      empty.appendChild(el("strong", "", "还没有记下任何路人"));
      empty.appendChild(document.createTextNode("等到非直属用户收到账号的评论回复，这里会自动出现。"));
      empty.hidden = false;
      return;
    }
    empty.hidden = true;

    users.forEach(function (u) {
      var card = el("button", "card");
      card.type = "button";
      card.setAttribute("aria-label", "查看 " + (u.nickname || "路人") + " 的画像");
      card.addEventListener("click", function () { openDetail(u.sec_uid); });

      var top = el("span", "card-top");
      top.appendChild(el("span", "avatar", initialOf(u.nickname)));
      top.appendChild(el("span", "nickname", u.nickname || "（没有昵称）"));
      card.appendChild(top);

      card.appendChild(el("span", "uid", u.sec_uid));
      card.appendChild(el("span", "card-count", "总结次数：" + (Number(u.summary_count) || 0)));
      cards.appendChild(card);
    });
  }

  // ---------------- 用户画像：详情 ----------------

  function addField(parent, label, value) {
    var row = el("div", "field");
    row.appendChild(el("span", "field-label", label));
    row.appendChild(el("span", "field-value", value));
    parent.appendChild(row);
  }

  function renderRound(r) {
    var item = el("article", "round");

    var head = el("div", "round-head");
    head.appendChild(el("span", "round-time", fmtTime(r.ts)));
    var tags = el("span", "round-tags");
    if (r.reply_kind === "mention") {
      tags.appendChild(el("span", "tag tag-info", "转 @主人"));
    }
    if (r.sent === false) {
      tags.appendChild(el("span", "tag tag-warn", "发送失败"));
    }
    head.appendChild(tags);
    item.appendChild(head);

    addField(item, "视频", r.video_title || "（没取到标题）");
    addField(item, "他的评论", r.user_comment || "（空）");
    addField(item, "账号回复", r.bot_reply || "（空）");
    return item;
  }

  function fillRoundList(container, list) {
    container.textContent = "";
    if (!list.length) {
      container.appendChild(el("p", "round-empty", "暂无"));
      return;
    }
    list.forEach(function (r) { container.appendChild(renderRound(r)); });
  }

  function renderDetail(u) {
    $("detail-avatar").textContent = initialOf(u.nickname);
    $("detail-nickname").textContent = u.nickname || "（没有昵称）";
    $("detail-uid").textContent = u.sec_uid;

    var profile = String(u.profile || "").trim();
    var textBox = $("profile-text");
    textBox.textContent = profile || "还没生成画像（未总结回合满 3 轮后会自动生成）";
    textBox.classList.toggle("is-empty", !profile);
    var meta = "总结次数：" + (Number(u.summary_count) || 0);
    if (profile && u.profile_updated_at) meta += " · 最近更新：" + fmtTime(u.profile_updated_at);
    $("profile-meta").textContent = meta;

    var rounds = Array.isArray(u.rounds) ? u.rounds.slice() : [];
    rounds.sort(function (a, b) { return (Number(b.ts) || 0) - (Number(a.ts) || 0); });
    var done = rounds.filter(function (r) { return !!r.summarized; });
    var pending = rounds.filter(function (r) { return !r.summarized; });
    $("summarized-count").textContent = String(done.length);
    $("unsummarized-count").textContent = String(pending.length);
    fillRoundList($("summarized-list"), done);
    fillRoundList($("unsummarized-list"), pending);
  }

  function openDetail(sec) {
    var u = findUser(sec);
    if (!u) return;
    currentSec = sec;
    renderDetail(u);
    $("grid-view").hidden = true;
    $("detail-view").hidden = false;
    window.scrollTo(0, 0);
  }

  function backToGrid() {
    currentSec = null;
    $("detail-view").hidden = true;
    $("grid-view").hidden = false;
    window.scrollTo(0, 0);
  }

  async function loadProfiles() {
    if (profilesLoading) return;
    profilesLoading = true;
    syncRefreshButton();
    try {
      var res = await apiGet("comment_profiles", {});
      var list = res && Array.isArray(res.users) ? res.users : [];
      users = list.filter(function (u) { return u && u.sec_uid; });
      if (currentSec) {
        var still = findUser(currentSec);
        if (still) { renderDetail(still); } else { backToGrid(); renderGrid(); }
      } else {
        renderGrid();
      }
      setNotice("profiles", "");
    } catch (e) {
      var msg = errorText(e);
      setNotice("profiles", "读取失败：" + msg);
      if (!users.length) {
        $("summary-line").textContent = "";
        $("cards").textContent = "";
        var empty = $("empty");
        empty.textContent = "";
        empty.appendChild(el("strong", "", "现在读不到数据"));
        empty.appendChild(document.createTextNode("点右上角“刷新”再试一次。"));
        empty.hidden = false;
      }
    } finally {
      profilesLoading = false;
      syncRefreshButton();
    }
  }

  // ---------------- 视频备注：表单状态与提示 ----------------

  function setResolveStatus(text, kind) {
    var box = $("note-resolve-status");
    box.textContent = text || "";
    box.className = "resolve-status" + (kind ? " is-" + kind : "");
    box.hidden = !text;
  }

  function setFormMessage(text, kind) {
    var box = $("note-form-msg");
    box.textContent = text || "";
    box.className = "note-form-msg" + (kind ? " is-" + kind : "");
    box.hidden = !text;
  }

  function updateNoteCount() {
    var input = $("note-text-input");
    var count = $("note-count");
    var len = Array.from(input.value).length;
    var over = len > NOTE_MAX_CHARS;
    count.textContent = len + " / " + NOTE_MAX_CHARS + " 字";
    count.classList.toggle("is-over", over);
    input.setAttribute("aria-invalid", over ? "true" : "false");
  }

  function syncNoteControls() {
    var refInput = $("note-ref-input");
    var textInput = $("note-text-input");
    var saveBtn = $("note-save-btn");
    var saving = noteForm.saving;
    var hasResolvedId = !!noteForm.resolvedId;

    refInput.disabled = saving;
    textInput.disabled = saving || noteForm.resolving || !hasResolvedId;
    textInput.placeholder = hasResolvedId ? "" : "先粘贴作品链接或编号";

    if (saving) {
      saveBtn.textContent = "保存中…";
      saveBtn.disabled = true;
      return;
    }
    saveBtn.textContent = hasResolvedId && noteForm.hasExisting ? "保存修改" : "确定保存";
    saveBtn.disabled = !hasResolvedId || noteForm.resolving || !!deletingId;
  }

  function resetNoteForm() {
    if (noteForm.timer) {
      clearTimeout(noteForm.timer);
      noteForm.timer = null;
    }
    noteForm.resolveSeq += 1;
    noteForm.resolvedId = null;
    noteForm.formVideoId = null;
    noteForm.existing = null;
    noteForm.hasExisting = false;
    noteForm.resolving = false;
    noteForm.saving = false;
    $("note-ref-input").value = "";
    $("note-text-input").value = "";
    setResolveStatus("", "");
    updateNoteCount();
    syncNoteControls();
  }

  function onRefInput() {
    if (noteForm.saving) return;
    var raw = $("note-ref-input").value;
    var ref = raw.trim();

    if (noteForm.timer) {
      clearTimeout(noteForm.timer);
      noteForm.timer = null;
    }
    noteForm.resolveSeq += 1;
    noteForm.resolvedId = null;
    noteForm.existing = null;
    noteForm.hasExisting = false;
    noteForm.resolving = false;
    setFormMessage("", "");

    if (!ref) {
      resetNoteForm();
      return;
    }

    var seq = noteForm.resolveSeq;
    noteForm.resolving = true;
    setResolveStatus("正在解析作品编号…", "info");
    syncNoteControls();
    noteForm.timer = window.setTimeout(function () {
      noteForm.timer = null;
      resolveNoteRef(raw, seq);
    }, RESOLVE_DELAY_MS);
  }

  async function resolveNoteRef(raw, seq) {
    if (seq !== noteForm.resolveSeq || $("note-ref-input").value !== raw) return;
    try {
      var res = await apiPost("video_notes_resolve", { input: raw });
      if (seq !== noteForm.resolveSeq || $("note-ref-input").value !== raw) return;
      if (!res || res.status !== "success" || res.video_id === undefined || res.video_id === null ||
          String(res.video_id).trim() === "") {
        throw new Error((res && (res.message || res.error)) || "未能解析作品编号");
      }

      var id = String(res.video_id);
      var entry = res.note && typeof res.note === "object" ? res.note : null;
      var hasExisting = !!res.exists;
      var sameVideo = noteForm.formVideoId === id;
      if (!sameVideo) {
        $("note-text-input").value = entry && entry.note !== undefined && entry.note !== null
          ? String(entry.note)
          : "";
      }

      noteForm.formVideoId = id;
      noteForm.resolvedId = id;
      noteForm.existing = entry;
      noteForm.hasExisting = hasExisting;
      noteForm.resolving = false;
      setResolveStatus(
        "作品编号：" + id + (hasExisting ? " · 已有备注，修改后保存会覆盖旧备注" : ""),
        "success"
      );
      updateNoteCount();
      syncNoteControls();
    } catch (e) {
      if (seq !== noteForm.resolveSeq || $("note-ref-input").value !== raw) return;
      noteForm.resolving = false;
      noteForm.resolvedId = null;
      noteForm.existing = null;
      noteForm.hasExisting = false;
      setResolveStatus(errorText(e), "error");
      syncNoteControls();
    }
  }

  function onTextInput() {
    if (noteForm.saving) return;
    updateNoteCount();
    setFormMessage("", "");
  }

  function editNote(entry) {
    if (noteForm.saving || deletingId) return;
    var id = String(entry.video_id === undefined || entry.video_id === null ? "" : entry.video_id).trim();
    if (!id) return;

    if (noteForm.timer) {
      clearTimeout(noteForm.timer);
      noteForm.timer = null;
    }
    noteForm.resolveSeq += 1;
    noteForm.resolving = false;
    noteForm.resolvedId = id;
    noteForm.formVideoId = id;
    noteForm.existing = entry;
    noteForm.hasExisting = true;
    $("note-ref-input").value = id;
    $("note-text-input").value = entry.note === undefined || entry.note === null ? "" : String(entry.note);
    setResolveStatus("作品编号：" + id + " · 已有备注，修改后保存会覆盖旧备注", "success");
    setFormMessage("", "");
    updateNoteCount();
    syncNoteControls();

    var panel = $("note-form-panel");
    if (panel && typeof panel.scrollIntoView === "function") {
      panel.scrollIntoView({ block: "start" });
    }
    $("note-text-input").focus();
  }

  async function saveNote() {
    if (noteForm.saving || noteForm.resolving || deletingId || !noteForm.resolvedId) return;
    var raw = $("note-text-input").value;
    var len = Array.from(raw).length;
    if (len > NOTE_MAX_CHARS) {
      setFormMessage("备注最多 " + NOTE_MAX_CHARS + " 字", "error");
      return;
    }
    if (!raw.trim()) {
      setFormMessage("备注不能为空", "error");
      return;
    }

    var videoId = noteForm.resolvedId;
    var wasExisting = noteForm.hasExisting;
    noteForm.saving = true;
    setFormMessage("", "");
    syncNoteControls();
    renderNotes();
    try {
      var res = await apiPost("video_notes_save", { video_id: videoId, note: raw });
      if (!res || res.status !== "success") {
        throw new Error((res && (res.message || res.error)) || "保存失败");
      }
      noteForm.saving = false;
      resetNoteForm();
      setFormMessage(wasExisting ? "备注修改已保存。" : "备注已保存。", "success");
      renderNotes();
      await loadNotes({ force: true });
    } catch (e) {
      noteForm.saving = false;
      setFormMessage(errorText(e), "error");
      syncNoteControls();
      renderNotes();
    }
  }

  async function deleteNote(entry) {
    var id = String(entry.video_id === undefined || entry.video_id === null ? "" : entry.video_id).trim();
    if (!id || noteForm.saving || deletingId) return;
    if (!window.confirm(DELETE_CONFIRM_TEXT)) return;

    deletingId = id;
    setFormMessage("", "");
    syncNoteControls();
    renderNotes();
    try {
      var res = await apiPost("video_notes_delete", { video_id: id });
      if (!res || res.status !== "success") {
        throw new Error((res && (res.message || res.error)) || "删除失败");
      }
      deletingId = null;
      if (noteForm.formVideoId === id) {
        resetNoteForm();
      }
      setFormMessage("备注已删除。", "success");
      syncNoteControls();
      renderNotes();
      await loadNotes({ force: true });
    } catch (e) {
      deletingId = null;
      setFormMessage(errorText(e), "error");
      syncNoteControls();
      renderNotes();
    }
  }

  // ---------------- 视频备注：列表 ----------------

  function renderNoteCard(entry) {
    var id = String(entry.video_id === undefined || entry.video_id === null ? "" : entry.video_id);
    var card = el("article", "note-card");
    card.setAttribute("data-video-id", id);
    var main = el("div", "note-main");

    var rawTitle = entry.title === undefined || entry.title === null ? "" : String(entry.title);
    var titleText = rawTitle.trim() ? rawTitle : "标题待补充";
    var title = el("h4", "note-title", titleText);
    if (!rawTitle.trim()) title.classList.add("is-placeholder");
    main.appendChild(title);

    var meta = el("div", "note-meta");
    if (entry.author !== undefined && entry.author !== null && String(entry.author).trim() !== "") {
      meta.appendChild(el("span", "note-meta-item", "作者：" + String(entry.author)));
    }
    meta.appendChild(el("span", "note-meta-item", "作品编号：" + id));
    var updatedRaw = entry.updated_at !== undefined && entry.updated_at !== null && entry.updated_at !== ""
      ? entry.updated_at
      : entry.created_at;
    meta.appendChild(el("span", "note-meta-item", "更新：" + fmtNoteTime(updatedRaw)));
    main.appendChild(meta);

    var bodyText = entry.note === undefined || entry.note === null ? "" : String(entry.note);
    main.appendChild(el("p", "note-body", bodyText));
    card.appendChild(main);

    var actions = el("div", "note-actions");
    var actionsLocked = noteForm.saving || !!deletingId;

    var editBtn = el("button", "note-action-btn", "修改");
    editBtn.type = "button";
    editBtn.disabled = actionsLocked || !id;
    editBtn.setAttribute("aria-label", "修改作品 " + id + " 的备注");
    editBtn.addEventListener("click", function () { editNote(entry); });
    actions.appendChild(editBtn);

    var isDeleting = deletingId === id;
    var deleteBtn = el("button", "note-action-btn is-danger", isDeleting ? "删除中…" : "删除");
    deleteBtn.type = "button";
    deleteBtn.disabled = actionsLocked || !id;
    deleteBtn.setAttribute("aria-label", "删除作品 " + id + " 的备注");
    deleteBtn.addEventListener("click", function () { deleteNote(entry); });
    actions.appendChild(deleteBtn);

    card.appendChild(actions);
    return card;
  }

  function renderNotes() {
    var list = $("notes-list");
    list.textContent = "";
    $("note-count-total").textContent = String(notes.length);

    var empty = $("notes-empty");
    empty.textContent = "";
    if (notes.length) {
      empty.hidden = true;
    } else if (notesLoading) {
      empty.appendChild(el("strong", "", "正在读取视频备注…"));
      empty.hidden = false;
    } else if (notesLoadError) {
      empty.appendChild(el("strong", "", "备注读取失败"));
      empty.appendChild(document.createTextNode("点右上角“刷新”重试。"));
      empty.hidden = false;
    } else if (notesLoaded) {
      empty.appendChild(el("strong", "", "还没有视频备注"));
      empty.appendChild(document.createTextNode("添加一条备注，下次回评论时就不用重复看视频了。"));
      empty.hidden = false;
    } else {
      empty.hidden = true;
    }

    notes.forEach(function (entry) {
      list.appendChild(renderNoteCard(entry));
    });
  }

  function loadNotes(options) {
    var force = !!(options && options.force);
    if (notesLoading) {
      if (!force) return notesLoadPromise || Promise.resolve();
      if (!notesQueuedPromise) {
        notesQueuedPromise = (notesLoadPromise || Promise.resolve()).then(function () {
          notesQueuedPromise = null;
          return loadNotes({ force: true });
        });
      }
      return notesQueuedPromise;
    }

    notesLoading = true;
    notesLoadError = "";
    syncRefreshButton();
    renderNotes();
    var p = (async function () {
      try {
        var res = await apiGet("video_notes", {});
        if (!res || res.status !== "success" || !Array.isArray(res.notes)) {
          throw new Error((res && (res.message || res.error)) || "备注接口返回异常");
        }
        notes = res.notes.filter(function (n) { return n && typeof n === "object"; });
        notesLoaded = true;
        notesLoadError = "";
        setNotice("notes", "");
        renderNotes();
      } catch (e) {
        var msg = errorText(e);
        notesLoadError = msg;
        setNotice("notes", "读取失败：" + msg);
        renderNotes();
      } finally {
        notesLoading = false;
        notesLoadPromise = null;
        renderNotes();
        syncRefreshButton();
      }
    })();
    notesLoadPromise = p;
    return p;
  }

  // ---------------- 发言记录 ----------------

  function historyText(value) {
    return value === undefined || value === null ? "" : String(value);
  }

  function formatHistoryMessage(record) {
    var text = historyText(record.text);
    if (record.kind === "reply") {
      var targetName = historyText(record.target_name);
      if (!targetName.trim()) targetName = "对方";
      var targetText = historyText(record.target_text);
      if (!targetText.trim()) targetText = "（没取到原评论）";
      return "回复 @" + targetName + "：" + targetText + "\n我：" + text;
    }
    if (record.kind === "mention") {
      var mentionName = historyText(record.mention_name);
      if (!mentionName.trim()) mentionName = "主人";
      if (!text.trim()) return "@" + mentionName;
      return "@" + mentionName + " " + text;
    }
    return text;
  }

  function renderHistoryCard(record) {
    var id = record.id;
    var key = id === undefined || id === null ? "" : String(id);
    var card = el("article", "history-card");
    card.setAttribute("data-record-id", key);
    var main = el("div", "history-main");

    var time = el("time", "history-time", fmtTime(record.ts));
    main.appendChild(time);

    var rawTitle = historyText(record.video_title);
    var title = el("h4", "history-title", rawTitle.trim() ? rawTitle : "（没取到视频标题）");
    if (!rawTitle.trim()) title.classList.add("is-placeholder");
    main.appendChild(title);

    main.appendChild(el("p", "history-message", formatHistoryMessage(record)));
    card.appendChild(main);

    var actions = el("div", "history-actions");
    var isDeleting = historyDeletingId === key;
    var deleteBtn = el(
      "button",
      "note-action-btn is-danger history-delete",
      isDeleting ? "删除中…" : "删除"
    );
    deleteBtn.type = "button";
    deleteBtn.disabled = historyLoading || historyDeletingId !== null || id === undefined || id === null;
    deleteBtn.addEventListener("click", function () { deleteHistoryRecord(record); });
    actions.appendChild(deleteBtn);
    card.appendChild(actions);
    return card;
  }

  function renderHistory() {
    var list = $("history-list");
    list.textContent = "";
    $("history-count-total").textContent = String(historyRecords.length);

    var empty = $("history-empty");
    empty.textContent = "";
    if (historyRecords.length) {
      empty.hidden = true;
    } else if (historyLoading) {
      empty.appendChild(el("strong", "", "正在读取发言记录…"));
      empty.hidden = false;
    } else if (historyLoadError) {
      empty.appendChild(el("strong", "", "发言记录读取失败"));
      empty.appendChild(document.createTextNode("点右上角“刷新”重试。"));
      empty.hidden = false;
    } else if (historyLoaded) {
      empty.appendChild(el("strong", "", "还没有发言记录"));
      empty.appendChild(document.createTextNode("从更新后开始记录。bot 成功发出评论后，会出现在这里。"));
      empty.hidden = false;
    } else {
      empty.hidden = true;
    }

    historyRecords.forEach(function (record) {
      list.appendChild(renderHistoryCard(record));
    });
  }

  function loadHistory() {
    historyRequested = true;
    if (historyLoading) return historyLoadPromise || Promise.resolve();
    if (historyDeletingId !== null) return Promise.resolve();

    historyLoading = true;
    historyLoadError = "";
    syncRefreshButton();
    renderHistory();
    var p = (async function () {
      try {
        var res = await apiGet("comment_history", {});
        if (!res || res.status !== "success" || !Array.isArray(res.records)) {
          throw new Error((res && (res.message || res.error)) || "发言记录接口返回异常");
        }
        var list = res.records.filter(function (record) {
          return record && typeof record === "object";
        });
        historyRecords = list.slice().sort(function (a, b) {
          return (Number(b.ts) || 0) - (Number(a.ts) || 0);
        });
        historyLoaded = true;
        historyLoadError = "";
        setNotice("history", "");
      } catch (e) {
        var msg = errorText(e);
        historyLoadError = msg;
        setNotice("history", "读取失败：" + msg);
      } finally {
        historyLoading = false;
        historyLoadPromise = null;
        renderHistory();
        syncRefreshButton();
      }
    })();
    historyLoadPromise = p;
    return p;
  }

  async function deleteHistoryRecord(record) {
    var id = record && record.id;
    if (id === undefined || id === null) return;
    if (historyLoading || historyDeletingId !== null) return;
    if (!window.confirm(HISTORY_DELETE_CONFIRM_TEXT)) return;

    var key = String(id);
    historyDeletingId = key;
    syncRefreshButton();
    renderHistory();
    try {
      var res = await apiPost("comment_history_delete", { id: record.id });
      if (!res || res.status !== "success") {
        throw new Error((res && (res.message || res.error)) || "删除失败");
      }
      historyDeletingId = null;
      historyRecords = historyRecords.filter(function (item) { return item !== record; });
      historyLoadError = "";
      setNotice("history", "");
      renderHistory();
      syncRefreshButton();
    } catch (e) {
      historyDeletingId = null;
      setNotice("history", "删除失败：" + errorText(e));
      renderHistory();
      syncRefreshButton();
    }
  }

  // ---------------- 标签切换、刷新与初始化 ----------------

  var TAB_ORDER = ["profiles", "notes", "history"];

  function activateTab(tab) {
    if (TAB_ORDER.indexOf(tab) === -1) return;
    if (activeTab === tab) return;
    activeTab = tab;
    TAB_ORDER.forEach(function (name) {
      var selected = name === tab;
      var btn = $("tab-" + name);
      btn.setAttribute("aria-selected", selected ? "true" : "false");
      btn.classList.toggle("is-active", selected);
      $(name + "-view").hidden = !selected;
    });
    renderNotice();
    syncRefreshButton();
    if (tab === "notes" && !notesLoaded && !notesLoading) {
      loadNotes();
    }
    if (tab === "history" && !historyRequested) {
      loadHistory();
    }
  }

  function onTabKeydown(tab, event) {
    if (event.key === "Enter" || event.key === " " || event.key === "Spacebar") {
      event.preventDefault();
      activateTab(tab);
      return;
    }
    if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      event.preventDefault();
      var index = TAB_ORDER.indexOf(tab);
      var step = event.key === "ArrowRight" ? 1 : TAB_ORDER.length - 1;
      var next = TAB_ORDER[(index + step) % TAB_ORDER.length];
      activateTab(next);
      $("tab-" + next).focus();
    }
  }

  function refreshCurrent() {
    if (activeTab === "profiles") return loadProfiles();
    if (activeTab === "notes") return loadNotes();
    return loadHistory();
  }

  function init() {
    $("refresh-btn").addEventListener("click", refreshCurrent);
    $("back-btn").addEventListener("click", backToGrid);
    $("tab-profiles").addEventListener("click", function () { activateTab("profiles"); });
    $("tab-notes").addEventListener("click", function () { activateTab("notes"); });
    $("tab-history").addEventListener("click", function () { activateTab("history"); });
    $("tab-profiles").addEventListener("keydown", function (event) { onTabKeydown("profiles", event); });
    $("tab-notes").addEventListener("keydown", function (event) { onTabKeydown("notes", event); });
    $("tab-history").addEventListener("keydown", function (event) { onTabKeydown("history", event); });
    $("note-ref-input").addEventListener("input", onRefInput);
    $("note-text-input").addEventListener("input", onTextInput);
    $("note-save-btn").addEventListener("click", saveNote);

    renderNotice();
    renderHistory();
    updateNoteCount();
    syncNoteControls();
    syncRefreshButton();
    // 初始只加载用户画像；首次进入“视频备注”“发言记录”时才请求各自数据。
    loadProfiles();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
