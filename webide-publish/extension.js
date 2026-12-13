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
async function project() {
  const info = await rpc({op:'list'});
  const root = info.root;
  const folders = vscode.workspace.workspaceFolders || [];
  const containing = file => {
    if (!file) return null;
    const relative = path.relative(root, file);
    if (!relative || relative === '..' || relative.startsWith('../') || path.isAbsolute(relative)) return null;
    const first = relative.split(path.sep)[0];
    return info.projects.includes(first) ? first : null;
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
