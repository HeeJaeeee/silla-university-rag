const get = id => document.getElementById(id);
const question = get("question");
const thread = get("thread");
const authDialog = get("auth-dialog");
const username = get("username");
const password = get("password");
const state = {
  account: null,
  ready: false,
  busy: false,
  guestLimit: 5,
  guestRemaining: null,
  recentTurns: [],
};
let fingerprint;
let authMode = "login";

function element(tag, content, className) {
  const item = document.createElement(tag);
  if (content !== undefined) item.textContent = content;
  if (className) item.className = className;
  return item;
}

function showStatus(id, message = "", error = false) {
  const target = get(id);
  target.textContent = message;
  target.classList.toggle("error", error);
  target.hidden = !message;
}

async function api(path, payload) {
  const options = {credentials: "same-origin", cache: "no-store", redirect: "error"};
  if (payload !== undefined) {
    options.method = "POST";
    options.headers = {"Content-Type": "application/json"};
    options.body = JSON.stringify(payload);
  }
  let response, data;
  try {
    response = await fetch("/api/" + path, options);
    data = await response.json();
  } catch {
    throw new Error("서버에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.");
  }
  if (!response.ok) {
    const error = new Error(data.error || "요청을 처리하지 못했습니다.");
    error.status = response.status;
    error.code = data.code;
    error.remaining = data.remaining;
    throw error;
  }
  return data;
}

function updateControls() {
  const {account, guestLimit, guestRemaining, ready, busy} = state;
  const isGuest = !account;
  get("guest-actions").hidden = !ready || !isGuest;
  get("member-actions").hidden = !ready || isGuest;
  get("account-name").textContent = account?.username ?? "";
  get("account-name").title = account?.username ?? "";
  get("quota").hidden = !ready || !isGuest;
  get("guest-notice").hidden = !ready || !isGuest;
  get("quota").textContent = guestRemaining === null
    ? "비회원 질문은 " + guestLimit + "회까지 가능합니다."
    : "비회원 남은 질문 " + guestRemaining + "회";
  get("send").disabled = !ready || busy || (isGuest && guestRemaining === 0);
  for (const id of ["login", "signup", "logout"]) get(id).disabled = busy;
}

function useSession(data) {
  if (state.account?.id !== data.account?.id) {
    thread.replaceChildren();
    state.recentTurns = [];
  }
  state.account = data.account;
  state.guestLimit = data.guestLimit;
  state.ready = true;
  updateControls();
}

function visitorId() {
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

function officialSourceLink(source) {
  try {
    const url = new URL(source.url);
    const official = url.hostname === "silla.ac.kr" || url.hostname.endsWith(".silla.ac.kr");
    if (url.protocol !== "https:" || !official || url.username || url.password || url.port) return null;
    if (source.page && !url.hash) url.hash = "page=" + source.page;
    const link = element("a", "공식 원문 열기");
    link.href = url.href;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  } catch {
    return null;
  }
}

function answerSources(result) {
  const chunks = result.sources ?? [];
  const numbers = result.status === "answered"
    ? result.citations.filter(number => chunks[number - 1])
    : chunks.map((_, index) => index + 1);
  if (!numbers.length) return null;

  const sources = element("details", undefined, "sources");
  const label = result.status === "answered" ? "답변 출처" : "검색된 공식 자료";
  sources.append(element("summary", label + " (" + numbers.length + ")"));
  sources.open = result.status === "unavailable";
  for (const number of numbers) {
    const source = chunks[number - 1];
    const row = element("details", undefined, "source");
    const page = source.page ? " · PDF " + source.page + "쪽" : "";
    row.append(element("summary", "[" + number + "] " + source.title + page));
    const metadata = [
      source.department !== "신라대학교" ? source.department : null,
      source.academic_year ? "적용 학번 " + source.academic_year : null,
      source.published,
    ].filter(Boolean).join(" · ");
    if (metadata) row.append(element("p", metadata, "source-meta"));
    row.append(element("p", source.text));
    const link = officialSourceLink(source);
    if (link) row.append(link);
    sources.append(row);
  }
  return sources;
}

async function submitQuestion(event) {
  event.preventDefault();
  const value = question.value.trim();
  if (!value || get("send").disabled) return;
  state.busy = true;
  updateControls();
  showStatus("question-status", "공식 자료를 찾는 중입니다.");
  try {
    const payload = {question: value};
    if (!state.account) payload.visitorId = await visitorId();
    if (state.recentTurns.length) payload.history = state.recentTurns.map((turn, index, turns) => ({
      question: turn.question,
      answer: turn.answer.slice(0, index >= turns.length - 3 ? 600 : 120),
      source_urls: turn.source_urls || [],
    }));
    const result = await api("ask", payload);
    state.recentTurns = [...state.recentTurns, {
      question: value.slice(0, 140),
      answer: result.status === "answered" ? result.text.slice(0, 600) : "",
      source_urls: result.status === "answered"
        ? (result.citations || []).map(n => result.sources?.[n - 1]?.url).filter(url => url && url.length <= 360).slice(0, 3)
        : [],
    }].slice(-8);
    if (Number.isInteger(result.remaining)) state.guestRemaining = result.remaining;
    const turn = element("article", undefined, "turn");
    turn.append(element("p", value, "prompt"), element("p", result.text, "answer"));
    const sources = answerSources(result);
    if (sources) turn.append(sources);
    thread.append(turn);
    if (question.value.trim() === value) question.value = "";
    turn.scrollIntoView({block: "nearest"});
    showStatus("question-status");
  } catch (error) {
    if (Number.isInteger(error.remaining)) state.guestRemaining = error.remaining;
    if (state.account && (error.status === 401 || error.status === 403 || error.code === "fingerprint_required")) {
      try { useSession(await api("session")); } catch {}
    }
    showStatus("question-status", error.message, true);
  } finally {
    state.busy = false;
    updateControls();
  }
}

function openAuth(mode) {
  authMode = mode;
  const signup = mode === "signup";
  const label = signup ? "가입 신청" : "로그인";
  get("auth-title").textContent = label;
  get("auth-submit").textContent = label;
  get("auth-switch").textContent = signup ? "로그인으로 이동" : "가입 신청으로 이동";
  get("username-hint").hidden = !signup;
  get("password-hint").hidden = !signup;
  get("approval-notice").hidden = !signup;
  password.minLength = signup ? 12 : 0;
  password.autocomplete = signup ? "new-password" : "current-password";
  password.value = "";
  showStatus("auth-status");
  if (!authDialog.open) authDialog.showModal();
  username.focus();
}

async function submitAuth(event) {
  event.preventDefault();
  const submit = get("auth-submit");
  if (submit.disabled) return;
  submit.disabled = true;
  get("auth-switch").disabled = true;
  get("auth-close").disabled = true;
  showStatus("auth-status");
  try {
    const response = await api(authMode, {username: username.value, password: password.value});
    if (response.status === "pending") {
      openAuth("login");
      showStatus("auth-status", response.message);
      return;
    }
    useSession(response);
    authDialog.close();
    get("auth-form").reset();
    showStatus("question-status");
  } catch (error) {
    showStatus("auth-status", error.message, true);
  } finally {
    submit.disabled = false;
    get("auth-switch").disabled = false;
    get("auth-close").disabled = false;
  }
}

async function logout() {
  state.busy = true;
  updateControls();
  try {
    useSession(await api("logout", {}));
    question.value = "";
    showStatus("question-status");
    if (fingerprint) {
      const result = await api("quota", {visitorId: await fingerprint});
      state.guestRemaining = result.remaining;
    }
  } catch (error) {
    showStatus("question-status", error.message, true);
  } finally {
    state.busy = false;
    updateControls();
  }
}

get("question-form").addEventListener("submit", submitQuestion);
get("login").addEventListener("click", () => openAuth("login"));
get("signup").addEventListener("click", () => openAuth("signup"));
get("auth-switch").addEventListener("click", () => openAuth(authMode === "signup" ? "login" : "signup"));
get("auth-close").addEventListener("click", () => authDialog.close());
authDialog.addEventListener("close", () => { password.value = ""; });
authDialog.addEventListener("cancel", event => {
  if (get("auth-submit").disabled) event.preventDefault();
});
get("auth-form").addEventListener("submit", submitAuth);
get("logout").addEventListener("click", logout);

api("session").then(useSession).catch(error => showStatus("question-status", error.message, true));
