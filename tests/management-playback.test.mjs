import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:net';
import { request as httpRequest } from 'node:http';
import { spawn, execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { createInterface } from 'node:readline';
import { once } from 'node:events';
import { mkdtemp, symlink, writeFile, readFile, chmod, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { runInNewContext } from 'node:vm';

test('seeking settings follow both routing sections and the header has no local badge', async () => {
  const html = await readFile(new URL('../src/web/index.html', import.meta.url), 'utf8');
  const seeking = html.indexOf('<section class="playback-section"');
  const manualEnd = html.indexOf('</section>', html.indexOf('id="manual-section"'));
  assert.ok(seeking > manualEnd);
  assert.ok(seeking < html.indexOf('<footer>'));
  assert.doesNotMatch(html, /local-badge/);
});

test('management preference API is CSRF-protected, strict, persistent and does not write config', {
  timeout: 15000
}, async () => {
  const server = createServer();
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const port = server.address().port;
  await new Promise(resolve => server.close(resolve));
  const dir = await mkdtemp(join(tmpdir(), 'cast2sendspin-playback-'));
  const config = { management_port: port, stop_receiver_on_seek: false };
  await writeFile(join(dir, 'config.json'), JSON.stringify(config));
  await chmod(join(dir, 'config.json'), 0o444);
  await symlink(fileURLToPath(new URL('../src/', import.meta.url)), join(dir, 'src'));
  let child;
  async function start() {
    child = spawn(process.execPath, [fileURLToPath(new URL('../src/manager.mjs', import.meta.url))], {
      cwd: dir, stdio: ['ignore', 'pipe', 'pipe']
    });
    child.stderr.resume();
    const lines = createInterface({ input: child.stdout });
    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Manager startup timed out')), 5000);
      child.once('error', reject);
      lines.on('line', line => {
        let event;
        try { event = JSON.parse(line); } catch { return; }
        if (event.event === 'MANAGER_READY') {
          clearTimeout(timer);
          resolve();
        }
      });
    });
  }
  async function stop() {
    if (child && child.exitCode === null && child.signalCode === null) {
      const exited = once(child, 'exit', { signal: AbortSignal.timeout(5000) });
      child.kill('SIGTERM');
      try { await exited; }
      catch { child.kill('SIGKILL'); throw new Error('Manager shutdown timed out'); }
    }
  }
  const base = `http://127.0.0.1:${port}`;
  try {
    // No virtualenv or routes in this private fixture: discovery fails locally
    // before any network/MA/token access. Only management runs.
    await start();
    const proxyRequest = origin => new Promise((resolve, reject) => {
      const request = httpRequest({
        host: '127.0.0.1', port, path: '/api/state',
        headers: { Host: 'music.example.test', Origin: origin }
      }, response => {
        response.resume();
        response.on('end', () => resolve(response.statusCode));
      });
      request.on('error', reject);
      request.end();
    });
    assert.equal(await proxyRequest('https://music.example.test'), 200);
    assert.equal(await proxyRequest('https://attacker.test'), 403);
    if (process.platform === 'linux') {
      assert.equal((await fetch(`http://127.0.0.2:${port}/api/state`)).status, 200);
    }
    await promisify(execFile)(process.execPath, [fileURLToPath(new URL('../src/healthcheck.mjs', import.meta.url))], { cwd: dir });
    let state = await (await fetch(`${base}/api/state`)).json();
    assert.equal(state.playback.stop_receiver_on_seek, false);
    const post = (input, csrf = state.csrf, origin) => fetch(`${base}/api/playback`, {
      method: 'POST', headers: {
        'Content-Type': 'application/json', 'X-CSRF-Token': csrf,
        ...(origin ? { Origin: origin } : {})
      }, body: JSON.stringify(input)
    });
    assert.equal((await post({ stop_receiver_on_seek: true }, 'wrong')).status, 403);
    assert.equal((await post({ stop_receiver_on_seek: true }, state.csrf, 'http://attacker.test')).status, 403);
    assert.equal((await post({ stop_receiver_on_seek: 'true' })).status, 400);
    assert.equal((await post({ stop_receiver_on_seek: true, gapless_buffer_seconds: 61 })).status, 400);
    assert.equal((await post({ stop_receiver_on_seek: true, gapless_next_track: 'true' })).status, 400);
    const response = await post({
      stop_receiver_on_seek: true, gapless_next_track: true, gapless_buffer_seconds: 30
    });
    assert.equal(response.status, 200);
    state = await response.json();
    assert.equal(state.playback.stop_receiver_on_seek, true);
    assert.equal(state.playback.pending, false);
    assert.equal(state.playback.gapless_next_track, true);
    assert.equal(state.playback.gapless_buffer_seconds, 30);
    const saved = JSON.parse(await readFile(join(dir, '.state/receivers.json'), 'utf8'));
    assert.equal(saved.playback.stop_receiver_on_seek, true);
    assert.equal(saved.playback.gapless_next_track, true);
    assert.equal(saved.playback.gapless_buffer_seconds, 30);
    assert.deepEqual(JSON.parse(await readFile(join(dir, 'config.json'), 'utf8')), config);
    const html = await (await fetch(base)).text();
    assert.match(html, /Stop Sendspin output while seeking/);
    assert.match(html, /Stop old audio before jumping/);
    assert.match(html, /not when you press Skip/);
    assert.doesNotMatch(html, /MiB|playback parameters|validation fails/);
    assert.match(html, /Prepare next track/);
    assert.doesNotMatch(html, /experimental/i);
    assert.match(html, /name="gapless_buffer_seconds"/);
    await stop();
    await start();
    state = await (await fetch(`${base}/api/state`)).json();
    assert.equal(state.playback.stop_receiver_on_seek, true);
    assert.equal(state.playback.gapless_next_track, true);
    assert.equal(state.playback.gapless_buffer_seconds, 30);
  } finally {
    await stop();
    await rm(dir, { recursive: true, force: true });
  }
});

test('web UI switch renders the saved value and submits a positive boolean with CSRF', async () => {
  const nodes = new Map();
  function node(selector) {
    if (!nodes.has(selector)) nodes.set(selector, {
      dataset: {}, listeners: {}, checked: false, disabled: true,
      addEventListener(event, callback) { this.listeners[event] = callback; },
      setAttribute() {}, replaceChildren() {},
      querySelector() { return node(`${selector}-save`); },
      elements: { namedItem(name) { return node(`${selector}-${name}`); } }
    });
    return nodes.get(selector);
  }
  let state = {
    csrf: 'synthetic-csrf', mode: 'automatic', routes: [], players: [], manual: null,
    playback: { stop_receiver_on_seek: false, gapless_next_track: false,
      gapless_buffer_seconds: 60, pending: false }
  };
  const calls = [];
  runInNewContext(await readFile(new URL('../src/web/app.js', import.meta.url), 'utf8'), {
    document: {
      querySelector: node, activeElement: null,
      querySelectorAll: selector => selector === 'button'
        ? [node('#refresh'), node('#playback-form-save')] : []
    },
    fetch: async (url, input) => {
      calls.push({ url, input });
      if (input?.method === 'POST') state = { ...state, playback: JSON.parse(input.body) };
      return { ok: true, json: async () => state };
    },
    setInterval() {}, confirm() { return true; }
  });
  await new Promise(setImmediate);
  const field = node('#playback-form-stop_receiver_on_seek');
  assert.equal(field.checked, false);
  assert.equal(field.disabled, false);
  field.checked = true;
  const gapless = node('#playback-form-gapless_next_track');
  const buffer = node('#playback-form-gapless_buffer_seconds');
  assert.equal(gapless.checked, false);
  assert.equal(gapless.disabled, false);
  assert.equal(buffer.value, 60);
  gapless.checked = true;
  buffer.value = '30';
  node('#playback-form').listeners.submit({
    preventDefault() {}, currentTarget: node('#playback-form')
  });
  await new Promise(setImmediate);
  const submitted = calls.find(call => call.url === '/api/playback');
  assert.deepEqual(JSON.parse(submitted.input.body), {
    stop_receiver_on_seek: true, gapless_next_track: true, gapless_buffer_seconds: 30
  });
  assert.equal(submitted.input.headers['X-CSRF-Token'], 'synthetic-csrf');
  assert.equal(field.checked, true);
  assert.equal(gapless.checked, true);
  assert.equal(buffer.value, 30);
});
