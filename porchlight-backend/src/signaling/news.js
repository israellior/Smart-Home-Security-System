import { createCluster } from 'redis';
import {
  tellBrowsers,
  disconnectMember,
  disconnectUser,
  forgetDoorbell,
  deviceConnected,
  deviceDisconnected,
  handleLink,
  handleCallStatus
} from './index.js';
import { redisSignIn } from './awsPass.js';
import { ORDERS_CHANNEL, readOrder } from './orders.js';

/**
 * Live news from the Python server, passed to the browsers on this process,
 * and its orders, carried out here (orders.js).
 *
 * While the backend is rewritten, the browsers' sockets stay here, and the
 * modules that have moved (Events first) run in the Python server, which
 * has no sockets of its own. So Python publishes each live message on Redis
 * as `{ doorbell, frame }`, and this passes `frame` to every socket open on
 * that doorbell - exactly what an in-process emit does for the modules still
 * here. Node's own news does not go through Redis; it is sent as before.
 *
 * Best-effort, like every push on the socket: a message published while
 * this process is restarting or reconnecting is lost, and the browser has
 * what it missed the next time it loads the page or says hello.
 *
 * Only with REDIS_URL. Without it, nothing listens and everything else runs
 * exactly as before. A cluster client because ElastiCache Serverless is a
 * cluster; sharded pub/sub (SSUBSCRIBE) because that is what it runs inside.
 * In AWS it signs in with the instance role, as the database does
 * (awsPass.js, with REDIS_IAM_CACHE).
 *
 * The orders come on their own channel, for what the Python server can't
 * do itself once it ends someone's access: close their sockets, or forget a
 * deleted doorbell's live calls (orders.js says which there are).
 * See docs/backend-rewrite-plan.md, "Live connections" and "Module 7".
 */

export const NEWS_CHANNEL = 'porchlight:browsers';

// The largest real message is an event with its visitor's name and a little
// meta, well under a few kilobytes. A frame bigger than the browsers' own
// limit on the socket is not news.
const MAX_MESSAGE_BYTES = 64 * 1024;

// While Redis cannot be reached at start: how long until the next try.
const RETRY_START_MS = 5_000;

let cluster = null;
let retry = null;
let stopped = false;

export function startNews() {
  const url = process.env.REDIS_URL;
  if (!url) {
    console.log('No REDIS_URL: live news from the Python server is off');
    return;
  }
  let signIn;
  try {
    signIn = redisSignIn(process.env);
  } catch (err) {
    // Not worth stopping the server for: everything but live news from
    // the Python server works without it.
    console.error('Live news from the Python server is off:', err.message);
    return;
  }
  stopped = false;
  connect(signIn);
}

async function connect(signIn) {
  const { url, credentialsProvider } = signIn;
  const next = createCluster({
    rootNodes: [{ url }],
    defaults: {
      ...(credentialsProvider && { credentialsProvider }),
      socket: {
        // rediss:// in AWS (Serverless only takes TLS); the nodes the
        // cluster names have to be reached the same way as the first.
        tls: url.startsWith('rediss:'),
        connectTimeout: 5_000,
        reconnectStrategy: (retries) => Math.min(250 * 2 ** retries, 5_000)
      }
    }
  });
  // Without a listener, an error event takes the process down. The client
  // reconnects by itself and subscribes again.
  next.on('error', (err) => console.error('Redis (live news):', err.message));

  try {
    await next.connect();
    await next.sSubscribe(NEWS_CHANNEL, onMessage);
    await next.sSubscribe(ORDERS_CHANNEL, onOrder);
  } catch (err) {
    console.error('Could not listen for live news on Redis:', err.message);
    next.destroy();
    if (!stopped) retry = setTimeout(() => connect(signIn), RETRY_START_MS).unref();
    return;
  }

  if (stopped) {
    next.destroy();
    return;
  }
  cluster = next;
  console.log(`Listening for live news and orders on Redis (${NEWS_CHANNEL}, ${ORDERS_CHANNEL})`);
}

function onMessage(message) {
  if (Buffer.byteLength(message, 'utf8') > MAX_MESSAGE_BYTES) {
    console.warn('Live news: a message over 64 KiB, dropped');
    return;
  }
  let news;
  try {
    news = JSON.parse(message);
  } catch {
    console.warn('Live news: a message that is not JSON, dropped');
    return;
  }
  const { doorbell, frame } = news ?? {};
  if (typeof doorbell !== 'string' || !frame || typeof frame !== 'object' || typeof frame.type !== 'string') {
    console.warn('Live news: a message without a doorbell and a frame, dropped');
    return;
  }
  // tellBrowsers never throws for a socket that has gone; anything else is
  // a bug here, and must not stop the next message.
  try {
    tellBrowsers(doorbell, frame);
  } catch (err) {
    console.error(`Live news for ${doorbell} failed:`, err.message);
  }
}

// What each order does here: what the same route did when it was Node's.
const CARRY_OUT = {
  'end-member': ({ doorbell, user }) => disconnectMember(doorbell, user),
  // No reason is disconnectUser's own: "Signed out".
  'end-user': ({ user, reason }) => disconnectUser(user, reason),
  'forget-doorbell': ({ doorbell }) => forgetDoorbell(doorbell),
  // Module 8: what the Python server's inbox reader hears for these sockets
  // and live calls.
  'doorbell-presence': ({ doorbell, connected }) =>
    connected ? deviceConnected(doorbell) : deviceDisconnected(doorbell),
  link: ({ doorbell, rssi, ssid }) => handleLink({ deviceKey: doorbell }, { rssi, ssid }),
  'call-status': ({ doorbell, state, session }) => handleCallStatus({ deviceKey: doorbell }, { state, session })
};

// Too frequent to log each one: a signal reading every half minute per
// doorbell, and a call's state at every viewer.
const QUIET = new Set(['link', 'call-status']);

function onOrder(message) {
  if (Buffer.byteLength(message, 'utf8') > MAX_MESSAGE_BYTES) {
    console.warn('Orders: a message over 64 KiB, dropped');
    return;
  }
  const { order, dropped } = readOrder(message);
  if (!order) {
    console.warn(`Orders: ${dropped}, dropped`);
    return;
  }
  const about = [order.doorbell && `doorbell ${order.doorbell}`, order.user && `user ${order.user}`]
    .filter(Boolean)
    .join(', ');
  if (!QUIET.has(order.order)) {
    const state = order.order === 'doorbell-presence' ? (order.connected ? ', connected' : ', disconnected') : '';
    console.log(`Order from the Python server: ${order.order} (${about}${state})`);
  }
  // As with the news: a failure here is a bug, and must not stop the next one.
  try {
    CARRY_OUT[order.order](order);
  } catch (err) {
    console.error(`Order ${order.order} failed:`, err.message);
  }
}

/** For shutdown: no more frames to sockets that are about to close. */
export async function stopNews() {
  stopped = true;
  clearTimeout(retry);
  const current = cluster;
  cluster = null;
  if (!current) return;
  await current.close().catch(() => current.destroy());
}
