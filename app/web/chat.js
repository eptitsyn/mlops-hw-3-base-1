const byId = (id) => document.getElementById(id);
const login = byId("login");
const composer = byId("composer");
const messages = byId("messages");
const status = byId("status");
const question = byId("question");
const memory = byId("memory");
let token = "";
let conversation = crypto.randomUUID();
let active = null;
let session = null;
let openingChat = false;

async function request(path, { body, method = "GET", signal, credential = token } = {}) {
  const headers = { Authorization: "Bearer " + credential };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const response = await fetch(path, { method, headers, body: JSON.stringify(body), signal });
  if (!response.ok) {
    const details = {
      401: "Your access token was rejected.",
      403: "Your account cannot perform this action.",
      404: "This item is unavailable.",
      409: "This request conflicts with an active request or a newer proposal.",
    };
    throw new Error(details[response.status] || `Request failed (HTTP ${response.status}).`);
  }
  return response;
}

function append(parent, tag, content, className) {
  const element = document.createElement(tag);
  element.textContent = content;
  if (className) element.className = className;
  parent.append(element);
  return element;
}

function scrollToLatest() {
  messages.scrollTop = messages.scrollHeight;
}

function updateChatControls() {
  const busy = Boolean(active) || openingChat;
  byId("send").disabled = busy;
  byId("new").disabled = busy;
  byId("stop").hidden = !active;
  for (const button of byId("chats").querySelectorAll("button")) {
    const current = button.dataset.conversation === conversation;
    button.setAttribute("aria-current", String(current));
    button.disabled = busy || current;
  }
}

function newConversation() {
  conversation = crypto.randomUUID();
  messages.replaceChildren();
  question.value = "";
  status.textContent = "Start a new conversation.";
  updateChatControls();
}

function addMessage(role, text) {
  const card = append(messages, "article", "", role === "You" ? "message user" : "message");
  append(card, "strong", role);
  append(card, "p", text);
  return card;
}

async function openConversation(id) {
  if (active || openingChat || !session) return;
  const currentSession = session;
  openingChat = true;
  updateChatControls();
  status.textContent = "Loading conversation…";
  try {
    const response = await request("/v1/conversations/history?" + new URLSearchParams({ conversation: id }), {
      signal: currentSession.signal,
    });
    const { turns, proposal } = await response.json();
    if (session !== currentSession) return;
    conversation = id;
    messages.replaceChildren();
    question.value = "";
    for (const turn of turns) {
      addMessage("You", turn.question);
      if (turn.answer) addMessage("NimbusDesk", turn.answer);
      else append(messages, "p", turn.status === "running" ? "Reply in progress." : "No completed reply.", "notice");
    }
    if (proposal) showProposal(append(messages, "article", "", "message"), proposal);
    status.textContent = "Conversation loaded.";
    scrollToLatest();
  } catch (error) {
    if (session === currentSession) status.textContent = error.message;
  } finally {
    if (session === currentSession) {
      openingChat = false;
      updateChatControls();
      question.focus();
    }
  }
}

async function refreshChats() {
  const currentSession = session;
  const feedback = byId("chats-status");
  try {
    const response = await request("/v1/conversations", { signal: currentSession.signal });
    const chats = await response.json();
    if (session !== currentSession) return;
    const list = byId("chats");
    list.replaceChildren();
    feedback.textContent = chats.length ? "" : "No conversations yet.";
    for (const chat of chats) {
      const row = append(list, "li", "");
      const button = append(row, "button", chat.title, "chat-link quiet");
      button.type = "button";
      button.title = chat.title;
      button.dataset.conversation = chat.conversation;
      button.addEventListener("click", () => openConversation(chat.conversation));
    }
    updateChatControls();
  } catch (error) {
    if (session === currentSession) feedback.textContent = error.message;
  }
}

async function refreshFacts() {
  const currentSession = session;
  const feedback = byId("memory-list-status");
  try {
    const response = await request("/v1/memory", { signal: currentSession.signal });
    const facts = await response.json();
    if (session !== currentSession) return;
    const list = byId("facts");
    list.replaceChildren();
    feedback.textContent = facts.length ? "" : "No saved facts.";
    for (const fact of facts) {
      const row = append(list, "li", "", "fact");
      append(row, "strong", fact.name);
      append(row, "p", fact.value);
      const button = append(row, "button", "Delete", "quiet");
      button.type = "button";
      button.setAttribute("aria-label", `Delete fact ${fact.name}`);
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await request("/v1/memory/" + encodeURIComponent(fact.name), {
            method: "DELETE", signal: currentSession.signal,
          });
          if (session !== currentSession) return;
          row.remove();
          byId("memory-status").textContent = "Fact deleted.";
          await refreshFacts();
        } catch (error) {
          if (session === currentSession) {
            button.disabled = false;
            byId("memory-status").textContent = error.message;
          }
        }
      });
    }
  } catch (error) {
    if (session === currentSession) feedback.textContent = error.message;
  }
}

login.addEventListener("submit", async (event) => {
  event.preventDefault();
  const field = byId("token");
  const button = login.querySelector("button");
  const feedback = byId("login-status");
  button.disabled = true;
  feedback.textContent = "Signing in…";
  try {
    const credential = field.value.trim();
    const response = await request("/v1/me", { credential });
    const profile = await response.json();
    token = credential;
    session = new AbortController();
    field.value = "";
    byId("identity").textContent = `${profile.user_id} · ${profile.tenant_id} · ${profile.role}`;
    login.hidden = true;
    byId("identity").hidden = false;
    byId("account-controls").hidden = false;
    composer.hidden = false;
    newConversation();
    question.focus();
    feedback.textContent = "";
    void refreshChats();
    if (byId("memory-panel").open) void refreshFacts();
  } catch (error) {
    feedback.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

byId("new").addEventListener("click", () => {
  newConversation();
  question.focus();
});

byId("logout").addEventListener("click", () => {
  active?.abort();
  active = null;
  session?.abort();
  session = null;
  openingChat = false;
  token = "";
  newConversation();
  byId("chats").replaceChildren();
  byId("chats-status").textContent = "";
  byId("facts").replaceChildren();
  byId("memory-list-status").textContent = "";
  byId("memory-panel").open = false;
  memory.reset();
  byId("memory-status").textContent = "";
  status.textContent = "Sign in to start a conversation.";
  byId("identity").hidden = true;
  byId("account-controls").hidden = true;
  composer.hidden = true;
  login.hidden = false;
  byId("token").focus();
});

byId("memory-panel").addEventListener("toggle", () => {
  if (session && byId("memory-panel").open) void refreshFacts();
});

memory.addEventListener("submit", async (event) => {
  event.preventDefault();
  const currentSession = session;
  const feedback = byId("memory-status");
  const name = byId("fact").value;
  const value = byId("value").value.trim();
  if (!value) {
    feedback.textContent = "Enter a value to save.";
    return;
  }
  const button = memory.querySelector("button");
  button.disabled = true;
  try {
    await request("/v1/memory/" + encodeURIComponent(name), {
      method: "PUT", body: { value }, signal: currentSession.signal,
    });
    if (session === currentSession) {
      memory.reset();
      feedback.textContent = "Fact saved. Search may take a moment to pick it up.";
      await refreshFacts();
    }
  } catch (error) {
    if (session === currentSession) feedback.textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

async function* readEvents(body) {
  const reader = body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) return;
      buffer += value;
      let boundary;
      while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
        const lines = buffer.slice(0, boundary.index).split(/\r?\n/);
        buffer = buffer.slice(boundary.index + boundary[0].length);
        const event = lines.find((line) => line.startsWith("event:"))?.slice(6).trim();
        const data = lines.filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trimStart()).join("\n");
        if (event && data) yield { event, data: JSON.parse(data) };
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function showProposal(parent, proposal) {
  const card = append(parent, "section", "", "proposal");
  const { subject, description, service_id, priority } = proposal.payload;
  append(card, "strong", "Ticket proposal");
  append(card, "p", subject);
  append(card, "p", description);
  append(card, "p", `${service_id} · ${priority} · Version ${proposal.version}`);
  const button = append(card, "button", "Confirm ticket");
  button.type = "button";
  const result = append(card, "p", "", "notice");
  result.setAttribute("role", "status");
  button.addEventListener("click", async () => {
    button.disabled = true;
    result.textContent = "Submitting…";
    try {
      const response = await request("/v1/proposals/" + encodeURIComponent(proposal.id) + "/confirm", {
        method: "POST",
        body: { version: proposal.version, digest: proposal.digest },
      });
      const ticket = await response.json();
      result.textContent = `Ticket ${ticket.ticket_id} created.`;
      button.hidden = true;
    } catch (error) {
      result.textContent = error.message;
      button.disabled = false;
    }
  });
}

byId("stop").addEventListener("click", () => active?.abort());

composer.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = question.value.trim();
  if (!text || active || openingChat) return;
  const controller = new AbortController();
  active = controller;
  updateChatControls();
  question.value = "";
  addMessage("You", text);
  const incoming = append(messages, "article", "", "message");
  append(incoming, "strong", "NimbusDesk");
  const tools = append(incoming, "p", "", "tool");
  const answer = append(incoming, "p", "");
  status.textContent = "Waiting for a reply…";
  scrollToLatest();
  const toolNames = [];
  let terminal;
  try {
    const response = await request("/v1/chat", {
      method: "POST",
      body: { conversation, idempotency_key: crypto.randomUUID(), text },
      signal: controller.signal,
    });
    if (response.status === 202) throw new Error("This message is already processing.");
    for await (const { event, data } of readEvents(response.body)) {
      if (active !== controller) return;
      if (event === "tool") {
        toolNames.push(data);
        tools.textContent = toolNames.join(" · ");
      }
      if (event === "text") answer.append(data);
      if (event === "proposal") showProposal(incoming, data);
      if (event === "terminal") terminal = data;
      scrollToLatest();
    }
    const outcomes = {
      completed: "Reply complete.",
      cancelled: "Reply cancelled.",
      limit_exceeded: "The agent reached its execution limit.",
      failed: "The agent couldn't complete the reply.",
    };
    status.textContent = outcomes[terminal] || "The reply ended before completion.";
    if (terminal !== "completed") append(incoming, "p", status.textContent, "notice");
  } catch (error) {
    if (active !== controller) return;
    status.textContent = controller.signal.aborted ? "Reply stopped." : error.message;
    append(incoming, "p", status.textContent, "notice");
    if (!answer.textContent && !question.value) question.value = text;
  } finally {
    if (active === controller) {
      active = null;
      updateChatControls();
      void refreshChats();
      question.focus();
      scrollToLatest();
    }
  }
});
