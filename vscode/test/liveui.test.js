const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const L = require('../lib.js');

const tmp = () => fs.mkdtempSync(path.join(os.tmpdir(), 'pigeon-live-'));
function copy(ext, version, core = 'core-a') {
  const d = path.join(ext, `pigeon.pigeon-vscode-${version}`);
  fs.mkdirSync(path.join(d, 'media'), { recursive: true });
  fs.writeFileSync(path.join(d, 'package.json'), JSON.stringify({ version }));
  fs.writeFileSync(path.join(d, 'media', 'main.js'), `// ${version}`);
  fs.writeFileSync(path.join(d, 'extension.js'), core);
  fs.writeFileSync(path.join(d, 'lib.js'), 'lib');
  return d;
}

test('the newest installed copy is the one served, by real version order', () => {
  const ext = tmp();
  copy(ext, '0.5.4'); copy(ext, '0.7.1'); copy(ext, '0.10.0');
  fs.mkdirSync(path.join(ext, 'pigeon.pigeon-vscode-9.9.9')); // a half-copied folder (no package.json) never wins
  fs.mkdirSync(path.join(ext, 'someone.else-1.0.0'));
  assert.equal(L.newestCopy(ext).version, '0.10.0');
  assert.equal(L.newestCopy(path.join(ext, 'nope')), null);
  assert.ok(L.cmpVersion('0.10.0', '0.9.9') > 0 && L.cmpVersion('1.0.0', '1.0.0') === 0);
});

test('a UI change is noticed; nothing changed means no reload', () => {
  const d = copy(tmp(), '0.7.1');
  const media = path.join(d, 'media');
  const a = L.filesSignature(media, L.UI_FILES);
  assert.equal(L.filesSignature(media, L.UI_FILES), a);
  fs.writeFileSync(path.join(media, 'main.js'), '// a new failure dot');
  assert.notEqual(L.filesSignature(media, L.UI_FILES), a);
});

test('background code differences are told apart from UI-only changes', () => {
  const ext = tmp();
  const loaded = copy(ext, '0.7.1', 'core-a');
  const same = copy(ext, '0.7.2', 'core-a');
  const changed = copy(ext, '0.7.3', 'core-b');
  assert.equal(L.coreDiffers(loaded, loaded), false);
  assert.equal(L.coreDiffers(loaded, same), false, 'only the UI changed: no prompt, it just swaps');
  assert.equal(L.coreDiffers(loaded, changed), true, 'background code changed: ask once');
});

test('install-local copies in place, updates VS Code\'s registry once, and a second run changes nothing', () => {
  const ext = tmp();
  fs.writeFileSync(path.join(ext, 'extensions.json'), JSON.stringify([
    { identifier: { id: 'pigeon.pigeon-vscode' }, version: '0.5.4', relativeLocation: 'pigeon.pigeon-vscode-0.5.4', location: { path: '/x', fsPath: '/x' } },
    { identifier: { id: 'other.ext' }, version: '1.0.0', relativeLocation: 'other.ext-1.0.0' }]));
  const run = () => execFileSync(process.execPath, [path.join(__dirname, '..', 'scripts', 'install-local.mjs')], { env: { ...process.env, PIGEON_VSCODE_EXT_DIR: ext } }).toString();
  const out = run();
  const { version } = require('../package.json');
  const dst = path.join(ext, `pigeon.pigeon-vscode-${version}`);
  assert.match(out, /installed/);
  for (const f of ['extension.js', 'lib.js', 'package.json', 'readme.md', 'media/main.js', 'media/main.css', 'media/tools.js', 'media/compose.js'])
    assert.ok(fs.existsSync(path.join(dst, f)), f);
  const reg = JSON.parse(fs.readFileSync(path.join(ext, 'extensions.json'), 'utf8'));
  assert.equal(reg.find((e) => e.identifier.id === 'pigeon.pigeon-vscode').relativeLocation, path.basename(dst));
  assert.equal(reg.find((e) => e.identifier.id === 'other.ext').version, '1.0.0', 'other extensions untouched');
  assert.ok(fs.existsSync(path.join(ext, 'extensions.json.bak-pigeon')));
  assert.match(run(), /\(0 files changed\)/);
  assert.equal(L.newestCopy(ext).version, version);
});
