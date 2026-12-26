/**
 * Checks for the session handling in app.js.
 *
 * app.js is a plain browser script, so it is loaded into a vm context with the
 * handful of browser globals it touches at load time. Run with:
 *   node --test web/app.test.js
 */

const test = require('node:test');
const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const SOURCE = fs.readFileSync(path.join(__dirname, 'app.js'), 'utf8');

/** Only the element features app.js uses. */
function stubElement() {
  return {
    hidden: false, textContent: '', className: '', href: '', files: [], children: [],
    append(...nodes) { this.children.push(...nodes); },
    replaceChildren(...nodes) { this.children = nodes; },
  };
}

/** Loads app.js fresh and hands back its globals and stub elements. */
function loadApp(storedToken) {
  const store = new Map();
  if (storedToken !== undefined) store.set('id_token', storedToken);

  // app.js holds its elements in `const`s, which do not attach to the vm
  // global, so keep a handle on every element the script asks for.
  const elements = new Map();
  const querySelector = (selector) => {
    if (!elements.has(selector)) {
      elements.set(selector, stubElement());
    }
    return elements.get(selector);
  };

  // app.js announces status changes on window; record them so tests can assert.
  const events = [];

  const context = {
    document: { querySelector, createElement: stubElement },
    window: {
      STREAMFORGE_CONFIG: { apiEndpoint: '', cognitoDomain: '', clientId: '', redirectUri: '' },
      dispatchEvent: (event) => events.push(event),
    },
    CustomEvent: class {
      constructor(type, init = {}) {
        this.type = type;
        this.detail = init.detail;
      }
    },
    sessionStorage: {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, v),
      removeItem: (k) => store.delete(k),
    },
    location: { search: '' },
    atob: (b64) => Buffer.from(b64, 'base64').toString('binary'),
    btoa: (bin) => Buffer.from(bin, 'binary').toString('base64'),
    console,
    fetch: () => Promise.reject(new Error('network disabled in tests')),
  };
  vm.createContext(context);
  vm.runInContext(SOURCE, context);
  return { context, store, elements, events };
}

/** Builds a JWT whose payload expires `secondsFromNow` from now. */
function jwt(secondsFromNow) {
  const payload = { exp: Math.floor(Date.now() / 1000) + secondsFromNow };
  const body = Buffer.from(JSON.stringify(payload))
    .toString('base64')
    .replace(/\+/g, '-')
    .replace(/\//g, '_')
    .replace(/=+$/, '');
  return `header.${body}.signature`;
}

test('a valid unexpired token is returned', () => {
  const { context } = loadApp(jwt(3600));
  assert.ok(context.token(), 'expected the token to be usable');
});

test('no stored token yields null', () => {
  const { context } = loadApp();
  assert.strictEqual(context.token(), null);
});

test('an expired token is rejected', () => {
  const { context } = loadApp(jwt(-1));
  assert.strictEqual(context.token(), null, 'expired token must not count as signed in');
});

test('a token expiring inside the skew window is rejected', () => {
  const { context } = loadApp(jwt(5));
  assert.strictEqual(context.token(), null, 'token would die mid-request');
});

test('a token just outside the skew window is accepted', () => {
  const { context } = loadApp(jwt(120));
  assert.ok(context.token());
});

test('a malformed token is rejected rather than throwing', () => {
  for (const bad of ['', 'not-a-jwt', 'a.b', 'a.!!!not-base64!!!.c', 'a.e30.c']) {
    const { context } = loadApp(bad);
    assert.strictEqual(context.token(), null, `expected null for ${JSON.stringify(bad)}`);
  }
});

test('signOut clears the token and restores the sign-in button', () => {
  const { context, store, elements } = loadApp(jwt(3600));
  context.signOut('Your session expired.');

  assert.strictEqual(store.has('id_token'), false, 'stale token must be cleared');
  assert.strictEqual(elements.get('#login').hidden, false, 'sign-in button must come back');
  assert.strictEqual(elements.get('#app').hidden, true, 'upload form must be hidden');
  assert.strictEqual(elements.get('#message').textContent, 'Your session expired.');
});

test('a signed-out user is not left stranded after the token expires', () => {
  // The original bug: any stored token counted as signed in, so an expired
  // token hid the sign-in button forever.
  const { context } = loadApp(jwt(-1));
  assert.strictEqual(context.token(), null);
});

test('exposes the session helpers for the portal modules', () => {
  // web/api.js relies on this: app.js holds token/signOut in consts, which ES
  // modules cannot reach, so a second copy would drift out of sync.
  const { context } = loadApp(jwt(3600));

  assert.strictEqual(typeof context.window.StreamForge.token, 'function');
  assert.strictEqual(typeof context.window.StreamForge.signOut, 'function');
  assert.ok(context.window.StreamForge.token(), 'shared token() must work');
});

test('announces status changes on window for the timeline', () => {
  const { context, events } = loadApp(jwt(3600));
  events.length = 0;

  context.setStatus('Validating rows…', 'processing');

  assert.strictEqual(events.length, 1);
  assert.strictEqual(events[0].type, 'streamforge:status');
  // Field-by-field: the detail object comes from the vm realm, so its prototype
  // is not the host's and deepStrictEqual would reject it.
  assert.strictEqual(events[0].detail.text, 'Validating rows…');
  assert.strictEqual(events[0].detail.state, 'processing');
});

test('file selection rejects invalid files without enabling Upload', () => {
  const { context, elements } = loadApp(jwt(3600));
  for (const files of [
    [{ name: 'test.txt', size: 1024 }],
    [{ name: 'empty.csv', size: 0 }],
    [{ name: 'large.csv', size: 11 * 1024 * 1024 }],
    [{ name: 'one.csv', size: 12 }, { name: 'two.csv', size: 12 }],
  ]) {
    context.selectFiles(files);
    assert.equal(elements.get('#upload').disabled, true);
    assert.match(elements.get('#selected-file').className, /is-invalid/);
  }
  context.selectFiles([{ name: 'customers.CSV', size: 35 }]);
  assert.equal(elements.get('#upload').disabled, false);
});

test('a status error can be retried without a second upload', async () => {
  const { context, elements, events } = loadApp(jwt(3600));
  const calls = [];
  const response = (body, code = 200) => ({
    ok: code < 400, status: code, json: async () => body,
  });
  context.fetch = async (url, options) => {
    calls.push([url, options.method]);
    if (url === '/uploads') return response({ key: 'uploads/test/file.csv', upload_url: 'https://example.test/upload' });
    if (options.method === 'PUT') return response({});
    if (calls.length === 3) return response({ message: 'Temporarily unavailable' }, 503);
    return response({ status: 'COMPLETE', batch_id: 'batch-1', valid_records: 2, downloads: { clean: 'https://example.test/clean' } });
  };
  context.selectFiles([{ name: 'customers.csv', size: 35 }]);
  await elements.get('#upload').onclick();
  assert.equal(elements.get('#retry-status').hidden, false);
  assert.equal(elements.get('#file').disabled, false);
  await elements.get('#retry-status').onclick();
  assert.deepEqual(calls.map(([, method]) => method), ['POST', 'PUT', undefined, undefined]);
  assert.equal(elements.get('#retry-status').hidden, true);
  assert.equal(elements.get('#download-clean').hidden, false);
  assert.equal(events.find((event) => event.type === 'streamforge:result').detail.key, 'uploads/test/file.csv');
});

test('rejection reasons are listed most common first and cleared for the next batch', () => {
  const { context, elements } = loadApp(jwt(3600));
  const rows = () => elements.get('#reason-list').children.map((li) => li.children.map((c) => c.textContent));

  context.renderResult({ rejection_reasons: { 'name is missing': 1, 'email is not valid': 5 } });
  assert.equal(elements.get('#rejection-reasons').hidden, false);
  assert.deepEqual(rows(), [['email is not valid', 5], ['name is missing', 1]]);

  // Batches validated before reasons were recorded, and clean ones.
  for (const reasons of [undefined, {}]) {
    context.renderResult({ rejection_reasons: reasons });
    assert.equal(elements.get('#rejection-reasons').hidden, true);
    assert.deepEqual(rows(), []);
  }
});

test('a refused file shows its reason and cannot be checked again', async () => {
  const { context, elements } = loadApp(jwt(3600));
  context.fetch = async () => ({
    ok: true, status: 200, json: async () => ({ status: 'FAILED', reason: 'Missing required columns: email' }),
  });
  await context.checkValidation('uploads/test/file.csv');
  assert.match(elements.get('#message').textContent, /Missing required columns: email/);
  assert.match(elements.get('#status-region').className, /is-error/);
  assert.equal(elements.get('#retry-status').hidden, true);
});
