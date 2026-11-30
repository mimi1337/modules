"use strict";
const $ = id => document.getElementById(id);
let sessionToken = sessionStorage.getItem("bs_session") || "";
let backend = sessionStorage.getItem("bs_api") || "";
let bots = [], active = "", tab = "commands", edit = null;
function normalizeApi(value) {
  const url = new URL(value.trim());
  if (url.protocol !== "https:" || url.username || url.password || url.search || url.hash)
    throw new Error("API должен иметь HTTPS-адрес без логина, параметров и якоря.");
  return url.origin + url.pathname.replace(/\/+$/, "");
}
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
};
const button = (label, fn, cls = "btn") => {
  const node = el("button", cls, label);
  node.type = "button";
  node.onclick = fn;
  return node;
};
function notify(text, good = false) {
  const node = $("notice");
  node.textContent = text;
  node.className = "banner" + (good ? " success" : "");
  node.classList.remove("hidden");
}
async function api(path, method = "GET", body) {
  if (!backend) throw new Error("Сначала укажи адрес API-сервера.");
  const options = {method, credentials: "omit", headers: {}};
  if (sessionToken && path !== "/login") options.headers["Authorization"] = "Bearer " + sessionToken;
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const r = await fetch(backend + "/api" + path, options);
  let data;
  try { data = await r.json(); } catch { throw new Error("API недоступен или ответ не JSON"); }
  if (!r.ok) {
    if (r.status === 401 && path !== "/login") {
      sessionToken = ""; sessionStorage.removeItem("bs_session"); loginView();
    }
    throw new Error(data.error || "Ошибка " + r.status);
  }
  return data;
}
function loginView() {
  $("login").classList.remove("hidden");
  $("app").classList.add("hidden");
}
function appView() {
  $("login").classList.add("hidden");
  $("app").classList.remove("hidden");
}
function openModal(title, fields, onSave) {
  $("modalTitle").textContent = title;
  const root = $("fields");
  root.replaceChildren();
  const inputs = {};
  for (const f of fields) {
    const lab = el("label", "", f.label);
    const input = el(f.multi ? "textarea" : "input");
    input.value = f.value ?? "";
    input.maxLength = f.max || 3000;
    input.placeholder = f.placeholder || "";
    if (f.secret) {
      input.type = "password";
      input.autocomplete = "off";
    }
    root.append(lab, input);
    inputs[f.key] = input;
  }
  edit = async () => {
    const values = {};
    for (const [key, input] of Object.entries(inputs)) values[key] = input.value.trim();
    await onSave(values);
    $("modal").close();
  };
  $("modal").showModal();
}
$("modalForm").addEventListener("submit", async event => {
  event.preventDefault();
  if (!edit) return;
  try { await edit(); } catch (e) { alert(e.message); }
});
$("closeModal").onclick = () => $("modal").close();
function current() { return bots.find(b => b.id === active); }
async function refresh() {
  const data = await api("/bots");
  bots = data.bots;
  if (!bots.some(b => b.id === active)) active = bots[0]?.id || "";
  render();
}
async function mutate(action) {
  try {
    await action();
    await refresh();
    notify("Изменения сохранены ✅", true);
  } catch (error) { notify(error.message); }
}
function box(title) {
  const result = el("div", "panel");
  result.append(el("h2", "", title));
  return result;
}
function render() {
  const list = $("bots");
  list.replaceChildren();
  if (!bots.length) list.append(el("p", "muted", "Пока нет ботов."));
  for (const b of bots) {
    const node = button("", () => { active = b.id; tab = "commands"; render(); }, "bot" + (b.id === active ? " active" : ""));
    const top = el("div", "username");
    top.append(el("span", "dot" + (b.enabled ? " on" : "")), document.createTextNode("@" + b.username));
    node.append(top, el("div", "muted mono", "ID " + b.id));
    list.append(node);
  }
  const work = $("workspace");
  work.replaceChildren();
  const bot = current();
  if (!bot) {
    work.append(el("div", "panel empty", "Создай первого бота через BotFather и подключи токен."));
    return;
  }
  const header = box("");
  header.firstElementChild.remove();
  const info = el("div", "row between");
  const name = el("div");
  name.append(el("h2", "", "@" + bot.username), el("div", "muted mono", "ID " + bot.id));
  const toggle = button(bot.enabled ? "⏹ Остановить" : "▶ Запустить", () => mutate(() =>
    api("/bots/" + bot.id + (bot.enabled ? "/stop" : "/start"), "POST")),
  "btn " + (bot.enabled ? "danger" : "primary"));
  info.append(name, toggle);
  header.append(info);
  const stats = el("p", "hint",
    Object.keys(bot.commands).length + " команд · " +
    Object.values(bot.buttons).reduce((sum, items) => sum + items.length, 0) + " кнопок");
  header.append(stats);
  if (bot.error) header.append(el("div", "banner", "Ошибка Telegram API: " + bot.error));
  work.append(header);
  const tabs = el("div", "tabs");
  for (const [name, title] of [["commands", "⚡ Команды"], ["buttons", "🔘 Кнопки"], ["settings", "⚙️ Настройки"]]) {
    tabs.append(button(title, () => { tab = name; render(); },
      "btn" + (tab === name ? " active" : "")));
  }
  work.append(tabs);
  if (tab === "commands") renderCommands(work, bot);
  else if (tab === "buttons") renderButtons(work, bot);
  else renderSettings(work, bot);
}
async function saveConfig(bot, commands, buttons) {
  await api("/bots/" + bot.id, "PUT", {commands, buttons});
  await refresh();
  notify("Настройки бота обновлены ✅", true);
}
function renderCommands(root, bot) {
  const panel = box("Команды");
  panel.append(button("＋ Добавить команду", () => openModal("Новая команда", [
    {key: "name", label: "Имя команды без /", placeholder: "help", max: 32},
    {key: "reply", label: "Текст ответа", multi: true, max: 3000}
  ], async v => {
    const name = v.name.toLowerCase();
    if (!/^[a-z][a-z0-9_]{0,31}$/.test(name)) throw new Error("Неверное имя команды");
    if (!v.reply) throw new Error("Ответ пуст");
    const commands = {...bot.commands, [name]: v.reply};
    await saveConfig(bot, commands, bot.buttons);
  }), "btn primary"));
  for (const [name, reply] of Object.entries(bot.commands)) {
    const node = el("div", "item");
    const row = el("div", "row between");
    const info = el("div", "grow");
    info.append(el("div", "title", "/" + name), el("div", "preview", reply));
    const controls = el("div", "row");
    controls.append(button("✏️", () => openModal("Редактировать /" + name, [
      {key: "reply", label: "Ответ", value: reply, multi: true, max: 3000}
    ], async v => {
      if (!v.reply) throw new Error("Ответ пуст");
      await saveConfig(bot, {...bot.commands, [name]: v.reply}, bot.buttons);
    }), "btn small"));
    controls.append(button("✕", async () => {
      if (!confirm("Удалить /" + name + "?")) return;
      const commands = {...bot.commands}; delete commands[name];
      const buttons = {...bot.buttons}; delete buttons[name];
      await mutate(() => api("/bots/" + bot.id, "PUT", {commands, buttons}));
    }, "btn danger small"));
    row.append(info, controls); node.append(row); panel.append(node);
  }
  if (!Object.keys(bot.commands).length) panel.append(el("div", "empty", "Нет команд."));
  root.append(panel);
}
function renderButtons(root, bot) {
  const panel = box("Inline-кнопки");
  const names = Object.keys(bot.commands);
  if (!names.length) {
    panel.append(el("p", "muted", "Сначала добавь команду."));
    root.append(panel); return;
  }
  let chosen = window.__command;
  if (!names.includes(chosen)) chosen = names[0];
  window.__command = chosen;
  const label = el("label", "", "Кнопки команды");
  const selector = el("select");
  selector.className = "btn";
  selector.style.width = "100%";
  for (const name of names) {
    const option = el("option", "", "/" + name);
    option.value = name;
    selector.append(option);
  }
  selector.value = chosen;
  selector.onchange = () => { window.__command = selector.value; render(); };
  panel.append(label, selector, el("div", "", ""));
  panel.append(button("＋ Новая кнопка", () => openModal("Добавить кнопку", [
    {key: "title", label: "Текст кнопки", placeholder: "📚 Каталог", max: 45},
    {key: "reply", label: "Ответ после нажатия", multi: true, max: 3000}
  ], async v => {
    if (!v.title || !v.reply) throw new Error("Заполни оба поля");
    const buttons = JSON.parse(JSON.stringify(bot.buttons));
    buttons[chosen] ||= [];
    buttons[chosen].push({title: v.title, reply: v.reply});
    await saveConfig(bot, bot.commands, buttons);
  }), "btn primary"));
  const buttons = bot.buttons[chosen] || [];
  buttons.forEach((item, i) => {
    const row = el("div", "item");
    const wrap = el("div", "row between");
    const info = el("div", "grow");
    info.append(el("div", "title", item.title), el("div", "preview", item.reply));
    const actions = el("div", "row");
    actions.append(button("✏️", () => openModal("Редактировать кнопку", [
      {key: "title", label: "Название", value: item.title, max: 45},
      {key: "reply", label: "Ответ", value: item.reply, multi: true, max: 3000}
    ], async v => {
      if (!v.title || !v.reply) throw new Error("Заполни поля");
      const updated = JSON.parse(JSON.stringify(bot.buttons));
      updated[chosen][i] = {title: v.title, reply: v.reply};
      await saveConfig(bot, bot.commands, updated);
    }), "btn small"));
    actions.append(button("✕", async () => {
      if (!confirm("Удалить кнопку?")) return;
      const updated = JSON.parse(JSON.stringify(bot.buttons));
      updated[chosen].splice(i, 1);
      await mutate(() => api("/bots/" + bot.id, "PUT", {commands: bot.commands, buttons: updated}));
    }, "btn danger small"));
    wrap.append(info, actions); row.append(wrap); panel.append(row);
  });
  if (!buttons.length) panel.append(el("div", "empty", "Кнопок пока нет."));
  root.append(panel);
}
function renderSettings(root, bot) {
  const panel = box("Настройки");
  panel.append(el("p", "muted", "Бот: @" + bot.username + " · ID: " + bot.id));
  panel.append(el("p", "hint", "Экспорт не содержит токена. Файл можно импортировать в другого бота."));
  const tools = el("div", "row");
  tools.append(button("↓ Экспорт JSON", () => {
    const blob = new Blob([JSON.stringify({format: "BotStudio-v1", commands: bot.commands,
      buttons: bot.buttons}, null, 2)], {type: "application/json"});
    const link = document.createElement("a"); link.href = URL.createObjectURL(blob);
    link.download = "botstudio-" + bot.id + ".json"; link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }));
  const input = el("input"); input.type = "file"; input.accept = ".json,application/json";
  input.classList.add("hidden");
  input.onchange = async () => {
    const file = input.files[0];
    if (!file) return;
    if (file.size > 150000) { notify("Файл слишком большой"); return; }
    try {
      const content = JSON.parse(await file.text());
      if (content.format !== "BotStudio-v1") throw new Error("Неверный формат");
      if (!confirm("Заменить команды и кнопки этого бота?")) return;
      await saveConfig(bot, content.commands, content.buttons);
    } catch (e) { notify(e.message); }
    input.value = "";
  };
  tools.append(button("↑ Импорт JSON", () => input.click()), input);
  panel.append(tools);
  const danger = el("div", "item");
  danger.append(el("p", "issue", "Удаление уберёт бота из менеджера, но не удалит его в @BotFather."));
  danger.append(button("🗑 Удалить бота", () => {
    if (!confirm("Удалить @" + bot.username + " из BotStudio?")) return;
    if (!confirm("Подтверди окончательное удаление конфигурации")) return;
    mutate(() => api("/bots/" + bot.id, "DELETE"));
  }, "btn danger"));
  panel.append(danger); root.append(panel);
}
$("backend").value = backend;
$("loginForm").onsubmit = async ev => {
  try {
    backend = normalizeApi($("backend").value);
  } catch(e) {
    $("loginError").textContent = e.message; $("loginError").classList.remove("hidden");
    return;
  }

  ev.preventDefault();
  try {
    const result = await api("/login", "POST", {password: $("pass").value});
    sessionToken = result.session;
    sessionStorage.setItem("bs_session", sessionToken);
    sessionStorage.setItem("bs_api", backend);
    $("pass").value = "";
    $("loginError").classList.add("hidden");
    appView(); await refresh();
  } catch (e) {
    $("loginError").textContent = e.message;
    $("loginError").classList.remove("hidden");
  }
};
$("addBot").onclick = () => openModal("Подключить Telegram-бота", [
  {key: "token", label: "Токен из @BotFather", secret: true, max: 180,
    placeholder: "123456789:AA..."}
], async v => {
  if (!/^\d{5,20}:[A-Za-z0-9_-]{20,}$/.test(v.token))
    throw new Error("Некорректный токен");
  const b = await api("/bots", "POST", {token: v.token});
  active = b.id; await refresh(); notify("Бот добавлен. Нажми «Запустить».", true);
});
$("refresh").onclick = () => mutate(async () => {});
$("logout").onclick = async () => {
  try { await api("/logout", "POST"); } catch {}
  sessionToken = ""; sessionStorage.removeItem("bs_session"); bots = []; loginView();
};
(async () => {
  try {
    const me = await api("/me");
    if (!me.authenticated) throw new Error("Not authenticated");
    appView(); await refresh();
  } catch { loginView(); }
})();
