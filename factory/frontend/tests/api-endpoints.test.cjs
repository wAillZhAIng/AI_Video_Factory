/* eslint-disable @typescript-eslint/no-require-imports -- CommonJS harness tests the actual TypeScript endpoint helper. */
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const ts = require('typescript');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../src/lib/api.ts'), 'utf8');
const handler = source.match(/export function productionSocketUrl[\s\S]*?\n\}/)?.[0];
assert.ok(handler, 'test the actual endpoint helper, not a separate example');
const compiled = ts.transpileModule(handler, {compilerOptions: {module: ts.ModuleKind.CommonJS}}).outputText;
const context = {exports: {}, URL};
vm.runInNewContext(compiled, context);
const {productionSocketUrl} = context.exports;
test('tailnet HTTPS browser uses same-origin WSS, not client localhost', () => {
  assert.equal(productionSocketUrl('/factory-api', '/ws/production', 'https://factory.example.ts.net/dashboard'), 'wss://factory.example.ts.net/factory-api/ws/production');
});
test('local acceptance websocket preserves same-origin prefix and task', () => {
  assert.equal(productionSocketUrl('/factory-api/', '/ws/tasks/tsk-123', 'http://127.0.0.1:3040/tasks/tsk-123'), 'ws://127.0.0.1:3040/factory-api/ws/tasks/tsk-123');
});
test('existing explicit Mac API origin remains compatible', () => {
  assert.equal(productionSocketUrl('http://127.0.0.1:8000', '/ws/production', 'http://127.0.0.1:3000/'), 'ws://127.0.0.1:8000/ws/production');
});
test('app shell health uses the shared API base without a client-localhost fallback', () => {
  const shell = fs.readFileSync(path.join(__dirname, '../src/components/app-shell.tsx'), 'utf8');
  assert.match(shell, /import \{ API_URL,/);
  assert.ok(shell.includes('fetch(`${API_URL}/api/health`'));
  assert.doesNotMatch(shell, /NEXT_PUBLIC_API_URL|https?:\/\/(?:localhost|127\.0\.0\.1):8000/);
});

test('retired manual composition and matte-repair routes have no frontend entry', () => {
  const root = path.join(__dirname, '../src');
  const files = fs.readdirSync(root, { recursive: true }).filter(file => /\.(?:ts|tsx)$/.test(file));
  const frontend = files.map(file => fs.readFileSync(path.join(root, file), 'utf8')).join('\n');
  assert.doesNotMatch(frontend, /\/api\/manual-compose/);
  assert.doesNotMatch(frontend, /\/api\/tasks\/[^\n"`]*\/repairs/);
  for (const retired of [
    'components/manual-compose.tsx', 'components/matte-repair-drawer.tsx', 'components/person-position-preview.tsx',
    'components/transform-controls.tsx', 'components/asset-picker.tsx', 'lib/repair-annotations.ts',
  ]) assert.equal(fs.existsSync(path.join(root, retired)), false, retired);

  const compose = fs.readFileSync(path.join(root, 'app/compose/page.tsx'), 'utf8');
  assert.match(compose, /<RealWorkbench[^>]*kind="compose"[^>]*readOnly/);
  assert.doesNotMatch(compose, /ManualCompose|mode=manual/);
});

test('manual background upload is retired while historic assets remain displayable', () => {
  const root = path.join(__dirname, '../src');
  const workbench = fs.readFileSync(path.join(root, 'components/real-workbench.tsx'), 'utf8');
  const settings = fs.readFileSync(path.join(root, 'app/settings/page.tsx'), 'utf8');
  const types = fs.readFileSync(path.join(root, 'lib/types.ts'), 'utf8');

  assert.doesNotMatch(workbench, /\/api\/background\/manual/);
  assert.doesNotMatch(workbench, /Manual Upload|上传背景图片|选择背景图片/);
  assert.match(workbench, /历史手动上传背景（已退役 · 只读）/);
  assert.doesNotMatch(settings, /等待手动上传真实背景/);
  assert.doesNotMatch(types, /background_strategy:"chatgpt_rpa"\|"manual"/);
});
