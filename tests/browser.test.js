// Exercise the actual page scripts with controlled peers, fetches, and timers.
// These tests validate lifecycle behavior; they do not emulate WebRTC media.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const script = page => fs.readFileSync(path.join(__dirname, '..', 'app', page), 'utf8')
  .match(/<script>([\s\S]*?)<\/script>/)[1];
const flush = () => new Promise(resolve => setImmediate(resolve));
const response = (status = 200, body = {type: 'answer', sdp: 'fixture'}) => ({
  ok: status >= 200 && status < 300, status, json: async () => body
});

function harness(page, fetchImpl = async () => response(), {visible = false} = {}) {
  const peers = [], calls = [], timers = new Map(), listeners = new Map();
  const documentListeners = new Map();
  const elements = new Map();
  const element = () => ({
    style: {}, dataset: {}, classList: {add() {}, remove() {}},
    getContext: () => ({}), addEventListener() {},
    cloneNode() { return element(); },
    replaceWith(next) { this.replacedBy = next; },
    children: [], append(...kids) { this.children.push(...kids); },
    replaceChildren() { this.children = []; },
    querySelector() { return this.child ||= element(); }
  });
  class Peer {
    constructor() {
      this.connectionState = 'new';
      this.iceGatheringState = 'complete';
      peers.push(this);
    }
    createDataChannel() { return {}; }
    addTrack() {}
    getTransceivers() { return []; }
    getSenders() { return []; }
    getReceivers() { return []; }
    async createOffer() { return {type: 'offer', sdp: 'fixture'}; }
    async createAnswer() { return {type: 'answer', sdp: 'fixture'}; }
    async setLocalDescription(value) { this.localDescription = value; }
    async setRemoteDescription(value) {
      if (!value.sdp) throw new Error('Invalid fixture SDP');
      this.remoteDescription = value;
    }
    close() { this.connectionState = 'closed'; }
    state(value) { this.connectionState = value; this.onconnectionstatechange?.(); }
  }
  const capture = () => {
    const track = {readyState: 'live', stop() { this.readyState = 'ended'; }};
    return {getVideoTracks: () => [track], getTracks: () => [track]};
  };
  let timerId = 0;
  const context = vm.createContext({
    console: {error() {}}, AbortController, AbortSignal, DOMException,
    BroadcastChannel: class {postMessage() {}}, RTCPeerConnection: Peer,
    document: {
      visibilityState: visible ? 'visible' : 'hidden', fullscreenElement: null,
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, element());
        return elements.get(id);
      },
      createElement: () => element(), createTextNode: value => ({value}),
      querySelector: () => element(), body: element(),
      addEventListener(name, callback) {
        if (!documentListeners.has(name)) documentListeners.set(name, new Set());
        documentListeners.get(name).add(callback);
      }
    },
    window: {
      addEventListener(name, callback) {
        if (!listeners.has(name)) listeners.set(name, new Set());
        listeners.get(name).add(callback);
      },
      removeEventListener(name, callback) { listeners.get(name)?.delete(callback); }
    },
    navigator: {},
    setTimeout(callback, delay) { timers.set(++timerId, {callback, delay}); return timerId; },
    clearTimeout(id) { timers.delete(id); },
    setInterval() { return 1; }, clearInterval() {},
    fetch(url, options) { calls.push({url, options}); return fetchImpl(url, options); },
    fixtureCapture: capture(), nextCapture: capture()
  });
  vm.runInContext(script(page), context, {filename: page});
  if (page === 'cast.html') vm.runInContext('stream = fixtureCapture', context);
  return {
    peers, calls, listeners, document: context.document,
    run: code => vm.runInContext(code, context),
    fire(name) {
      for (const callback of documentListeners.get(name) ?? []) callback();
      return flush();
    },
    pending: delay => [...timers.values()].filter(timer => timer.delay === delay).length,
    async tick(delay) {
      const due = [...timers.entries()].filter(([, timer]) => timer.delay === delay);
      assert.ok(due.length, `Expected a ${delay}ms timer`);
      for (const [id, timer] of due) { timers.delete(id); timer.callback(); }
      await flush();
    }
  };
}

test('caster reconnect negotiates once despite duplicate failure events', async () => {
  const h = harness('cast.html');
  await h.run('connect()');
  h.peers[0].state('disconnected');
  h.peers[0].state('failed');
  await h.tick(1000);
  assert.equal(h.peers.length, 2);
  assert.ok(h.peers[1].remoteDescription);
  assert.equal(h.peers[0].connectionState, 'closed');
  assert.equal(h.calls.filter(call => call.url === '/offer').length, 2);
});

test('caster retries rejected signaling responses with backoff', async () => {
  let offers = 0;
  const h = harness('cast.html', async url =>
    response(url === '/offer' && ++offers === 1 ? 503 : 200));
  const pending = h.run('reconnect()');
  await h.tick(1000);
  await h.tick(1500);
  await pending;
  assert.equal(offers, 2);
  assert.ok(h.peers[1].remoteDescription);
});

test('stopping during retry cannot replace a later capture', async () => {
  const h = harness('cast.html');
  await h.run('connect()');
  h.run('reconnect()');
  h.run('stopCast(); stream = nextCapture');
  await h.run('connect()');
  const current = h.peers[1];
  await h.tick(1000);
  assert.equal(h.peers.length, 2);
  assert.equal(h.run('pc'), current);
  assert.ok(current.remoteDescription);
});

test('a peer failure while awaiting an answer restarts the retry attempt', async () => {
  let answers = 0;
  const h = harness('cast.html', async url =>
    response(url === '/answer' && ++answers === 1 ? 204 : 200));
  const pending = h.run('reconnect()');
  await h.tick(1000);
  h.peers[0].state('failed');
  await h.tick(500);
  await h.tick(1500);
  await pending;
  assert.equal(h.peers.length, 2);
  assert.ok(h.peers[1].remoteDescription);
});

test('late reset response cannot resurrect a stopped cast', async () => {
  let resolveReset, resets = 0;
  const h = harness('cast.html', url => {
    if (url === '/reset' && ++resets === 1) {
      return new Promise(resolve => { resolveReset = resolve; });
    }
    return Promise.resolve(response());
  });
  const pending = assert.rejects(h.run('connect()'), {name: 'AbortError'});
  h.run('stopCast()');
  resolveReset(response());
  await pending;
  assert.equal(h.peers.length, 0);
  assert.equal(h.run('pc'), null);
});

test('late answer cannot modify a replacement peer', async () => {
  let resolveAnswer, answers = 0;
  const h = harness('cast.html', url => {
    if (url === '/answer' && ++answers === 1) {
      return new Promise(resolve => { resolveAnswer = resolve; });
    }
    return Promise.resolve(response());
  });
  const pending = assert.rejects(h.run('connect()'), {name: 'AbortError'});
  await flush();
  await h.run('connect()');
  resolveAnswer(response());
  await pending;
  assert.equal(h.peers[0].remoteDescription, undefined);
  assert.ok(h.peers[1].remoteDescription);
});

test('viewer retries answer failures and removes old resize listeners', async () => {
  let answers = 0;
  const h = harness('view.html', async url => {
    if (url === '/answer') {
      h.peers.at(-1).ondatachannel({channel: {readyState: 'open', send() {}}});
      return response(++answers === 1 ? 503 : 200);
    }
    return response(200, {type: 'offer', sdp: 'fixture'});
  });
  await flush();
  assert.equal(h.peers[0].connectionState, 'closed');
  assert.equal(h.listeners.get('resize').size, 0);
  await h.tick(1000);
  assert.equal(h.peers.length, 2);
  assert.equal(h.listeners.get('resize').size, 1);
  h.peers[1].state('disconnected');
  h.peers[1].state('failed');
  await flush();
  assert.equal(h.listeners.get('resize').size, 0);
  await h.tick(1000);
  assert.equal(h.peers.length, 3);
});

test('viewer retries invalid descriptions instead of abandoning connect', async () => {
  let offers = 0;
  const h = harness('view.html', async url => response(200,
    url === '/offer' && ++offers === 1 ? {} : {type: 'offer', sdp: 'fixture'}));
  await flush();
  assert.equal(h.peers[0].connectionState, 'closed');
  await h.tick(1000);
  assert.ok(h.peers[1].localDescription);
});

test('viewer retries network errors while waiting for a cast', async () => {
  let calls = 0;
  const h = harness('view.html', async () => {
    if (++calls === 1) throw new Error('fixture network unavailable');
    return response(200, {type: 'offer', sdp: 'fixture'});
  });
  await flush();
  await h.tick(1000);
  assert.ok(h.peers[0].localDescription);
});

// Picture-in-picture can leave Chrome's persistent-video style on the element,
// which overrides the mirroring transform. The attribute looks removable; it
// is not.
test('viewer video opts out of picture-in-picture', () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'app', 'view.html'), 'utf8');
  const video = html.match(/<video\b[^>]*>/)[0];
  assert.match(video, /\sdisablepictureinpicture[\s>]/);
});

// The persistent-video mark lives on the element, so a new connection must not
// inherit the previous connection's element.
test('viewer gives every connection a fresh video element', async () => {
  const h = harness('view.html', async () => response(200, {type: 'offer', sdp: 'fixture'}));
  await flush();
  const first = h.run('video');
  h.peers[0].ontrack({streams: ['stream-1']});
  assert.equal(first.srcObject, 'stream-1');
  h.peers[0].state('failed');
  await flush();
  assert.equal(first.srcObject, null);
  await h.tick(1000);
  const second = h.run('video');
  assert.notEqual(second, first);
  assert.equal(first.replacedBy, second);
  assert.equal(second.muted, true);
  h.peers[1].ontrack({streams: ['stream-2']});
  assert.equal(second.srcObject, 'stream-2');
});

// ─── Asking the laptop to restore fullscreen ─────────────────────────────
//
// Only a tap can enter fullscreen from the page, so the viewer asks the
// laptop, which supplies one over Chrome's debugging protocol.

const restoreCalls = h => h.calls.filter(call => call.url === '/viewer/restore');
const noCast = async () => response(204);

test('a viewer on screen but not fullscreen asks after a grace period', async () => {
  const h = harness('view.html', noCast, {visible: true});
  await flush();
  assert.equal(restoreCalls(h).length, 0);
  await h.tick(5000);
  const [call] = restoreCalls(h);
  assert.equal(call.options.method, 'POST');
});

test('entering fullscreen during the grace period cancels the request', async () => {
  const h = harness('view.html', noCast, {visible: true});
  await flush();
  h.document.fullscreenElement = {};
  await h.fire('fullscreenchange');
  assert.equal(h.pending(5000), 0);
});

test('a viewer that is not on screen never asks', async () => {
  // Switching the tablet to another tab or app is the user's call.
  const h = harness('view.html', noCast, {visible: false});
  await flush();
  assert.equal(h.pending(5000), 0);
  h.document.visibilityState = 'visible';
  await h.fire('visibilitychange');
  assert.equal(h.pending(5000), 1);
  h.document.visibilityState = 'hidden';
  await h.fire('visibilitychange');
  assert.equal(h.pending(5000), 0);
});

test('the viewer asks again less often until it is restored', async () => {
  const h = harness('view.html', noCast, {visible: true});
  await flush();
  for (const delay of [5000, 10000, 20000, 40000, 60000, 60000]) await h.tick(delay);
  assert.equal(restoreCalls(h).length, 6);
});

test('a failed request is retried and a restore resets the grace', async () => {
  const h = harness('view.html', async url => {
    if (url === '/viewer/restore') throw new Error('fixture server unavailable');
    return response(204);
  }, {visible: true});
  await flush();
  await h.tick(5000);
  await h.tick(10000);
  assert.equal(restoreCalls(h).length, 2);
  h.document.fullscreenElement = {};
  await h.fire('fullscreenchange');   // the laptop restored it
  h.document.fullscreenElement = null;
  await h.fire('fullscreenchange');   // a tap took it out again
  assert.equal(h.pending(5000), 1);
});

test('all inline page scripts parse', () => {
  for (const page of ['cast.html', 'view.html', 'latency-test.html']) new vm.Script(script(page));
});

// ─── Adopting the shared window ──────────────────────────────────────────
//
// Adoption runs in the background after a capture starts, so a slow window
// lookup must not be allowed to write a target that no longer applies.

// Serve the focus routes, with /windows held open until the test releases it.
function focusHarness({surface = 'window', focusedId = '2'} = {}) {
  let release;
  const held = new Promise(resolve => { release = resolve; });
  const windows = [{id: focusedId, title: 'Call', wm_class: 'zoom',
                    width: 100, height: 100, focused: true, mru: 0}];
  const h = harness('cast.html', async url => {
    if (url === '/windows') { await held; return response(200, windows); }
    if (url === '/focus') return response(200, windows[0]);
    if (url === '/focus/target') return response(200, windows[0]);
    return response();
  });
  h.release = () => { release(); return flush(); };
  h.adopt = () => h.run(`
    adoptionTask = new AbortController();
    adoptSharedWindow(
      {readyState: 'live', getSettings: () => ({displaySurface: '${surface}',
                                                width: 100, height: 100})},
      Promise.resolve('1'), fixtureCapture, adoptionTask);
  `);
  h.targetBodies = () => h.calls
    .filter(call => call.url === '/focus/target' && call.options?.method === 'POST')
    .map(call => JSON.parse(call.options.body));
  h.targetWrites = () => h.targetBodies().map(body => body.id);
  return h;
}

test('adoption remembers the window that took focus from the cast window', async () => {
  const h = focusHarness();
  h.adopt();
  await h.release();
  assert.deepEqual(h.targetWrites(), ['2']);
});

test('adopting a shared tab tells the server it is a tab', async () => {
  // The server only follows a tab between windows when it knows the
  // remembered title belongs to a tab.
  const h = focusHarness({surface: 'browser'});
  h.adopt();
  await h.release();
  assert.deepEqual(h.targetBodies(), [{id: '2', surface: 'browser'}]);
});

test('a manual pick pins a window rather than following a tab', async () => {
  // The picked window may be showing some other tab, so its title is not
  // known to be the shared tab's.
  const h = focusHarness({surface: 'browser'});
  await h.run("rememberAndFocus('9')");
  assert.deepEqual(h.targetBodies(), [{id: '9'}]);
});

test('a stopped capture cannot adopt a window afterwards', async () => {
  const h = focusHarness();
  h.adopt();
  h.run('stopCast()');
  await h.release();
  assert.deepEqual(h.targetWrites(), []);
});

test('a replacement capture invalidates the previous adoption', async () => {
  const h = focusHarness();
  h.adopt();
  h.run('stream = nextCapture');
  await h.release();
  assert.deepEqual(h.targetWrites(), []);
});

test('a manual pick is not overwritten by an adoption still in flight', async () => {
  const h = focusHarness();
  h.adopt();
  await h.run("rememberAndFocus('9')");
  await h.release();
  assert.deepEqual(h.targetWrites(), ['9']);
});

test('sharing a whole screen leaves the target alone', async () => {
  const h = focusHarness({surface: 'monitor'});
  h.adopt();
  await h.release();
  await flush();
  assert.deepEqual(h.targetWrites(), []);
  assert.equal(h.calls.filter(call => call.url === '/windows').length, 0);
});

test('the picker offers the focused window too', async () => {
  // /cast in an ordinary tab: the window hosting the shared tab is the
  // focused one, and excluding it left nothing to choose.
  const h = focusHarness();
  const pending = h.run('showPicker()');
  await h.release();
  await pending;
  assert.equal(h.run("document.getElementById('windowPicker').style.display"), 'flex');
  assert.notEqual(h.run("document.getElementById('focusInfo').textContent"),
                  'No windows to choose from.');
});

for (const name of ['NotAllowedError', 'AbortError']) {
  test(`window picker ${name} releases listeners and allows another attempt`, async () => {
    const h = harness('cast.html');
    await h.run(`
      stream = null;
      navigator.mediaDevices = {getDisplayMedia: async () => {
        throw new DOMException('fixture picker failure', '${name}');
      }};
      startCast();
    `);
    assert.equal(h.run("document.getElementById('startBtn').disabled"), false);
    assert.equal(h.listeners.get('focus').size, 0);
    const status = h.run("document.getElementById('status').textContent");
    assert.equal(status, name === 'NotAllowedError' ? 'Cancelled.' : 'Error: fixture picker failure');
  });
}
