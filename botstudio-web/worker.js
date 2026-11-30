/* BotStudio Python runtime — executed in an isolated Web Worker. */
let runtime = null;
let busy = false;
let abortFlag = false;
const CDN = "https://cdn.jsdelivr.net/pyodide/v0.27.7/full/pyodide.js";
function emit(type, value) { self.postMessage({type, value: String(value ?? "")}); }
self.onmessage = async event => {
  const data = event.data || {};
  if (data.type !== "run" || busy) return;
  busy = true;
  try {
    emit("status", "Загрузка Python...");
    if (!runtime) {
      importScripts(CDN);
      runtime = await loadPyodide({
        stdout: text => emit("stdout", text),
        stderr: text => emit("stderr", text)
      });
    }
    emit("status", "Подготовка файлов...");
    try { runtime.FS.mkdir("/workspace"); } catch (e) {}
    const files = data.files || {};
    // A fresh workspace is created each run. Avoid path traversal.
    for (const fileName of Object.keys(files)) {
      if (!/^[a-zA-Z0-9А-Яа-яЁё_. -]{1,100}$/.test(fileName) ||
          fileName === "." || fileName === ".." || fileName.startsWith(".")) continue;
      const text = String(files[fileName]);
      if (text.length > 750000) continue;
      runtime.FS.writeFile("/workspace/" + fileName, text, {encoding: "utf8"});
    }
    runtime.runPython("import os, sys\nos.chdir('/workspace')\nif '/workspace' not in sys.path: sys.path.insert(0, '/workspace')");
    emit("status", "Выполняется...");
    const name = data.entry;
    if (!Object.prototype.hasOwnProperty.call(files, name)) throw Error("Файл не найден");
    if (!name.toLowerCase().endsWith(".py")) throw Error("Для запуска нужен .py-файл");
    const safe = JSON.stringify(name);
    const source = runtime.FS.readFile("/workspace/" + name, {encoding:"utf8"});
    runtime.globals.set("__bs_source", source);
    runtime.globals.set("__bs_filename", "/workspace/" + name);
    await runtime.runPythonAsync(
      "import __main__\n__main__.__dict__['__file__'] = __bs_filename\n" +
      "exec(compile(__bs_source, __bs_filename, 'exec'), __main__.__dict__)\n"
    );
    emit("exit", "Скрипт завершён успешно.");
  } catch (error) {
    emit("error", String(error && error.message || error));
  } finally {
    busy = false;
    emit("done", "");
  }
};