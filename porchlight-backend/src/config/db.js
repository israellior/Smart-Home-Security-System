import mongoose from 'mongoose';

const MAX_ATTEMPTS = 5;
const RETRY_DELAY_MS = 1500;

// The driver defaults to 100 connections and opens them on demand, so a
// burst of concurrent requests means a burst of new TLS handshakes. Ten
// concurrent operations is more than this workload needs, and the driver
// queues the rest rather than dropping them. Raising this is not how you
// serve more traffic: every server holds its own pool, so it multiplies
// by the number of servers sharing the database.
//
// It was first capped for Atlas M0, where one failed handshake cleared
// the whole pool and failed everything in flight (a doorbell flushing an
// hour of backlog saw 86 of 90 requests fail). That database is gone -
// DocumentDB since 2026-12-05 - and the sizing stayed because it was
// right anyway.
//
// What makes a transient failure survivable is the contract rather than
// the pool: it produces no acknowledgement, and an unacknowledged alert
// is one the device sends again.
const MAX_POOL_SIZE = 10;

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Retry wrapper for the start-up steps that must finish before the port
 * opens - each one retried on its own, not just the connect.
 *
 * Written for Atlas M0, whose TLS handshakes failed intermittently; that
 * database is gone. It stays for DocumentDB, which builds one index at a
 * time per collection: ensureIndexes can meet the build Mongoose's
 * autoIndex starts by itself when a model compiles, and be refused. One
 * retry absorbed exactly that on the move to DocumentDB (2026-12-05). A
 * retry costs 1.5 s; not starting costs a rolled-back release.
 */
async function withRetry(label, run) {
  let lastError;
  for (let attempt = 1; attempt <= MAX_ATTEMPTS; attempt++) {
    try {
      return await run();
    } catch (err) {
      lastError = err;
      const summary = err.message.split('\n')[0].slice(0, 100);
      console.warn(`${label} attempt ${attempt}/${MAX_ATTEMPTS} failed: ${summary}`);
      if (attempt < MAX_ATTEMPTS) await wait(RETRY_DELAY_MS);
    }
  }
  throw lastError;
}

export async function connectDB() {
  const uri = process.env.MONGODB_URI;
  if (!uri) {
    throw new Error('MONGODB_URI is not set - copy .env.example to .env and fill it in.');
  }

  mongoose.connection.on('connected', () => {
    console.log('MongoDB connected');
  });
  mongoose.connection.on('error', (err) => {
    console.error('MongoDB connection error:', err.message);
  });

  // Retried because without it the process exits on the first failed
  // connect, and the release with it (deploy.sh rolls back). Once a
  // connection is established the driver's own pool handles later drops;
  // this only covers getting off the ground.
  await withRetry('MongoDB connect', () => mongoose.connect(uri, { maxPoolSize: MAX_POOL_SIZE }));
}

/**
 * Blocks until every registered model's indexes actually exist.
 *
 * Mongoose does build indexes on its own, but it does it in the
 * background when the model is compiled, and it tells nobody how it
 * went: the build is fire-and-forget, and a failure is emitted on an
 * 'index' event that nothing listens to. So a freshly started process
 * serves requests during the window before its unique indexes exist.
 *
 * That window is not academic. A unique index here is not tidiness, it
 * is the only thing enforcing a rule - one doorbell per deviceId, one
 * membership per (device, user), one share code in the world. During the
 * gap those rules simply do not hold, and the damage outlives it: two
 * devices provisioned under one deviceId stay that way, and afterwards
 * the index can never finish building.
 *
 * This is exactly the shape of bug the device-side notes warn about -
 * every check passes, because the missing guarantee is invisible until
 * something concurrent hits it. Found by two doorbells successfully
 * claiming the same deviceId in an end-to-end run.
 *
 * Model.init() resolves when that model's build is done and rejects if
 * it failed, so awaiting all of them turns a silent race into a startup
 * step that either succeeds or refuses to boot. Models register
 * themselves when their modules are imported, which ESM does before
 * main() runs, so by the time this is called the list is complete.
 */
export async function ensureIndexes() {
  const names = Object.keys(mongoose.models);

  // One model at a time, each with its own retry, rather than one
  // Promise.all over all of them: a failure then costs one model one
  // retry, where a batch would reject as a whole and retrying it would
  // re-roll every build together. (On Atlas M0, where one failed
  // handshake failed everything in flight, five batch attempts in a row
  // once failed that way.)
  //
  // These are no-op calls once the indexes exist, so serialising them
  // costs nothing worth measuring at start-up.
  for (const name of names) {
    // createIndexes(), not init(): init() memoises its promise, including
    // a rejected one, so retrying it would replay the same failure
    // forever instead of actually trying again.
    await withRetry(`Index build (${name})`, () => mongoose.models[name].createIndexes());
  }

  console.log(`Indexes ready (${names.length} models: ${names.join(', ')})`);
}
