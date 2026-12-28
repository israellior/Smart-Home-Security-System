import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readOrder, ORDERS_CHANNEL } from '../src/signaling/orders.js';

const DOORBELL = '65f0c0ffee0000000000000a';
const USER = '65f0c0ffee0000000000000b';

// What the Python server publishes (porchlight-server's shared/redis.py,
// RedisOrders), field for field.
test('the three orders the Python server sends are read as they are', () => {
  assert.equal(ORDERS_CHANNEL, 'porchlight:orders');
  assert.deepEqual(readOrder(JSON.stringify({ order: 'end-member', doorbell: DOORBELL, user: USER })), {
    order: { order: 'end-member', doorbell: DOORBELL, user: USER }
  });
  assert.deepEqual(readOrder(JSON.stringify({ order: 'end-user', user: USER, reason: 'Account deleted' })), {
    order: { order: 'end-user', user: USER, reason: 'Account deleted' }
  });
  assert.deepEqual(readOrder(JSON.stringify({ order: 'end-user', user: USER })), {
    order: { order: 'end-user', user: USER }
  });
  assert.deepEqual(readOrder(JSON.stringify({ order: 'forget-doorbell', doorbell: DOORBELL })), {
    order: { order: 'forget-doorbell', doorbell: DOORBELL }
  });
});

test('only the fields an order has are carried out', () => {
  const read = readOrder(JSON.stringify({ order: 'forget-doorbell', doorbell: DOORBELL, user: USER, reason: 'x' }));
  assert.deepEqual(read, { order: { order: 'forget-doorbell', doorbell: DOORBELL } });
});

test('anything that is not an order is dropped, saying why', () => {
  const dropped = (message) => readOrder(message).dropped;
  assert.equal(dropped('{'), 'not JSON');
  assert.equal(dropped('null'), 'not an object');
  assert.equal(dropped('[]'), 'not an object');
  assert.equal(dropped('"end-user"'), 'not an object');
  assert.equal(dropped(JSON.stringify({ order: 'toString', user: USER })), 'an order this server does not know');
  assert.equal(dropped(JSON.stringify({ order: 'end-everyone' })), 'an order this server does not know');
  assert.equal(dropped(JSON.stringify({ order: 'end-member', doorbell: DOORBELL })), 'end-member without a user');
  assert.equal(dropped(JSON.stringify({ order: 'end-member', user: USER })), 'end-member without a doorbell');
  // Upper case, a number, too short: not how the keys here are written.
  assert.ok(dropped(JSON.stringify({ order: 'end-user', user: USER.toUpperCase() })));
  assert.ok(dropped(JSON.stringify({ order: 'forget-doorbell', doorbell: 12 })));
  assert.ok(dropped(JSON.stringify({ order: 'forget-doorbell', doorbell: DOORBELL.slice(1) })));
});

// Module 8: what the Python server's inbox reader passes on.
test('the inbox orders are read as they are', () => {
  const read = (order) => readOrder(JSON.stringify(order)).order;
  assert.deepEqual(read({ order: 'doorbell-presence', doorbell: DOORBELL, connected: true }), {
    order: 'doorbell-presence',
    doorbell: DOORBELL,
    connected: true
  });
  assert.deepEqual(read({ order: 'doorbell-presence', doorbell: DOORBELL, connected: false }).connected, false);
  assert.deepEqual(read({ order: 'link', doorbell: DOORBELL, rssi: -61, ssid: 'Home' }), {
    order: 'link',
    doorbell: DOORBELL,
    rssi: -61,
    ssid: 'Home'
  });
  assert.deepEqual(read({ order: 'link', doorbell: DOORBELL, rssi: null, ssid: null }), {
    order: 'link',
    doorbell: DOORBELL,
    rssi: null,
    ssid: null
  });
  assert.deepEqual(read({ order: 'call-status', doorbell: DOORBELL, state: 'live', session: 'abc' }), {
    order: 'call-status',
    doorbell: DOORBELL,
    state: 'live',
    session: 'abc'
  });
  assert.deepEqual(read({ order: 'call-status', doorbell: DOORBELL, state: 'ended', session: null }).session, null);
});

test('an inbox order needs every field, null where there is nothing', () => {
  const dropped = (order) => readOrder(JSON.stringify(order)).dropped;
  assert.equal(dropped({ order: 'doorbell-presence', doorbell: DOORBELL }), 'doorbell-presence without a connected');
  assert.ok(dropped({ order: 'doorbell-presence', doorbell: DOORBELL, connected: 'true' }));
  assert.ok(dropped({ order: 'doorbell-presence', doorbell: DOORBELL, connected: null }));
  assert.equal(dropped({ order: 'link', doorbell: DOORBELL, rssi: -61 }), 'link without a ssid');
  assert.ok(dropped({ order: 'link', doorbell: DOORBELL, rssi: '-61', ssid: null }));
  assert.ok(dropped({ order: 'link', doorbell: DOORBELL, rssi: -61, ssid: 7 }));
  assert.equal(dropped({ order: 'call-status', doorbell: DOORBELL, state: 'live' }), 'call-status without a session');
  assert.ok(dropped({ order: 'call-status', doorbell: DOORBELL, state: null, session: null }));
  assert.ok(dropped({ order: 'link', rssi: null, ssid: null }));
});

test('a reason has to fit in a close frame', () => {
  const withReason = (reason) => readOrder(JSON.stringify({ order: 'end-user', user: USER, reason }));
  assert.ok(withReason('').dropped);
  assert.ok(withReason(7).dropped);
  assert.ok(withReason('x'.repeat(124)).dropped);
  assert.deepEqual(withReason('x'.repeat(123)).order.reason, 'x'.repeat(123));
  // Bytes, not characters: 62 two-byte letters are 124 bytes.
  assert.ok(withReason('é'.repeat(62)).dropped);
});
