"use strict";
/* BotStudio Python Workspace — @hardst1ly. Files are encrypted locally. */
const $ = id => document.getElementById(id);
const DB = "botstudio_python_workspace_v1";
const encoder = new TextEncoder(), decoder = new TextDecoder();
const ALLOWED = /^[a-zA-Z0-9А-Яа-яЁё_. -]{1,100}$/;
let project = {files:{"main.py":"print('Hello from BotStudio! 🐍')\n"},entry:"main.py"};
let password = "", active = "main.py", runner = null, running = false;
let saveTimer = null, saveSeq = Promise.resolve();
const MAX_FILE = 750000, MAX_TOTAL = 1900000;

function cleanName(name) {
  name = String(name || "").trim();
  if (!ALLOWED.test(name) || name==="." || name===".." || name.startsWith(".")) {
    throw Error("Имя: буквы, цифры, пробел, _, -, точка; без папок (до 100 символов)");
  }
  if (!/\.(py|txt|json|md|csv)$/i.test(name))
    throw Error("Допустимые расширения: .py, .txt, .json, .md, .csv");
  return name;
}
function bytes(text){return encoder.encode(text).byteLength}
function totalSize(files){return Object.values(files).reduce((v,s)=>v+bytes(s),0)}
const from64 = s => Uint8Array.from(atob(s), c=>c.charCodeAt(0));
const to64 = u => btoa(Array.from(u, x=>String.fromCharCode(x)).join(""));
async function derive(secret,salt){
  const base=await crypto.subtle.importKey("raw",encoder.encode(secret),"PBKDF2",false,["deriveKey"]);
  return crypto.subtle.deriveKey({name:"PBKDF2",salt,iterations:220000,hash:"SHA-256"},base,
    {name:"AES-GCM",length:256},false,["encrypt","decrypt"]);
}
async function encrypt(value,secret){
  const salt=crypto.getRandomValues(new Uint8Array(16)),iv=crypto.getRandomValues(new Uint8Array(12));
  const key=await derive(secret,salt);
  const ciphertext=await crypto.subtle.encrypt({name:"AES-GCM",iv},key,encoder.encode(JSON.stringify(value)));
  return JSON.stringify({v:1,s:to64(salt),i:to64(iv),d:to64(new Uint8Array(ciphertext))});
}
async function decrypt(payload,secret){
  const data=JSON.parse(payload);
  if(data.v!==1)throw Error("Unknown version");
  const key=await derive(secret,from64(data.s));
  const decoded=await crypto.subtle.decrypt({name:"AES-GCM",iv:from64(data.i)},key,from64(data.d));
  const parsed=JSON.parse(decoder.decode(decoded));
  if(!parsed||typeof parsed.files!=="object"||Array.isArray(parsed.files))throw Error("Bad data");
  const files=Object.create(null);
  for(const [name,text] of Object.entries(parsed.files)){
    cleanName(name);
    if(typeof text!=="string"||bytes(text)>MAX_FILE)throw Error("Bad file");
    files[name]=text;
  }
  if(totalSize(files)>MAX_TOTAL)throw Error("Project too large");
  return {files,entry:parsed.entry};
}
function status(text){ $("save-state").textContent=text }
function persist(){
  if(!password)return Promise.resolve();
  const snapshot=JSON.parse(JSON.stringify(project));
  if(totalSize(snapshot.files)>MAX_TOTAL){status("⚠️ Лимит 1.9 МБ");return Promise.reject(Error("Достигнут общий лимит 1.9 МБ"))}
  status("Сохранение...");
  // Serialize saves in order, so old async PBKDF2 calls never overwrite newer data.
  saveSeq=saveSeq.catch(()=>{}).then(async()=>{
    const crypt=await encrypt(snapshot,password);
    localStorage.setItem(DB,crypt);
    status("✓ Сохранено локально");
  });
  return saveSeq;
}
function scheduleSave(){
  status("● Не сохранено");
  clearTimeout(saveTimer);
  saveTimer=setTimeout(()=>persist().catch(e=>status("Ошибка сохранения: "+e.message)),650);
}
function flushEdits(){
  if(!Object.prototype.hasOwnProperty.call(project.files,active))return;
  const text=$("editor").value;
  if(bytes(text)>MAX_FILE)throw Error("Файл больше 750 КБ");
  project.files[active]=text;
}
function consoleLine(text,type="info"){
  const c=$("console");
  if(c.textContent==="Готов к запуску Python.")c.textContent="";
  const span=document.createElement("span");
  span.className=type;
  span.textContent=text+"\n";
  c.append(span);
  // Avoid letting large outputs consume unlimited browser memory.
  while(c.textContent.length>120000 && c.firstChild)c.firstChild.remove();
  c.scrollTop=c.scrollHeight;
}
function updateFiles(){
  const list=$("files");list.replaceChildren();
  for(const name of Object.keys(project.files).sort((a,b)=>a.localeCompare(b))){
    const button=document.createElement("button");button.className="file"+(name===active?" active":"");
    button.type="button";
    const icon=document.createElement("span");icon.className="mark";
    icon.textContent=name.endsWith(".py")?"🐍":"📄";
    const label=document.createElement("span");label.className="name";label.textContent=name;
    button.append(icon,label);
    button.onclick=()=>selectFile(name);
    list.append(button);
  }
  if(!Object.keys(project.files).length)list.textContent="Файлов пока нет.";
}
function selectFile(name,skipFlush=false){
  if(!Object.prototype.hasOwnProperty.call(project.files,name))return;
  if(!skipFlush){try{flushEdits()}catch(e){alert(e.message);return}}
  active=name;
  $("editor").value=project.files[name];
  $("active-filename").textContent=name;
  $("run").disabled=running||!name.endsWith(".py");
  $("delete").disabled=running;
  $("rename").disabled=running;
  updateFiles();
}
function refreshRunUI(){
  $("run").disabled=running||!active.endsWith(".py");
  $("stop").disabled=!running;
  $("delete").disabled=running;
  $("rename").disabled=running;
  $("new-file").disabled=running;
  $("upload-file").disabled=running;
  $("runtime").textContent=running?"● Python работает":"● Не запущено";
}
async function createFile(name,text=""){
  name=cleanName(name);
  if(Object.prototype.hasOwnProperty.call(project.files,name))throw Error("Файл уже существует");
  if(bytes(text)>MAX_FILE||totalSize(project.files)+bytes(text)>MAX_TOTAL)throw Error("Слишком большой файл/проект");
  flushEdits();
  project.files[name]=text;selectFile(name,true);await persist();
}
async function start(){
  if(running)return;
  try{
    flushEdits();
    if(!active.endsWith(".py"))throw Error("Выбери .py-файл для запуска");
    await persist();
    $("console").replaceChildren();
    consoleLine("▶ Запуск "+active+"...","info");
    runner=new Worker("./worker.js?v=20261130-runner1");
    running=true;refreshRunUI();
    runner.onmessage=event=>{
      const {type,value}=event.data||{};
      if(type==="stdout")consoleLine(value,"ok");
      else if(type==="stderr")consoleLine(value,"err");
      else if(type==="status"){$("runtime").textContent="● "+value;consoleLine(value,"info")}
      else if(type==="error")consoleLine("Ошибка: "+value,"err");
      else if(type==="exit")consoleLine(value,"ok");
      else if(type==="done")stop(false);
    };
    runner.onerror=event=>{
      consoleLine("Ошибка выполнения: "+event.message,"err");
      stop(false);
    };
    runner.postMessage({type:"run",files:project.files,entry:active});
  }catch(e){consoleLine("Ошибка запуска: "+e.message,"err");stop(false)}
}
function stop(manual=true){
  if(runner){runner.terminate();runner=null}
  if(running&&manual)consoleLine("■ Остановлено пользователем.","warn");
  running=false;refreshRunUI();
}
$("login-form").onsubmit=async ev=>{
  ev.preventDefault();
  const secret=$("password").value;
  if(secret.length<12){$("message").textContent="Минимум 12 символов.";return}
  $("login-button").disabled=true;$("message").textContent="Расшифровка...";
  try{
    if(!crypto.subtle)throw Error("Нужен HTTPS и поддержка WebCrypto");
    const stored=localStorage.getItem(DB);
    const loaded=stored?await decrypt(stored,secret):null;
    if(loaded)project=loaded;
    password=secret;
    if(!stored)await persist();
    $("password").value="";
    $("login").classList.add("hidden");
    $("workspace").classList.remove("hidden");
    active=Object.keys(project.files).includes(project.entry)?project.entry:Object.keys(project.files)[0]||"";
    if(active)selectFile(active,true);else{ $("editor").value="";updateFiles() }
    refreshRunUI();
  }catch(e){$("message").textContent="Неверный пароль или повреждённое хранилище: "+e.message}
  finally{$("login-button").disabled=false}
};
$("editor").addEventListener("input",()=>{
  try{flushEdits();scheduleSave()}catch(e){status("⚠️ "+e.message)}
});
$("new-file").onclick=async()=>{
  const name=prompt("Имя нового файла (например bot.py):","bot.py");
  if(name===null)return;
  try{await createFile(name,"# Новый Python-скрипт\n")}catch(e){alert(e.message)}
};
$("rename").onclick=async()=>{
  if(!active||running)return;
  const old=active,newName=prompt("Новое имя файла:",old);
  if(newName===null)return;
  try{
    const name=cleanName(newName);
    if(name!==old&&Object.prototype.hasOwnProperty.call(project.files,name))throw Error("Имя уже занято");
    flushEdits();
    if(name!==old){project.files[name]=project.files[old];delete project.files[old];active=name;}
    selectFile(active,true);await persist();
  }catch(e){alert(e.message)}
};
$("delete").onclick=async()=>{
  if(!active||running||!confirm("Удалить "+active+"?"))return;
  delete project.files[active];
  active=Object.keys(project.files)[0]||"";
  if(active)selectFile(active,true);
  else{$("editor").value="";$("active-filename").textContent="Нет файла";updateFiles();refreshRunUI();}
  await persist();
};
$("upload-file").onclick=()=>$("file-picker").click();
$("file-picker").onchange=async event=>{
  try{
    flushEdits();
    const inputs=Array.from(event.target.files||[]);
    const pending=Object.create(null);
    for(const file of inputs){
      const name=cleanName(file.name);
      if(file.size>MAX_FILE)throw Error(name+": лимит 750 КБ");
      if(Object.prototype.hasOwnProperty.call(project.files,name) &&
        !confirm("Заменить файл "+name+"?"))continue;
      const buf=await file.arrayBuffer();
      const text=new TextDecoder("utf-8",{fatal:true}).decode(buf);
      if(text.includes("\0"))throw Error("Бинарные файлы не поддерживаются");
      pending[name]=text;
    }
    const merged={...project.files,...pending};
    if(totalSize(merged)>MAX_TOTAL)throw Error("Превышен лимит проекта 1.9 МБ");
    project.files=merged;
    const first=Object.keys(pending)[0];
    if(first)selectFile(first,true);
    await persist();
  }catch(e){alert(e.message)}
  finally{event.target.value=""}
};
$("run").onclick=start;
$("stop").onclick=()=>stop(true);
$("clear").onclick=()=>$("console").replaceChildren();
$("lock").onclick=async()=>{
  if(running)stop(true);
  try{flushEdits();clearTimeout(saveTimer);await persist()}catch(e){alert(e.message);return}
  password="";$("workspace").classList.add("hidden");$("login").classList.remove("hidden");
  $("password").value="";$("message").textContent="";project={files:{},entry:""};
};
$("export").onclick=async()=>{
  try{
    flushEdits();await persist();
    const payload=localStorage.getItem(DB);
    const blob=new Blob([payload],{type:"application/json"});
    const url=URL.createObjectURL(blob);
    const link=document.createElement("a");link.href=url;link.download="botstudio-workspace-encrypted.json";link.click();
    setTimeout(()=>URL.revokeObjectURL(url),1500);
    consoleLine("Скачан зашифрованный backup. Пароль нужен для восстановления.","ok");
  }catch(e){alert(e.message)}
};
$("import-backup").onclick=()=>$("backup-picker").click();
$("backup-picker").onchange=async ev=>{
  const file=ev.target.files?.[0];
  try{
    if(!file) return;
    if(file.size>3000000)throw Error("Резервная копия больше 3 МБ");
    const raw=await file.text();
    const restored=await decrypt(raw,password);
    if(!confirm("Заменить все текущие файлы файлами из backup?"))return;
    if(running)stop(true);
    project=restored;
    active=Object.keys(project.files)[0]||"";
    if(active)selectFile(active,true);
    else{$("editor").value="";$("active-filename").textContent="Нет файла";updateFiles();}
    await persist();
    consoleLine("Файлы восстановлены из резервной копии.","ok");
  }catch(e){alert("Не удалось восстановить: "+e.message)}
  finally{ev.target.value=""}
};
window.addEventListener("beforeunload",()=>{if(running)stop(false)});
$("login-button").textContent=localStorage.getItem(DB)?"🔓 Открыть файлы":"🔐 Создать пароль и открыть";