// Minimal Chrome DevTools Protocol driver over stdin/stdout JSON lines (no npm deps).
import { spawn } from 'node:child_process';
import { readFileSync, existsSync, writeFileSync, mkdirSync, rmSync } from 'node:fs';
import { mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import readline from 'node:readline';

const chromePath = process.argv[2];
const profileDir = mkdtempSync(path.join(tmpdir(), 'studio-cdp-'));
const args = [
  '--headless=new', '--remote-debugging-port=0', '--remote-allow-origins=*',
  `--user-data-dir=${profileDir}`, '--no-first-run', '--no-default-browser-check',
  '--disable-gpu', '--window-size=1440,1000', '--no-proxy-server', 'about:blank',
];
if (process.platform !== 'win32' && typeof process.getuid === 'function' && process.getuid() === 0) {
  args.unshift('--no-sandbox');
}
const chrome = spawn(chromePath, args, { stdio: 'ignore' });
let browserExit = null;
chrome.once('exit', (code, signal) => { browserExit = { code, signal, error: null }; });
chrome.once('error', err => { browserExit = { code: null, signal: null, error: err.message }; });

async function getTarget() {
  const portFile = path.join(profileDir, 'DevToolsActivePort');
  for (let i = 0; i < 80; i++) {
    if (existsSync(portFile)) {
      const port = readFileSync(portFile, 'utf8').split(/\r?\n/)[0].trim();
      if (port) {
        try {
          const res = await fetch(`http://127.0.0.1:${port}/json/list`);
          const list = await res.json();
          const page = list.find(t => t.type === 'page');
          if (page) return page.webSocketDebuggerUrl;
        } catch {}
      }
    }
    await new Promise(r => setTimeout(r, 100));
  }
  throw new Error('Timed out waiting for Chrome DevTools endpoint');
}

let ws, seq = 0;
const pending = new Map();
const exceptions = [];
let loadWaiter = null;

function send(method, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });
}

const wsUrl = await getTarget();
ws = new WebSocket(wsUrl);
await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
ws.onmessage = event => {
  const msg = JSON.parse(typeof event.data === 'string' ? event.data : event.data.toString());
  if (msg.id && pending.has(msg.id)) {
    const p = pending.get(msg.id);
    pending.delete(msg.id);
    if (msg.error) p.reject(new Error(JSON.stringify(msg.error)));
    else p.resolve(msg.result);
  } else if (msg.method === 'Runtime.exceptionThrown') {
    exceptions.push(msg.params.exceptionDetails?.exception?.description || msg.params.exceptionDetails?.text || 'exception');
  } else if (msg.method === 'Page.loadEventFired' && loadWaiter) {
    const fn = loadWaiter; loadWaiter = null; fn();
  }
};
await send('Page.enable');
await send('Runtime.enable');

const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
async function closeBrowser() {
  if (browserExit) {
    if (browserExit.error) {
      return { ok: false, browser_exited: false, error: `browser spawn failed: ${browserExit.error}` };
    }
    return { ok: true, browser_exited: true, browser_exit_code: browserExit.code, browser_signal: browserExit.signal };
  }
  try { chrome.kill(); } catch {}
  let deadline = Date.now() + 3000;
  while (!browserExit && Date.now() < deadline) await delay(50);
  if (!browserExit) {
    try { chrome.kill('SIGKILL'); } catch {}
    deadline = Date.now() + 2000;
    while (!browserExit && Date.now() < deadline) await delay(50);
  }
  if (!browserExit) {
    return { ok: false, browser_exited: false, error: `browser process ${chrome.pid} did not exit after close` };
  }
  if (browserExit.error) {
    return { ok: false, browser_exited: false, error: `browser close failed: ${browserExit.error}` };
  }
  return { ok: true, browser_exited: true, browser_exit_code: browserExit.code, browser_signal: browserExit.signal };
}

let closeResult = null;
const rl = readline.createInterface({ input: process.stdin });
for await (const line of rl) {
  if (!line.trim()) continue;
  const req = JSON.parse(line);
  const reply = payload => process.stdout.write(JSON.stringify({ id: req.id, ...payload }) + '\n');
  try {
    if (req.cmd === 'navigate') {
      let loaded = false;
      const done = new Promise(r => { loadWaiter = () => { loaded = true; r(); }; });
      await send('Page.navigate', { url: req.url });
      await Promise.race([done, new Promise(r => setTimeout(r, req.timeout || 10000))]);
      reply({ ok: true, loaded });
    } else if (req.cmd === 'eval') {
      const res = await send('Runtime.evaluate', { expression: req.expr, awaitPromise: true, returnByValue: true });
      reply({ ok: !res.exceptionDetails, value: res.result?.value, exception: res.exceptionDetails ? JSON.stringify(res.exceptionDetails).slice(0, 1500) : null });
    } else if (req.cmd === 'setFiles') {
      const doc = await send('DOM.getDocument', { depth: 1 });
      const node = await send('DOM.querySelector', { nodeId: doc.root.nodeId, selector: req.selector });
      await send('DOM.setFileInputFiles', { files: req.files, nodeId: node.nodeId });
      reply({ ok: true });
    } else if (req.cmd === 'screenshot') {
      const shot = await send('Page.captureScreenshot', { format: 'png' });
      mkdirSync(path.dirname(req.path), { recursive: true });
      writeFileSync(req.path, Buffer.from(shot.data, 'base64'));
      reply({ ok: true });
    } else if (req.cmd === 'exceptions') {
      reply({ ok: true, exceptions: exceptions.splice(0, exceptions.length) });
    } else if (req.cmd === 'close') {
      closeResult = await closeBrowser();
      reply(closeResult);
      break;
    } else {
      reply({ ok: false, error: 'unknown cmd ' + req.cmd });
    }
  } catch (err) {
    reply({ ok: false, error: err.message });
  }
}
if (closeResult === null) closeResult = await closeBrowser();
try { ws.close(); } catch {}
const exitCode = closeResult && closeResult.ok && closeResult.browser_exited ? 0 : 1;
if (browserExit && !browserExit.error) {
  try { rmSync(profileDir, { recursive: true, force: true }); } catch {}
}
setTimeout(() => process.exit(exitCode), 30);
