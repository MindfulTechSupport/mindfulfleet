/* Windows and Mac computers (#64, first part): cards the owner adds by hand, saved on the hub.
   Connect opens the owner's own RustDesk app at that computer. MindfulFleet doesn't include or change RustDesk,
   and never asks for or keeps its password: RustDesk asks for that itself. No live readings on these cards yet. */
(function () {
  "use strict";

  const KINDS = { windows: "Windows", mac: "Mac" };
  const ID_SHAPE = /^[A-Za-z0-9][A-Za-z0-9_-]{5,31}$/;
  const MOST = 64; // Same as MAX_COMPUTERS on the hub.
  let list = [];
  let editing = -1; // The card being changed; list.length means a new one.

  /* The ID without spaces, "" when empty, or null when it isn't an ID. */
  function tidyId(text) {
    const id = String(text || "").replace(/\s+/g, "");
    return id === "" || ID_SHAPE.test(id) ? id : null;
  }

  function spacedId(id) {
    return /^\d+$/.test(id) ? id.replace(/\B(?=(\d{3})+$)/g, " ") : id;
  }

  /* RustDesk's own link. The ID goes in the path, where its capital letters are kept. */
  function rustdeskLink(action, id) {
    return `rustdesk://${action}/${encodeURIComponent(id)}`;
  }

  if (typeof module !== "undefined") {
    module.exports = { tidyId, spacedId, rustdeskLink };
    return;
  }

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function press(text, run) {
    const node = make("button", "", text);
    node.type = "button";
    node.addEventListener("click", run);
    return node;
  }

  function say(text) {
    document.getElementById("computers-message").textContent = text;
  }

  async function save(next, words) {
    try {
      const response = await fetch("/api/computers", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ computers: next }),
      });
      const data = await response.json();
      if (!response.ok) {
        say(response.status === 401 ? "You're signed out. Reload this page and sign in, then try again." : `Not saved: ${data.error || "try again in a moment"}.`);
        return;
      }
      list = data.computers;
      editing = -1;
      say(words);
      draw();
    } catch {
      say("Not saved: can't reach the hub. Check it's switched on, then try again.");
    }
  }

  function field(label, input) {
    const node = make("label", "", label);
    node.appendChild(input);
    return node;
  }

  function editForm(computer, index) {
    const form = make("form", "computer-body");
    const name = make("input");
    name.type = "text";
    name.maxLength = 40;
    name.required = true;
    name.value = computer.name;
    const kind = make("select");
    for (const [value, text] of Object.entries(KINDS)) {
      const option = make("option", "", text);
      option.value = value;
      kind.appendChild(option);
    }
    kind.value = computer.kind;
    const id = make("input");
    id.type = "text";
    id.autocomplete = "off";
    id.placeholder = "123 456 789";
    id.value = spacedId(computer.rustdesk);
    const submit = make("button", "", "Save");
    submit.type = "submit";
    const row = make("div", "computer-row");
    row.append(submit, press("Cancel", () => { editing = -1; say(""); draw(); }));
    form.append(field("Name", name), field("Type", kind), field("RustDesk ID", id),
      make("p", "help", "The ID is the number RustDesk shows on that computer. Don't put its password here."), row);
    if (index < list.length) {
      const remove = press("Remove this computer", () => {
        if (remove.dataset.sure) void save(list.filter((_, i) => i !== index), `${computer.name} removed.`);
        remove.dataset.sure = "yes";
        remove.textContent = "Press again to remove";
      });
      form.appendChild(remove);
    }
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const rustdesk = tidyId(id.value);
      if (rustdesk === null) {
        say("That doesn't look like a RustDesk ID. It's the number RustDesk shows on that computer.");
        id.focus();
        return;
      }
      const next = [...list];
      next[index] = { name: name.value.trim(), kind: kind.value, rustdesk };
      void save(next, "Saved.");
    });
    return form;
  }

  function openLink(text, action, computer, className) {
    const node = make("a", className, text);
    node.href = rustdeskLink(action, computer.rustdesk);
    node.setAttribute("aria-label", `${text}: ${computer.name}`);
    return node;
  }

  function card(computer, index) {
    const article = make("article", "computer");
    const head = make("div", "computer-head");
    head.append(make("h3", "", computer.name || "New computer"), make("p", "", KINDS[computer.kind]));
    article.appendChild(head);
    if (editing === index) {
      article.appendChild(editForm(computer, index));
      return article;
    }
    const body = make("div", "computer-body");
    const change = press(computer.rustdesk ? "Edit" : "Add its RustDesk ID", () => { editing = index; say(""); draw(); });
    if (computer.rustdesk) {
      const row = make("div", "computer-row");
      row.append(openLink("Send files", "file-transfer", computer, "computer-link"), change);
      body.append(make("p", "computer-id", `RustDesk ID ${spacedId(computer.rustdesk)}`),
        openLink("Connect", "connect", computer, "computer-link main"), row);
    } else {
      body.append(make("p", "help", "Install RustDesk on this computer, then add its ID here."), change);
    }
    article.appendChild(body);
    return article;
  }

  function draw() {
    const shown = editing === list.length ? [...list, { name: "", kind: "windows", rustdesk: "" }] : list;
    document.getElementById("computers-list").replaceChildren(...shown.map(card));
    document.getElementById("computers-add").disabled = editing >= 0 || list.length >= MOST;
    const first = document.querySelector("#computers-list form input");
    if (first) first.focus();
  }

  async function load() {
    try {
      const response = await fetch("/api/computers", { cache: "no-store" });
      const data = await response.json();
      if (!response.ok) {
        say(data.error || "Couldn't load your Windows and Mac computers.");
        return;
      }
      list = data.computers;
      document.getElementById("computers-add").hidden = false;
      draw();
    } catch {
      say("Can't reach the hub to load your Windows and Mac computers.");
    }
  }

  document.getElementById("computers-add").addEventListener("click", () => { editing = list.length; say(""); draw(); });
  window.MindfulComputers = { load };
})();
