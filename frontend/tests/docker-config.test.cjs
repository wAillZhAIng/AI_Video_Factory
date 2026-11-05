const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const ts = require('typescript');

function load(origin, standalone = false) {
  const source = fs.readFileSync(path.join(__dirname, '../next.config.ts'), 'utf8');
  const code = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const exports = {};
  vm.runInNewContext(code, { exports, URL, process: { env: {
    ...(origin ? { FACTORY_API_ORIGIN: origin } : {}),
    ...(standalone ? { FACTORY_STANDALONE: 'true' } : {}),
  } } });
  return exports.default;
}

test('manifest and lock agree on the PostCSS pipeline', () => {
  const root = path.join(__dirname, '..');
  const manifest = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
  const lock = JSON.parse(fs.readFileSync(path.join(root, 'package-lock.json'), 'utf8'));
  assert.deepEqual(lock.packages[''].devDependencies, manifest.devDependencies);
  assert.deepEqual(lock.packages[''].dependencies, manifest.dependencies);
  assert.equal(lock.packages['node_modules/@tailwindcss/postcss'].version, '4.3.3');
  assert.equal(lock.packages['node_modules/@tailwindcss/turbopack'], undefined);
});

test('native startup keeps its loopback API and original build output', async () => {
  const config = load();
  assert.equal(config.output, undefined);
  assert.equal((await config.rewrites())[0].destination, 'http://127.0.0.1:8000/:path*');
});

test('Compose permits only the fixed backend service hostname', async () => {
  const config = load('http://backend:8000', true);
  assert.equal(config.output, 'standalone');
  assert.equal((await config.rewrites())[0].destination, 'http://backend:8000/:path*');
});

test('Docker support does not turn the frontend into an arbitrary target proxy', () => {
  for (const origin of ['http://example.com:8000', 'https://backend:8000', 'http://backend.evil:8000',
    'http://user:pass@backend:8000', 'http://backend:8000/path', 'http://backend:8000/?target=evil',
    'http://backend:8000/#evil']) {
    assert.throws(() => load(origin), /never expose an arbitrary proxy target/);
  }
});
