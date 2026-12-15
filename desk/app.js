"use strict";

const publicApp = globalThis.SillaPublic;
const byId = id => document.getElementById(id);
const room = byId("room");
const promptBox = byId("prompt");
const modal = byId("dialog");
const modalBody = byId("dialog-body");
const state = { chats: [], projects: [], preferences: {}, chat: null, view: "chat", project: null, pending: null, navigation: 0 };
const systemTheme = matchMedia("(prefers-color-scheme: dark)");
let toastTimer;

function node(tag, text, css) {
  const n = document.createElement(tag);
  if (text) n.textContent = text;
  if (css) n.className = css;
  return n;
}

function icon(id) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + id);
  svg.append(use);
  return svg;
}

function button(label, action, css = "text-button", glyph = "") {
  const el = node("button", label, css);
  el.type = "button";
  if (glyph) {
    el.prepend(icon(glyph));
    if (css === "icon-button") {
      el.lastChild.remove();
      el.setAttribute("aria-label", label);
      el.title = label;
    }
  }
  el.addEventListener("click", () => Promise.resolve().then(action).catch(report));
  return el;
}

async function api(path, payload, signal) {
  if (publicApp) return publicApp.request(path, payload, signal);
  const options = payload === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload), signal,
  };
  const response = await fetch("/api/" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "요청을 처리하지 못했습니다.");
  return data;
}

function notice(message) {
  const box = byId("toast");
  box.textContent = message;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, 4500);
}

function report(error) {
  if (error?.name !== "AbortError") notice(error?.message || "작업을 완료하지 못했습니다.");
}

function setSidebar(open) {
  byId("sidebar").classList.toggle("open", open);
  byId("scrim").hidden = !open;
  byId("open-sidebar").setAttribute("aria-expanded", String(open));
}

function sheet(title, content) {
  byId("dialog-title").textContent = title;
  modalBody.replaceChildren(content);
  if (!modal.open) modal.showModal();
}

function confirmAction(title, description, label, action) {
  const body = node("div");
  body.append(node("p", description));
  const actions = node("div", "", "form-actions");
  actions.append(button("취소", () => modal.close(), "ghost"), button(label, async () => {
    await action();
    modal.close();
  }, "ghost danger"));
  body.append(actions);
  sheet(title, body);
}

function editText(title, label, value, action, multiline = false) {
  const form = node("form");
  const field = node("label", label, "field");
  const input = node(multiline ? "textarea" : "input", "", "control");
  if (multiline) input.rows = 5;
  input.value = value;
  input.required = true;
  input.maxLength = multiline ? 2000 : 90;
  field.append(input);
  const actions = node("div", "", "form-actions");
  const submit = node("button", "저장", "primary");
  submit.type = "submit";
  actions.append(button("취소", () => modal.close(), "ghost"), submit);
  form.append(field, actions);
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (!input.value.trim()) return;
    submit.disabled = true;
    try {
      const value = input.value.trim();
      modal.close();
      await action(value);
    } catch (error) {
      report(error);
    } finally {
      submit.disabled = false;
    }
  });
  sheet(title, form);
  input.focus();
  if (!multiline) input.select();
}

function destination(id) {
  if (id) history.replaceState(null, "", "#대화/" + id);
  else history.replaceState(null, "", location.pathname);
}

async function refreshIndex() {
  const data = await api("bootstrap");
  Object.assign(state, data);
  renderSidebar();
  applyTheme();
}

function applyTheme() {
  const theme = state.preferences.theme;
  document.documentElement.dataset.theme = theme === "system" ? (systemTheme.matches ? "dark" : "light") : theme;
  byId("account-name").textContent = publicApp ? publicApp.accountLabel() : (state.preferences.name || "내 계정");
}

function renderSidebar() {
  const list = byId("chat-list");
  list.replaceChildren();
  const chats = state.chats.filter(c => !c.archived && !c.deleted);
  for (const [title, rows] of [["고정된 대화", chats.filter(c => c.pinned)], ["최근 대화", chats.filter(c => !c.pinned)]]) {
    if (!rows.length) continue;
    list.append(node("div", title, "side-label"));
    for (const item of rows) {
      const row = node("div", "", "chat-row" + (state.chat?.id === item.id ? " active" : ""));
      const open = button(item.title, () => openChat(item.id), "chat-name");
      open.title = item.title;
      if (state.chat?.id === item.id) open.setAttribute("aria-current", "true");
      row.append(open, button(item.title + " 관리", () => manageChat(item), "icon-button", "more"));
      list.append(row);
    }
  }
  for (const action of document.querySelectorAll("[data-view]")) {
    if (state.view === action.dataset.view) action.setAttribute("aria-current", "page");
    else action.removeAttribute("aria-current");
  }
}

async function openChat(id) {
  const navigation = ++state.navigation;
  const chat = await api("chat/" + encodeURIComponent(id));
  if (navigation !== state.navigation) return;
  modal.close();
  setSidebar(false);
  state.chat = chat;
  state.view = "chat";
  destination(id);
  promptBox.value = "";
  fitPrompt();
  render(true);
}

function newChat(temporary = false) {
  state.navigation += 1;
  state.view = "chat";
  state.project = null;
  state.chat = temporary ? {temporary: true, title: "임시 대화", turns: [], snapshots: [[]], step: 0} : null;
  destination(null);
  setSidebar(false);
  render();
  promptBox.value = "";
  fitPrompt();
  promptBox.focus();
}

function navigate(view, project = null) {
  state.navigation += 1;
  modal.close();
  state.view = view;
  state.project = project;
  setSidebar(false);
  render();
}

function sourceAnchor(source, page) {
  const a = node("a", "공식 원문 열기");
  try {
    const url = new URL(source.url);
    if (url.protocol !== "https:" || url.username || url.password ||
        !(url.hostname === "silla.ac.kr" || url.hostname.endsWith(".silla.ac.kr"))) return null;
    if (page && !url.hash) url.hash = "page=" + page;
    a.href = url.href;
  } catch {
    return null;
  }
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  return a;
}

function renderSources(message) {
  const numbers = message.status === "answered" ? message.citations : message.sources.map((_, i) => i + 1);
  if (!numbers.length || message.status === "insufficient") return null;
  const block = node("details", "", "sources");
  block.open = state.preferences.sources && message.status === "unavailable";
  block.append(node("summary", "공식 출처 (" + numbers.length + ")"));
  const body = node("div", "", "source-body");
  for (const n of numbers) {
    const source = message.sources[n - 1];
    if (!source) continue;
    const item = node("div", "", "source-item");
    const details = node("details");
    const page = source.page ? " · PDF " + source.page + "쪽" : "";
    details.append(node("summary", "[" + n + "] " + source.title + page));
    const excerpt = [source.published, source.text].filter(Boolean).join("\n\n");
    details.append(node("pre", excerpt, "excerpt"));
    const anchor = sourceAnchor(source, source.page);
    if (anchor) details.append(anchor);
    item.append(details);
    body.append(item);
  }
  block.append(body);
  return block;
}

function inline(target, value) {
  for (const item of value.split(/(\*\*[^*\n]+\*\*|[\x60][^\x60\n]+[\x60])/g)) {
    if (item.startsWith("**") && item.endsWith("**") && item.length > 4) target.append(node("strong", item.slice(2, -2)));
    else if (item.startsWith("\x60") && item.endsWith("\x60") && item.length > 2) target.append(node("code", item.slice(1, -1)));
    else target.append(document.createTextNode(item));
  }
}

function markdown(target, value) {
  let list = null;
  let fence = null;
  for (const line of value.split("\n")) {
    if (line.startsWith("\x60\x60\x60")) {
      if (fence) {
        target.append(fence);
        fence = null;
      } else {
        fence = node("pre");
      }
      list = null;
      continue;
    }
    if (fence) {
      fence.textContent += line + "\n";
      continue;
    }
    const item = line.match(/^\s*(?:([-+*])|(\d+)\.)\s+(.+)$/);
    if (item) {
      const tag = item[2] ? "ol" : "ul";
      if (list?.tagName.toLowerCase() !== tag) {
        list = node(tag);
        if (item[2]) list.start = Number(item[2]);
        target.append(list);
      }
      const entry = node("li");
      inline(entry, item[3]);
      list.append(entry);
    } else {
      list = null;
      if (!line.trim()) continue;
      const heading = line.match(/^#{1,6}\s+(.+)$/);
      const paragraph = node(heading ? "h3" : "p");
      inline(paragraph, heading ? heading[1] : line);
      target.append(paragraph);
    }
  }
  if (fence) target.append(fence);
}

function renderTurn(message, index, disabled) {
  const section = node("article", "", "turn");
  section.dataset.turn = message.id;
  const question = node("div", "", "question");
  question.append(node("p", message.question));
  if (!disabled && message.status !== "pending") question.append(
    button("질문 편집", () => editText("질문 편집", "질문", message.question, q => requestAnswer(q, "edit", index), true),
      "icon-button", "edit")
  );
  section.append(question);
  const body = node("div", "", "answer");
  if (message.status === "pending") {
    body.append(node("p", "답변 작성 중", "pending"));
    section.append(body);
    return section;
  }
  if (message.status === "answered") markdown(body, message.text);
  else if (message.text) body.append(node("p", message.text, message.status === "unavailable" ? "warning" : "label-muted"));
  const sources = renderSources(message);
  if (sources) body.append(sources);
  const actions = node("div", "", "turn-actions");
  actions.append(button("복사", async () => {
    await navigator.clipboard.writeText(message.text);
    notice("복사했습니다.");
  }, "text-button", "copy"));
  if (!disabled) {
    actions.append(button("재시도", () => requestAnswer(message.question, "retry", index), "text-button", "retry"));
    if (!state.chat?.temporary) actions.append(button("분기 생성", async () => {
      const branch = await api("branch", {id: state.chat.id, at: index});
      await refreshIndex();
      await openChat(branch.id);
    }, "text-button", "branch"));
    actions.append(button("이후 대화 지우기", () => {
      confirmAction("이후 대화 지우기", "이 질문부터 이어진 내용을 되돌릴 수 있는 상태로 지웁니다.", "지우기",
                    async () => { await changeTurns("remove", index); render(); });
    }, "text-button"));
  }
  body.append(actions);
  section.append(body);
  return section;
}

function visiblePending() {
  if (!state.pending) return false;
  if (!state.pending.target) return !state.chat && state.navigation === state.pending.navigation;
  return state.pending.target === state.chat || Boolean(state.chat?.id && state.pending.target?.id === state.chat.id);
}

function render(scroll = false) {
  renderSidebar();
  room.replaceChildren();
  const chatView = state.view === "chat";
  const chat = state.chat;
  const pending = chatView && visiblePending();
  const title = chatView ? (chat?.title || "새 대화") : {
    projects: "프로젝트", project: state.projects.find(item => item.id === state.project)?.title,
    archive: "보관함", trash: "휴지통",
  }[state.view];
  byId("work-name").textContent = title || "신라대학교";
  document.querySelector(".workspace").classList.toggle("workspace-empty", chatView && !pending && !chat?.turns.length && !chat?.archived && !chat?.deleted);
  byId("composer-area").hidden = !chatView || !!chat?.deleted || !!chat?.archived;
  byId("export-chat").hidden = !chatView || !chat?.turns.length;
  byId("temporary").setAttribute("aria-pressed", String(Boolean(chat?.temporary && chatView)));
  const editable = chatView && !chat?.deleted && !chat?.archived && !state.pending;
  byId("undo").disabled = !editable || !(chat?.temporary ? chat.step > 0 : chat?.undo);
  byId("redo").disabled = !editable || !(chat?.temporary ? chat.step + 1 < chat.snapshots.length : chat?.redo);
  byId("send").replaceChildren(icon(pending ? "stop" : "up"));
  byId("send").setAttribute("aria-label", pending ? "응답 중지" : "보내기");
  byId("send").type = pending ? "button" : "submit";
  byId("send").disabled = Boolean(state.pending) && !pending;
  if (!chatView) return renderCollection();
  if (chat?.archived || chat?.deleted) {
    const bar = node("div", "", "list-row");
    bar.append(node("strong", chat.deleted ? "휴지통" : "보관함"), button("복원", () =>
      manageAction(chat.id, chat.deleted ? "deleted" : "archived", false, true), "ghost"));
    room.append(bar);
  }
  const turns = chat?.turns || [];
  if (!turns.length && !pending) {
    const empty = node("section", "", "empty");
    empty.append(node("h1", chat?.temporary ? "임시 대화" : "신라대학교 자료 찾기"));
    room.append(empty);
  }
  const display = pending ? turns.slice(0, state.pending.at) : turns;
  display.forEach((turn, i) => room.append(renderTurn(turn, i, !editable)));
  if (pending) room.append(renderTurn({id: "pending", question: state.pending.question, status: "pending"}, state.pending.at, true));
  if (scroll) requestAnimationFrame(() => { const view = byId("scroll-region"); view.scrollTop = view.scrollHeight; });
}

async function changeTurns(action, index, turn, captured = state.chat) {
  if (!captured) return;
  if (captured.temporary) {
    if (action === "undo") captured.step -= 1;
    else if (action === "redo") captured.step += 1;
    else {
      captured.snapshots = captured.snapshots.slice(0, captured.step + 1);
      captured.snapshots.push(captured.turns.slice(0, index).concat(turn ? [turn] : []));
      captured.step += 1;
    }
    captured.turns = captured.snapshots[captured.step];
    return;
  }
  const updated = await api("edit", {id: captured.id, version: captured.version, action, at: index, turn});
  if (state.chat?.id === updated.id) state.chat = updated;
  await refreshIndex();
}

async function requestAnswer(question, action = "append", index) {
  if (state.pending || !question.trim()) return;
  let target = state.chat;
  const project = state.project;
  const navigation = state.navigation;
  const at = action === "append" ? (target?.turns.length || 0) : index;
  const controller = new AbortController();
  const job = { target, controller, at, question, navigation };
  state.pending = job;
  if (action === "append") {
    promptBox.value = "";
    fitPrompt();
  }
  render(true);
  try {
    const past = (target?.turns || []).slice(Math.max(0, at - 8), at).map(turn => ({
      question: turn.question.slice(0, 600),
      answer: turn.status === "answered" ? turn.text.slice(0, 600) : "",
      source_urls: turn.status === "answered"
        ? (turn.citations || []).map(n => turn.sources?.[n - 1]?.url).filter(url => url && url.length <= 360).slice(0, 3)
        : [],
    }));
    const response = await api("generate", {question, past}, controller.signal);
    if (controller.signal.aborted) return;
    if (!target) {
      const created = await api("new", {project});
      target = await api("chat/" + created.id);
      job.target = target;
      if (state.navigation === navigation) {
        state.chat = target;
        destination(target.id);
      }
    }
    if (!controller.signal.aborted) await changeTurns(action, at, response, target);
  } catch (error) {
    if (action === "append" && visiblePending() && !promptBox.value) {
      promptBox.value = question;
      fitPrompt();
    }
    report(error);
  } finally {
    if (state.pending === job) state.pending = null;
    render(true);
  }
}

async function manageAction(id, action, value, reopen = false) {
  await api("chat", {id, action, value});
  await refreshIndex();
  if (state.chat?.id === id) {
    if (action === "purge" || action === "deleted" && value || action === "archived" && value) {
      state.chat = null;
      destination(null);
    } else if (state.view === "chat" || reopen) {
      await openChat(id);
    }
  }
  render();
}

function manageChat(chat) {
  const body = node("div", "", "menu-list");
  if (chat.deleted) {
    body.append(button("대화 복원", async () => {
      await manageAction(chat.id, "deleted", false);
      modal.close();
    }, "ghost"), button("영구 삭제", () => confirmAction("대화 영구 삭제", chat.title, "영구 삭제",
                  () => manageAction(chat.id, "purge", true)), "ghost danger"));
  } else {
    const immediate = (label, action, value) => button(label, async () => {
      await manageAction(chat.id, action, value);
      modal.close();
    }, "ghost");
    body.append(button("이름 바꾸기", () => editText("대화 이름 바꾸기", "이름", chat.title,
      value => manageAction(chat.id, "rename", value)), "ghost"),
    immediate(chat.pinned ? "고정 해제" : "고정", "pinned", !chat.pinned),
    immediate(chat.archived ? "보관 해제" : "보관", "archived", !chat.archived),
    button("프로젝트로 이동", () => moveChat(chat), "ghost"),
    button("내보내기", async () => saveChat(await api("chat/" + chat.id)), "ghost"),
    button("링크 복사", async () => {
      await navigator.clipboard.writeText(location.origin + "/#대화/" + chat.id);
      notice("이 컴퓨터에서 열 수 있는 링크를 복사했습니다.");
    }, "ghost"),
    immediate("휴지통으로 이동", "deleted", true));
  }
  sheet(chat.title, body);
}

function moveChat(chat) {
  const body = node("div", "", "menu-list");
  for (const item of [{id: null, title: "일반 대화"}, ...state.projects]) {
    body.append(button(item.title, async () => {
      await manageAction(chat.id, "project", item.id);
      modal.close();
    }, "ghost"));
  }
  sheet("프로젝트로 이동", body);
}

function chatRow(item) {
  const row = node("div", "", "list-row");
  const name = button(item.title, () => openChat(item.id), "list-label");
  const actions = node("div", "", "list-actions");
  actions.append(button(item.title + " 관리", () => manageChat(item), "icon-button", "more"));
  row.append(name, actions);
  return row;
}

function archiveTabs() {
  const tabs = node("div", "", "page-tabs");
  for (const [key, name] of [["archive", "보관함"], ["trash", "휴지통"]]) {
    const tab = button(name, () => navigate(key), "");
    tab.setAttribute("aria-selected", String(state.view === key));
    tabs.append(tab);
  }
  return tabs;
}

function renderCollection() {
  const heading = node("header", "", "view-heading");
  if (state.view === "projects") {
    heading.append(node("h1", "프로젝트"), button("새 프로젝트", () => editText("새 프로젝트", "프로젝트 이름", "", async title => {
      const result = await api("project", {action: "create", title});
      await refreshIndex();
      navigate("project", result.id);
    }), "primary"));
    room.append(heading);
    for (const project of state.projects) {
      const row = node("div", "", "list-row");
      row.append(button(project.title, () => navigate("project", project.id), "list-label", "folder"));
      room.append(row);
    }
    if (!state.projects.length) room.append(node("p", "프로젝트가 없습니다.", "label-muted"));
    return;
  }
  if (state.view === "project") {
    const project = state.projects.find(x => x.id === state.project);
    if (!project) return navigate("projects");
    const buttons = node("div", "", "actions-inline");
    buttons.append(button("이름 바꾸기", () => editText("프로젝트 이름 바꾸기", "이름", project.title, async title => {
      await api("project", {action: "rename", id: project.id, title});
      await refreshIndex();
      render();
    }), "ghost"), button("삭제", () => confirmAction("프로젝트 삭제", "프로젝트의 대화는 일반 목록으로 이동합니다.", "삭제", async () => {
      await api("project", {action: "remove", id: project.id});
      await refreshIndex();
      navigate("projects");
    }), "ghost danger"), button("새 대화", async () => {
      const chat = await api("new", {project: project.id});
      await refreshIndex();
      await openChat(chat.id);
      promptBox.focus();
    }, "primary"));
    heading.append(node("h1", project.title), buttons);
    room.append(heading);
    const chats = state.chats.filter(c => c.project === project.id && !c.archived && !c.deleted);
    room.append(...chats.map(chatRow));
    if (!chats.length) room.append(node("p", "프로젝트 대화가 없습니다.", "label-muted"));
    return;
  }
  const trash = state.view === "trash";
  heading.append(node("h1", trash ? "휴지통" : "보관함"));
  room.append(heading, archiveTabs());
  const chats = state.chats.filter(c => trash ? c.deleted : c.archived && !c.deleted);
  room.append(...chats.map(chatRow));
  if (!chats.length) room.append(node("p", trash ? "삭제된 대화가 없습니다." : "보관된 대화가 없습니다.", "label-muted"));
}

function openSearch() {
  const body = node("div");
  const input = node("input", "", "control");
  input.placeholder = "제목 또는 대화 내용";
  input.setAttribute("aria-label", "대화 검색어");
  const results = node("div", "", "search-results");
  let serial = 0;
  const update = async () => {
    const sequence = ++serial;
    const value = input.value.trim();
    const data = value ? await api("search?q=" + encodeURIComponent(value)) : {chats: state.chats};
    if (sequence !== serial) return;
    const chats = data.chats.filter(c => !c.deleted);
    results.replaceChildren(...chats.map(chatRow));
    if (!chats.length) results.append(node("p", "일치하는 대화가 없습니다.", "label-muted"));
  };
  let timer;
  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => update().catch(report), 140);
  });
  body.append(input, results);
  sheet("대화 검색", body);
  update().catch(report);
  input.focus();
}

function download(filename, body, type = "text/plain") {
  const href = URL.createObjectURL(new Blob([body], {type}));
  const link = document.createElement("a");
  link.href = href;
  link.download = filename.replace(/[\\/:*?"<>|]/g, "_");
  link.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

function saveChat(chat) {
  const lines = chat.turns.map(turn => {
    const links = turn.citations.map(n => turn.sources[n-1]?.url).filter(Boolean);
    return "## 질문\n" + turn.question + "\n\n## 답변\n" + turn.text + (links.length ? "\n\n" + links.join("\n") : "");
  });
  download((chat.title || "신라대 대화") + ".md", "# " + chat.title + "\n\n" + lines.join("\n\n"));
}

function choice(form, label, key, choices) {
  const field = node("label", label, "field");
  const select = node("select", "", "control");
  select.name = key;
  for (const [value, name] of choices) {
    const option = node("option", name);
    option.value = value;
    select.append(option);
  }
  select.value = state.preferences[key];
  field.append(select);
  form.append(field);
}

function switchField(form, label, key) {
  const field = node("label", "", "check-field");
  const input = node("input");
  input.type = "checkbox";
  input.name = key;
  input.checked = state.preferences[key];
  field.append(input, document.createTextNode(label));
  form.append(field);
}

function settingText(form, label, key, multiline) {
  const field = node("label", label, "field");
  const input = node(multiline ? "textarea" : "input", "", "control");
  input.name = key;
  input.value = state.preferences[key];
  input.maxLength = multiline ? 1500 : 40;
  if (multiline) input.rows = 4;
  field.append(input);
  form.append(field);
}

const settingsTabs = {
  general: "일반", personal: "개인 설정", data: "데이터 관리", network: "서버 연결", account: "계정", plan: "요금제",
};

function openSettings(tab = "general") {
  const layout = node("div", "", "settings-layout");
  const nav = node("nav", "", "settings-nav");
  nav.setAttribute("aria-label", "설정 항목");
  for (const [key, label] of Object.entries(settingsTabs)) {
    if (publicApp && ["network", "account", "plan"].includes(key)) continue;
    const item = button(label, () => openSettings(key));
    if (key === tab) item.setAttribute("aria-current", "page");
    nav.append(item);
  }
  const panel = node("section", "", "settings-panel");
  panel.append(node("h3", settingsTabs[tab]));
  if (tab === "plan") {
    const plans = node("ul", "", "plan-list");
    for (const level of ["Plus", "Pro", "Max"]) {
      const row = node("li", "", "plan-row");
      row.append(node("span", level));
      if (level === "Max") row.append(node("strong", "구독 중"));
      plans.append(row);
    }
    panel.append(plans);
  } else if (tab === "data") {
    const items = node("div", "", "menu-list");
    items.append(button("보관된 대화 보기", () => navigate("archive"), "ghost"),
      button("휴지통 보기", () => navigate("trash"), "ghost"),
      button("전체 데이터 내보내기", async () =>
        download("silla-chat.json", JSON.stringify(await api("export"), null, 2), "application/json"), "ghost"),
      button("전체 대화 보관", () => bulkAction("archive", "모든 대화를 보관함으로 이동합니다."), "ghost"),
      button("전체 대화 휴지통으로 이동", () => bulkAction("trash", "휴지통에서 대화를 복원할 수 있습니다."), "ghost danger"));
    panel.append(items);
  } else {
    const form = node("form");
    if (tab === "general") {
      choice(form, "화면 모드", "theme", [["system", "시스템"], ["light", "밝게"], ["dark", "어둡게"]]);
      switchField(form, "Enter로 보내기", "enter");
      switchField(form, "답변 오류 시 검색된 출처 펼치기", "sources");
    } else if (tab === "personal") {
      if (!publicApp) {
        choice(form, "답변 길이", "style", [["default", "기본"], ["brief", "간결하게"], ["detailed", "자세하게"]]);
        settingText(form, "답변 문체 요청", "instructions", true);
      }
      switchField(form, "최근 질문을 이어서 이해하기", "context");
    } else if (tab === "network") {
      form.append(node("p", state.model, "label-muted"));
      choice(form, "접속 경로", "network", [["default", "BAT 설정 사용"], ["on", "교내"], ["off", "교외"]]);
      choice(form, "동작", "mode", [["answer", "학교 Qwen으로 답변"], ["search", "자료 검색"]]);
      form.append(button("학교 API 연결 확인", async () => {
        const data = await api("connection");
        notice(data.message);
      }, "ghost"));
    } else {
      settingText(form, "표시 이름", "name", false);
      form.append(button("구독 보기", () => openSettings("plan"), "ghost"));
    }
    const actions = node("div", "", "form-actions");
    const submit = node("button", "설정 저장", "primary");
    submit.type = "submit";
    actions.append(submit);
    form.append(actions);
    form.addEventListener("submit", async event => {
      event.preventDefault();
      submit.disabled = true;
      try {
        const values = {...state.preferences};
        for (const field of form.querySelectorAll("[name]")) {
          values[field.name] = field.type === "checkbox" ? field.checked : field.value;
        }
        state.preferences = await api("settings", values);
        applyTheme();
        render();
        notice("설정을 저장했습니다.");
      } catch (error) {
        report(error);
      } finally {
        submit.disabled = false;
      }
    });
    panel.append(form);
  }
  layout.append(nav, panel);
  sheet("설정", layout);
}

function bulkAction(action, description) {
  const archive = action === "archive";
  confirmAction(archive ? "전체 대화 보관" : "전체 대화 휴지통으로 이동", description, archive ? "보관" : "이동", async () => {
    await api("collect", {action});
    state.chat = null;
    destination(null);
    await refreshIndex();
    navigate(archive ? "archive" : "trash");
  });
}

function fitPrompt() {
  promptBox.style.height = "38px";
  promptBox.style.height = Math.min(150, Math.max(38, promptBox.scrollHeight)) + "px";
}

byId("composer").addEventListener("submit", event => {
  event.preventDefault();
  requestAnswer(promptBox.value).catch(report);
});
byId("send").addEventListener("click", () => {
  if (visiblePending()) state.pending.controller.abort();
});
promptBox.addEventListener("input", fitPrompt);
promptBox.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229 && state.preferences.enter) {
    event.preventDefault();
    if (!state.pending && promptBox.value.trim()) byId("composer").requestSubmit();
  }
});
byId("new-chat").onclick = () => newChat();
byId("temporary").onclick = () => newChat(!state.chat?.temporary);
byId("open-sidebar").onclick = () => setSidebar(true);
byId("close-sidebar").onclick = byId("scrim").onclick = () => setSidebar(false);
byId("collapse-sidebar").onclick = () => {
  document.body.classList.add("sidebar-collapsed");
  byId("expand-sidebar").hidden = false;
  byId("expand-sidebar").focus();
};
byId("expand-sidebar").onclick = () => {
  document.body.classList.remove("sidebar-collapsed");
  byId("expand-sidebar").hidden = true;
  byId("collapse-sidebar").focus();
};
byId("open-search").onclick = openSearch;
byId("open-settings").onclick = () => openSettings();
byId("open-plan").onclick = () => publicApp ? publicApp.openAccount() : openSettings("plan");
byId("close-dialog").onclick = () => modal.close();
byId("export-chat").onclick = () => { if (state.chat) saveChat(state.chat); };
byId("undo").onclick = () => changeTurns("undo").then(() => render()).catch(report);
byId("redo").onclick = () => changeTurns("redo").then(() => render()).catch(report);
modal.addEventListener("click", event => { if (event.target === modal) modal.close(); });
document.querySelectorAll("[data-view]").forEach(item => {
  item.onclick = () => navigate(item.dataset.view);
});
document.addEventListener("keydown", event => {
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    openSearch();
  }
});
systemTheme.addEventListener("change", applyTheme);

async function start() {
  if (publicApp) await publicApp.start();
  await refreshIndex();
  const shared = decodeURIComponent(location.hash).match(/^#대화\/([a-z0-9]+)$/);
  if (shared) {
    try {
      await openChat(shared[1]);
      return;
    } catch (error) {
      report(error);
      destination(null);
    }
  }
  render();
}

start().catch(report);
