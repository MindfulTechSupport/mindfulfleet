/* Remote (Settings → Remote): unlock with the password, allow a Pi, press a button, see how it went.
   The hub decides everything (hub/remote.py); this only shows it and asks. */
(function () {
  "use strict";

  const STATES = { waiting: "Waiting for the Pi", sent: "Working on it", done: "Done", failed: "Didn't work",
    missed: "Missed", lost: "Stopped", dropped: "Stopped", unknown: "No answer", held: "Waiting for the first Pi" };
  let shown = null; // The hub's last answer.
  let lockAt = 0;
  let timer = null;

  const byId = (id) => document.getElementById(id);

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function press(text, label, run) {
    const node = make("button", "small", text);
    node.type = "button";
    node.setAttribute("aria-label", label);
    node.addEventListener("click", run);
    return node;
  }

  function say(text) {
    byId("remote-message").textContent = text;
  }

  async function send(path, body, words) {
    try {
      const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const data = await response.json();
      const wait = data.wait ? ` Try again in ${data.wait} seconds.` : "";
      say(response.ok ? words : `${data.error || "That didn't work."}${wait}`);
      return response.ok;
    } catch {
      say("Can't reach the hub. Check it's switched on, then try again.");
      return false;
    } finally {
      await load();
    }
  }

  function nameOf(id) {
    const heading = document.querySelector(`.pi[data-id="${CSS.escape(id)}"] h2`);
    const logged = shown.log.find((entry) => entry.device === id);
    return heading ? heading.textContent : logged ? logged.name : `Pi ${id.slice(0, 6)}`;
  }

  function line(...parts) {
    const item = make("li", "remote-line");
    item.append(...parts);
    return item;
  }

  function secondsLeft() {
    return Math.max(0, Math.round((lockAt - Date.now()) / 1000));
  }

  function showLock() {
    const left = secondsLeft();
    byId("remote-unlock").hidden = left > 0 || !shown;
    byId("remote-open").hidden = left === 0;
    byId("remote-left").textContent = `Unlocked for ${Math.ceil(left / 60)} more minute${left > 60 ? "s" : ""}.`;
    for (const button of document.querySelectorAll("#remote-lists button")) button.disabled = left === 0;
  }

  // One button per action, and one per choice for an action that takes one (Show log: reporter, miner, remote).
  function buttonsFor(ids, name) {
    const everyone = ids.length > 1;
    const wanted = shown.actions.filter((action) => !everyone || action.all);
    return wanted.flatMap((action) => {
      const [key] = Object.keys(action.args);
      const choices = key ? action.args[key].map((value) => ({ [key]: value })) : [{}];
      return choices.map((args) => {
        const label = key ? `${action.label}: ${args[key]}` : action.label;
        const node = press(label, `${label}: ${name}`, () => {
          if (action.confirm && !node.dataset.sure) {
            node.dataset.sure = "yes";
            node.textContent = `Press again: ${label}`;
            const hub = ids.includes(shown.hub) && ["reboot", "shut-down"].includes(action.name) ? " This is your hub, so the dashboard goes off too." : "";
            const first = everyone && action.changes ? " One Pi goes first; the others only once it has worked." : "";
            say(`${label} on ${name}? ${action.confirm}${first}${hub}`);
            setTimeout(() => { delete node.dataset.sure; node.textContent = label; }, 8000);
            return;
          }
          delete node.dataset.sure;
          node.textContent = label;
          void send("/api/remote/do", { ids, action: action.name, args }, `Asked ${name}. It picks this up within a few seconds.`);
        });
        node.title = action.meaning;
        return node;
      });
    });
  }

  function draw() {
    const open = secondsLeft() > 0;
    const lists = byId("remote-lists");
    if (!shown) {
      lists.replaceChildren();
      showLock();
      return;
    }
    const parts = [];
    if (shown.problem) parts.push(make("p", "auth-message", shown.problem));
    if (shown.waiting.length) {
      const list = make("ul", "find-pis-list");
      for (const pi of shown.waiting) {
        list.appendChild(line(make("strong", "", pi.name), make("span", "", ` wants to be allowed. Its code: `), make("strong", "remote-code", pi.code), " ",
          press("Allow", `Allow ${pi.name}, code ${pi.code}`, () => void send("/api/remote/allow", { id: pi.id, code: pi.code }, `${pi.name} is on.`))));
      }
      parts.push(make("p", "help", "Allow a Pi only if its own screen shows the same code."), list);
    }
    if (shown.on.length) {
      const list = make("ul", "find-pis-list");
      if (shown.on.length > 1) {
        list.appendChild(line(make("strong", "", "All Pis"), " ", ...buttonsFor(shown.on, "all Pis")));
      }
      for (const id of shown.on) {
        const name = nameOf(id);
        const buttons = buttonsFor([id], name);
        const off = press("Turn off", `Turn remote off for ${name}`, () => {
          if (off.dataset.sure) {
            void send("/api/remote/forget", { id }, `Remote is off for ${name}. To turn it back on, run remote on at that Pi.`);
            return;
          }
          off.dataset.sure = "yes";
          off.textContent = "Press again to turn off";
        });
        list.appendChild(line(make("strong", "", name), " ", ...buttons, " ", off));
      }
      parts.push(list);
    } else if (!shown.waiting.length) {
      const help = make("p", "help", "No Pis take part yet. To add one, type this on that Pi: ");
      help.appendChild(make("code", "", "sudo mindful-fleet remote on"));
      parts.push(help);
    }
    if (shown.log.length) {
      const list = make("ul", "find-pis-list");
      for (const entry of shown.log.slice(0, 10)) {
        const action = shown.actions.find((a) => a.name === entry.action);
        const when = window.MindfulClock ? window.MindfulClock(entry.when) : "";
        const long = entry.text.includes("\n");
        const item = line(make("strong", "", `${action ? action.label : entry.action}: ${entry.name}`),
          make("div", "soft", [when, STATES[entry.state] || entry.state, long ? "" : entry.text].filter(Boolean).join(" · ")));
        if (long) {
          const box = make("details", "remote-log");
          box.append(make("summary", "", "The log"), make("pre", "", entry.text));
          item.appendChild(box);
        }
        list.appendChild(item);
      }
      parts.push(make("h3", "remote-heading", "What was done"), list);
    }
    // Keep a half-pressed "Turn off" and the keyboard's place while nothing has changed.
    const wanted = JSON.stringify([shown.problem, shown.waiting, shown.on, shown.log, open]);
    if (lists.dataset.drawn !== wanted) {
      lists.dataset.drawn = wanted;
      lists.replaceChildren(...parts);
    }
    showLock();
  }

  async function load() {
    try {
      const response = await fetch("/api/remote", { cache: "no-store" });
      const data = await response.json();
      shown = response.ok ? data : null;
      lockAt = response.ok ? Date.now() + data.unlocked * 1000 : 0;
      if (!response.ok) say(data.error || "Remote isn't available right now.");
    } catch {
      shown = null;
      say("Can't reach the hub. Check it's switched on, then try again.");
    }
    draw();
  }

  byId("remote").addEventListener("toggle", () => {
    clearInterval(timer);
    timer = null;
    if (!byId("remote").open) return;
    say("");
    void load();
    timer = setInterval(() => void load(), 3000); // Only while it's open.
  });
  byId("remote-unlock").addEventListener("submit", async (event) => {
    event.preventDefault();
    const box = byId("remote-password");
    const password = box.value;
    box.value = "";
    await send("/api/remote/unlock", { password }, "Unlocked. It locks itself again in 15 minutes.");
  });
  byId("remote-lock").addEventListener("click", () => void send("/api/remote/lock", {}, "Locked."));
})();
