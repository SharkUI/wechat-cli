const state = {
  sessions: [],
  selected: null,
  historyOffset: 0,
  historyLimit: 80,
};

const $ = (selector) => document.querySelector(selector);

function setStatus(text, isError = false) {
  const node = $("#statusText");
  node.textContent = text;
  node.classList.toggle("error", isError);
}

async function fetchJSON(path) {
  const response = await fetch(path);
  const payload = await response.json();
  if (!response.ok) {
    const message = payload.error && typeof payload.error === "object" ? payload.error.message : payload.error;
    throw new Error(message || `请求失败: ${response.status}`);
  }
  if (Object.prototype.hasOwnProperty.call(payload, "ok")) {
    if (!payload.ok) throw new Error(payload.error || `请求失败: ${response.status}`);
    return payload.data;
  }
  return payload;
}

function params(data) {
  const qs = new URLSearchParams();
  Object.entries(data).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== "") qs.set(key, value);
  });
  return qs.toString();
}

function displayName(contact) {
  return contact.remark || contact.nick_name || contact.username;
}

function listItems(data) {
  return Array.isArray(data) ? data : data.items || [];
}

function renderSessions() {
  const filter = $("#sessionFilter").value.trim().toLowerCase();
  const list = $("#sessions");
  list.textContent = "";
  state.sessions
    .filter((item) => {
      if (!filter) return true;
      return (
        item.chat.toLowerCase().includes(filter) ||
        item.username.toLowerCase().includes(filter) ||
        item.last_message.toLowerCase().includes(filter)
      );
    })
    .forEach((item) => {
      const button = document.createElement("button");
      button.className = "session-item";
      if (state.selected && state.selected.username === item.username) {
        button.classList.add("active");
      }
      button.type = "button";
      button.innerHTML = `
        <div class="session-main">
          <span class="session-name"></span>
          <span class="session-time"></span>
        </div>
        <div class="session-meta">
          <span class="kind-chip"></span>
          <span class="session-preview"></span>
          ${item.unread ? '<span class="unread"></span>' : ""}
        </div>
      `;
      button.querySelector(".session-name").textContent = item.chat;
      button.querySelector(".session-time").textContent = item.time || "";
      button.querySelector(".kind-chip").textContent = item.kind_label || (item.is_group ? "群聊" : "联系人");
      button.querySelector(".kind-chip").dataset.kind = item.kind || (item.is_group ? "group" : "contact");
      button.querySelector(".session-preview").textContent =
        `${item.sender ? `${item.sender}: ` : ""}${item.last_message || ""}`;
      const unread = button.querySelector(".unread");
      if (unread) unread.textContent = item.unread > 99 ? "99+" : String(item.unread);
      button.addEventListener("click", () => selectSession(item));
      list.appendChild(button);
    });
}

async function loadSessions() {
  setStatus("正在读取会话...");
  const data = await fetchJSON(`/api/sessions?${params({ limit: 120 })}`);
  state.sessions = listItems(data);
  renderSessions();
  setStatus(`已加载 ${state.sessions.length} 个会话`);
}

async function selectSession(item) {
  state.selected = item;
  state.historyOffset = 0;
  $("#chatTitle").textContent = item.chat;
  $("#chatType").textContent = item.kind_label || (item.is_group ? "群聊" : "联系人");
  $("#searchChat").disabled = false;
  $("#olderMessages").disabled = false;
  renderSessions();
  await loadHistory(false);
}

function parseMessage(line) {
  const match = line.match(/^\[([^\]]+)\]\s*(?:(.*?):\s)?([\s\S]*)$/);
  if (!match) return { time: "", sender: "", text: line };
  return { time: match[1], sender: match[2] || "", text: match[3] || "" };
}

function renderMessages(lines, mode = "history") {
  const pane = $("#messages");
  pane.textContent = "";
  if (!lines.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.innerHTML = `<h3>没有结果</h3><p>${mode === "search" ? "换个关键词或范围再试。" : "这个范围内没有消息。"}</p>`;
    pane.appendChild(empty);
    return;
  }
  const list = document.createElement("div");
  list.className = "message-list";
  lines.forEach((entry) => {
    const parsed =
      typeof entry === "string"
        ? parseMessage(entry)
        : { time: entry.time || "", sender: entry.sender || "", text: entry.text || "", attachment: entry.attachment };
    const row = document.createElement("article");
    row.className = "message-row";
    const head = document.createElement("div");
    head.className = "message-head";
    const time = document.createElement("span");
    time.textContent = parsed.time;
    head.appendChild(time);
    if (parsed.sender) {
      const sender = document.createElement("span");
      sender.className = "message-sender";
      sender.textContent = parsed.sender;
      head.appendChild(sender);
    }
    const text = document.createElement("div");
    text.className = "message-text";
    text.textContent = parsed.text;
    row.appendChild(head);
    row.appendChild(text);
    if (parsed.attachment && parsed.attachment.type === "image") {
      row.appendChild(renderImageAttachment(parsed.attachment));
    }
    list.appendChild(row);
  });
  pane.appendChild(list);
  pane.scrollTop = pane.scrollHeight;
}

function renderImageAttachment(attachment) {
  const box = document.createElement("div");
  box.className = "image-attachment";
  if (attachment.available && attachment.previewable) {
    const link = document.createElement("a");
    link.href = attachment.url;
    link.target = "_blank";
    link.rel = "noreferrer";
    const img = document.createElement("img");
    img.src = attachment.url;
    img.alt = attachment.filename || "图片";
    link.appendChild(img);
    box.appendChild(link);
  } else if (attachment.available) {
    const link = document.createElement("a");
    link.href = attachment.url;
    link.target = "_blank";
    link.rel = "noreferrer";
    link.textContent = attachment.filename ? `打开本地文件: ${attachment.filename}` : "打开本地图片文件";
    box.appendChild(link);
  }
  if (attachment.note) {
    const note = document.createElement("div");
    note.className = "attachment-note";
    note.textContent = attachment.note;
    box.appendChild(note);
  }
  return box;
}

async function loadHistory(older) {
  if (!state.selected) return;
  if (older) state.historyOffset += state.historyLimit;
  const query = params({
    chat: state.selected.username,
    limit: state.historyLimit,
    offset: state.historyOffset,
    type: $("#messageType").value,
  });
  setStatus("正在读取聊天记录...");
  const data = await fetchJSON(`/api/history?${query}`);
  renderMessages(data.items || data.messages);
  setStatus(`${data.chat}: ${data.count} 条消息，offset=${data.offset}`);
}

async function runSearch(scopeCurrent) {
  const keyword = $("#globalSearch").value.trim();
  if (!keyword) {
    setStatus("请输入搜索关键词", true);
    return;
  }
  const query = params({
    keyword,
    chat: scopeCurrent && state.selected ? state.selected.username : "",
    limit: 80,
    type: $("#messageType").value,
  });
  setStatus("正在搜索...");
  const data = await fetchJSON(`/api/search?${query}`);
  $("#chatTitle").textContent = `搜索: ${keyword}`;
  $("#chatType").textContent = data.scope;
  renderMessages(data.results, "search");
  setStatus(`在 ${data.scope} 找到 ${data.count} 条结果`);
}

async function loadContacts() {
  const query = $("#contactSearch").value.trim();
  const data = await fetchJSON(`/api/contacts?${params({ query, limit: 80 })}`);
  const contacts = listItems(data);
  const list = $("#contacts");
  list.textContent = "";
  contacts.forEach((item) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "contact-item";
    button.innerHTML = `
      <div class="contact-main"><span class="contact-name"></span></div>
      <div class="contact-username"></div>
    `;
    button.querySelector(".contact-name").textContent = displayName(item);
    button.querySelector(".contact-username").textContent = item.username;
    button.addEventListener("click", () => {
      selectSession({
        chat: displayName(item),
        username: item.username,
        is_group: item.username.includes("@chatroom"),
        kind: item.kind,
        kind_label: item.kind_label,
        unread: 0,
        last_message: "",
      });
    });
    list.appendChild(button);
  });
}

function debounce(fn, delay = 200) {
  let timer = null;
  return (...args) => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => fn(...args), delay);
  };
}

window.addEventListener("DOMContentLoaded", async () => {
  $("#refreshSessions").addEventListener("click", () => loadSessions().catch(showError));
  $("#sessionFilter").addEventListener("input", renderSessions);
  $("#olderMessages").addEventListener("click", () => loadHistory(true).catch(showError));
  $("#searchAll").addEventListener("click", () => runSearch(false).catch(showError));
  $("#searchChat").addEventListener("click", () => runSearch(true).catch(showError));
  $("#globalSearch").addEventListener("keydown", (event) => {
    if (event.key === "Enter") runSearch(false).catch(showError);
  });
  $("#messageType").addEventListener("change", () => {
    if (state.selected) loadHistory(false).catch(showError);
  });
  $("#contactSearch").addEventListener("input", debounce(() => loadContacts().catch(showError)));

  try {
    await Promise.all([loadSessions(), loadContacts()]);
  } catch (error) {
    showError(error);
  }
});

function showError(error) {
  setStatus(error.message || String(error), true);
}
