// The page of the API itself: no build step, no packages. Text goes in as text, never as HTML.
const $ = (s) => document.querySelector(s);
const el = (tag, props = {}, ...children) => {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...children);
  return e;
};
const note = (words) => ($("#note").textContent = words);
let conversation = null;
let openedFrom = null;

async function api(path, options) {
  const r = await fetch(path, options);
  if (r.ok) return r;
  const { detail } = await r.json().catch(() => ({}));
  throw new Error(typeof detail === "string" ? detail : `The server answered with error ${r.status}.`);
}

let demo = false;
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const words = { queued: "Waiting", parsing: "Reading the pages", embedding: "Preparing the search", failed: "Could not be read" };
const examples = ["What are the most important points?", "Who can apply, and who cannot?", "Which dates and limits matter?"];

async function documents() {
  const docs = await (await api("documents")).json();
  $("#docs").replaceChildren(...docs.map((d) => {
    const title = el("button", { type: "button", className: "title" }, d.title);
    title.onclick = () => source({ document_id: d.id, title: d.title }, title);
    const state = d.status === "ready" ? plural(d.page_count, "page") : d.error || words[d.status];
    const item = el("li", {}, title, el("span", { className: d.status }, state));
    if (d.unread_pages.length) item.append(el("span", { className: "failed" }, `Scanned, could not be read: page${d.unread_pages.length === 1 ? "" : "s"} ${d.unread_pages.join(", ")}`));
    if (demo) return item;
    const remove = el("button", { type: "button", className: "remove", ariaLabel: `Remove ${d.title}` }, "Remove");
    remove.onclick = async () => {
      if (!confirm(`Remove "${d.title}"?`)) return;
      try { await api(`documents/${d.id}`, { method: "DELETE" }); await documents(); } catch (e) { note(e.message); }
    };
    item.append(remove);
    return item;
  }));
  const ready = docs.filter((d) => d.status === "ready").length;
  $("#count").textContent = docs.length || "";
  $("#hello").textContent = ready ? `${plural(ready, "document")} ready. Ask in your own words, and every answer names the page it came from.`
    : docs.length ? "Your documents are being read. You can ask as soon as one is ready." : "Add a PDF, then ask about it in your own words. Every answer names the page it came from.";
  $("#examples").hidden = !ready;
  $("#add").hidden = demo || docs.length > 0;
  if (docs.some((d) => !["ready", "failed"].includes(d.status))) setTimeout(() => documents().catch((e) => note(e.message)), 1500);
}
$("#examples").append(...examples.map((q) => el("button", { type: "button", className: "plain", onclick: () => { $("#question").value = q; $("#ask").requestSubmit(); } }, q)));

async function upload(files) {
  const problems = [];
  $("#file").disabled = true;
  for (const file of files) {
    const body = new FormData();
    body.append("file", file);
    note(`Adding ${file.name}…`);
    try {
      const d = await (await api("documents", { method: "POST", body })).json();
      if (d.duplicate) problems.push(`${file.name} is already here.`);
    } catch (x) { problems.push(`${file.name}: ${x.message}`); }
  }
  $("#file").disabled = false;
  $("#upload").reset();
  note(problems.join(" ") || (files.length === 1 ? "Added." : `Added ${files.length} documents.`));
  await documents().catch((e) => note(e.message));
}
$("#add").onclick = () => $("#file").click();
$("#file").onchange = (e) => upload([...e.target.files]);
const dropping = (e) => !demo && e.dataTransfer.types.includes("Files");
addEventListener("dragover", (e) => { if (dropping(e)) { e.preventDefault(); document.body.classList.add("dropping"); } });
addEventListener("dragleave", (e) => { if (!e.relatedTarget) document.body.classList.remove("dropping"); });
addEventListener("drop", (e) => {
  if (!dropping(e)) return;
  e.preventDefault();
  document.body.classList.remove("dropping");
  $("#shelf").open = true;
  upload([...e.dataTransfer.files]);
});

function source(c, from) {
  if (openedFrom?.ariaExpanded) openedFrom.ariaExpanded = "false";
  openedFrom = from;
  if (from.className === "cite") from.ariaExpanded = "true";
  const file = `documents/${c.document_id}/file${c.page ? `#page=${c.page}` : ""}`;
  $("#where").textContent = `${c.title}${c.page ? `, page ${c.page}` : ""}`;
  $("#snippet").textContent = (c.snippet ?? "").replace(/\n+/g, "\n");
  $("#snippet").hidden = !c.snippet;
  $("#open").href = file;
  $("#view").replaceChildren(el("iframe", { src: file, title: $("#where").textContent }));
  $("#source").hidden = false;
  $("#where").focus();
}
const close = () => {
  $("#source").hidden = true;
  $("#view").replaceChildren();
  if (openedFrom?.ariaExpanded) openedFrom.ariaExpanded = "false";
  openedFrom?.focus();
  openedFrom = null;
};
$("#close").onclick = close;
addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("#source").hidden) close(); });


// In the finished answer "[1, 2]" becomes a button for each source,
// **words** become bold and "* " starts a point.
function cite(answer, text, citations) {
  const linked = (words) =>
    words.split(/(\[\d+(?:\s*,\s*\d+)*\])/).flatMap((part, i) =>
      i % 2 === 0
        ? [part]
        : part.match(/\d+/g).map((n) => {
            const c = citations.find((x) => x.marker === Number(n));
            if (!c) return "";

            const b = el(
              "button",
              {
                type: "button",
                className: "cite",
                title: c.title,
                ariaExpanded: "false",
                ariaLabel: `Source ${n}: ${c.title}${c.page ? `, page ${c.page}` : ""}`,
              },
              c.page ? `Page ${c.page}` : `Source ${n}`
            );

            b.onclick = () => source(c, b);
            return b;
          })
    );

  answer.replaceChildren(
    ...text
      .replace(/^(\s*)[*-] +/gm, "$1• ")
      .split(/\*\*(.+?)\*\*/)
      .flatMap((part, i) =>
        i % 2 ? [el("b", {}, ...linked(part))] : linked(part)
      )
  );

  // Prepare a plain-text answer with its document sources.
  const uniqueSources = [
    ...new Map(citations.map((c) => [c.marker, c])).values(),
  ].sort((a, b) => a.marker - b.marker);

  const plainAnswer = text
    .replace(/^(\s*)[*-] +/gm, "$1• ")
    .replace(/\*\*(.+?)\*\*/g, "$1");

  const sourceText = uniqueSources.length
    ? "\n\nSources:\n" +
      uniqueSources
        .map(
          (c) =>
            `[${c.marker}] ${c.title}${c.page ? ` — Page ${c.page}` : ""}`
        )
        .join("\n")
    : "";

  const copyButton = el(
    "button",
    { type: "button", className: "plain" },
    "Copy answer"
  );

  const status = el("span", { role: "status" });

  copyButton.onclick = async () => {
    copyButton.disabled = true;
    status.className = "";
    status.textContent = "Copying…";

    try {
      await navigator.clipboard.writeText(plainAnswer + sourceText);
      status.textContent = "Copied answer and sources!";
    } catch {
      status.className = "failed";
      status.textContent = "Could not copy. Please try again.";
    } finally {
      copyButton.disabled = false;
    }
  };

  answer.append(
    el(
      "span",
      {
        className: "feedback",
        role: "group",
        ariaLabel: "Copy answer",
      },
      copyButton,
      status
    )
  );
}


const welcome = $("#welcome");
const bubble = (words) => el("p", { className: "question" }, words);
function current(id) {
  conversation = id;
  $("#new").hidden = !$(".question");
  document.querySelectorAll("#chats button").forEach((b) => (b.ariaCurrent = String(b.value === id)));
}
async function conversations() {
  const all = await (await api("conversations")).json();
  $("#past").hidden = !all.length;
  $("#chats").replaceChildren(...all.map((c) => {
    const b = el("button", { type: "button", value: c.id }, c.title);
    b.onclick = () => openConversation(c.id).catch((e) => note(e.message));
    return el("li", {}, b);
  }));
  current(conversation);
}
function feedback(answer, id, saved) {
  const status = el("span", { role: "status" });
  const choices = [1, -1].map((value) => {
    const button = el("button", { type: "button", className: "plain", ariaPressed: String(saved === value) },
      value === 1 ? "Helpful" : "Not helpful");
    button.onclick = async () => {
      if (status.ariaBusy === "true" || button.ariaPressed === "true") return;
      status.ariaBusy = "true";
      status.className = "";
      status.textContent = "Saving…";
      try {
        await api(`messages/${id}/feedback`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ value }),
        });
        for (const choice of choices) choice.ariaPressed = String(choice === button);
        status.textContent = `Saved: ${button.textContent}.`;
      } catch {
        status.className = "failed";
        status.textContent = "Could not save feedback. Please try again.";
      } finally {
        status.ariaBusy = "false";
      }
    };
    return button;
  });
  answer.append(el("span", { className: "feedback", role: "group", ariaLabel: "Rate this answer" }, ...choices, status));
}

async function openConversation(id) {
  const { messages } = await (await api(`conversations/${id}`)).json();
  close();
  $("#talk").replaceChildren(...messages.map((m) => {
    if (m.role === "user") return bubble(m.content);
    const answer = el("p", { className: "answer" });
    cite(answer, m.content, m.citations);
    feedback(answer, m.id, m.feedback);
    return answer;
  }));
  current(id);
  $("#talk").focus();
}
$("#new").onclick = () => { close(); $("#talk").replaceChildren(welcome); current(null); $("#question").focus(); };

$("#ask").onsubmit = async (e) => {
  e.preventDefault();
  const button = $("#ask button"), message = $("#question").value.trim(), talk = $("#talk");
  if (!message || button.disabled) return;
  welcome.remove();
  const answer = el("p", { className: "answer", ariaBusy: "true" }, "Looking through your documents…");
  talk.append(bubble(message), answer);
  talk.scrollTop = talk.scrollHeight;
  button.disabled = $("#new").disabled = $("#chats").inert = true; // one conversation at a time
  let text = "", rest = "", citations = [], finished = false;
  try {
    const r = await api("chat", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ message, conversation_id: conversation }) });
    const reader = r.body.pipeThrough(new TextDecoderStream()).getReader();
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      const events = (rest + value).split("\n\n");
      rest = events.pop();
      for (const event of events) {
        const [, name, data] = event.match(/^event: (\w+)\ndata: (.*)$/s), d = JSON.parse(data);
        if (name === "token") { answer.textContent = text += d.t; answer.classList.add("started"); }
        if (name === "citations") citations = d;
        if (name === "error") throw new Error(d.message);
        if (name === "done") { finished = true; conversation = d.conversation_id; cite(answer, d.answer, citations); feedback(answer, d.message_id); }
      }
      talk.scrollTop = talk.scrollHeight;
    }
    if (!finished) throw new Error("The answer stopped early. Please ask again.");
    $("#question").value = "";
  } catch (x) { answer.textContent = x.message; answer.classList.add("failed"); }
  answer.ariaBusy = "false";
  button.disabled = $("#new").disabled = $("#chats").inert = false;
  $("#question").focus();
  conversations().catch((x) => note(x.message));
};

// Enter sends, Shift + Enter starts a new line
$("#question").onkeydown = (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("#ask").requestSubmit(); } };

if (matchMedia("(max-width: 860px)").matches) $("#shelf").open = $("#past").open = false;
try { ({ demo } = await (await api("health")).json()); } catch (e) { note(e.message); }
$("#demo").hidden = !demo;
$("#upload").hidden = demo;
documents().catch((e) => note(e.message));
conversations().catch((e) => note(e.message));
