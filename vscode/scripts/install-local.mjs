// Install this panel into VS Code (~/.vscode/extensions/pigeon.pigeon-vscode-<version>) the way the earlier copies were, in place:
// files are replaced one by one (write, then rename), so an open Pigeon panel picks up the new UI on its next check, by itself.
// PIGEON_VSCODE_EXT_DIR overrides the extensions folder (tests).
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const src = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const extDir = process.env.PIGEON_VSCODE_EXT_DIR || path.join(os.homedir(), '.vscode', 'extensions');
const { version } = JSON.parse(fs.readFileSync(path.join(src, 'package.json'), 'utf8'));
const dst = path.join(extDir, `pigeon.pigeon-vscode-${version}`);

const put = (from, to) => { // atomic per file: a reader never sees half a file
  fs.mkdirSync(path.dirname(to), { recursive: true });
  const tmp = `${to}.tmp-${process.pid}`;
  fs.copyFileSync(from, tmp);
  fs.renameSync(tmp, to);
};
const files = ['extension.js', 'lib.js', 'package.json', ...fs.readdirSync(path.join(src, 'media')).map((f) => path.join('media', f))];
let changed = 0;
for (const f of files) {
  const a = path.join(src, f), b = path.join(dst, f);
  if (fs.statSync(a).isDirectory()) continue;
  if (fs.existsSync(b) && fs.readFileSync(a).equals(fs.readFileSync(b))) continue;
  put(a, b);
  changed++;
}
put(path.join(src, 'README.md'), path.join(dst, 'readme.md'));

// VS Code's registry of installed extensions: point Pigeon at this copy (backed up once)
const reg = path.join(extDir, 'extensions.json');
if (fs.existsSync(reg)) {
  const list = JSON.parse(fs.readFileSync(reg, 'utf8'));
  const e = list.find((x) => x.identifier?.id === 'pigeon.pigeon-vscode');
  if (e && (e.version !== version || e.relativeLocation !== path.basename(dst))) {
    if (!fs.existsSync(reg + '.bak-pigeon')) fs.copyFileSync(reg, reg + '.bak-pigeon');
    e.version = version;
    e.relativeLocation = path.basename(dst);
    if (e.location && typeof e.location === 'object') e.location = { ...e.location, path: dst, fsPath: dst };
    fs.writeFileSync(reg, JSON.stringify(list));
  }
}
console.log(`Pigeon ${version} installed at ${dst} (${changed} file${changed === 1 ? '' : 's'} changed). An open panel updates itself within a few seconds.`);
