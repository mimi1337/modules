const vscode = require('vscode');
const net = require('net');
const path = require('path');
const SOCKET = '/data/runtime/gitsync/ide.sock';
let busy = false;
function rpc(data) {
  return new Promise((resolve, reject) => {
    const conn = net.createConnection(SOCKET);
    let buffer = '', settled = false;
    const finish = (error, value) => {
      if (settled) return;
      settled = true;
      conn.destroy();
      error ? reject(error) : resolve(value);
    };
    conn.setEncoding('utf8');
    conn.setTimeout(600000);
    conn.on('connect', () => conn.write(JSON.stringify(data) + '\n'));
    conn.on('data', chunk => {
      buffer += chunk;
      if (buffer.length > 65536) return finish(new Error('GitSync response too large'));
      const end = buffer.indexOf('\n');
      if (end < 0) return;
      try {
        const result = JSON.parse(buffer.slice(0, end));
        if (!result.ok) return finish(new Error(result.error || 'GitSync error'));
        finish(null, result.data);
      } catch (e) { finish(e); }
    });
    conn.on('timeout', () => finish(new Error('GitSync timeout; check status before retrying')));
    conn.on('error', () => finish(new Error('GitSync bridge unavailable. Update GitSync in Hikka.')));
    conn.on('end', () => finish(new Error('GitSync disconnected; check repository before retrying')));
  });
}
async function project(info) {
  info = info || await rpc({op:'list'});
  const root = info.root;
  const folders = vscode.workspace.workspaceFolders || [];
  const containing = file => {
    if (!file) return null;
    const relative = path.relative(root, file);
    if (relative === '..' || relative.startsWith('../') || path.isAbsolute(relative)) return null;
    const first = relative.split(path.sep)[0];
    return info.projects.includes(first) ? first : info.projects.includes('.') ? '.' : null;
  };
  const wholeRoot = folders.some(f => path.resolve(f.uri.fsPath) === path.resolve(root));
  const eligible = wholeRoot ? info.projects : [...new Set(folders.map(f => containing(f.uri.fsPath)).filter(Boolean))];
  if (!eligible.length) throw new Error('Open a project folder inside WebIDE/projects first.');
  if (eligible.length === 1) return eligible[0];
  const picked = await vscode.window.showQuickPick(eligible, {placeHolder:'Project to publish'});
  return picked;
}
function activate(context) {
  const output = vscode.window.createOutputChannel('MiMi GitSync');
  const item = vscode.window.createStatusBarItem('mimi.publish', vscode.StatusBarAlignment.Left, 95);
  item.name = 'MiMi GitHub Publish';
  item.text = '$(cloud-upload) Publish to GitHub';
  item.tooltip = 'Save, scan, commit and push the selected WebIDE project';
  item.command = 'mimi.publish';
  item.show();
  const folderItem = vscode.window.createStatusBarItem('mimi.webFolder', vscode.StatusBarAlignment.Left, 97);
  folderItem.text = '$(folder-opened) Website Folder';
  folderItem.tooltip = 'Select the actual IDE folder to display in Telegram WebBuilder';
  folderItem.command = 'mimi.webFolder';
  folderItem.show();
  context.subscriptions.push(folderItem, vscode.commands.registerCommand('mimi.webFolder', async () => {
    if (!vscode.workspace.isTrusted) return vscode.window.showWarningMessage('Trust your own workspace first.');
    try {
      const current = vscode.workspace.workspaceFolders?.[0]?.uri;
      const picked = await vscode.window.showOpenDialog({defaultUri:current,canSelectFiles:false,canSelectFolders:true,canSelectMany:false,openLabel:'Use folder in WebBuilder'});
      if (!picked?.length) return;
      const root = picked[0].fsPath;
      const yes = await vscode.window.showWarningMessage('Use this folder for private WebBuilder hosting?', {modal:true,detail:root+'\nChoose only your own website files. Existing files will not be moved or deleted.'},'Use folder');
      if (yes !== 'Use folder') return;
      if (!await vscode.workspace.saveAll(false)) throw new Error('Could not save files.');
      const result = await rpc({op:'web_set_root',root});
      vscode.window.showInformationMessage('WebBuilder folder: '+result.root+'. Refresh .web in Telegram.');
    } catch(e) { vscode.window.showErrorMessage('MiMi Website Folder: '+String(e.message||e).slice(0,350)); }
  }));
  const previewItem = vscode.window.createStatusBarItem('mimi.preview', vscode.StatusBarAlignment.Left, 96);
  previewItem.name = 'MiMi Website Preview';
  previewItem.text = '$(globe) Preview Website';
  previewItem.tooltip = 'Open local HTML from WebIDE without GitHub';
  previewItem.command = 'mimi.preview';
  previewItem.show();
  let previewBusy = false;
  context.subscriptions.push(previewItem, vscode.commands.registerCommand('mimi.preview', async (uri) => {
    if (previewBusy) return;
    if (!vscode.workspace.isTrusted) return vscode.window.showWarningMessage('Trust your own workspace first.');
    previewBusy = true;
    try {
      if (!await vscode.workspace.saveAll(false)) throw new Error('Could not save all files.');
      const info = await rpc({op:'web_list'});
      const active = uri && uri.fsPath ? uri : vscode.window.activeTextEditor?.document.uri;
      let name, folder, entry = 'index.html';
      if (active && /\.html?$/i.test(active.fsPath)) {
        const rel = path.relative(info.root,active.fsPath);
        const parts = rel.split(path.sep);
        if (rel && rel!=='..' && !rel.startsWith('../') && !path.isAbsolute(rel)) {
          if (parts.length >= 2 && info.projects.includes(parts[0])) name = parts.shift();
          else if (info.projects.includes('.')) name = '.';
          if (name) { entry = parts.pop(); folder = parts.join('/') || '.'; }
        }
      }
      if (!name) {
        name = await project(info);
        if (!name) return;
        const data = await rpc({op:'preview_list',name,root:info.root});
        if (!data.folders.length) throw new Error('No index.html found. Open your HTML file first.');
        folder = data.folders.length===1 ? data.folders[0] : await vscode.window.showQuickPick(data.folders,{placeHolder:'Choose website folder'});
        if (folder===undefined) return;
      }
      previewItem.text='$(sync~spin) Opening preview...';
      const result=await rpc({op:'preview_start',name,folder,entry,root:info.root});
      const url=vscode.Uri.parse(result.url);
      if(url.scheme!=='https') throw new Error('Private HTTPS WebIDE is required.');
      if(!await vscode.env.openExternal(url)) throw new Error('Could not open browser tab.');
    } catch(e) {
      vscode.window.showErrorMessage('MiMi Preview: '+String(e.message||e).slice(0,350));
    } finally {
      previewItem.text='$(globe) Preview Website';
      previewBusy=false;
    }
  }),vscode.commands.registerCommand('mimi.previewStop',async()=>{
    try{
      const info=await rpc({op:'web_list'});
      const name=await project(info);
      if(!name)return;
      await rpc({op:'preview_stop',name,root:info.root});
      vscode.window.showInformationMessage('Website preview stopped.');
    }catch(e){vscode.window.showErrorMessage('MiMi Preview: '+String(e.message||e).slice(0,350));}
  }));
  const releaseItem = vscode.window.createStatusBarItem('mimi.release', vscode.StatusBarAlignment.Left, 94);
  releaseItem.name = 'MiMi GitHub Release';
  releaseItem.text = '$(package) GitHub Release';
  releaseItem.command = 'mimi.release';
  releaseItem.show();
  context.subscriptions.push(releaseItem, vscode.commands.registerCommand('mimi.release', async () => {
    if (busy) return vscode.window.showWarningMessage('Another GitHub operation is running.');
    if (!vscode.workspace.isTrusted) return vscode.window.showWarningMessage('Trust your own workspace first.');
    busy = true;
    try {
      const name = await project();
      if (!name) return;
      if (!await vscode.workspace.saveAll(false)) throw new Error('Some files could not be saved.');
      const target = await rpc({op:'release_target',name});
      const tag = await vscode.window.showInputBox({title:'Release tag (new)',prompt:'Example: v1.0.0',ignoreFocusOut:true,validateInput:v=>/^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$/.test(v)?undefined:'Use a new tag such as v1.0.0'});
      if (!tag) return;
      const title = await vscode.window.showInputBox({title:'Release title',value:tag,ignoreFocusOut:true});
      if (title === undefined) return;
      const notesMode = await vscode.window.showQuickPick(['Generate changelog automatically','Write notes manually'],{placeHolder:'Release notes'});
      if (!notesMode) return;
      const auto = notesMode.startsWith('Generate');
      const notes = auto ? '' : await vscode.window.showInputBox({title:'Release notes',prompt:'Optional description',ignoreFocusOut:true});
      if (notes === undefined) return;
      const mode = await vscode.window.showQuickPick(['Stable release','Pre-release','Draft only'],{placeHolder:'Release type'});
      if (!mode) return;
      const pick = await vscode.window.showQuickPick(['Select EXE / ZIP / other build artifacts','No assets'],{placeHolder:'Attach files?'});
      if (!pick) return;
      let assets = [];
      if (pick.startsWith('Select')) {
        const files = await vscode.window.showOpenDialog({defaultUri:vscode.Uri.file(target.path),canSelectMany:true,canSelectFiles:true,canSelectFolders:false,filters:{'Build artifacts':['exe','zip','msi','apk','tar','gz','whl','deb','AppImage','dmg','7z','rar']}});
        if (!files || !files.length) return;
        assets = files.map(f=>path.relative(target.path,f.fsPath));
      }
      const plan = await rpc({op:'release_plan',name,tag,assets});
      const summary = plan.assets.map(a=>a.name+' ('+(a.size/1048576).toFixed(2)+' MiB)').join('\n');
      const yes = await vscode.window.showWarningMessage(
        'Create '+mode+' '+target.repo+' @ '+tag+' ('+(target.private?'PRIVATE':'PUBLIC')+')?',
        {modal:true,detail:'Commit: '+target.sha.slice(0,12)+'\n'+(summary||'No assets')+'\nVerify files contain no credentials. GitSync cannot fully scan binary archives.'},'Create release');
      if (yes !== 'Create release') return;
      releaseItem.text='$(sync~spin) Creating release...';
      const result=await vscode.window.withProgress({location:vscode.ProgressLocation.Notification,title:'MiMi: creating GitHub release',cancellable:false},()=>rpc({
        op:'release_create',name,tag,title:title||tag,notes,auto,mode,assets,plan:plan.nonce,
        repo:target.repo,id:target.id,private:target.private,sha:target.sha
      }));
      output.appendLine(result.message);
      const action=await vscode.window.showInformationMessage(result.message,'Open GitHub');
      if(action==='Open GitHub') await vscode.env.openExternal(vscode.Uri.parse(result.url));
    } catch(e) {
      output.appendLine(String(e.message||e));
      const action=await vscode.window.showErrorMessage('MiMi Release: '+String(e.message||e).slice(0,500),'Show output');
      if(action==='Show output') output.show(true);
    } finally {
      releaseItem.text='$(package) GitHub Release';
      busy=false;
    }
  }));
  context.subscriptions.push(output,item,vscode.commands.registerCommand('mimi.publish', async () => {
    if (busy) return vscode.window.showWarningMessage('Publication already running.');
    if (!vscode.workspace.isTrusted) return vscode.window.showWarningMessage('Trust your own workspace before publishing.');
    busy = true;
    try {
      const name = await project();
      if (!name) return;
      const state = await rpc({op:'inspect',name});
      let repo = state.repo;
      if (!repo) {
        repo = await vscode.window.showInputBox({title:'GitHub repository',prompt:'Existing repository: owner/repo or https://github.com/owner/repo',ignoreFocusOut:true});
        if (!repo) return;
      }
      const target = await rpc({op:'target',name,repo});
      const destination = target.repo + ' / ' + target.branch;
      const answer = await vscode.window.showWarningMessage(
        'Publish '+name+' → '+destination+' ('+(target.private?'PRIVATE':'PUBLIC')+')?',
        {modal:true,detail:'Save files, scan for common secrets, commit and push. No force push. Review code before publishing.'},'Publish');
      if (answer !== 'Publish') return;
      if (!await vscode.workspace.saveAll(false)) throw new Error('Some files could not be saved.');
      item.text = '$(sync~spin) Publishing...';
      const result = await vscode.window.withProgress({location:vscode.ProgressLocation.Notification,title:'MiMi: publishing '+name,cancellable:false},()=>rpc({
        op:'publish',name,repo:target.repo,id:target.id,private:target.private,branch:target.branch
      }));
      output.appendLine(result.message);
      const action = await vscode.window.showInformationMessage('Published to '+destination,'Open GitHub','Show output');
      if (action==='Open GitHub') await vscode.env.openExternal(vscode.Uri.parse('https://github.com/'+target.repo));
      if (action==='Show output') output.show(true);
    } catch (e) {
      output.appendLine(String(e.message || e));
      const action = await vscode.window.showErrorMessage('MiMi: '+String(e.message || e).slice(0,400),'Show output');
      if (action==='Show output') output.show(true);
    } finally {
      item.text = '$(cloud-upload) Publish to GitHub';
      busy = false;
    }
  }));
}
module.exports={activate};
