import 'dotenv/config';
import { createServer } from 'node:http';
import mongoose from 'mongoose';
import { createApp } from './src/app.js';
import { connectDB, ensureIndexes } from './src/config/db.js';
import { attachSignaling } from './src/signaling/index.js';
import { startNews, stopNews } from './src/signaling/news.js';
import { startUpdateSchedule } from './src/services/updates/index.js';
import { startDeviceInbox, stopDeviceInbox } from './src/devicelink/inbox.js';

const PORT = process.env.PORT || 4000;

// Who reads the doorbells' inbox and runs the update round: this server
// (`node`, the default) or the Python server's worker (`python`), which
// took them over in module 8 of the rewrite. Both may read for a while -
// the queue hands each message to one of them - and then only one does.
// See docs/backend-rewrite-plan.md, "Module 8".
const INBOX_READER = process.env.INBOX_READER || 'node';
if (!['node', 'python'].includes(INBOX_READER)) {
  throw new Error(`INBOX_READER is "node" or "python", not "${INBOX_READER}"`);
}

async function main() {
  await connectDB();
  // Before the port opens, not after. Every unique index in this app
  // enforces a rule that has no other enforcement, so serving traffic
  // without them is serving traffic with those rules switched off.
  await ensureIndexes();
  // No presence reset here: doorbells are connected to IoT Core, not to
  // this process, and a restart changes nothing about them.

  const app = createApp();

  // An explicit http server rather than app.listen(), so the WebSocket
  // can share the port. One origin for both means the browser needs no
  // second host and no second CORS story, and the API and the socket
  // cannot drift apart in deployment.
  const server = createServer(app);
  const wss = attachSignaling(server);
  // Live news from the Python server, for these sockets. Only with
  // REDIS_URL; see src/signaling/news.js.
  startNews();

  server.listen(PORT, () => {
    console.log(`Porchlight API listening on http://localhost:${PORT}`);
  });

  // Every deploy sends SIGTERM (docker stop), and without a handler Node
  // just dies: every socket drops with 1006, which says "something broke"
  // to a doorbell and to anyone watching. 1012 says "service restart",
  // which is what it is. The bridge retries anything but 4001/4002, so
  // the device comes straight back to the new process either way - this
  // is about the close being honest, and about in-flight HTTP requests
  // finishing instead of being cut off mid-write.
  process.once('SIGTERM', () => shutdown(server, wss, 'SIGTERM'));
  process.once('SIGINT', () => shutdown(server, wss, 'SIGINT'));

  // Activity's week (deleting what nobody saved) is the Python server's
  // hourly sweep since 2026-12-27, when events moved there
  // (porchlight-server/src/porchlight/events/_retention.py).

  if (INBOX_READER === 'python') {
    console.log("Device inbox and update round: the Python server's worker's (INBOX_READER=python)");
    return;
  }

  // Software updates: finishes trials, gives up on silent updates, and
  // offers the latest release to doorbells in their 3am hour.
  startUpdateSchedule();

  // What the doorbells on IoT Core have said, waiting in SQS - including
  // whatever they said while this process was down for a deploy. Only when
  // DEVICE_INBOX_URL is set; see src/config/deviceLink.js.
  startDeviceInbox();
}

// Under Docker's default 10s stop timeout, after which it sends SIGKILL
// and none of this matters. Anything still open by then is a socket that
// did not answer its close frame - the same peer the heartbeat would
// have terminated anyway.
const SHUTDOWN_GRACE_MS = 8000;

function shutdown(server, wss, signal) {
  console.log(`${signal} received - closing connections`);
  setTimeout(() => {
    console.warn('Shutdown grace period over - exiting with connections open');
    process.exit(1);
  }, SHUTDOWN_GRACE_MS).unref();

  // Takes no more doorbell messages, and finishes the ones in hand. What
  // does not finish is not deleted, so it waits in the queue for the next
  // process - nothing a doorbell said is lost to a deploy.
  const inboxStopped = stopDeviceInbox();
  const newsStopped = stopNews();

  // Stops accepting, and fires the callback once every connection -
  // upgraded WebSockets included - has ended. Idle keep-alive sockets
  // are closed by Node itself (19+), so they cannot hold this open.
  server.close(async () => {
    // After the sockets and the inbox, not before: both may still be
    // writing, and those writes need the connection up.
    await inboxStopped;
    await newsStopped;
    await mongoose.disconnect().catch(() => {});
    console.log('Shut down cleanly');
    process.exit(0);
  });

  for (const socket of wss.clients) socket.close(1012, 'Service restart');
}

main().catch((err) => {
  console.error('Failed to start server:', err);
  process.exit(1);
});
