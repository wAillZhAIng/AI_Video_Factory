const {createHash} = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const {assertArchitecture} = require('./check-binary-architecture.cjs');

// The frozen service has one production implementation: Jianying UI RPA.
const SOURCE_ASSETS = [
  'server/backend_entry.py', 'server/main.py', 'server/matting_queue.py',
  'server/handoff.py',
  'server/jianying_ui_matting.py', 'server/media_timeline.py',
];
const HIDDEN_IMPORTS = [
  'server.main', 'server.matting_queue', 'server.handoff',
  'server.jianying_ui_matting',
  'server.media_timeline',
];
const EXCLUDED_IMPORTS = [];
const ENGINE_ID = 'jianying-ui-rpa';
const PROVIDER_ASSET = 'server/jianying_ui_matting.py';
const RETIRED_RUNTIME_ASSETS = [];

function fileSha256(file) {
  return createHash('sha256').update(fs.readFileSync(file)).digest('hex');
}

function assertProviderSource(root) {
  const provider = path.join(root, PROVIDER_ASSET);
  if (!fs.existsSync(provider) || !fs.statSync(provider).isFile()) {
    throw new Error(`缺少唯一生产抠像 provider：${PROVIDER_ASSET}`);
  }
  return provider;
}

function buildArguments(root, runtime, metadata = []) {
  const args = ['-m', 'PyInstaller', '--noconfirm', '--onefile',
    '--paths', root, '--paths', path.join(root, 'server')];
  for (const name of HIDDEN_IMPORTS) args.push('--hidden-import', name);
  for (const name of EXCLUDED_IMPORTS) args.push('--exclude-module', name);
  for (const name of metadata) args.push('--copy-metadata', name);
  for (const asset of SOURCE_ASSETS) args.push('--add-data', path.join(root, asset) + path.delimiter + path.dirname(asset));
  return args.concat(['--name', 'VideoFusionBackend', '--distpath', runtime,
    '--workpath', path.join(path.dirname(runtime), 'pyinstaller'),
    '--specpath', path.dirname(runtime), path.join(root, 'server', 'backend_entry.py')]);
}

function mediaTools(root) {
  const suffix = process.platform === 'win32' ? '.exe' : '';
  return ['ffmpeg', 'ffprobe'].map(name => {
    const bundled = path.join(root, 'build', 'runtime', name + suffix);
    let source = bundled;
    try { assertArchitecture(source); } catch {
      source = name === 'ffmpeg' ? require('ffmpeg-static') : require('ffprobe-static').path;
      if (!source || !fs.existsSync(source)) throw new Error(`缺少 ${name} 的当前平台二进制。`);
      assertArchitecture(source);
    }
    return [source, name + suffix];
  });
}

function defaultPython(root, environment = process.env) {
  if (environment.VIDEOSTUDIO_PYTHON) return environment.VIDEOSTUDIO_PYTHON;
  const local = process.platform === 'win32'
    ? path.join(root, '.venv', 'Scripts', 'python.exe') : path.join(root, '.venv', 'bin', 'python');
  return fs.existsSync(local) ? local : (process.platform === 'win32' ? 'python' : 'python3');
}

function pruneRetiredRuntime(runtime) {
  for (const relative of RETIRED_RUNTIME_ASSETS) fs.rmSync(path.join(runtime, relative), {force:true});
  // The package staging directory must contain only the explicitly approved
  // Jianying service modules.  This does not traverse or modify user
  // workbench `.runtime` data.
  const serverRoot = path.join(runtime, 'server');
  if (!fs.existsSync(serverRoot)) return;
  const approved = new Set(SOURCE_ASSETS.filter(asset => asset.startsWith('server/'))
    .map(asset => path.basename(asset)));
  for (const entry of fs.readdirSync(serverRoot, {withFileTypes:true})) {
    if (entry.isFile() && entry.name.endsWith('.py') && !approved.has(entry.name)) {
      fs.rmSync(path.join(serverRoot, entry.name), {force:true});
    }
  }
}

function stageRuntimeAssets(root, runtime) {
  assertProviderSource(root);
  for (const asset of SOURCE_ASSETS) {
    if (!fs.statSync(path.join(root, asset)).isFile()) throw new Error('缺少运行时资产：' + asset);
  }
  for (const asset of SOURCE_ASSETS) {
    const source = path.join(root, asset);
    const target = path.join(runtime, asset);
    fs.mkdirSync(path.dirname(target), {recursive:true});
    const temporary = target + '.staging-' + process.pid;
    try {
      fs.copyFileSync(source, temporary);
      fs.renameSync(temporary, target);
    } finally { fs.rmSync(temporary, {force:true}); }
  }
  pruneRetiredRuntime(runtime);
}

function prepareRuntime({root = path.join(__dirname, '..'), runtime = path.join(root, 'build', 'runtime'),
  python = defaultPython(root)} = {}) {
  assertProviderSource(root); // Fail before the expensive build if the RPA provider is missing.
  fs.mkdirSync(runtime, {recursive:true});
  const result = require('node:child_process').spawnSync(python, buildArguments(root, runtime), {stdio:'inherit', cwd:root});
  if (result.error || result.status !== 0) throw new Error('构建后端失败：' + (result.error || result.status));
  stageRuntimeAssets(root, runtime);
  for (const [source, name] of mediaTools(root)) {
    const target = path.join(runtime, name);
    if (path.resolve(source) !== path.resolve(target)) fs.copyFileSync(source, target);
    if (process.platform !== 'win32') fs.chmodSync(target, 0o755);
  }
  return runtime;
}

module.exports = {SOURCE_ASSETS, HIDDEN_IMPORTS, EXCLUDED_IMPORTS, ENGINE_ID, PROVIDER_ASSET,
  RETIRED_RUNTIME_ASSETS, fileSha256, assertProviderSource, buildArguments, mediaTools, defaultPython,
  pruneRetiredRuntime, stageRuntimeAssets, prepareRuntime};
if (require.main === module) {
  try {prepareRuntime();} catch(error) {console.error(String(error)); process.exitCode = 1;}
}
