import { test, beforeEach, afterEach, mock } from 'node:test';
import assert from 'node:assert/strict';
import {
  createViewerSessions,
  TooManyViewers,
  FIRST_WORD_MS,
  SILENCE_MS,
  SOCKET_GRACE_MS,
  KEEPALIVE_MS,
  LINGER_MS,
  REJOIN_GAP_MS,
  RESTART_GAP_MS
} from '../src/services/media/viewerSessions.js';

const DOORBELL = { _id: 'd1', deviceId: 'porch-2' };
const KEY = 'd1';
const CHANNEL = 'arn:aws:kinesisvideo:eu-west-1:000000000000:channel/porchlight-porch-2/1';

let calls; // what reached the outside, in order
let s;

// The outside world's calls are made on a later tick; this lets them land.
const settle = () => new Promise((resolve) => setImmediate(resolve));
const count = (kind) => calls.filter(([k]) => k === kind).length;
const joined = () => calls.filter(([k]) => k === 'join').map(([, id]) => id);

beforeEach(() => {
  mock.timers.enable({ apis: ['setTimeout', 'setInterval', 'Date'], now: 1_000_000 });
  calls = [];
  s = createViewerSessions({
    join: async (channelArn, clientId) => calls.push(['join', clientId, channelArn]),
    requestCall: async (device) => calls.push(['request', device.deviceId]),
    endCall: async (device) => calls.push(['end', device.deviceId]),
    onViewers: (deviceKey, viewers) => calls.push(['viewers', viewers.map((v) => v.name)]),
    onLive: (deviceKey, live) => calls.push(['live', live]),
    onSessionEnded: ({ clientId, why }) => calls.push(['ended', clientId, why]),
    log: { warn: () => {} }
  });
});

afterEach(() => {
  s.clear();
  mock.timers.reset();
});

const open = (clientId, userId = 'u1', name = 'Ana') =>
  s.open(DOORBELL, { channelArn: CHANNEL, clientId, userId, name });

test('opening asks the doorbell for its call at once, then every minute', async () => {
  open('viewer-a');
  await settle();
  assert.equal(count('request'), 1);
  // Renewing every thirty seconds, as a browser with a picture does.
  for (let i = 1; i <= 4; i++) {
    s.renew(KEY, 'viewer-a', 'u1', {}, { connected: true });
    mock.timers.tick(KEEPALIVE_MS / 2);
    await settle();
  }
  assert.equal(count('request'), 3);
  // A viewer that stops renewing is gone, and so is the asking: the last
  // renewal, at 90 s, runs out at 165 s, before the ask due at 180 s.
  mock.timers.tick(SILENCE_MS + KEEPALIVE_MS);
  await settle();
  assert.equal(count('request'), 3);
});

test('a viewer is joined only once its socket is open and the doorbell is live - socket first', async () => {
  open('viewer-a');
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: false });
  await settle();
  assert.deepEqual(joined(), []);
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  await settle();
  assert.deepEqual(joined(), ['viewer-a']);
  assert.equal(calls.find(([k]) => k === 'join')[2], CHANNEL);
});

test('a viewer is joined only once its socket is open and the doorbell is live - doorbell first', async () => {
  open('viewer-a');
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  await settle();
  assert.deepEqual(joined(), [], 'its socket to the channel is not open yet');
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: false });
  await settle();
  assert.deepEqual(joined(), ['viewer-a']);
});

test('a fourth viewer is refused, and the same person twice counts twice', () => {
  open('viewer-a', 'u1', 'Ana');
  open('viewer-b', 'u1', 'Ana');
  open('viewer-c', 'u2', 'Ben');
  assert.throws(() => open('viewer-d', 'u3', 'Cy'), TooManyViewers);
  assert.equal(s.count(KEY), 3);
  // Who is watching is people, once each.
  assert.deepEqual(s.viewersOf(KEY).map((v) => v.name).sort(), ['Ana', 'Ben']);
});

test('the last viewer leaving ends the call after the linger, not before', async () => {
  open('viewer-a');
  s.leave(KEY, 'viewer-a', 'u1');
  mock.timers.tick(LINGER_MS - 1);
  await settle();
  assert.equal(count('end'), 0);
  mock.timers.tick(1);
  await settle();
  assert.equal(count('end'), 1);
  // And nothing keeps asking for a call nobody is watching.
  const asked = count('request');
  mock.timers.tick(KEEPALIVE_MS * 3);
  await settle();
  assert.equal(count('request'), asked);
});

test('a reload inside the linger keeps the call running', async () => {
  open('viewer-a');
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  s.leave(KEY, 'viewer-a', 'u1');
  mock.timers.tick(LINGER_MS / 2);
  open('viewer-b');
  mock.timers.tick(LINGER_MS);
  await settle();
  assert.equal(count('end'), 0);
  // Still live: the new viewer is joined as soon as its socket is open.
  s.renew(KEY, 'viewer-b', 'u1', {}, { connected: false });
  await settle();
  assert.deepEqual(joined(), ['viewer-b']);
});

test('a viewer without a picture is joined again after the gap, and not sooner', async () => {
  open('viewer-a');
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: false });
  await settle();
  mock.timers.tick(REJOIN_GAP_MS - 1000);
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: false });
  await settle();
  assert.deepEqual(joined(), ['viewer-a']);
  mock.timers.tick(1000);
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: false });
  await settle();
  assert.deepEqual(joined(), ['viewer-a', 'viewer-a']);
  // With a picture, never.
  mock.timers.tick(REJOIN_GAP_MS * 2);
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: true });
  await settle();
  assert.equal(joined().length, 2);
});

test('a new storage session on the doorbell joins every viewer again', async () => {
  open('viewer-a', 'u1');
  open('viewer-b', 'u2');
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: false });
  s.renew(KEY, 'viewer-b', 'u2', {}, { connected: false });
  await settle();
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: true });
  s.renew(KEY, 'viewer-b', 'u2', {}, { connected: true });
  // The doorbell rejoined (its hour, or its network): both pictures were on
  // the old session, whatever their browsers last said.
  s.doorbellStatus(KEY, { state: 'down' });
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-2' });
  await settle();
  assert.deepEqual(joined().sort(), ['viewer-a', 'viewer-a', 'viewer-b', 'viewer-b']);
  // `live` again for the same session - the answer to a keepalive - is not
  // a reason to join anyone.
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-2' });
  await settle();
  assert.equal(joined().length, 4);
});

test('after a restart, a viewer that already has a picture is not joined again', async () => {
  // This process knows nothing; the browser renews a session it had.
  const adopted = s.renew(KEY, 'viewer-a', 'u1', {}, {
    connected: true,
    device: DOORBELL,
    channelArn: CHANNEL,
    name: 'Ana'
  });
  assert.equal(adopted, true);
  await settle();
  assert.equal(count('request'), 1, 'the doorbell is asked, and answers live');
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-7' });
  await settle();
  assert.deepEqual(joined(), []);
  // A second, new viewer is joined as usual.
  open('viewer-b', 'u2', 'Ben');
  s.renew(KEY, 'viewer-b', 'u2', {}, { connected: false });
  await settle();
  assert.deepEqual(joined(), ['viewer-b']);
});

test('a renewal is refused for a session that is not the caller\'s, or with nothing to open it with', () => {
  open('viewer-a', 'u1');
  assert.equal(s.renew(KEY, 'viewer-a', 'u2', {}, { device: DOORBELL, channelArn: CHANNEL }), false);
  assert.equal(s.renew(KEY, 'viewer-z', 'u1', {}), false);
  assert.equal(s.belongsTo(KEY, 'viewer-a', 'u1'), true);
  assert.equal(s.belongsTo(KEY, 'viewer-a', 'u2'), false);
});

test('a session that never says a word, or goes silent, ends', async () => {
  open('viewer-a', 'u1');
  open('viewer-b', 'u2');
  s.renew(KEY, 'viewer-b', 'u2', {}, { connected: true });
  mock.timers.tick(FIRST_WORD_MS);
  assert.deepEqual(calls.filter(([k]) => k === 'ended'), [['ended', 'viewer-a', 'never-connected']]);
  mock.timers.tick(SILENCE_MS - FIRST_WORD_MS);
  assert.deepEqual(calls.filter(([k]) => k === 'ended').at(-1), ['ended', 'viewer-b', 'silent']);
  assert.equal(s.count(KEY), 0);
});

test('a closed socket gets a grace, and coming back inside it keeps the session', () => {
  const first = {};
  const second = {};
  open('viewer-a', 'u1');
  open('viewer-b', 'u2');
  s.renew(KEY, 'viewer-a', 'u1', first, { connected: true });
  s.renew(KEY, 'viewer-b', 'u2', second, { connected: true });
  s.socketClosed(first);
  s.socketClosed(second);
  mock.timers.tick(SOCKET_GRACE_MS - 1);
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: true });
  mock.timers.tick(1);
  assert.equal(s.belongsTo(KEY, 'viewer-a', 'u1'), true);
  assert.equal(s.belongsTo(KEY, 'viewer-b', 'u2'), false);
  assert.deepEqual(calls.filter(([k]) => k === 'ended'), [['ended', 'viewer-b', 'socket-closed']]);
});

test('a call that ended with viewers waiting is asked for again, but not in a loop', async () => {
  open('viewer-a');
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: true });
  await settle();
  assert.equal(count('request'), 1);
  // Moments after the ask: the doorbell may have found it cannot run a call.
  s.doorbellStatus(KEY, { state: 'ended' });
  await settle();
  assert.equal(count('request'), 1);
  mock.timers.tick(RESTART_GAP_MS);
  s.renew(KEY, 'viewer-a', 'u1', {}, { connected: true });
  s.doorbellStatus(KEY, { state: 'ended' });
  await settle();
  assert.equal(count('request'), 2);
  // Whatever its browser last said, its picture went with the call.
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-9' });
  await settle();
  assert.deepEqual(joined(), ['viewer-a']);
});

test('live is told to the browsers only when it changes', () => {
  open('viewer-a');
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  s.doorbellStatus(KEY, { state: 'down' });
  assert.deepEqual(calls.filter(([k]) => k === 'live'), [['live', true], ['live', false]]);
  assert.equal(s.isLive(KEY), false);
});

test('status from a doorbell nobody here is watching changes nothing', async () => {
  s.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  s.doorbellStatus(KEY, { state: 'ended' });
  await settle();
  assert.deepEqual(calls, []);
});

test('someone removed loses every session at once; the doorbell deleted loses the call silently', async () => {
  open('viewer-a', 'u1');
  open('viewer-b', 'u1');
  open('viewer-c', 'u2');
  s.endSessionsOf(KEY, 'u1');
  assert.equal(s.count(KEY), 1);
  s.forget(KEY);
  assert.equal(s.count(KEY), 0);
  mock.timers.tick(LINGER_MS * 2);
  await settle();
  assert.equal(count('end'), 0, 'there is no doorbell left to tell');
  assert.deepEqual(
    calls.filter(([k]) => k === 'ended').map(([, id, why]) => `${id}:${why}`),
    ['viewer-a:removed', 'viewer-b:removed', 'viewer-c:deleted']
  );
});

test('a join that fails is tried again on a later renewal', async () => {
  let fail = true;
  const attempts = [];
  const t = createViewerSessions({
    join: async (arn, id) => {
      attempts.push(id);
      if (fail) throw Object.assign(new Error('no session yet'), { name: 'ResourceNotFoundException' });
    },
    requestCall: async () => {},
    endCall: async () => {},
    log: { warn: () => {} }
  });
  t.open(DOORBELL, { channelArn: CHANNEL, clientId: 'viewer-a', userId: 'u1', name: 'Ana' });
  t.doorbellStatus(KEY, { state: 'live', session: 'kvs-1' });
  t.renew(KEY, 'viewer-a', 'u1', {}, { connected: false });
  await settle();
  fail = false;
  mock.timers.tick(REJOIN_GAP_MS);
  t.renew(KEY, 'viewer-a', 'u1', {}, { connected: false });
  await settle();
  assert.deepEqual(attempts, ['viewer-a', 'viewer-a']);
  t.clear();
});
