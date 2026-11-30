// UNIT_ONLY maintenance UI contracts; no real services, scanning or deletion.
/* eslint-disable @typescript-eslint/no-require-imports -- CommonJS harness transpiles application TSX. */
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const root = path.join(__dirname, "..");
const empty = () => null;
const children = props => React.createElement("div", null, props.children);
const link = props => React.createElement("a", { href: props.href }, props.children);
function load(filename, mocks) {
  const code = ts.transpileModule(fs.readFileSync(path.join(root, filename), "utf8"), {
    fileName: filename, compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true },
  }).outputText;
  const loaded = { exports: {} };
  new Function("require", "module", "exports", code)(name => Object.hasOwn(mocks, name) ? mocks[name] : require(name), loaded, loaded.exports);
  return loaded.exports;
}
function elements(value, rows = []) {
  if (Array.isArray(value)) value.forEach(item => elements(item, rows));
  else if (React.isValidElement(value)) { rows.push(value); elements(value.props.children, rows); }
  return rows;
}
const icons = new Proxy({}, { get: () => empty });
const mocks = {
  "next/link": link, "lucide-react": icons,
  "@/components/ui/button": { Button: children, buttonVariants: () => "button" },
  "@/components/ui/input": { Input: empty },
  "@/components/factory-ui": { PageHeading: children, Panel: children, FactoryGuard: empty },
  "@/lib/types": { stageLabels: {}, timeLabel: () => "UNIT_ONLY" },
};

test("dashboard keeps the maintenance entry available when the Factory API is offline", () => {
  const Dashboard = load("src/app/dashboard/page.tsx", { ...mocks,
    "@/lib/api": { useFactory: () => ({ data: undefined, error: new Error("UNIT_OFFLINE") }),
      useProductionEvents: () => {}, useProductionQueue: () => ({ data: undefined }) },
    react: { ...React, useState: initial => [initial, () => {}] },
  }).default;
  const html = renderToStaticMarkup(React.createElement(Dashboard));
  assert.match(html, /href="\/maintenance"/);
  assert.match(html, /程序管理与清理/);
});

test("shared navigation exposes the maintenance page", () => {
  const shell = load("src/components/app-shell.tsx", { ...mocks,
    "next/navigation": {}, "@tanstack/react-query": {}, "next-themes": {},
    "@/components/ui/dialog": {}, "@/lib/api": {},
  });
  assert.ok(shell.navigation.some(item => item.href === "/maintenance" && item.label === "程序管理与清理"));
});

test("maintenance embeds the independent manager with scope and shutdown caveats; retry remounts only the frame", () => {
  let version = 0;
  const Maintenance = load("src/app/maintenance/page.tsx", { ...mocks,
    react: { ...React, useState: initial => [version ?? initial, update => { version = typeof update === "function" ? update(version) : update; }] },
    "@/lib/api": new Proxy({}, { get() { throw new Error("maintenance must not depend on Factory API"); } }),
  }).default;
  const first = Maintenance();
  const rows = elements(first);
  const iframe = rows.find(row => row.type === "iframe");
  assert.equal(iframe.props.src, "http://127.0.0.1:9780/embed");
  assert.ok(iframe.props.title);
  const standalone = rows.find(row => row.type === "a" && row.props.href === "http://127.0.0.1:9780/");
  assert.equal(standalone.props.target, "_blank");
  assert.match(standalone.props.rel, /noopener/);
  assert.match(standalone.props.rel, /noreferrer/);
  const html = renderToStaticMarkup(first);
  for (const warning of ["~/AI_Video_Factory", "VideoAutomationStudio", "3100/8100", "重新扫描", "刷新", "启动程序管理器.command"]) assert.ok(html.includes(warning), warning);
  for (const warning of ["生产总览", "采集", "离线", "查重", "付费", "不会自动停止", "产品图片"]) assert.ok(html.includes(warning), warning);
  assert.ok(!html.includes("尚未适配"));
  assert.ok(!html.includes("__TOKEN__"));
  const retry = rows.find(row => row.props.children === "重试加载");
  retry.props.onClick();
  const next = elements(Maintenance()).find(row => row.type === "iframe");
  assert.notEqual(next.key, iframe.key);
  assert.equal(next.props.src, iframe.props.src);
});
