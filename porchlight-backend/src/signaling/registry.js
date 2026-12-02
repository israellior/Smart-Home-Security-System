/**
 * Who is watching, per doorbell: the browsers with a socket to this process.
 *
 * Keyed by Device._id rather than by the `porch-1` slug, because every
 * browser resolves to a Device document but only paired hardware has a
 * slug. One key means one lookup and no second addressing scheme to keep in
 * step.
 *
 * Only browsers. The doorbells themselves connect through AWS IoT Core and
 * have no socket here: what they say arrives through devicelink/inbox.js,
 * and what is said to them leaves through devicelink/send.js.
 */

// Close codes. 4000+ is the application-private range, so these never
// collide with the protocol's own.
export const CLOSE_UNAUTHORIZED = 4002;
export const CLOSE_NO_HELLO = 4003;

/**
 * "Not now, ask again." A standard code rather than a private one,
 * because its meaning is the opposite of CLOSE_UNAUTHORIZED's: a browser
 * reconnects on this one and not on that. See handleHello.
 */
export const CLOSE_TRY_LATER = 1013;

/**
 * "Not here." For a doorbell from before IoT Core that still says hello on
 * this socket. Not 4002, which a doorbell takes as a dead credential - it
 * stops for good and lights its fault pattern - when its credential is
 * fine and only the way in has moved. Its bridge retries this one with
 * backoff, harmlessly; none is left that would.
 */
export const CLOSE_WRONG_WAY = 1008;

// The roles a doorbell's processes used to sign in with, to be refused with
// CLOSE_WRONG_WAY: the daemon's bridge, and the media script long ago.
export const HARDWARE_ROLES = ['device', 'pi'];
export const ROLE_BROWSER = 'browser';

const rooms = new Map(); // deviceKey -> Set of browser sockets

export function add(deviceKey, socket) {
  let browsers = rooms.get(deviceKey);
  if (!browsers) {
    browsers = new Set();
    rooms.set(deviceKey, browsers);
  }
  browsers.add(socket);
}

/** Removes a socket; returns whether it was registered. */
export function remove(deviceKey, socket) {
  const browsers = rooms.get(deviceKey);
  if (!browsers) return false;
  const removed = browsers.delete(socket);
  if (browsers.size === 0) rooms.delete(deviceKey);
  return removed;
}

export function browserSockets(deviceKey) {
  const browsers = rooms.get(deviceKey);
  return browsers ? [...browsers] : [];
}

/**
 * Every browser socket a user has open, across all their doorbells. A
 * walk of every room rather than an index: it runs only on "sign out
 * everywhere", which is rare enough not to earn a second map to keep in
 * step with this one.
 */
export function browserSocketsOfUser(userId) {
  const found = [];
  for (const browsers of rooms.values()) {
    for (const socket of browsers) {
      if (socket.ctx && String(socket.ctx.userId) === String(userId)) found.push(socket);
    }
  }
  return found;
}

export function stats() {
  let browsers = 0;
  for (const room of rooms.values()) browsers += room.size;
  return { rooms: rooms.size, browsers };
}

export function clear() {
  rooms.clear();
}
