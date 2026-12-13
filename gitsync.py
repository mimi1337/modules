# meta developer: @hardst1ly
# requires: aiohttp
"""GitSync: explicit Git operations for trusted WebIDE projects."""
import asyncio
import hashlib
import secrets
import time
import html
import json
import os
import re
import shlex
import shutil
import signal
import tempfile
import stat
import zipfile
from pathlib import Path
from urllib.parse import urlsplit, quote

import aiohttp
from .. import loader, utils


class GitHubAPIError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@loader.tds
class GitSyncMod(loader.Module):
    """GitHub + WebIDE: clone, commit, push, pull, branches."""
    strings = {"name": "GitSync"}
    VERSION = "2.3.0"
    ROOT = Path("/data/runtime/gitsync")
    IDE_MANIFEST = "{\n  \"name\": \"mimi-github-publish\",\n  \"displayName\": \"MiMi WebIDE Tools\",\n  \"description\": \"Publish WebIDE projects using local GitSync\",\n  \"version\": \"1.3.0\",\n  \"publisher\": \"mimi\",\n  \"engines\": {\n    \"vscode\": \"^1.74.0\"\n  },\n  \"categories\": [\n    \"Other\"\n  ],\n  \"main\": \"./extension.js\",\n  \"extensionKind\": [\n    \"workspace\"\n  ],\n  \"activationEvents\": [\n    \"onStartupFinished\",\n    \"onCommand:mimi.publish\",\n    \"onCommand:mimi.release\",\n    \"onCommand:mimi.preview\",\n    \"onCommand:mimi.previewStop\",\n    \"onCommand:mimi.webFolder\"\n  ],\n  \"capabilities\": {\n    \"untrustedWorkspaces\": {\n      \"supported\": false\n    }\n  },\n  \"contributes\": {\n    \"commands\": [\n      {\n        \"command\": \"mimi.publish\",\n        \"title\": \"MiMi: Publish to GitHub\",\n        \"icon\": \"$(cloud-upload)\"\n      },\n      {\n        \"command\": \"mimi.release\",\n        \"title\": \"MiMi: Create GitHub Release\",\n        \"icon\": \"$(package)\"\n      },\n      {\n        \"command\": \"mimi.preview\",\n        \"title\": \"MiMi: Preview Website\",\n        \"icon\": \"$(globe)\"\n      },\n      {\n        \"command\": \"mimi.previewStop\",\n        \"title\": \"MiMi: Stop Website Preview\"\n      },\n      {\n        \"command\": \"mimi.webFolder\",\n        \"title\": \"MiMi: Website Folder\",\n        \"icon\": \"$(folder-opened)\"\n      }\n    ],\n    \"menus\": {\n      \"scm/title\": [\n        {\n          \"command\": \"mimi.publish\",\n          \"group\": \"navigation\"\n        },\n        {\n          \"command\": \"mimi.release\",\n          \"group\": \"navigation@2\"\n        }\n      ],\n      \"editor/title\": [\n        {\n          \"command\": \"mimi.preview\",\n          \"when\": \"resourceExtname == .html || resourceExtname == .htm\",\n          \"group\": \"navigation\"\n        }\n      ],\n      \"explorer/context\": [\n        {\n          \"command\": \"mimi.preview\",\n          \"when\": \"resourceExtname == .html || resourceExtname == .htm\",\n          \"group\": \"navigation\"\n        }\n      ]\n    }\n  }\n}\n"
    IDE_JS = "const vscode = require('vscode');\nconst net = require('net');\nconst path = require('path');\nconst SOCKET = '/data/runtime/gitsync/ide.sock';\nlet busy = false;\nfunction rpc(data) {\n  return new Promise((resolve, reject) => {\n    const conn = net.createConnection(SOCKET);\n    let buffer = '', settled = false;\n    const finish = (error, value) => {\n      if (settled) return;\n      settled = true;\n      conn.destroy();\n      error ? reject(error) : resolve(value);\n    };\n    conn.setEncoding('utf8');\n    conn.setTimeout(600000);\n    conn.on('connect', () => conn.write(JSON.stringify(data) + '\\n'));\n    conn.on('data', chunk => {\n      buffer += chunk;\n      if (buffer.length > 65536) return finish(new Error('GitSync response too large'));\n      const end = buffer.indexOf('\\n');\n      if (end < 0) return;\n      try {\n        const result = JSON.parse(buffer.slice(0, end));\n        if (!result.ok) return finish(new Error(result.error || 'GitSync error'));\n        finish(null, result.data);\n      } catch (e) { finish(e); }\n    });\n    conn.on('timeout', () => finish(new Error('GitSync timeout; check status before retrying')));\n    conn.on('error', () => finish(new Error('GitSync bridge unavailable. Update GitSync in Hikka.')));\n    conn.on('end', () => finish(new Error('GitSync disconnected; check repository before retrying')));\n  });\n}\nasync function project(info) {\n  info = info || await rpc({op:'list'});\n  const root = info.root;\n  const folders = vscode.workspace.workspaceFolders || [];\n  const containing = file => {\n    if (!file) return null;\n    const relative = path.relative(root, file);\n    if (relative === '..' || relative.startsWith('../') || path.isAbsolute(relative)) return null;\n    const first = relative.split(path.sep)[0];\n    return info.projects.includes(first) ? first : info.projects.includes('.') ? '.' : null;\n  };\n  const wholeRoot = folders.some(f => path.resolve(f.uri.fsPath) === path.resolve(root));\n  const eligible = wholeRoot ? info.projects : [...new Set(folders.map(f => containing(f.uri.fsPath)).filter(Boolean))];\n  if (!eligible.length) throw new Error('Open a project folder inside WebIDE/projects first.');\n  if (eligible.length === 1) return eligible[0];\n  const picked = await vscode.window.showQuickPick(eligible, {placeHolder:'Project to publish'});\n  return picked;\n}\nfunction activate(context) {\n  const output = vscode.window.createOutputChannel('MiMi GitSync');\n  const item = vscode.window.createStatusBarItem('mimi.publish', vscode.StatusBarAlignment.Left, 95);\n  item.name = 'MiMi GitHub Publish';\n  item.text = '$(cloud-upload) Publish to GitHub';\n  item.tooltip = 'Save, scan, commit and push the selected WebIDE project';\n  item.command = 'mimi.publish';\n  item.show();\n  const folderItem = vscode.window.createStatusBarItem('mimi.webFolder', vscode.StatusBarAlignment.Left, 97);\n  folderItem.text = '$(folder-opened) Website Folder';\n  folderItem.tooltip = 'Select the actual IDE folder to display in Telegram WebBuilder';\n  folderItem.command = 'mimi.webFolder';\n  folderItem.show();\n  context.subscriptions.push(folderItem, vscode.commands.registerCommand('mimi.webFolder', async () => {\n    if (!vscode.workspace.isTrusted) return vscode.window.showWarningMessage('Trust your own workspace first.');\n    try {\n      const current = vscode.workspace.workspaceFolders?.[0]?.uri;\n      const picked = await vscode.window.showOpenDialog({defaultUri:current,canSelectFiles:false,canSelectFolders:true,canSelectMany:false,openLabel:'Use folder in WebBuilder'});\n      if (!picked?.length) return;\n      const root = picked[0].fsPath;\n      const yes = await vscode.window.showWarningMessage('Use this folder for private WebBuilder hosting?', {modal:true,detail:root+'\\nChoose only your own website files. Existing files will not be moved or deleted.'},'Use folder');\n      if (yes !== 'Use folder') return;\n      if (!await vscode.workspace.saveAll(false)) throw new Error('Could not save files.');\n      const result = await rpc({op:'web_set_root',root});\n      vscode.window.showInformationMessage('WebBuilder folder: '+result.root+'. Refresh .web in Telegram.');\n    } catch(e) { vscode.window.showErrorMessage('MiMi Website Folder: '+String(e.message||e).slice(0,350)); }\n  }));\n  const previewItem = vscode.window.createStatusBarItem('mimi.preview', vscode.StatusBarAlignment.Left, 96);\n  previewItem.name = 'MiMi Website Preview';\n  previewItem.text = '$(globe) Preview Website';\n  previewItem.tooltip = 'Open local HTML from WebIDE without GitHub';\n  previewItem.command = 'mimi.preview';\n  previewItem.show();\n  let previewBusy = false;\n  context.subscriptions.push(previewItem, vscode.commands.registerCommand('mimi.preview', async (uri) => {\n    if (previewBusy) return;\n    if (!vscode.workspace.isTrusted) return vscode.window.showWarningMessage('Trust your own workspace first.');\n    previewBusy = true;\n    try {\n      if (!await vscode.workspace.saveAll(false)) throw new Error('Could not save all files.');\n      const info = await rpc({op:'web_list'});\n      const active = uri && uri.fsPath ? uri : vscode.window.activeTextEditor?.document.uri;\n      let name, folder, entry = 'index.html';\n      if (active && /\\.html?$/i.test(active.fsPath)) {\n        const rel = path.relative(info.root,active.fsPath);\n        const parts = rel.split(path.sep);\n        if (rel && rel!=='..' && !rel.startsWith('../') && !path.isAbsolute(rel)) {\n          if (parts.length >= 2 && info.projects.includes(parts[0])) name = parts.shift();\n          else if (info.projects.includes('.')) name = '.';\n          if (name) { entry = parts.pop(); folder = parts.join('/') || '.'; }\n        }\n      }\n      if (!name) {\n        name = await project(info);\n        if (!name) return;\n        const data = await rpc({op:'preview_list',name,root:info.root});\n        if (!data.folders.length) throw new Error('No index.html found. Open your HTML file first.');\n        folder = data.folders.length===1 ? data.folders[0] : await vscode.window.showQuickPick(data.folders,{placeHolder:'Choose website folder'});\n        if (folder===undefined) return;\n      }\n      previewItem.text='$(sync~spin) Opening preview...';\n      const result=await rpc({op:'preview_start',name,folder,entry,root:info.root});\n      const url=vscode.Uri.parse(result.url);\n      if(url.scheme!=='https') throw new Error('Private HTTPS WebIDE is required.');\n      if(!await vscode.env.openExternal(url)) throw new Error('Could not open browser tab.');\n    } catch(e) {\n      vscode.window.showErrorMessage('MiMi Preview: '+String(e.message||e).slice(0,350));\n    } finally {\n      previewItem.text='$(globe) Preview Website';\n      previewBusy=false;\n    }\n  }),vscode.commands.registerCommand('mimi.previewStop',async()=>{\n    try{\n      const info=await rpc({op:'web_list'});\n      const name=await project(info);\n      if(!name)return;\n      await rpc({op:'preview_stop',name,root:info.root});\n      vscode.window.showInformationMessage('Website preview stopped.');\n    }catch(e){vscode.window.showErrorMessage('MiMi Preview: '+String(e.message||e).slice(0,350));}\n  }));\n  const releaseItem = vscode.window.createStatusBarItem('mimi.release', vscode.StatusBarAlignment.Left, 94);\n  releaseItem.name = 'MiMi GitHub Release';\n  releaseItem.text = '$(package) GitHub Release';\n  releaseItem.command = 'mimi.release';\n  releaseItem.show();\n  context.subscriptions.push(releaseItem, vscode.commands.registerCommand('mimi.release', async () => {\n    if (busy) return vscode.window.showWarningMessage('Another GitHub operation is running.');\n    if (!vscode.workspace.isTrusted) return vscode.window.showWarningMessage('Trust your own workspace first.');\n    busy = true;\n    try {\n      const name = await project();\n      if (!name) return;\n      if (!await vscode.workspace.saveAll(false)) throw new Error('Some files could not be saved.');\n      const target = await rpc({op:'release_target',name});\n      const tag = await vscode.window.showInputBox({title:'Release tag (new)',prompt:'Example: v1.0.0',ignoreFocusOut:true,validateInput:v=>/^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/.test(v)?undefined:'Use a new tag such as v1.0.0'});\n      if (!tag) return;\n      const title = await vscode.window.showInputBox({title:'Release title',value:tag,ignoreFocusOut:true});\n      if (title === undefined) return;\n      const notesMode = await vscode.window.showQuickPick(['Generate changelog automatically','Write notes manually'],{placeHolder:'Release notes'});\n      if (!notesMode) return;\n      const auto = notesMode.startsWith('Generate');\n      const notes = auto ? '' : await vscode.window.showInputBox({title:'Release notes',prompt:'Optional description',ignoreFocusOut:true});\n      if (notes === undefined) return;\n      const mode = await vscode.window.showQuickPick(['Stable release','Pre-release','Draft only'],{placeHolder:'Release type'});\n      if (!mode) return;\n      const pick = await vscode.window.showQuickPick(['Select EXE / ZIP / other build artifacts','No assets'],{placeHolder:'Attach files?'});\n      if (!pick) return;\n      let assets = [];\n      if (pick.startsWith('Select')) {\n        const files = await vscode.window.showOpenDialog({defaultUri:vscode.Uri.file(target.path),canSelectMany:true,canSelectFiles:true,canSelectFolders:false,filters:{'Build artifacts':['exe','zip','msi','apk','tar','gz','whl','deb','AppImage','dmg','7z','rar']}});\n        if (!files || !files.length) return;\n        assets = files.map(f=>path.relative(target.path,f.fsPath));\n      }\n      const plan = await rpc({op:'release_plan',name,tag,assets});\n      const summary = plan.assets.map(a=>a.name+' ('+(a.size/1048576).toFixed(2)+' MiB)').join('\\n');\n      const yes = await vscode.window.showWarningMessage(\n        'Create '+mode+' '+target.repo+' @ '+tag+' ('+(target.private?'PRIVATE':'PUBLIC')+')?',\n        {modal:true,detail:'Commit: '+target.sha.slice(0,12)+'\\n'+(summary||'No assets')+'\\nVerify files contain no credentials. GitSync cannot fully scan binary archives.'},'Create release');\n      if (yes !== 'Create release') return;\n      releaseItem.text='$(sync~spin) Creating release...';\n      const result=await vscode.window.withProgress({location:vscode.ProgressLocation.Notification,title:'MiMi: creating GitHub release',cancellable:false},()=>rpc({\n        op:'release_create',name,tag,title:title||tag,notes,auto,mode,assets,plan:plan.nonce,\n        repo:target.repo,id:target.id,private:target.private,sha:target.sha\n      }));\n      output.appendLine(result.message);\n      const action=await vscode.window.showInformationMessage(result.message,'Open GitHub');\n      if(action==='Open GitHub') await vscode.env.openExternal(vscode.Uri.parse(result.url));\n    } catch(e) {\n      output.appendLine(String(e.message||e));\n      const action=await vscode.window.showErrorMessage('MiMi Release: '+String(e.message||e).slice(0,500),'Show output');\n      if(action==='Show output') output.show(true);\n    } finally {\n      releaseItem.text='$(package) GitHub Release';\n      busy=false;\n    }\n  }));\n  context.subscriptions.push(output,item,vscode.commands.registerCommand('mimi.publish', async () => {\n    if (busy) return vscode.window.showWarningMessage('Publication already running.');\n    if (!vscode.workspace.isTrusted) return vscode.window.showWarningMessage('Trust your own workspace before publishing.');\n    busy = true;\n    try {\n      const name = await project();\n      if (!name) return;\n      const state = await rpc({op:'inspect',name});\n      let repo = state.repo;\n      if (!repo) {\n        repo = await vscode.window.showInputBox({title:'GitHub repository',prompt:'Existing repository: owner/repo or https://github.com/owner/repo',ignoreFocusOut:true});\n        if (!repo) return;\n      }\n      const target = await rpc({op:'target',name,repo});\n      const destination = target.repo + ' / ' + target.branch;\n      const answer = await vscode.window.showWarningMessage(\n        'Publish '+name+' → '+destination+' ('+(target.private?'PRIVATE':'PUBLIC')+')?',\n        {modal:true,detail:'Save files, scan for common secrets, commit and push. No force push. Review code before publishing.'},'Publish');\n      if (answer !== 'Publish') return;\n      if (!await vscode.workspace.saveAll(false)) throw new Error('Some files could not be saved.');\n      item.text = '$(sync~spin) Publishing...';\n      const result = await vscode.window.withProgress({location:vscode.ProgressLocation.Notification,title:'MiMi: publishing '+name,cancellable:false},()=>rpc({\n        op:'publish',name,repo:target.repo,id:target.id,private:target.private,branch:target.branch\n      }));\n      output.appendLine(result.message);\n      const action = await vscode.window.showInformationMessage('Published to '+destination,'Open GitHub','Show output');\n      if (action==='Open GitHub') await vscode.env.openExternal(vscode.Uri.parse('https://github.com/'+target.repo));\n      if (action==='Show output') output.show(true);\n    } catch (e) {\n      output.appendLine(String(e.message || e));\n      const action = await vscode.window.showErrorMessage('MiMi: '+String(e.message || e).slice(0,400),'Show output');\n      if (action==='Show output') output.show(true);\n    } finally {\n      item.text = '$(cloud-upload) Publish to GitHub';\n      busy = false;\n    }\n  }));\n}\nmodule.exports={activate};\n"
    LIMIT = 2 * 1024 * 1024
    REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")
    SECRET = re.compile(
        rb"gh[pousr]_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{25,}|"
        rb"\b[0-9]{6,15}:[A-Za-z0-9_-]{30,}\b|"
        rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|"
        rb"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|"
        rb"\bsk-(?:proj-)?[A-Za-z0-9_-]{24,}|"
        rb"(?i:\b(?:api[_-]?key|access[_-]?token|bot[_-]?token|password|secret[_-]?key)\s*[:=]\s*[\"'][^\"'\r\n]{12,}[\"'])"
    )

    def __init__(self):
        self.config = loader.ModuleConfig(
            loader.ConfigValue("projects_dir", "/data/runtime/webide/projects", "Папка проектов WebIDE."),
            loader.ConfigValue("github_token", "", "Необязательный PAT. Старый токен из файла сохраняется. Настраивай только в Избранном; предпочтительно через SSH.", validator=loader.validators.Hidden(loader.validators.String())),
            loader.ConfigValue("author_name", "", "Имя автора Git. Если пусто, используется git config user.name проекта."),
            loader.ConfigValue("author_email", "", "Email автора Git, можно GitHub noreply."),
        )
        self._lock = asyncio.Lock()
        self._active = None
        self._delete_pending = {}
        self._ide_server = None
        self._ide_tasks = set()
        self._ide_install_task = None
        self._ide_install_lock = asyncio.Lock()
        self._ide_status = "Не установлен"
        self._ide_socket_inode = None
        self._release_plans = {}

    async def client_ready(self):
        self._owner = int((await self._client.get_me()).id)
        try:
            await self._ide_bridge_start()
            self._ide_install_task = asyncio.ensure_future(self._ide_auto_install())
        except Exception as exc:
            self._ide_status = "Bridge: " + type(exc).__name__

    async def on_unload(self):
        if self._ide_server:
            self._ide_server.close()
            await self._ide_server.wait_closed()
        tasks = list(self._ide_tasks)
        if self._ide_install_task:
            tasks.append(self._ide_install_task)
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._active:
            await self._terminate(self._active)
        p = self.ROOT / "ide.sock"
        try:
            if self._ide_socket_inode and p.lstat().st_ino == self._ide_socket_inode:
                p.unlink()
        except OSError:
            pass

    async def _ide_bridge_start(self):
        p = self._root() / "ide.sock"
        if p.exists() or p.is_symlink():
            info = p.lstat()
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise ValueError("Некорректный сокет GitSync")
            try:
                _, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(p)), 1)
            except (ConnectionRefusedError, FileNotFoundError):
                p.unlink(missing_ok=True)
            else:
                writer.close()
                await writer.wait_closed()
                raise ValueError("GitSync bridge already running")
        self._ide_server = await asyncio.start_unix_server(self._ide_connection, path=str(p), limit=8192)
        os.chmod(str(p), 0o600)
        self._ide_socket_inode = p.lstat().st_ino

    async def _ide_connection(self, reader, writer):
        task = asyncio.current_task()
        self._ide_tasks.add(task)
        try:
            try:
                line = await asyncio.wait_for(reader.readline(), 5)
                if not line or len(line) > 8192:
                    return
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("Некорректный запрос")
                async with self._lock:
                    data = await asyncio.wait_for(self._ide_rpc(request), 540)
                reply = {"ok": True, "data": data}
            except Exception as exc:
                try:
                    error = self._redact(str(exc))[:1800] if isinstance(exc, ValueError) else type(exc).__name__
                except Exception:
                    error = type(exc).__name__
                reply = {"ok": False, "error": error}
            writer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
            await asyncio.wait_for(writer.drain(), 5)
        except (OSError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            self._ide_tasks.discard(task)
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _ide_inspect(self, name):
        p = self._project(name)
        if not (p / ".git").exists():
            return p, "", "main"
        p = await self._repo(name)
        branch = await self._branch(p)
        remotes = (await self._txt(p, "remote")).splitlines()
        repo = urlsplit(await self._origin(p)).path[1:-4] if "origin" in remotes else ""
        return p, repo, branch

    async def _ide_target(self, name, value):
        p, existing, branch = await self._ide_inspect(name)
        if not isinstance(value, str):
            raise ValueError("Укажи owner/repo")
        if value.startswith("https://"):
            value = urlsplit(self._safe_url(value)).path[1:-4]
        self._url(value)
        if existing and existing.casefold() != value.casefold():
            raise ValueError("origin уже привязан к другому репозиторию")
        data = await self._api("GET", "/repos/" + value)
        full = data.get("full_name")
        if not isinstance(full, str) or full.casefold() != value.casefold():
            raise ValueError("GitHub вернул другой репозиторий")
        self._url(full)
        if not isinstance(data.get("id"), int) or not isinstance(data.get("private"), bool):
            raise ValueError("Не удалось подтвердить репозиторий")
        if data.get("archived") or data.get("disabled") or (data.get("permissions") or {}).get("push") is False:
            raise ValueError("Репозиторий недоступен для записи")
        return p, existing, {"repo": full, "id": data["id"], "private": data["private"], "branch": branch}

    async def _ide_rpc(self, request):
        op = request.get("op")
        if op == "list":
            root = self._projects()
            names = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.is_symlink()
                           and not p.name.startswith(".") and p.name.isprintable()
                           and len(p.name) <= 150 and "\\" not in p.name)
            return {"root": str(root), "projects": names[:300]}
        if op in ("web_list", "web_set_root", "preview_list", "preview_start", "preview_stop"):
            builder = self.lookup("WebBuilder")
            if not builder or not hasattr(builder, "_set_workspace"):
                raise ValueError("Обнови WebBuilder до 1.3")
            if op == "web_set_root":
                return await builder._set_workspace(request.get("root"))
            root = builder._root()
            if op == "web_list":
                return {"root": str(root), "projects": builder._names()[:300]}
            requested = request.get("root")
            if requested is None:
                if root != self._projects().resolve():
                    raise ValueError("Обнови расширение IDE до 1.3")
            elif requested != str(root):
                raise ValueError("Папка WebBuilder изменилась. Повтори действие.")
            return await builder._ide_preview(request)
        if op in ("release_target", "release_plan", "release_create"):
            return await self._release_rpc(request)
        if op not in ("inspect", "target", "publish"):
            raise ValueError("Unsupported operation")
        name = request.get("name")
        if not isinstance(name, str):
            raise ValueError("Укажи папку проекта")
        if op == "inspect":
            _, repo, branch = await self._ide_inspect(name)
            return {"repo": repo, "branch": branch}
        p, existing, target = await self._ide_target(name, request.get("repo"))
        if op == "target":
            return target
        if any(request.get(k) != target[k] for k in ("repo", "id", "private", "branch")):
            raise ValueError("Репозиторий, видимость или ветка изменились. Повтори подтверждение.")
        if not (p / ".git").exists():
            await self._git(p, "init", "-b", "main")
        p = await self._repo(name)
        if not existing:
            await self._git(p, "remote", "add", "origin", self._url(target["repo"]))
        if await self._branch(p) != target["branch"]:
            raise ValueError("Ветка изменилась")
        commit = await self._commit(p, "Update from MiMi WebIDE")
        code, _ = await self._git(p, "rev-parse", "--verify", "HEAD", check=False)
        if code != 0:
            raise ValueError("Нет безопасных файлов для первого коммита")
        _, _, latest = await self._ide_target(name, target["repo"])
        if latest != target:
            raise ValueError("Цель изменилась. Коммит сохранён локально, push отменён.")
        try:
            pushed = await self._push(p)
        except Exception as exc:
            raise ValueError("Коммит сохранён локально (если были изменения). Push не подтверждён: " +
                             (str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
        return {"message": commit + "\n" + pushed}

    async def _release_target(self, name):
        p, repo, branch = await self._ide_inspect(name)
        if not repo:
            raise ValueError("Сначала Publish to GitHub: origin не привязан")
        p, _, target = await self._ide_target(name, repo)
        if await self._txt(p, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError("Сначала отправь изменения через Publish to GitHub")
        sha = await self._txt(p, "rev-parse", "HEAD")
        remote = await self._api("GET", "/repos/" + target["repo"] + "/commits/" + quote(branch, safe=""))
        if remote.get("sha") != sha:
            raise ValueError("Локальный HEAD отличается от GitHub. Сначала Publish to GitHub / Pull.")
        return p, dict(target, sha=sha, path=str(p.resolve()))

    async def _release_tag(self, repo, tag):
        if not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", tag):
            raise ValueError("Тег: например v1.0.0")
        if ".." in tag or tag.endswith((".", ".lock")):
            raise ValueError("Некорректный тег")
        # This UI creates new releases, not updates to existing releases.
        for endpoint in ("/releases/tags/", "/git/ref/tags/"):
            try:
                await self._api("GET", "/repos/" + repo + endpoint + quote(tag, safe=""))
            except GitHubAPIError as exc:
                if exc.status != 404:
                    raise
            else:
                raise ValueError("Тег или релиз уже существует. Выбери новый тег.")

    def _release_files(self, project, paths):
        if not isinstance(paths, list) or len(paths) > 10:
            raise ValueError("Максимум 10 файлов")
        assets = []
        names = set()
        total = 0
        allowed = (".exe", ".zip", ".msi", ".apk", ".tar", ".gz", ".whl", ".deb", ".appimage", ".dmg", ".7z", ".rar")
        for raw in paths:
            if not isinstance(raw, str) or len(raw) > 500:
                raise ValueError("Некорректный путь файла")
            relative = Path(raw)
            if relative.is_absolute() or not relative.parts or ".." in relative.parts:
                raise ValueError("Файл должен находиться в проекте")
            if any(part.startswith(".") or part.lower() in ("venv", "node_modules", "__pycache__") for part in relative.parts):
                raise ValueError("Скрытые файлы и окружения не загружаются")
            p = project / relative
            if any((project.joinpath(*relative.parts[:i])).is_symlink() for i in range(1, len(relative.parts)+1)):
                raise ValueError("Символические ссылки запрещены")
            if not p.is_file() or project.resolve() not in p.resolve().parents or not p.name.lower().endswith(allowed):
                raise ValueError("Выбери готовый артефакт внутри проекта")
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,149}", p.name) or p.name in names:
                raise ValueError("Имя файла: латиница, цифры, ._-; без дубликатов")
            st = p.stat()
            total += st.st_size
            if not 0 < st.st_size <= 100*1024*1024 or total > 300*1024*1024:
                raise ValueError("Лимит 100 МиБ на файл, 300 МиБ суммарно")
            # Check archive names without extracting arbitrary archives.
            if p.suffix.lower() == ".zip":
                with zipfile.ZipFile(str(p)) as z:
                    for item in z.infolist():
                        if self._blocked(item.filename.rstrip("/")) or item.flag_bits & 1:
                            raise ValueError("ZIP содержит потенциально секретный или зашифрованный файл")
            names.add(p.name)
            assets.append({"path": str(relative), "name": p.name, "size": st.st_size,
                           "mtime": st.st_mtime_ns, "inode": st.st_ino})
        return assets

    async def _release_upload(self, project, repo, rid, asset):
        # Fixed official uploads endpoint; never follow a redirect carrying PAT.
        url = "https://uploads.github.com/repos/" + repo + "/releases/" + str(rid) + "/assets"
        path = project / asset["path"]
        headers = {"Authorization": "Bearer " + self._token(), "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/octet-stream",
                   "Content-Length": str(asset["size"])}
        fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or (st.st_size, st.st_mtime_ns, st.st_ino) != (asset["size"], asset["mtime"], asset["inode"]):
                raise ValueError("Артефакт изменился после подтверждения: " + asset["name"])
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=100)) as session:
                async with session.post(url, params={"name": asset["name"]}, data=stream,
                                        headers=headers, allow_redirects=False) as response:
                    if response.status != 201:
                        raise ValueError("Upload " + asset["name"] + ": HTTP " + str(response.status))
                    result = await response.json()
                    if result.get("state") != "uploaded" or result.get("size") != asset["size"]:
                        raise ValueError("GitHub не подтвердил полную загрузку: " + asset["name"])

    async def _release_rpc(self, request):
        name = request.get("name")
        if not isinstance(name, str):
            raise ValueError("Укажи проект")
        p, target = await self._release_target(name)
        op = request.get("op")
        if op == "release_target":
            return target
        tag = request.get("tag")
        await self._release_tag(target["repo"], tag)
        assets = self._release_files(p, request.get("assets", []))
        now = time.monotonic()
        self._release_plans = {k:v for k,v in self._release_plans.items() if v[0] > now}
        if op == "release_plan":
            if len(self._release_plans) >= 20:
                raise ValueError("Слишком много незавершённых подтверждений")
            nonce = secrets.token_urlsafe(18)
            fingerprint = hashlib.sha256(self._token().encode()).digest()
            self._release_plans[nonce] = (now+300, name, tag, target, assets, fingerprint)
            return {"nonce": nonce, "assets": [{"name": a["name"], "size": a["size"]} for a in assets]}
        nonce = request.get("plan")
        if not isinstance(nonce, str):
            raise ValueError("Подтверди создание релиза")
        plan = self._release_plans.pop(nonce, None)
        if not plan or plan[1:] != (name, tag, target, assets, hashlib.sha256(self._token().encode()).digest()):
            raise ValueError("Подтверждение истекло или проект/файлы изменились")
        if any(request.get(k) != target[k] for k in ("repo", "id", "private", "sha")):
            raise ValueError("Цель релиза изменилась")
        title, notes, mode = request.get("title"), request.get("notes"), request.get("mode")
        if not isinstance(title, str) or not 1 <= len(title) <= 150 or not isinstance(notes, str) or len(notes) > 2000:
            raise ValueError("Заголовок до 150, описание до 2000 символов")
        if mode not in ("Stable release", "Pre-release", "Draft only") or not isinstance(request.get("auto"), bool):
            raise ValueError("Некорректный тип релиза")
        self._scan(title.encode("utf-8"), "release title")
        self._scan(notes.encode("utf-8"), "release notes")
        repo = target["repo"]
        release = await self._api("POST", "/repos/" + repo + "/releases", {
            "tag_name": tag, "target_commitish": target["sha"], "name": title,
            "body": notes, "generate_release_notes": request["auto"],
            "draft": True, "prerelease": mode == "Pre-release"})
        rid = release.get("id")
        if not isinstance(rid, int) or release.get("draft") is not True:
            raise ValueError("GitHub не подтвердил создание черновика")
        url = "https://github.com/" + repo + "/releases"
        try:
            for asset in assets:
                await self._release_upload(p, repo, rid, asset)
            if mode != "Draft only":
                _, latest = await self._release_target(name)
                if latest != target:
                    raise ValueError("Репозиторий изменился во время загрузки")
                result = await self._api("PATCH", "/repos/" + repo + "/releases/" + str(rid), {"draft": False})
                if result.get("draft") is not False:
                    raise ValueError("Публикация не подтверждена")
                url = "https://github.com/" + repo + "/releases/tag/" + quote(tag, safe="")
        except Exception as exc:
            raise ValueError("Релиз создан как черновик; проверь " + url + ". " +
                             (str(exc) if isinstance(exc, ValueError) else type(exc).__name__))
        return {"message": ("Draft created: " if mode == "Draft only" else "Release published: ") + repo + " @ " + tag +
                " · assets: " + str(len(assets)), "url": url}

    async def _ide_auto_install(self):
        try:
            await self._ide_install()
        except Exception as exc:
            self._ide_status = "Ошибка установки: " + (str(exc)[:180] if isinstance(exc, ValueError) else type(exc).__name__)

    async def _ide_install(self, force=False):
        async with self._ide_install_lock:
            if not self._ide_server:
                raise ValueError("Локальный bridge не запущен")
            root = self._root()
            ide = self._projects().parent
            exe = shutil.which("code-server")
            if not exe or not (ide / "extensions").is_dir() or not (ide / "user-data").is_dir():
                raise ValueError("Сначала запусти WebIDE")
            marker = root / "ide-extension-version"
            if not force and marker.is_file() and not marker.is_symlink() and marker.read_text() == "1.3.0" and (ide / "extensions" / "mimi.mimi-github-publish-1.3.0").is_dir():
                self._ide_status = "Установлен"
                return
            self._ide_status = "Установка"
            manifest = '''<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011"><Metadata><Identity Language="en-US" Id="mimi-github-publish" Version="1.3.0" Publisher="mimi"/><DisplayName>MiMi GitHub Publish</DisplayName><Description xml:space="preserve">Publish WebIDE projects</Description><Categories>Other</Categories><Properties><Property Id="Microsoft.VisualStudio.Code.Engine" Value="^1.74.0"/><Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace"/></Properties></Metadata><Installation><InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation><Assets><Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/></Assets></PackageManifest>'''
            content_types = '''<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="json" ContentType="application/json"/><Default Extension="js" ContentType="application/javascript"/><Default Extension="vsixmanifest" ContentType="text/xml"/></Types>'''
            with tempfile.TemporaryDirectory(dir=str(root)) as td:
                archive = Path(td) / "mimi-publish.vsix"
                with zipfile.ZipFile(str(archive), "w", zipfile.ZIP_DEFLATED) as z:
                    z.writestr("[Content_Types].xml", content_types)
                    z.writestr("extension.vsixmanifest", manifest)
                    z.writestr("extension/package.json", self.IDE_MANIFEST)
                    z.writestr("extension/extension.js", self.IDE_JS)
                env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
                env.update(HOME=str(ide / "home"), XDG_CONFIG_HOME=str(ide / "home" / ".config"),
                           XDG_DATA_HOME=str(ide / "home" / ".local/share"))
                args = [exe, "--extensions-dir", str(ide / "extensions"),
                        "--user-data-dir", str(ide / "user-data"), "--install-extension", str(archive), "--force"]
                proc = await asyncio.create_subprocess_exec(*args, env=env, start_new_session=True,
                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL)
                try:
                    await asyncio.wait_for(proc.wait(), 90)
                except BaseException:
                    await self._terminate(proc)
                    raise
                if proc.returncode != 0:
                    raise ValueError("code-server install exit " + str(proc.returncode))
            self._write(marker, "1.3.0")
            self._ide_status = "Установлен; перезагрузи окно IDE"

    def _root(self):
        p = self.ROOT
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.geteuid() == 0 or p.is_symlink() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
            raise ValueError("GitSync требует непривилегированного пользователя и каталог 700")
        return p

    def _write(self, path, data, mode=0o600):
        fd, tmp = tempfile.mkstemp(dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
                os.fchmod(f.fileno(), mode)
            os.replace(tmp, str(path))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def _token(self):
        configured = str(self.config["github_token"]).strip()
        if configured:
            return configured
        p = self._root() / "token"
        if not p.exists() and not p.is_symlink():
            return ""
        if p.is_symlink() or not p.is_file() or p.stat().st_uid != os.geteuid() or p.stat().st_mode & 0o077:
            raise ValueError("Файл токена должен иметь права 600")
        return p.read_text(encoding="utf-8").strip()

    def _projects(self):
        ide = self.lookup("WebIDE")
        if ide:
            return (ide._root() / "projects").resolve()
        p = Path(str(self.config["projects_dir"])).expanduser()
        if not p.is_absolute():
            raise ValueError("projects_dir должен быть абсолютным")
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        if p.is_symlink() or not p.is_dir():
            raise ValueError("Некорректный каталог проектов")
        return p.resolve()

    def _project(self, name):
        if not name or len(name) > 150 or not name.isprintable() or name.startswith(".") or "/" in name or "\\" in name:
            raise ValueError("Укажи имя папки проекта")
        p = self._projects() / name
        if p.is_symlink() or not p.is_dir():
            raise ValueError("Проект не найден: " + name)
        return p

    def _url(self, repo):
        if not self.REPO.fullmatch(repo) or repo.split("/")[1] in (".", ".."):
            raise ValueError("Формат owner/repo")
        return "https://github.com/" + repo + ".git"

    def _safe_url(self, value):
        p = urlsplit(value)
        if (p.scheme != "https" or p.netloc.lower() != "github.com" or p.query or p.fragment
                or not p.path.startswith("/") or p.path.count("/") != 2):
            raise ValueError("origin должен быть HTTPS-адресом GitHub без токена")
        repo = p.path[1:]
        if repo.endswith(".git"):
            repo = repo[:-4]
        return self._url(repo)

    def _env(self, network):
        root = self._root()
        ask = root / "askpass.sh"
        self._write(ask, '#!/bin/sh\ncase "$1" in\n*Username*) printf "%s\\n" "x-access-token";;\n*Password*) printf "%s\\n" "$GS_TOKEN";;\n*) exit 1;;\nesac\n', 0o700)
        env = {k: os.environ[k] for k in ("TZ", "SSL_CERT_FILE", "SSL_CERT_DIR") if k in os.environ}
        env.update(PATH="/usr/local/bin:/usr/bin:/bin", HOME=str(root),
                   LC_ALL="C", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null",
                   GIT_TERMINAL_PROMPT="0", GIT_ASKPASS=str(ask), GIT_PAGER="cat",
                   GIT_LFS_SKIP_SMUDGE="1")
        env["GS_TOKEN"] = self._token() if network else ""
        return env

    async def _terminate(self, p):
        if p.returncode is None:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await p.wait()

    async def _read(self, stream, limit):
        data = bytearray()
        while True:
            block = await stream.read(16384)
            if not block:
                return bytes(data)
            data.extend(block)
            if len(data) > limit:
                raise ValueError("Вывод Git слишком большой; используй терминал WebIDE")

    async def _git(self, cwd, *args, network=False, check=True, limit=None, timeout=90):
        git = shutil.which("git")
        if not git:
            raise ValueError("Git не установлен")
        opts = ["-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
                "-c", "core.fsmonitor=false", "-c", "protocol.file.allow=never",
                "-c", "protocol.ext.allow=never", "-c", "http.followRedirects=false",
                "-c", "commit.gpgsign=false", "-c", "core.quotePath=false"]
        for key, conf in (("user.name", "author_name"), ("user.email", "author_email")):
            value = str(self.config[conf]).strip()
            if value:
                opts.extend(["-c", key + "=" + value])
        p = await asyncio.create_subprocess_exec(
            git, *opts, "--literal-pathspecs", *args, cwd=str(cwd), env=self._env(network),
            start_new_session=True, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self._active = p
        tasks = [asyncio.ensure_future(self._read(p.stdout, limit or self.LIMIT)),
                 asyncio.ensure_future(self._read(p.stderr, 128 * 1024)),
                 asyncio.ensure_future(p.wait())]
        try:
            out, err, code = await asyncio.wait_for(asyncio.gather(*tasks), timeout)
        except BaseException:
            await self._terminate(p)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        finally:
            self._active = None
        if code and check:
            error = self._redact(err.decode("utf-8", "replace"))[-700:].strip()
            raise ValueError("Git: " + (error or "код " + str(code)))
        return code, out

    def _redact(self, text):
        token = self._token()
        if token:
            text = text.replace(token, "[REDACTED]")
        text = re.sub(r"(https?://)[^/\s@]+@", r"\1[REDACTED]@", text)
        return self.SECRET.sub(b"[REDACTED]", text.encode("utf-8", "replace")).decode("utf-8", "replace")

    async def _txt(self, p, *args, **kwargs):
        _, b = await self._git(p, *args, **kwargs)
        return b.decode("utf-8", "replace").strip()

    async def _repo(self, name):
        p = self._project(name)
        if not (p / ".git").is_dir() or (p / ".git").is_symlink():
            raise ValueError("Это не Git-репозиторий. Выбери проект и нажми Git init.")
        top = await self._txt(p, "rev-parse", "--show-toplevel")
        if Path(top).resolve() != p.resolve():
            raise ValueError("Не совпадает корень Git")
        return p

    async def _branch(self, p):
        b = await self._txt(p, "symbolic-ref", "--short", "HEAD")
        if not b or b.startswith("-"):
            raise ValueError("Нужна обычная ветка, не detached HEAD")
        return b

    async def _origin(self, p):
        urls = []
        for args in (("remote", "get-url", "--all", "origin"),
                     ("remote", "get-url", "--push", "--all", "origin")):
            lines = (await self._txt(p, *args)).splitlines()
            if len(lines) != 1:
                raise ValueError("Поддерживается ровно один HTTPS origin")
            urls.append(self._safe_url(lines[0]))
        if urls[0] != urls[1]:
            raise ValueError("Fetch и push должны вести в один GitHub-репозиторий")
        return urls[0]

    @staticmethod
    def _blocked(path):
        parts = path.replace("\\", "/").lower().split("/")
        base = parts[-1]
        if any(x in (".git", ".venv", "venv", "node_modules", "__pycache__", ".cache", ".ssh", ".aws", ".gnupg") for x in parts):
            return True
        if any(x == ".env" or (x.startswith(".env.") and x not in (".env.example", ".env.sample", ".env.template")) for x in parts):
            return True
        return (base.endswith((".pem", ".key", ".p12", ".pfx", ".session", ".session-journal", ".sqlite", ".sqlite3", ".db", ".log"))
                or base in ("token", "tokens.json", "secrets.json", "credentials.json", "config.yaml",
                            "id_rsa", "id_ed25519", ".netrc", ".npmrc", ".pypirc", "service-account.json")
                or base.startswith(("secret-", "credentials-")))

    def _scan(self, data, path):
        if self.SECRET.search(data):
            raise ValueError("Возможный секрет: " + path + ". Удали секрет перед коммитом/push.")
        if b"\x00" in data:
            # Binary content cannot be reliably reviewed by a text-only guard.
            raise ValueError("Бинарный файл требует ручной проверки в WebIDE: " + path)

    @staticmethod
    def _paths(data):
        return [os.fsdecode(x) for x in data.split(b"\0") if x]

    async def _staged(self, p):
        _, raw = await self._git(p, "diff", "--cached", "--name-only", "-z",
                                 "--no-renames", "--diff-filter=ACMRT")
        names = self._paths(raw)
        if len(names) > 300:
            raise ValueError("Слишком много файлов для проверки. Сделай несколько коммитов.")
        for path in names:
            if self._blocked(path):
                raise ValueError("Запрещённый файл в индексе: " + path)
            _, data = await self._git(p, "show", ":" + path)
            self._scan(data, path)

    async def _commit(self, p, msg):
        if not msg or len(msg) > 250:
            raise ValueError("Сообщение коммита: 1–250 символов")
        self._scan(msg.encode("utf-8"), "commit message")
        # Verify identity before changing the index.
        for key in ("user.name", "user.email"):
            if not await self._txt(p, "config", "--get", key, check=False):
                raise ValueError("Укажи author_name и author_email в .config GitSync")
        await self._staged(p)
        _, raw = await self._git(p, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames")
        paths, skipped = [], []
        for row in self._paths(raw):
            if len(row) < 4:
                continue
            status, path = row[:2], row[3:]
            if status in ("DD", "AU", "UD", "UA", "DU", "AA", "UU"):
                raise ValueError("Сначала разреши конфликт в WebIDE")
            if self._blocked(path):
                skipped.append(path)
                continue
            paths.append(path)
        if len(paths) > 300:
            raise ValueError("Слишком много файлов; используй терминал WebIDE")
        # Check candidate files before staging to avoid placing obvious secrets in the index.
        for path in paths:
            f = p / path
            if f.is_symlink():
                raise ValueError("Символическая ссылка требует ручной проверки: " + path)
            if f.is_file():
                if p.resolve() not in f.resolve().parents or f.stat().st_size > self.LIMIT:
                    raise ValueError("Файл вне проекта или слишком большой: " + path)
                self._scan(f.read_bytes(), path)
        for i in range(0, len(paths), 50):
            await self._git(p, "add", "-A", "--", *paths[i:i+50])
        await self._staged(p)
        code, _ = await self._git(p, "diff", "--cached", "--quiet", check=False)
        if code == 0:
            return "Нет безопасных изменений для коммита" + ("\nПропущено файлов: " + str(len(skipped)) if skipped else "")
        if code != 1:
            raise ValueError("Не удалось проверить индекс")
        await self._git(p, "commit", "-m", msg, "--no-verify")
        sha = await self._txt(p, "rev-parse", "--short", "HEAD")
        return "✅ Коммит " + sha + ("\nПропущено файлов: " + str(len(skipped)) if skipped else "")

    async def _push(self, p):
        await self._origin(p)
        branch = await self._branch(p)
        # Refresh actual origin branches before inspecting unpublished commits.
        await self._git(p, "fetch", "--no-tags", "--prune", "origin",
                        "+refs/heads/*:refs/remotes/origin/*", network=True, timeout=180)
        revs = (await self._txt(p, "rev-list", "--max-count=101", "HEAD", "--not", "--remotes=origin")).splitlines()
        if len(revs) > 100:
            raise ValueError("Больше 100 неопубликованных коммитов: проверь историю вручную")
        seen = 0
        for rev in revs:
            self._scan((await self._txt(p, "show", "-s", "--format=%B", rev)).encode("utf-8"), "commit message")
            _, raw = await self._git(p, "diff-tree", "--root", "-m", "--no-commit-id",
                                     "--name-only", "--no-renames", "--diff-filter=ACMRT", "-r", "-z", rev)
            for path in set(self._paths(raw)):
                seen += 1
                if seen > 500:
                    raise ValueError("Слишком много файлов в истории; ручная проверка обязательна")
                if self._blocked(path):
                    raise ValueError("Небезопасный файл в неопубликованной истории: " + path)
                _, blob = await self._git(p, "show", rev + ":" + path)
                self._scan(blob, path)
        await self._git(p, "push", "--no-verify", "-u", "origin",
                        "HEAD:refs/heads/" + branch, network=True, timeout=180)
        return "✅ Push: " + branch + "\nПроверено новых коммитов: " + str(len(revs))

    async def _pull(self, p):
        await self._origin(p)
        branch = await self._branch(p)
        if await self._txt(p, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError("Сначала сохрани изменения. Pull только с чистыми отслеживаемыми файлами.")
        await self._git(p, "fetch", "--no-tags", "origin", "refs/heads/" + branch, network=True, timeout=180)
        await self._git(p, "merge", "--ff-only", "FETCH_HEAD")
        return "✅ Pull: " + branch

    async def _api(self, method, endpoint, payload=None, token=None):
        token = self._token() if token is None else token
        if not token:
            raise ValueError("Сначала привяжи GitHub PAT в Избранном")
        headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:
            async with session.request(method, "https://api.github.com" + endpoint,
                                       json=payload, headers=headers, allow_redirects=False) as response:
                if method == "DELETE" and response.status == 204:
                    return None
                if response.status not in (200, 201):
                    # Never include Authorization, query values or untrusted response bodies.
                    route = endpoint.split("?", 1)[0]
                    msg = "GitHub API HTTP {} — {} {}".format(response.status, method, route)
                    if response.status == 404:
                        msg += "\nРепозиторий не найден или PAT не имеет доступа. Проверь Resource owner, Repository access и разрешения."
                    elif response.status == 401:
                        msg += "\nPAT недействителен или истёк."
                    elif response.status == 403:
                        msg += "\nНедостаточно прав, ограничение организации или лимит API."
                    required = response.headers.get("X-Accepted-GitHub-Permissions", "")
                    if required and re.fullmatch(r"[A-Za-z0-9_=,; \-]{1,300}", required):
                        msg += "\nНеобходимые разрешения API: " + required
                    raise GitHubAPIError(response.status, msg)
                return await response.json()

    async def _create(self, name, repo_name, private=True):
        p = self._project(name)
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo_name) or repo_name in (".", ".."):
            raise ValueError("Некорректное имя репозитория")
        if not (p / ".git").exists():
            await self._git(p, "init", "-b", "main")
        await self._repo(name)
        if "origin" in (await self._txt(p, "remote")).splitlines():
            raise ValueError("origin уже существует")
        result = await self._api("POST", "/user/repos", {"name": repo_name, "private": private, "auto_init": False})
        url = self._url(result["full_name"])
        try:
            await self._git(p, "remote", "add", "origin", url)
        except Exception:
            raise ValueError("Репозиторий создан, но origin не добавлен: " + url)
        return "✅ Создан " + ("приватный" if private else "публичный") + " репозиторий: " + url + "\norigin подключён. Следом Commit и Push."

    async def _dashboard(self, name):
        p = self._project(name)
        prefix = "🐙 <b>GitSync · " + html.escape(name) + "</b>"
        if not (p / ".git").exists():
            return prefix + "\n📁 Локальный проект, Git ещё не настроен.\nСоздай репозиторий или инициализируй Git."
        p = await self._repo(name)
        branch = await self._branch(p)
        status = await self._txt(p, "status", "--short", "--branch")
        remotes = (await self._txt(p, "remote")).splitlines()
        return (prefix + "\n🌿 " + html.escape(branch)
                + "\n" + ("🔗 origin подключён" if "origin" in remotes else "⚪ origin не настроен")
                + "\n<pre>" + html.escape(self._redact(status)[:1800]) + "</pre>")

    async def _clone_repo(self, repo):
        url = self._url(repo)
        name = repo.replace("/", "--")
        root = self._projects()
        dest = root / name
        if dest.exists() or dest.is_symlink():
            raise ValueError("Папка уже существует: " + name)
        await self._git(root, "clone", "--no-recurse-submodules", "--", url, str(dest),
                        network=True, timeout=240)
        await self._origin(await self._repo(name))
        return name

    async def _remote_list(self, page=1, query=""):
        page = max(1, min(int(page), 100))
        query = str(query).strip()[:100]
        if query:
            # Bounded search among repositories accessible to this PAT.
            found = []
            scanned = 0
            truncated = False
            for n in range(1, 6):
                batch = await self._api("GET", "/user/repos?sort=updated&direction=desc&per_page=100&page=" + str(n))
                scanned += len(batch)
                found.extend(r for r in batch if query.casefold() in str(r.get("full_name", "")).casefold())
                if len(batch) < 100:
                    break
                if n == 5:
                    truncated = True
            total = max(1, (len(found)+7)//8)
            page = min(page, total)
            batch = found[(page-1)*8:page*8]
            more = page < total
            suffix = "\nПроверено: {} · найдено: {}".format(scanned, len(found))
            if truncated:
                suffix += " (поиск ограничен последними 500 репозиториями)"
        else:
            batch = await self._api("GET", "/user/repos?sort=updated&direction=desc&per_page=8&page=" + str(page))
            more = len(batch) == 8 and page < 100
            suffix = ""
        rows = []
        for r in batch:
            full = str(r.get("full_name", ""))
            if self.REPO.fullmatch(full):
                rows.append([self._cb(("🔒 " if r.get("private") else "🌐 ") + full[:52],
                                      full, "remote_detail")])
        nav = []
        if page > 1:
            nav.append(self._cb("◀", "", "remote_list", page-1, query))
        if more:
            nav.append(self._cb("▶", "", "remote_list", page+1, query))
        if nav:
            rows.append(nav)
        rows.append([self._cb("🔄 Обновить", "", "remote_list", page, query),
                     self._cb("⬅ Проекты", "", "menu")])
        out = "🐙 <b>Репозитории GitHub</b>\nСтраница: " + str(page) + suffix
        if query:
            out += "\nПоиск: " + html.escape(self._redact(query))
        if not batch:
            out += "\nНет результатов."
        rows.insert(0, [self._input_button("🔎 Поиск", "", "search", "Название репозитория"), self._input_button("📥 Clone URL", "", "clone", "owner/repo")])
        rows.insert(1, [self._input_button("📂 Открыть owner/repo", "", "remote_open", "owner/repo")])
        out += "\nИмена приватных репозиториев видны участникам этого чата."
        return out, rows

    async def _delete_begin(self, repo):
        self._url(repo)
        token = self._token()
        if not token:
            raise ValueError("Сначала подключи PAT")
        data = await self._api("GET", "/repos/" + repo, token=token)
        if not (data.get("permissions") or {}).get("admin"):
            raise ValueError("Удаление требует admin-доступа к репозиторию")
        full = str(data.get("full_name", ""))
        self._url(full)
        rid = data.get("id")
        if full.casefold() != repo.casefold() or not isinstance(rid, int):
            raise ValueError("Репозиторий изменился, обнови список")
        now = time.monotonic()
        self._delete_pending = {k: v for k, v in self._delete_pending.items() if v[3] > now}
        if len(self._delete_pending) >= 20:
            raise ValueError("Слишком много подтверждений, повтори через 2 минуты")
        nonce = secrets.token_urlsafe(12)
        self._delete_pending[nonce] = (full, rid, hashlib.sha256(token.encode()).digest(), now + 120, 1)
        out = ("⚠️ <b>Удаление репозитория</b>\n<code>" + html.escape(full) + "</code>\n"
               "GitHub удалит удалённый репозиторий, включая его историю, Issues и PR. "
               "Локальная папка WebIDE не удаляется.\nПродолжить?")
        rows = [[self._cb("Продолжить", full, "delete_confirm", nonce),
                 self._cb("Отмена", full, "delete_cancel", nonce)]]
        return out, rows

    def _delete_check(self, repo, nonce, stage):
        item = self._delete_pending.get(nonce)
        if not item or item[0] != repo or item[3] <= time.monotonic() or item[4] != stage:
            raise ValueError("Подтверждение истекло или уже использовано")
        if item[2] != hashlib.sha256(self._token().encode()).digest():
            self._delete_pending.pop(nonce, None)
            raise ValueError("PAT изменился. Начни удаление заново.")
        return item

    async def _delete_finish(self, repo, nonce):
        item = self._delete_check(repo, nonce, 2)
        self._delete_pending.pop(nonce, None)
        token = self._token()
        data = await self._api("GET", "/repos/" + repo, token=token)
        if (data.get("id") != item[1] or data.get("full_name") != repo
                or not (data.get("permissions") or {}).get("admin")):
            raise ValueError("Репозиторий или права изменились. Удаление отменено.")
        result = await self._api("DELETE", "/repos/" + repo, token=token)
        if result is not None:
            raise ValueError("GitHub не подтвердил удаление кодом 204. Проверь репозиторий вручную.")
        return "🗑 <b>Репозиторий удалён:</b> " + html.escape(repo) + "\nЛокальные файлы сохранены. Старый origin остаётся в локальном Git."

    def _remote_buttons(self, repo):
        return [[self._cb("📥 Clone", repo, "clone_confirm"),
                 {"text": "🌐 GitHub", "url": self._url(repo)[:-4]}],
                [self._cb("🐛 Issues", repo, "remote_issues"), self._cb("🔀 Pull Requests", repo, "remote_pulls")],
                [self._cb("📦 Releases", repo, "remote_releases"), self._cb("⚙ Actions", repo, "remote_actions")],
                [self._cb("🔄 Обновить", repo, "remote_detail"), self._cb("⬅ GitHub", "", "remote_list", 1, "")],
                [self._cb("🗑 Удалить репозиторий", repo, "delete_begin")]]

    async def _remote_detail(self, repo):
        self._url(repo)
        data = await self._api("GET", "/repos/" + repo)
        desc = self._redact(str(data.get("description") or ""))[:400]
        return ("🐙 <b>" + html.escape(repo) + "</b>\n"
                + ("🔒 Private" if data.get("private") else "🌐 Public")
                + "\n🌿 " + html.escape(str(data.get("default_branch") or "—"))
                + "\n⭐ {} · Forks {} · Open issues/PR {}".format(data.get("stargazers_count", 0),
                    data.get("forks_count", 0), data.get("open_issues_count", 0))
                + "\n" + html.escape(desc))

    async def _remote_info(self, repo, kind):
        self._url(repo)
        endpoints = {"issues": "/issues?state=open&per_page=10",
                     "pulls": "/pulls?state=open&per_page=10",
                     "releases": "/releases?per_page=10",
                     "actions": "/actions/runs?per_page=10"}
        data = await self._api("GET", "/repos/" + repo + endpoints[kind])
        if kind == "actions":
            data = data.get("workflow_runs", [])
        elif kind == "issues":
            data = [x for x in data if "pull_request" not in x]
        lines = []
        for item in data[:10]:
            if kind in ("issues", "pulls"):
                line = "#{} {}".format(item.get("number"), item.get("title", ""))
            elif kind == "releases":
                line = "{} · {}{}".format(item.get("tag_name", ""), item.get("name") or "",
                         " [draft]" if item.get("draft") else " [pre]" if item.get("prerelease") else "")
            else:
                line = "{} #{} · {}".format(item.get("name") or "Workflow", item.get("run_number", ""),
                                             item.get("conclusion") or item.get("status") or "")
            lines.append(html.escape(self._redact(line)[:160]))
        return ("🐙 <b>" + html.escape(repo) + " · " + kind + "</b>\n"
                + ("\n".join(lines) if lines else "Нет записей на первой странице.")
                + "\nПоследние до 10 записей.")

    async def _switch_branch(self, p, branch, create=False):
        if branch.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_./-]{1,100}", branch):
            raise ValueError("Некорректное имя ветки")
        await self._git(p, "check-ref-format", "--branch", branch)
        if await self._txt(p, "status", "--porcelain"):
            raise ValueError("Рабочая папка не чистая. Сохрани изменения перед переключением.")
        if create:
            await self._git(p, "switch", "-c", branch)
        else:
            await self._git(p, "switch", "--no-guess", branch)
        return "✅ Ветка: " + branch

    async def _branch_menu(self, name, p):
        branches = (await self._txt(p, "for-each-ref", "--format=%(refname:short)", "refs/heads")).splitlines()
        current = await self._branch(p)
        rows = [[self._cb(("✅ " if b == current else "🌿 ") + b[:45], name, "switch_confirm", b)]
                for b in branches[:20] if re.fullmatch(r"[A-Za-z0-9_./-]{1,100}", b) and not b.startswith("-")]
        rows.append([self._cb("⬅ Назад", name, "status")])
        rows.insert(0, [self._input_button("➕ Новая ветка", name, "branch", "Имя ветки")])
        out = "🌿 <b>Локальные ветки</b>\nВыбери ветку или создай новую."
        if len(branches) > 20:
            out += "\nПоказаны первые 20 веток."
        return out, rows

    def _cb(self, text, name, action, *extra):
        return {"text": text, "callback": self._panel, "args": (name, action, *extra)}

    def _input_button(self, text, name, action, prompt):
        return {"text": text, "input": prompt, "handler": self._input, "args": (name, action)}

    def _settings(self):
        rows = [[self._input_button("✏ Имя автора", "", "author_name", "Git author name")],
                [self._input_button("✉ Email автора", "", "author_email", "Git author email (лучше noreply)")],
                [self._cb("🔑 Проверить GitHub", "", "auth_check"),
                 self._cb("🔒 Подключение PAT", "", "auth_help")],
                [self._cb("💻 Установить инструменты WebIDE", "", "ide_install")],
                [self._cb("🚪 Отключить GitHub", "", "logout_confirm")],
                [self._cb("⬅ Назад", "", "menu")]]
        return ("⚙️ <b>GitSync · Настройки</b>\n"
                + ("🟢 PAT настроен" if self._token() else "⚪ PAT не настроен")
                + "\nWebIDE Publish: " + html.escape(self._ide_status)
                + "\nАвтор: " + html.escape(str(self.config["author_name"]) or "Git config")
                + "\nEmail: " + html.escape(str(self.config["author_email"]) or "Git config"), rows)

    async def _input(self, call, query, name, action):
        # Hikka delivers a chosen-inline result, not a normal callback query.
        if getattr(getattr(call, "from_user", None), "id", None) != self._owner:
            return
        value = str(query).strip()
        rows = [[self._cb("⬅ Проекты", "", "menu")]]
        try:
            if not value or len(value) > 250 or any(ord(c) < 32 for c in value):
                raise ValueError("Введите от 1 до 250 символов")
            self._scan(value.encode("utf-8"), "inline input")
            async with self._lock:
                if action == "search":
                    out, rows = await self._remote_list(1, value[:100])
                elif action == "remote_open":
                    self._url(value)
                    rows = self._remote_buttons(value)
                    out = await self._remote_detail(value)
                elif action == "clone":
                    repo = value
                    if repo.startswith("https://"):
                        repo = urlsplit(self._safe_url(repo)).path[1:-4]
                    self._url(repo)
                    out = "Клонировать <b>" + html.escape(repo) + "</b> в WebIDE?"
                    rows = [[self._cb("✅ Clone", repo, "clone_do"), self._cb("Отмена", "", "menu")]]
                elif action in ("new_repo", "repo_name"):
                    self._url("owner/" + value)
                    if value.startswith("."):
                        raise ValueError("Имя не должно начинаться с точки")
                    local = name if action == "repo_name" else value
                    if name:
                        self._project(name)
                    out = ("➕ <b>Создание репозитория</b>\nПапка: " + html.escape(local) +
                           "\nGitHub: " + html.escape(value) + "\nВыбери видимость. Код не отправляется автоматически.")
                    rows = [[self._cb("🔒 Private", local, "create_confirm", True, value),
                             self._cb("🌐 Public", local, "create_confirm", False, value)],
                            [self._cb("Отмена", "", "menu")]]
                elif action == "commit":
                    p = await self._repo(name)
                    status = await self._txt(p, "status", "--short")
                    out = ("📝 Коммит: <code>" + html.escape(value) + "</code>\n<pre>" +
                           html.escape(self._redact(status)[:1500] or "Нет изменений") + "</pre>")
                    rows = [[self._cb("✅ Commit", name, "commit", value), self._cb("Отмена", name, "status")]]
                elif action == "branch":
                    p = await self._repo(name)
                    if value.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_./-]{1,100}", value):
                        raise ValueError("Некорректное имя ветки")
                    await self._git(p, "check-ref-format", "--branch", value)
                    out = "Создать и переключиться на <b>" + html.escape(value) + "</b>?"
                    rows = [[self._cb("✅ Создать", name, "branch_do", value),
                             self._cb("Отмена", name, "branches")]]
                elif action == "origin":
                    p = await self._repo(name)
                    self._url(value)
                    if "origin" in (await self._txt(p, "remote")).splitlines():
                        raise ValueError("origin уже существует")
                    out = "Подключить origin: <code>" + html.escape(value) + "</code>?"
                    rows = [[self._cb("✅ Подключить", name, "origin_do", value),
                             self._cb("Отмена", name, "status")]]
                elif action in ("author_name", "author_email"):
                    if action == "author_email" and not re.fullmatch(r"[^@\s<>]+@[^@\s<>]+", value):
                        raise ValueError("Некорректный email")
                    self.config[action] = value
                    out, rows = self._settings()
                else:
                    raise ValueError("Неизвестное действие")
        except Exception as exc:
            out = "❌ " + html.escape(self._redact(str(exc)) if isinstance(exc, ValueError) else type(exc).__name__)
            if name:
                try:
                    rows = self._buttons(name)
                except Exception:
                    pass
        await call.edit(out, reply_markup=rows)

    def _buttons(self, name):
        p = self._project(name)
        back = self._cb("⬅ Проекты", name, "menu")
        if not (p / ".git").exists():
            return [[self._cb("➕ Создать репозиторий", name, "create_menu")],
                    [self._cb("📁 Git init", name, "init")], [back]]
        return [[self._cb("📤 Push", name, "push_confirm"), self._cb("📥 Pull", name, "pull")],
                [self._cb("📝 Commit", name, "commit_confirm"), self._cb("🔍 Diff stat", name, "diff")],
                [self._cb("🌿 Ветки", name, "branches"), self._cb("📜 История", name, "history")],
                [self._cb("➕ Создать репозиторий", name, "create_menu"), self._cb("💻 Путь проекта", name, "ide")],
                [self._input_button("🔗 Подключить origin", name, "origin", "owner/repo")],
                [self._cb("☁ GitHub", name, "project_remote"), self._cb("📡 Fetch", name, "fetch")],
                [back, self._cb("🔄 Обновить", name, "status")],
                [self._cb("🗑 Удалить репозиторий", name, "project_delete")]]

    async def _filter_projects(self, projects):
        """Only hide GitHub origins returning 404; never remove local data."""
        token = self._token()
        if not token:
            return projects, 0, 0
        linked = {}
        unknown = 0
        for p in projects:
            if not (p / ".git").is_dir() or (p / ".git").is_symlink():
                continue
            try:
                origin = await self._origin(p)
                repo = urlsplit(origin).path[1:-4]
                self._url(repo)
                linked[p] = repo
            except Exception:
                # Unlinked projects and unsupported remotes stay visible.
                continue
        if not linked:
            return projects, 0, 0
        semaphore = asyncio.Semaphore(5)

        async def verify(repo):
            async with semaphore:
                try:
                    await asyncio.wait_for(self._api("GET", "/repos/" + repo, token=token), timeout=8)
                    return "ok"
                except GitHubAPIError as exc:
                    return "missing" if exc.status == 404 else "unknown"
                except Exception:
                    return "unknown"

        repos = list(dict.fromkeys(linked.values()))
        tasks = {repo: asyncio.ensure_future(verify(repo)) for repo in repos}
        try:
            done, pending = await asyncio.wait(list(tasks.values()), timeout=18)
        finally:
            for task in tasks.values():
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
        states = {repo: task.result() if not task.cancelled() and task.exception() is None else "unknown"
                  for repo, task in tasks.items()}
        hidden = {p for p, repo in linked.items() if states[repo] == "missing"}
        unknown = sum(states[repo] == "unknown" for repo in linked.values())
        return [p for p in projects if p not in hidden], len(hidden), unknown

    async def _menu(self, page=0):
        projects = sorted(p for p in self._projects().iterdir()
                          if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")
                          and len(p.name) <= 150 and p.name.isprintable() and "\\" not in p.name)
        projects, hidden, unknown = await self._filter_projects(projects)
        pages = max(1, (len(projects) + 7) // 8)
        page = max(0, min(page, pages - 1))
        rows = [[self._cb(("🐙 " if (p / ".git").is_dir() else "📁 ") + p.name[:45], p.name, "status")]
                for p in projects[page*8:(page+1)*8]]
        nav = []
        if page:
            nav.append(self._cb("◀", "", "menu", page-1))
        if page+1 < pages:
            nav.append(self._cb("▶", "", "menu", page+1))
        if nav:
            rows.append(nav)
        rows.append([self._cb("☁ Репозитории GitHub", "", "remote_list", 1, "")])
        rows.append([self._input_button("➕ Новый репозиторий", "", "new_repo", "Имя нового репозитория"),
                     self._input_button("📥 Clone", "", "clone", "owner/repo или HTTPS URL")])
        rows.append([self._cb("⚙ Настройки", "", "settings"), self._cb("🔄 Обновить", "", "menu", page)])
        rows.append([{"text": "✖ Закрыть", "action": "close"}])
        return ("🐙 <b>GitSync v2.3.0</b>\n" +
                ("🟢 PAT настроен" if self._token() else "⚪ PAT не настроен") +
                "\nПроекты WebIDE: {} · {}/{}\n".format(len(projects), page+1, pages) +
                ("Скрыто недоступных GitHub-репозиториев: {} (404)\n".format(hidden) if hidden else "") +
                ("Не удалось проверить: {} — оставлены в списке.\n".format(unknown) if unknown else "") +
                ("Выбери проект." if projects else "Создай репозиторий кнопкой ниже."), rows)

    async def _panel(self, call, name, action, *extra):
        if getattr(getattr(call, "from_user", None), "id", None) != self._owner:
            await call.answer("Только владелец", show_alert=True)
            return
        await call.answer()
        rows = [[self._cb("⬅ Проекты", "", "menu")]]
        try:
            async with self._lock:
                if action == "menu":
                    out, rows = await self._menu(extra[0] if extra else 0)
                elif action == "remote_list":
                    out, rows = await self._remote_list(extra[0] if extra else 1, extra[1] if len(extra)>1 else "")
                elif action == "remote_detail":
                    rows = self._remote_buttons(name)
                    out = await self._remote_detail(name)
                elif action == "delete_begin":
                    rows = self._remote_buttons(name)
                    out, rows = await self._delete_begin(name)
                elif action == "project_delete":
                    p = await self._repo(name)
                    rows = self._buttons(name)
                    url = await self._origin(p)
                    repo = urlsplit(url).path[1:-4]
                    out, rows = await self._delete_begin(repo)
                elif action == "delete_confirm":
                    nonce = str(extra[0])
                    item = self._delete_check(name, nonce, 1)
                    self._delete_pending[nonce] = item[:4] + (2,)
                    out = ("⚠️ <b>Последнее подтверждение</b>\nУдалить с GitHub <code>" +
                           html.escape(name) + "</code>?\nОтменить эту операцию из GitSync нельзя.")
                    rows = [[self._cb("🗑 Удалить " + name[:45], name, "delete_do", nonce)],
                            [self._cb("Отмена", name, "delete_cancel", nonce)]]
                elif action == "delete_cancel":
                    nonce = str(extra[0])
                    item = self._delete_pending.get(nonce)
                    if item and item[0] == name:
                        self._delete_pending.pop(nonce, None)
                    out, rows = "Удаление отменено.", self._remote_buttons(name)
                elif action == "delete_do":
                    rows = self._remote_buttons(name)
                    out = await self._delete_finish(name, str(extra[0]))
                    rows = [[self._cb("⬅ GitHub", "", "remote_list", 1, ""),
                             self._cb("📁 Проекты", "", "menu")]]
                elif action == "project_remote":
                    p = await self._repo(name)
                    url = await self._origin(p)
                    repo = urlsplit(url).path[1:-4]
                    rows = self._remote_buttons(repo)
                    out = await self._remote_detail(repo)
                elif action in ("remote_issues", "remote_pulls", "remote_releases", "remote_actions"):
                    rows = self._remote_buttons(name)
                    out = await self._remote_info(name, action[7:])
                elif action == "clone_confirm":
                    self._url(name)
                    out = "Клонировать <b>" + html.escape(name) + "</b> в WebIDE?"
                    rows = [[self._cb("✅ Clone", name, "clone_do"), self._cb("Отмена", name, "remote_detail")]]
                elif action == "clone_do":
                    local = await self._clone_repo(name)
                    out = "✅ Клонирован в WebIDE: <code>" + html.escape(local) + "</code>"
                    rows = self._buttons(local)
                elif action == "settings":
                    out, rows = self._settings()
                elif action == "ide_install":
                    try:
                        await self._ide_install(force=True)
                    except Exception as exc:
                        self._ide_status = "Ошибка: " + (str(exc)[:180] if isinstance(exc, ValueError) else type(exc).__name__)
                    out, rows = self._settings()
                elif action == "auth_check":
                    user = await self._api("GET", "/user")
                    out, rows = self._settings()
                    out += "\n✅ GitHub: @" + html.escape(str(user["login"]))
                elif action == "auth_help":
                    out = ("🔒 <b>Подключение GitHub</b>\n"
                           "Существующий PAT сохраняется при обновлении.\n"
                           "Для нового PAT: в Избранном введи <code>.gs token TOKEN</code>. Сообщение с токеном будет удалено до проверки GitHub.\n"
                           "Не вводи токены в обычные inline-запросы или группы.")
                    rows = [[{"text": "Создать PAT", "url": "https://github.com/settings/personal-access-tokens/new"}],
                            [self._cb("⬅ Настройки", "", "settings")]]
                elif action == "logout_confirm":
                    out = "Удалить локальный PAT GitSync? Сам токен на GitHub останется действительным."
                    rows = [[self._cb("✅ Отключить", "", "logout_do"), self._cb("Отмена", "", "settings")]]
                elif action == "logout_do":
                    path = self._root() / "token"
                    if path.exists() or path.is_symlink():
                        path.unlink()
                    self.config["github_token"] = ""
                    self._delete_pending.clear()
                    out, rows = self._settings()
                    out += "\nЛокальный PAT удалён. Для полного отзыва удали его на GitHub."
                elif action == "create_menu":
                    p = self._project(name)
                    if (p / ".git").exists():
                        await self._repo(name)
                        if "origin" in (await self._txt(p, "remote")).splitlines():
                            raise ValueError("origin уже существует; новый репозиторий не нужен")
                    out = "➕ <b>Репозиторий для " + html.escape(name) + "</b>\nУкажи имя будущего репозитория."
                    rows = [[self._input_button("✏ Имя репозитория", name, "repo_name", "Имя репозитория")],
                            [self._cb("⬅ Назад", name, "status")]]
                    if self.REPO.fullmatch("owner/" + name) and not name.startswith("."):
                        rows.insert(0, [self._cb("🔒 Private: " + name[:30], name, "create_confirm", True, name),
                                        self._cb("🌐 Public", name, "create_confirm", False, name)])
                elif action == "create_confirm":
                    private, repo = bool(extra[0]), str(extra[1])
                    self._url("owner/" + repo)
                    out = "Создать " + ("приватный" if private else "публичный") + " репозиторий <b>" + html.escape(repo) + "</b> в аккаунте PAT?\nЛокальная папка: " + html.escape(name)
                    rows = [[self._cb("✅ Создать", name, "create_do", private, repo),
                             self._cb("Отмена", "", "menu")]]
                elif action == "create_do":
                    private, repo = bool(extra[0]), str(extra[1])
                    self._url("owner/" + repo)
                    if not self._token():
                        raise ValueError("Сначала подключи PAT в настройках")
                    root = self._projects()
                    if not name or len(name) > 150 or name.startswith(".") or "/" in name or "\\" in name or not name.isprintable():
                        raise ValueError("Некорректная папка")
                    dest = root / name
                    if not dest.exists() and not dest.is_symlink():
                        if name != repo:
                            raise ValueError("Локальная папка не найдена")
                        dest.mkdir(mode=0o700)
                    out = html.escape(await self._create(name, repo, private))
                    rows = self._buttons(name)
                elif action == "init":
                    p = self._project(name)
                    if (p / ".git").exists() or (p / ".git").is_symlink():
                        raise ValueError("Git уже инициализирован")
                    await self._git(p, "init", "-b", "main")
                    out, rows = await self._dashboard(name), self._buttons(name)
                elif action == "status":
                    out, rows = await self._dashboard(name), self._buttons(name)
                else:
                    p = await self._repo(name)
                    rows = self._buttons(name)
                    if action in ("push_confirm", "commit_confirm"):
                        if action == "push_confirm":
                            origin = await self._origin(p)
                            out = "📤 Отправить коммиты в <code>" + html.escape(origin) + "</code>?"
                            target = "push"
                        else:
                            status = await self._txt(p, "status", "--short")
                            out = ("📝 Создать коммит с сообщением <code>Update</code>?\n"
                                   "<pre>" + html.escape(self._redact(status)[:1500] or "Нет изменений") + "</pre>"
                                   "\nМожно ввести собственное сообщение коммита.")
                            target = "commit"
                        rows = [[self._cb("✅ Подтвердить", name, target),
                                 self._cb("Отмена", name, "status")]]
                        if action == "commit_confirm":
                            rows.insert(0, [self._input_button("✏ Свой текст", name, "commit", "Сообщение коммита")])
                    elif action == "push":
                        out = html.escape(await self._push(p))
                    elif action == "pull":
                        out = html.escape(await self._pull(p))
                    elif action == "commit":
                        out = html.escape(await self._commit(p, str(extra[0]) if extra else "Update"))
                    elif action == "ide":
                        out = "💻 Папка WebIDE:\n<code>" + html.escape(str(p)) + "</code>"
                    elif action == "diff":
                        out = "<pre>" + html.escape(self._redact(await self._txt(p, "diff", "--stat", "HEAD", check=False))[:1800] or "Нет изменений") + "</pre>"
                    elif action == "branches":
                        out, rows = await self._branch_menu(name, p)
                    elif action == "switch_confirm":
                        branch = str(extra[0])
                        out = "Переключиться на <b>" + html.escape(branch) + "</b>?"
                        rows = [[self._cb("✅ Switch", name, "switch_do", branch), self._cb("Отмена", name, "branches")]]
                    elif action == "switch_do":
                        out = html.escape(await self._switch_branch(p, str(extra[0])))
                    elif action == "branch_do":
                        out = html.escape(await self._switch_branch(p, str(extra[0]), create=True))
                    elif action == "origin_do":
                        if "origin" in (await self._txt(p, "remote")).splitlines():
                            raise ValueError("origin уже существует")
                        await self._git(p, "remote", "add", "origin", self._url(str(extra[0])))
                        out = "✅ origin подключён"
                    elif action == "fetch":
                        await self._origin(p)
                        await self._git(p, "fetch", "--no-tags", "--prune", "origin", network=True, timeout=180)
                        out = "✅ Fetch выполнен\n" + await self._dashboard(name)
                    elif action == "history":
                        out = "<pre>" + html.escape(self._redact(await self._txt(p, "log", "-10", "--oneline", check=False))[:1800]) + "</pre>"
                    else:
                        out = await self._dashboard(name)
        except Exception as exc:
            try:
                error = self._redact(str(exc)) if isinstance(exc, ValueError) else type(exc).__name__
            except Exception:
                error = type(exc).__name__
            out = "❌ " + html.escape(error)
            try:
                if name and self.REPO.fullmatch(name):
                    rows = self._remote_buttons(name)
                elif name:
                    # Preserve context-specific buttons if already resolved.
                    if action not in ("project_remote", "project_delete"):
                        rows = self._buttons(name)
                elif action == "remote_list":
                    rows = [[self._cb("🔄 Повторить", "", "remote_list", 1, "")],
                            [self._input_button("📂 Открыть owner/repo", "", "remote_open", "owner/repo")],
                            [self._cb("⚙ Настройки", "", "settings"), self._cb("⬅ Проекты", "", "menu")]]
            except Exception:
                pass
        await call.edit(out, reply_markup=rows)

    @loader.owner
    async def gscmd(self, message):
        """Открыть GitSync; token TOKEN — подключить PAT только в Избранном."""
        if not message.out or message.sender_id != self._owner:
            return
        raw = (utils.get_args_raw(message) or "").strip()
        parts = raw.split(maxsplit=1)
        if parts and parts[0].lower() == "token":
            if message.chat_id != self._owner:
                if len(parts) == 2:
                    try:
                        await message.delete()
                    except Exception:
                        pass
                    # A group message may already have been seen or copied.
                    await self._client.send_message(message.chat_id,
                        "❌ PAT мог попасть в общий чат. Отзови его на GitHub. Новый токен вводи только в Избранном.")
                else:
                    await utils.answer(message, "🔒 Подключение PAT доступно только в Избранном.")
                return
            if len(parts) != 2:
                await utils.answer(message, "🔑 Используй <code>.gs token TOKEN</code> в Избранном.")
                return
            token = parts[1].strip()
            try:
                await message.delete()
            except Exception:
                await self._client.send_message(self._owner, "❌ Не удалось удалить сообщение с PAT. Удали его вручную; токен не сохранён.")
                return
            try:
                if not re.fullmatch(r"(?:ghp_[A-Za-z0-9]{25,}|github_pat_[A-Za-z0-9_]{25,})", token):
                    raise ValueError("Некорректный формат GitHub PAT")
                async with self._lock:
                    account = await self._api("GET", "/user", token=token)
                    login = account.get("login")
                    if not isinstance(login, str) or not login:
                        raise ValueError("GitHub не подтвердил аккаунт")
                    self._write(self._root() / "token", token)
                    # The new file token must take precedence over older configured credentials.
                    self.config["github_token"] = ""
                    self._delete_pending.clear()
                result = "✅ GitHub подключён: @" + login + "\nPAT сохранён. Открой .gs"
            except Exception as exc:
                result = "❌ " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
                result = result.replace(token, "[REDACTED]")
            await self._client.send_message(self._owner, result, parse_mode=None)
            return
        try:
            async with self._lock:
                out, rows = await self._menu()
            ok = await self.inline.form(text=out, message=message, reply_markup=rows,
                                        force_me=True, ttl=600)
            if not ok:
                await utils.answer(message, "❌ Не удалось открыть inline-панель. Проверь Hikka inline bot.")
        except Exception as exc:
            try:
                error = self._redact(str(exc)) if isinstance(exc, ValueError) else type(exc).__name__
            except Exception:
                error = type(exc).__name__
            await utils.answer(message, "❌ GitSync: " + html.escape(error))
