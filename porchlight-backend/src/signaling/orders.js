/**
 * Orders from the Python server, for what only this process can do.
 *
 * While the backend is rewritten, the browsers' sockets and the live calls
 * stay here, and the routes that end someone's access move to the Python
 * server: removing a member or leaving, signing out everywhere, deleting an
 * account or a doorbell. It can't close a socket it doesn't hold, so it
 * publishes an order on Redis beside the news, and news.js carries out each
 * one this lets through:
 *
 * - `end-member` { doorbell, user }: someone removed from a doorbell, or
 *   leaving it (disconnectMember).
 * - `end-user` { user, reason? }: signed out everywhere, or the account
 *   deleted (disconnectUser).
 * - `forget-doorbell` { doorbell }: the doorbell deleted; its live calls and
 *   its signal strength go (forgetDoorbell), as purgeDevice leaves them.
 *
 * And since module 8, when the Python server's worker reads the doorbells'
 * inbox, what the inbox hears that only this process can act on:
 *
 * - `doorbell-presence` { doorbell, connected }: IoT Core's connect or
 *   disconnect, once the database says it changed (deviceConnected and
 *   deviceDisconnected: the screens told, the last signal reading dropped,
 *   the talk button let go).
 * - `link` { doorbell, rssi, ssid }: its Wi-Fi signal (handleLink, which
 *   keeps the reading for screens that open later).
 * - `call-status` { doorbell, state, session }: its live call (the viewer
 *   sessions here).
 *
 * The handlers check the values again, as they check a doorbell's own.
 * Best-effort, like the news: an order lost while this process restarts
 * leaves a socket open that the next hello or request refuses anyway, since
 * the membership or the session is gone from the database by then.
 * See docs/backend-rewrite-plan.md, "Module 7" and "Module 8".
 */

export const ORDERS_CHANNEL = 'porchlight:orders';

// Python sends an ObjectId as str() does: 24 lower-case hex digits, which
// is also how the registry and the live calls here are keyed.
const ID = /^[0-9a-f]{24}$/;

// The longest reason a WebSocket close frame can carry.
const MAX_REASON_BYTES = 123;

const id = (value) => typeof value === 'string' && ID.test(value);
const orNull = (check) => (value) => value === null || check(value);
const text = (value) => typeof value === 'string';

// Each order's fields, and what each must be. Python sends every one, with
// null where there is nothing.
const FIELDS = {
  'end-member': { doorbell: id, user: id },
  'end-user': { user: id },
  'forget-doorbell': { doorbell: id },
  'doorbell-presence': { doorbell: id, connected: (value) => typeof value === 'boolean' },
  link: { doorbell: id, rssi: orNull(Number.isFinite), ssid: orNull(text) },
  'call-status': { doorbell: id, state: text, session: orNull(text) }
};

/**
 * The order in a message from Redis: `{ order }`, or `{ dropped }` saying
 * why it isn't one. Never throws.
 */
export function readOrder(message) {
  let order;
  try {
    order = JSON.parse(message);
  } catch {
    return { dropped: 'not JSON' };
  }
  if (!order || typeof order !== 'object' || Array.isArray(order)) return { dropped: 'not an object' };
  const fields = Object.hasOwn(FIELDS, order.order) ? FIELDS[order.order] : null;
  if (!fields) return { dropped: 'an order this server does not know' };
  for (const [field, valid] of Object.entries(fields)) {
    if (!Object.hasOwn(order, field) || !valid(order[field])) {
      return { dropped: `${order.order} without a ${field}` };
    }
  }
  if (
    order.reason !== undefined &&
    (typeof order.reason !== 'string' || !order.reason || Buffer.byteLength(order.reason, 'utf8') > MAX_REASON_BYTES)
  ) {
    return { dropped: `${order.order} with a reason that is not one` };
  }
  const known = { order: order.order };
  for (const field of Object.keys(fields)) known[field] = order[field];
  if (order.order === 'end-user' && order.reason !== undefined) known.reason = order.reason;
  return { order: known };
}
