// The setup's page: shows what Bartimaeus says and sends back the answers.
// Everything is written with textContent: nothing said becomes HTML.
"use strict";

const said = document.getElementById("said");
const answer = document.getElementById("answer");
let shown = 0;
let asked = null;
let texts = {};
let sending = false;

function bubble(entry) {
  const div = document.createElement("div");
  div.className = "said " + (entry.from === "you" ? "you" : "bartimaeus");
  div.textContent = entry.text;
  said.appendChild(div);
  div.scrollIntoView({ block: "end" });
}

function button(label, onClick, secondary) {
  const b = document.createElement("button");
  b.type = "button";
  b.textContent = label;
  if (secondary) b.className = "secondary";
  b.addEventListener("click", onClick);
  return b;
}

async function send(value) {
  if (sending || asked === null) return;
  sending = true;
  answer.querySelectorAll("button, input").forEach((e) => (e.disabled = true));
  try {
    const response = await fetch("/api/answer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: asked.id, value: value }),
    });
    if (response.ok) render(await response.json());
  } finally {
    sending = false;
  }
}

function field(kind) {
  const form = document.createElement("form");
  const input = document.createElement("input");
  input.type = kind === "secret" ? "password" : "text";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.placeholder = texts.page_placeholder || "";
  form.appendChild(input);
  form.appendChild(Object.assign(document.createElement("button"), {
    type: "submit",
    textContent: texts.page_send || "OK",
  }));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    if (input.value.trim()) send(input.value);
  });
  setTimeout(() => input.focus(), 0);
  return form;
}

function showQuestion(question) {
  answer.replaceChildren();
  if (question === null) return;
  switch (question.kind) {
    case "yes_no":
      answer.appendChild(button(texts.page_yes, () => send("yes")));
      answer.appendChild(button(texts.page_no, () => send("no"), true));
      break;
    case "choice":
      question.options.forEach((o, i) =>
        answer.appendChild(button(o.label, () => send(o.value), i > 0)));
      break;
    case "ok":
      answer.appendChild(button(question.button, () => send("ok")));
      break;
    case "link": {
      const a = document.createElement("a");
      a.className = "button";
      a.href = question.url;
      a.textContent = question.button;
      answer.appendChild(a);
      break;
    }
    default:
      answer.appendChild(field(question.kind));
  }
}

function render(state) {
  texts = state.texts;
  while (shown < state.said.length) bubble(state.said[shown++]);
  const question = state.question;
  if ((question && question.id) !== (asked && asked.id)) {
    asked = question;
    showQuestion(question);
  }
  if (state.finished && question === null) {
    answer.replaceChildren(Object.assign(document.createElement("p"), {
      className: "note",
      textContent: texts.page_done,
    }));
  }
}

async function poll() {
  try {
    const response = await fetch("/api/state");
    if (response.ok) {
      const state = await response.json();
      render(state);
      if (state.finished && state.question === null) return;
    }
  } catch (error) {
    answer.replaceChildren(Object.assign(document.createElement("p"), {
      className: "note",
      textContent: texts.page_lost || "…",
    }));
    asked = null;
  }
  setTimeout(poll, 800);
}

poll();
