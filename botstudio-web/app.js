"use strict";
// BotStudio Local: GitHub Pages cannot execute bots or protect public HTML.
// All editor state is AES-GCM encrypted in this browser with a password.
const $ = id => document.getElementById(id);
const KEY = "botstudio_encrypted_v1";
const enc = new TextEncoder(), dec = new TextDecoder();
let state = {bots:[]}, passphrase = "", selected = "", tab = "commands";
const e = (t,cl,txt) => {const n=document.createElement(t); if(cl)n.className=cl;if(txt!==undefined)n.textContent=txt;return n};
const btn = (text,handler,cl="btn")=>{const b=e("button",cl,text);b.type="button";b.onclick=handler;return b};
const b64 = a => btoa(String.fromCharCode(...a));
const from64 = s => Uint8Array.from(atob(s),x=>x.charCodeAt(0));
async function keyFor(pass,salt){
 const base=await crypto.subtle.importKey("raw",enc.encode(pass),"PBKDF2",false,["deriveKey"]);
 return crypto.subtle.deriveKey({name:"PBKDF2",salt,iterations:220000,hash:"SHA-256"},base,
 {name:"AES-GCM",length:256},false,["encrypt","decrypt"]);
}
async function seal(obj,pass){
 const salt=crypto.getRandomValues(new Uint8Array(16)),iv=crypto.getRandomValues(new Uint8Array(12));
 const key=await keyFor(pass,salt);
 const cipher=await crypto.subtle.encrypt({name:"AES-GCM",iv},key,enc.encode(JSON.stringify(obj)));
 return JSON.stringify({v:1,s:b64(salt),i:b64(iv),d:b64(new Uint8Array(cipher))});
}
async function unseal(blob,pass){
 const o=JSON.parse(blob);
 if(o.v!==1||!o.s||!o.i||!o.d)throw Error("Неверный формат");
 const key=await keyFor(pass,from64(o.s));
 const plain=await crypto.subtle.decrypt({name:"AES-GCM",iv:from64(o.i)},key,from64(o.d));
 const data=JSON.parse(dec.decode(plain));
 if(!Array.isArray(data.bots))throw Error("Повреждённые данные");
 return data;
}
const message=(txt,good=false)=>{
 const n=$("notice");n.textContent=txt;n.className="banner"+(good?" success":"");
};
async function save(){
 if(!passphrase)throw Error("Сначала войди");
 localStorage.setItem(KEY,await seal(state,passphrase));
 message("💾 Сохранено в этом браузере (AES-GCM).",true);
}
function modal(title,fields,onSave){
 $("modalTitle").textContent=title;
 const root=$("fields");root.replaceChildren();
 const inputs={};
 for(const f of fields){
  const input=e(f.multi?"textarea":"input"),label=e("label","",f.label);
  input.value=f.value||"";input.placeholder=f.placeholder||"";input.maxLength=f.max||3000;
  if(f.password)input.type="password";
  root.append(label,input);inputs[f.name]=input;
 }
 $("modalForm").onsubmit=async ev=>{
  ev.preventDefault();const v={};for(const [k,input] of Object.entries(inputs))v[k]=input.value.trim();
  try{await onSave(v);await save();$("modal").close();render()}catch(err){alert(err.message)}
 };
 $("modal").showModal();
}
$("closeModal").onclick=()=>$("modal").close();
function bot(){return state.bots.find(x=>x.id===selected)}
function mkPanel(title){const p=e("div","panel");p.append(e("h2","",title));return p}
function render(){
 const list=$("bots");list.replaceChildren();
 if(!state.bots.length)list.append(e("p","muted","Пока нет проектов."));
 for(const b of state.bots){
  const row=btn("🤖 "+b.name,()=>{selected=b.id;tab="commands";render()},"bot"+(b.id===selected?" active":""));
  row.append(e("div","muted mono",b.username?"@"+b.username:"Локальный проект"));
  list.append(row);
 }
 const work=$("workspace");work.replaceChildren();const b=bot();
 if(!b){work.append(e("div","panel empty","Создай проект бота. Его можно экспортировать в JSON."));return}
 const h=mkPanel(b.name),info=e("div","row between");
 info.append(e("span","muted","Локальный конструктор · не запускает бота"),
 btn("✏️ Имя",()=>modal("Переименовать",[{name:"name",label:"Название",value:b.name,max:80},{name:"username",label:"Username (необязательно)",value:b.username,max:64}],async v=>{
  if(!v.name)throw Error("Название обязательно");
  b.name=v.name;b.username=v.username;
 })));
 h.append(info);work.append(h);
 const tabs=e("div","tabs");
 for(const [k,t] of [["commands","⚡ Команды"],["buttons","🔘 Кнопки"],["settings","⚙️ Данные"]])
 tabs.append(btn(t,()=>{tab=k;render()},"btn"+(tab===k?" active":"")));
 work.append(tabs);
 if(tab==="commands")renderCommands(work,b);
 if(tab==="buttons")renderButtons(work,b);
 if(tab==="settings")renderSettings(work,b);
}
function renderCommands(root,b){
 const p=mkPanel("Команды");
 p.append(btn("＋ Создать команду",()=>modal("Новая команда",[
 {name:"cmd",label:"Имя без /",max:32,value:"help"},
 {name:"reply",label:"Ответ",multi:true,max:3000}
 ],async v=>{
  const cmd=v.cmd.toLowerCase();if(!/^[a-z][a-z0-9_]{0,31}$/.test(cmd))throw Error("Неверное имя команды");
  if(!v.reply)throw Error("Ответ пуст");
  if(Object.keys(b.commands).length>=50&&!Object.hasOwn(b.commands,cmd))throw Error("Максимум 50 команд");
  b.commands[cmd]=v.reply;
 }),"btn primary"));
 for(const [cmd,text] of Object.entries(b.commands)){
  const row=e("div","item"),wrap=e("div","row between"),info=e("div","grow");
  info.append(e("div","title","/"+cmd),e("div","preview",text));
  const actions=e("div","row");
  actions.append(btn("✏️",()=>modal("/"+cmd,[{name:"reply",label:"Ответ",multi:true,max:3000,value:text}],async v=>{
   if(!v.reply)throw Error("Ответ пуст");b.commands[cmd]=v.reply;
  }),"btn small"));
  actions.append(btn("✕",async()=>{
   if(!confirm("Удалить /"+cmd+"?"))return;delete b.commands[cmd];delete b.buttons[cmd];await save();render();
  },"btn small danger"));
  wrap.append(info,actions);row.append(wrap);p.append(row);
 }
 root.append(p);
}
function renderButtons(root,b){
 const p=mkPanel("Inline-кнопки"),cmds=Object.keys(b.commands);
 if(!cmds.length){p.append(e("p","muted","Сначала создай команду."));root.append(p);return}
 let cmd=window.selectedCommand;if(!cmds.includes(cmd))cmd=cmds[0];window.selectedCommand=cmd;
 const selector=e("select","btn");selector.style.width="100%";
 for(const name of cmds){const opt=e("option","", "/"+name);opt.value=name;selector.append(opt)}
 selector.value=cmd;selector.onchange=()=>{window.selectedCommand=selector.value;render()};p.append(selector);
 p.append(btn("＋ Добавить кнопку",()=>modal("Новая кнопка",[
  {name:"title",label:"Надпись",max:45},{name:"reply",label:"Текст при нажатии",max:3000,multi:true}
 ],async v=>{
  if(!v.title||!v.reply)throw Error("Заполни поля");
  const a=b.buttons[cmd] ||= [];if(a.length>=16)throw Error("Максимум 16 кнопок");
  a.push({title:v.title,reply:v.reply});
 }),"btn primary"));
 for(const [i,item] of (b.buttons[cmd]||[]).entries()){
  const row=e("div","item"),wrap=e("div","row between"),info=e("div","grow");
  info.append(e("div","title",item.title),e("div","preview",item.reply));
  const actions=e("div","row");
  actions.append(btn("✏️",()=>modal("Редактор кнопки",[
    {name:"title",label:"Надпись",value:item.title,max:45},
    {name:"reply",label:"Ответ",value:item.reply,max:3000,multi:true}
  ],async v=>{if(!v.title||!v.reply)throw Error("Заполни поля");b.buttons[cmd][i]={title:v.title,reply:v.reply}}),"btn small"));
  actions.append(btn("✕",async()=>{if(!confirm("Удалить кнопку?"))return;b.buttons[cmd].splice(i,1);await save();render()},"btn small danger"));
  wrap.append(info,actions);row.append(wrap);p.append(row);
 }
 root.append(p);
}
function download(name,content,mime){
 const url=URL.createObjectURL(new Blob([content],{type:mime}));
 const a=e("a");a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
}
function importValidation(data){
 if(!data||typeof data!=="object"||data.format!=="BotStudio-v1"||
 !data.commands||typeof data.commands!=="object"||!data.buttons||typeof data.buttons!=="object")
 throw Error("Неверный JSON BotStudio");
 const commands=data.commands,buttons=data.buttons;
 if(Object.keys(commands).length>50)throw Error("Максимум 50 команд");
 for(const [k,v] of Object.entries(commands)){
  if(!/^[a-z][a-z0-9_]{0,31}$/.test(k)||typeof v!=="string"||!v||v.length>3000)
  throw Error("Некорректная команда");
 }
 for(const [name,items] of Object.entries(buttons)){
  if(!Object.hasOwn(commands,name)||!Array.isArray(items)||items.length>16)throw Error("Некорректные кнопки");
  for(const item of items)if(!item||typeof item.title!=="string"||!item.title||item.title.length>45||
   typeof item.reply!=="string"||!item.reply||item.reply.length>3000)throw Error("Некорректная кнопка");
 }
 return {commands,buttons};
}
function renderSettings(root,b){
 const p=mkPanel("Проект и экспорт");
 p.append(e("p","muted","JSON без токенов. Экспорт подходит для переноса конфигурации команд и кнопок."));
 p.append(btn("↓ Скачать JSON",()=>download("botstudio-"+b.id+".json",
 JSON.stringify({format:"BotStudio-v1",commands:b.commands,buttons:b.buttons},null,2),"application/json")));
 const input=e("input");input.type="file";input.accept=".json,application/json";input.style.display="none";
 input.onchange=async()=>{try{
  const file=input.files[0];if(!file||file.size>150000)throw Error("Файл отсутствует или >150 КБ");
  const obj=importValidation(JSON.parse(await file.text()));
  if(!confirm("Заменить команды и кнопки?"))return;
  b.commands=obj.commands;b.buttons=obj.buttons;await save();render();
 }catch(ex){alert(ex.message)}finally{input.value=""}};
 p.append(btn("↑ Импорт JSON",()=>input.click()),input);
 const div=e("div","item");div.append(btn("🗑 Удалить проект",async()=>{
  if(!confirm("Удалить проект "+b.name+"?"))return;
  state.bots=state.bots.filter(x=>x.id!==b.id);selected=state.bots[0]?.id||"";
  await save();render();
 },"btn danger"));p.append(div);root.append(p);
}
$("addBot").onclick=()=>modal("Создать проект бота",[
 {name:"name",label:"Название",value:"Мой бот",max:80},
 {name:"username",label:"Username (необязательно)",max:64}
],async v=>{
 if(!v.name)throw Error("Название обязательно");
 const id=String(Date.now())+Math.random().toString(36).slice(2,7);
 state.bots.push({id,name:v.name,username:v.username,commands:{start:"Привет, {first_name}!"},buttons:{}});
 selected=id;
});
$("refresh").textContent="↓ Все JSON";
$("refresh").onclick=()=>download("botstudio-all.json",
 JSON.stringify({format:"BotStudio-projects-v1",bots:state.bots},null,2),"application/json");
$("logout").textContent="🔒 Закрыть";
$("logout").onclick=()=>{passphrase="";state={bots:[]};selected="";$("app").classList.add("hidden");$("login").classList.remove("hidden");$("pass").value="";};
$("loginForm").onsubmit=async ev=>{
 ev.preventDefault();const pw=$("pass").value,stored=localStorage.getItem(KEY);
 if(pw.length<12){$("loginError").textContent="Пароль минимум 12 символов";$("loginError").classList.remove("hidden");return}
 try{
  if(stored)state=await unseal(stored,pw);
  else state={bots:[]};
  passphrase=pw;
  if(!stored)await save();
  $("loginError").classList.add("hidden");$("login").classList.add("hidden");$("app").classList.remove("hidden");
  $("pass").value="";selected=state.bots[0]?.id||"";render();
 }catch(err){$("loginError").textContent="Неверный пароль или повреждённые данные";$("loginError").classList.remove("hidden")}
};
$("pass").placeholder=localStorage.getItem(KEY)?"Введите пароль":"Придумайте пароль (от 12 символов)";
document.querySelector("#login h1").textContent=localStorage.getItem(KEY)?"🔐 Войти в BotStudio":"🔐 Создать пароль";
