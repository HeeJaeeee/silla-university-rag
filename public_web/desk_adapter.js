/* Public transport for the shared Silla desk. The server remains the authority for
   authentication and question allowance. History stays in the current browser. */
globalThis.SillaPublic = (() => {
  "use strict";

  const defaults = {theme: "system", name: "", enter: true, sources: true, context: true};
  let account;
  let guestLimit;
  let remaining;
  let fingerprint;

  async function remote(path, payload, signal) {
    const options = {credentials: "same-origin", cache: "no-store", redirect: "error", signal};
    if (payload !== undefined) {
      options.method = "POST";
      options.headers = {"Content-Type": "application/json"};
      options.body = JSON.stringify(payload);
    }
    const response = await fetch("/api/" + path, options);
    const data = await response.json();
    if (!response.ok) {
      const error = new Error(data.error || "요청을 처리하지 못했습니다.");
      error.code = data.code;
      error.remaining = data.remaining;
      throw error;
    }
    return data;
  }

  function identify() {
    if (!fingerprint) {
      fingerprint = import("/fingerprint.js")
        .then(module => module.load({monitoring: false}))
        .then(agent => agent.get())
        .then(result => {
          if (!/^[a-f0-9]{32}$/.test(result.visitorId)) throw new Error("Invalid visitor ID");
          return result.visitorId;
        })
        .catch(() => {
          fingerprint = undefined;
          throw new Error("브라우저를 확인할 수 없습니다. 다시 시도하거나 로그인해 주세요.");
        });
    }
    return fingerprint;
  }

  function updateQuota() {
    const quota = document.querySelector("#open-plan .plan-level");
    if (account) quota.textContent = "";
    else quota.textContent = remaining == null ? "최대 " + guestLimit + "회" : remaining + "회 남음";
  }

  function accountLabel() {
    return account?.username || "로그인 · 가입 신청";
  }

  function authForm(signup) {
    const form = node("form");
    const username = node("input", "", "control");
    username.name = "username";
    username.required = true;
    username.autocomplete = "username";
    username.minLength = 3;
    username.maxLength = 32;
    username.pattern = "[a-zA-Z0-9._\\-]{3,32}";
    const password = node("input", "", "control");
    password.type = "password";
    password.name = "password";
    password.required = true;
    password.maxLength = 128;
    password.autocomplete = signup ? "new-password" : "current-password";
    if (signup) password.minLength = 12;
    const nameLabel = node("label", "아이디", "field");
    const passLabel = node("label", "비밀번호", "field");
    nameLabel.append(username);
    passLabel.append(password);
    const status = node("p", "", "label-muted");
    status.setAttribute("role", "status");
    const actions = node("div", "", "form-actions");
    const submit = node("button", signup ? "가입 신청" : "로그인", "primary");
    submit.type = "submit";
    actions.append(button(signup ? "로그인으로 이동" : "가입 신청", () => authForm(!signup), "ghost"), submit);
    form.append(nameLabel, passLabel);
    if (signup) form.append(node("p", "관리자 승인 후 로그인할 수 있습니다.", "label-muted"));
    form.append(status, actions);
    form.addEventListener("submit", async event => {
      event.preventDefault();
      submit.disabled = true;
      try {
        const result = await remote(signup ? "signup" : "login", {username: username.value, password: password.value});
        password.value = "";
        if (signup) {
          form.replaceChildren(node("p", result.message), button("로그인", () => authForm(false), "primary"));
        } else {
          location.replace("/");
        }
      } catch (error) {
        status.textContent = error.message;
      } finally {
        submit.disabled = false;
      }
    });
    sheet(signup ? "가입 신청" : "로그인", form);
    username.focus();
  }

  function openAccount() {
    if (!account) {
      authForm(false);
      return;
    }
    const panel = node("div", "", "menu-list");
    panel.append(node("p", account.username));
    panel.append(button("로그아웃", async () => {
      await remote("logout", {});
      location.replace("/");
    }, "ghost"));
    sheet("계정", panel);
  }

  async function ensureSession() {
    const session = await remote("session");
    if (session.account?.id !== account?.id) {
      location.replace("/");
      throw new Error("로그인 계정이 변경되었습니다.");
    }
  }

  async function start() {
    const session = await remote("session");
    account = session.account;
    guestLimit = session.guestLimit;
    remaining = null;
    document.getElementById("prompt").maxLength = 1000;
    updateQuota();
    window.addEventListener("focus", () => ensureSession().catch(() => {}));
  }

  function workspace() {
    const storage = account ? localStorage : sessionStorage;
    const key = "silla-desk:" + (account?.id || "guest");
    const saved = storage.getItem(key);
    return {
      value: saved ? JSON.parse(saved) : {chats: [], projects: [], preferences: {...defaults}},
      save(value) { storage.setItem(key, JSON.stringify(value)); },
    };
  }

  function view(chat) {
    const {events, cursor, ...data} = chat;
    return {...data, undo: cursor > 0, redo: cursor < events.length};
  }

  function index(data, query = "") {
    const chats = data.chats.filter(chat => !query || (!chat.deleted &&
      [chat.title, ...chat.turns.flatMap(turn => [turn.question, turn.text])]
        .some(text => text.toLowerCase().includes(query.toLowerCase()))));
    chats.sort((left, right) => Number(right.pinned) - Number(left.pinned) || right.touched - left.touched);
    return {chats: chats.map(({id, title, pinned, archived, deleted, project}) => ({id, title, pinned, archived, deleted, project})),
            projects: [...data.projects].sort((a, b) => a.title.localeCompare(b.title, "ko"))};
  }

  function lookup(data, id) {
    const chat = data.chats.find(item => item.id === id);
    if (!chat) throw new Error("대화를 찾을 수 없습니다.");
    return chat;
  }

  function id() {
    return crypto.randomUUID().replaceAll("-", "");
  }

  function create(data, project = null, title = "새 대화", turns = []) {
    const chat = {id: id(), title, turns, version: 0, events: [], cursor: 0, touched: Date.now(),
                  pinned: false, archived: false, deleted: false, project};
    data.chats.push(chat);
    return {id: chat.id};
  }

  function edit(chat, request) {
    const {action, at, turn, version} = request;
    if (chat.deleted || chat.archived || chat.version !== version) {
      throw new Error("다른 창에서 대화가 바뀌었습니다. 대화를 다시 열어 주세요.");
    }
    if (action === "undo" || action === "redo") {
      const undo = action === "undo";
      const event = chat.events[undo ? chat.cursor - 1 : chat.cursor];
      if (!event) return view(chat);
      chat.turns = chat.turns.slice(0, event.at).concat(undo ? event.before : event.after);
      chat.cursor += undo ? -1 : 1;
    } else {
      const offset = action === "append" ? chat.turns.length : at;
      if (!Number.isInteger(offset) || offset < 0 || offset > chat.turns.length ||
          (action !== "append" && offset === chat.turns.length)) throw new Error("변경할 질문을 확인해 주세요.");
      const after = action === "remove" ? [] : [turn];
      chat.events.splice(chat.cursor, chat.events.length, {at: offset, before: chat.turns.slice(offset), after});
      chat.cursor += 1;
      chat.turns = chat.turns.slice(0, offset).concat(after);
    }
    if (chat.title === "새 대화" && chat.turns.length) chat.title = chat.turns[0].question.slice(0, 48);
    chat.version += 1;
    chat.touched = Date.now();
    return view(chat);
  }

  async function generate(payload, signal) {
    try {
      const visitorId = account ? undefined : await identify();
      const history = workspace().value.preferences.context ? payload.past.map((turn, index, turns) => ({
        question: turn.question,
        answer: turn.answer.slice(0, index >= turns.length - 3 ? 600 : 450),
        source_urls: [...new Set(turn.source_urls || [])],
      })) : [];
      const request = {question: payload.question, history, visitorId, expectedAccount: account?.id ?? null};
      const encoder = new TextEncoder();
      // The server caps the UTF-8 request body at 16 KiB.
      for (const field of ["answer", "source_urls", "question"]) {
        for (const turn of history) {
          if (encoder.encode(JSON.stringify(request)).length <= 16384) break;
          if (field === "answer") turn.answer = turn.answer.slice(0, 120);
          if (field === "source_urls") turn.source_urls = [];
          if (field === "question") turn.question = turn.question.slice(0, 140);
        }
      }
      const data = await remote("ask", request, signal);
      remaining = data.remaining;
      updateQuota();
      return {id: id(), question: payload.question, ...data};
    } catch (error) {
      if (error.remaining !== undefined) {
        remaining = error.remaining;
        updateQuota();
      }
      if (error.code === "session_expired") location.replace("/");
      throw error;
    }
  }

  async function request(path, payload, signal) {
    if (path === "generate") return generate(payload, signal);
    const storage = workspace();
    const data = storage.value;
    const {preferences, projects} = data;
    if (path === "bootstrap") return {...index(data), preferences};
    if (path.startsWith("search?")) return index(data, new URLSearchParams(path.split("?")[1]).get("q") || "");
    if (path.startsWith("chat/")) return view(lookup(data, decodeURIComponent(path.slice(5))));
    if (path === "export") return {...data, chats: data.chats.map(view),
                                  revisions: data.chats.flatMap(chat => chat.events.map(event => ({chat: chat.id, ...event})))};

    let result = {ok: true};
    if (path === "new") {
      result = create(data, payload.project || null);
    } else if (path === "branch") {
      const chat = lookup(data, payload.id);
      result = create(data, chat.project, chat.title.slice(0, 70) + " · 분기", chat.turns.slice(0, payload.at + 1));
    } else if (path === "edit") {
      result = edit(lookup(data, payload.id), payload);
    } else if (path === "chat") {
      const chat = lookup(data, payload.id);
      const {action, value} = payload;
      if (action === "rename") chat.title = value.trim().slice(0, 90);
      else if (["pinned", "archived", "deleted", "project"].includes(action)) chat[action] = value;
      else if (action === "purge" && chat.deleted) data.chats = data.chats.filter(item => item.id !== chat.id);
    } else if (path === "settings") {
      data.preferences = {...preferences, ...payload};
      result = data.preferences;
    } else if (path === "collect") {
      const key = payload.action === "archive" ? "archived" : "deleted";
      for (const chat of data.chats) if (!chat.deleted) chat[key] = true;
    } else if (path === "project") {
      const {action, title} = payload;
      if (action === "create") {
        result = {id: id()};
        projects.push({id: result.id, title: title.trim().slice(0, 80)});
      } else {
        const project = projects.find(item => item.id === payload.id);
        if (!project) throw new Error("프로젝트를 찾을 수 없습니다.");
        if (action === "rename") project.title = title.trim().slice(0, 80);
        else if (action === "remove") {
          data.projects = projects.filter(item => item.id !== payload.id);
          for (const chat of data.chats) if (chat.project === payload.id) chat.project = null;
        }
      }
    } else {
      throw new Error("이 주소를 열 수 없습니다.");
    }
    try {
      storage.save(data);
    } catch {
      throw new Error("브라우저 저장 공간이 부족합니다. 대화를 내보내거나 정리해 주세요.");
    }
    return result;
  }

  return {start, request, accountLabel, openAccount};
})();
