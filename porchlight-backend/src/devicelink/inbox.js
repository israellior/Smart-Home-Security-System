import { setTimeout as sleep } from 'node:timers/promises';
import mongoose from 'mongoose';
import {
  ReceiveMessageCommand,
  DeleteMessageBatchCommand,
  ChangeMessageVisibilityCommand
} from '@aws-sdk/client-sqs';
import { sqs, inboxUrl } from '../config/deviceLink.js';
import { Device } from '../models/Device.js';
import { routeDeviceFrame } from '../signaling/index.js';
import { onDeviceHello } from '../services/updates/index.js';
import { onFacesHello } from '../services/faces.js';
import { applyPresence } from './presence.js';

/**
 * The inbox: everything the doorbells on IoT Core say, read from SQS.
 *
 * IoT Core's rules put each message there in an envelope it writes itself
 * (infra/terraform/iot.tf):
 *
 *   { topic, receivedAt, clientId?, payload: <what arrived, base64> }
 *
 * Who sent it comes from `topic` alone. The device policy only lets a
 * doorbell publish under its own name, and the doorbell's own JSON is sealed
 * in `payload`, so nothing it writes can stand in for a field IoT Core wrote.
 *
 * Delivery is at least once. A message is deleted once it has been handled,
 * and one that was not comes back after the queue's visibility timeout - so
 * every handler here has to be safe to run twice, which they already were:
 * the doorbell resends an alert nobody acknowledged, whichever transport.
 *
 * Every process reads the same queue, and SQS hands each message to one of
 * them. Nothing here needs to know how many there are.
 */

const MAX_MESSAGES = 10;
const WAIT_SECONDS = 20;

// What a doorbell may say, by the type its topic names. The topic decides
// the type, not the payload's own `type`.
const UP_TYPES = new Set([
  'hello',
  'event',
  'link',
  'wifi-networks',
  'wifi-status',
  'update-status',
  'faces-status',
  'call-status'
]);

// Readings that mean nothing once old: a signal strength, the networks in
// range, how a join is going, whether a call is up. Passed on fresh or not
// at all - a message can sit in the queue while the server restarts.
const PERISHABLE = new Set(['link', 'wifi-networks', 'wifi-status', 'call-status']);
const PERISHABLE_MS = 60_000;

// A doorbell that drops and is back within a few seconds should not be
// shown offline in between - or have the microphone taken off whoever was
// talking. A disconnect younger than this is put back for the rest of it,
// by which time the reconnect, if there is one, has usually landed and made
// it stale. What AWS recommends for these events.
const SETTLE_MS = 5_000;

const UP_TOPIC = /^porchlight\/([^/]+)\/up\/([^/]+)$/;
const PRESENCE_TOPIC = /^\$aws\/events\/presence\/(connected|disconnected)\/([^/]+)$/;

// What became of one message.
const DONE = 'done'; // handled: delete it
const DROP = 'drop'; // nothing to do with it, now or ever: delete it
const RETRY = 'retry'; // failed in a way that may pass: keep it, and pause
const KEEP = 'keep'; // not yet, or not ours to delete: leave it be

let running = false;
let stopping = null; // aborts the long poll and the pauses on shutdown
let finished = null; // the loop's promise

export function startDeviceInbox() {
  if (!sqs || running) return;
  running = true;
  stopping = new AbortController();
  // Named, because the one way this goes wrong unseen is a development
  // machine reading production's queue - see .env.example.
  console.log(`Device inbox: reading ${inboxUrl.split('/').pop()}`);
  finished = loop().catch((err) => console.error('Device inbox stopped:', err));
}

/**
 * Stops taking messages and waits for the ones in hand to finish. Whatever
 * does not finish in time is simply not deleted, and comes back for the
 * next process to read.
 */
export async function stopDeviceInbox() {
  if (!running) return;
  running = false;
  stopping.abort();
  await finished;
}

/** Sleeps, but wakes for shutdown. */
async function rest(ms) {
  try {
    await sleep(ms, undefined, { signal: stopping.signal });
  } catch {
    // Aborted: the loop sees `running` is false.
  }
}

async function loop() {
  let receiveBackoff = 0;
  let paused = false;

  while (running) {
    if (paused) {
      await untilDatabaseAnswers();
      paused = false;
      continue;
    }

    let messages;
    try {
      const res = await sqs.send(
        new ReceiveMessageCommand({
          QueueUrl: inboxUrl,
          MaxNumberOfMessages: MAX_MESSAGES,
          WaitTimeSeconds: WAIT_SECONDS
        }),
        { abortSignal: stopping.signal }
      );
      messages = res.Messages ?? [];
      receiveBackoff = 0;
    } catch (err) {
      if (!running) break;
      // SQS itself: unreachable, throttling, credentials gone. Nothing has
      // been taken, so there is nothing to put back - wait and ask again.
      receiveBackoff = Math.min(receiveBackoff ? receiveBackoff * 2 : 1000, 60_000);
      console.error(`Device inbox: receive failed (${err.name}), again in ${receiveBackoff / 1000}s: ${err.message}`);
      await rest(receiveBackoff);
      continue;
    }
    if (messages.length === 0) continue;

    // In parallel: the queue has no order to keep, and every handler copes
    // with what arrives out of it.
    const outcomes = await Promise.all(messages.map(handle));
    await remove(messages.filter((_, i) => outcomes[i] === DONE || outcomes[i] === DROP));

    // A failure that may pass is almost always the database. Taking more
    // mail while it is down would spend every message's few deliveries
    // and send them all to the dead-letter queue, through no fault of
    // their own - so stop until it answers, and let them wait in the queue,
    // which keeps them for days.
    if (outcomes.includes(RETRY)) paused = true;
  }
}

// Said every time, both ways. A ping can hang until the database is back
// rather than fail - the driver waits for a server to appear - so "only
// when a ping fails" would leave a whole outage out of the logs.
async function untilDatabaseAnswers() {
  const since = Date.now();
  console.warn('Device inbox: paused until the database answers');
  let delay = 1000;
  while (running) {
    try {
      await mongoose.connection.db.admin().ping();
      console.log(`Device inbox: the database answers again - reading (paused ${Math.round((Date.now() - since) / 1000)}s)`);
      return;
    } catch {
      await rest(delay);
      delay = Math.min(delay * 2, 30_000);
    }
  }
}

async function remove(messages) {
  if (messages.length === 0) return;
  try {
    const res = await sqs.send(
      new DeleteMessageBatchCommand({
        QueueUrl: inboxUrl,
        Entries: messages.map((m, i) => ({ Id: String(i), ReceiptHandle: m.ReceiptHandle }))
      })
    );
    for (const failure of res.Failed ?? []) {
      console.error(`Device inbox: could not delete a message (${failure.Code}); it will be handled again`);
    }
  } catch (err) {
    // They come back and are handled twice, which every handler allows for.
    console.error(`Device inbox: delete failed (${err.name}); ${messages.length} message(s) will be handled again`);
  }
}

function drop(reason) {
  console.warn(`Device inbox: dropped - ${reason}`);
  return DROP;
}

/** One message to its outcome. Never throws. */
async function handle(message) {
  let envelope;
  let payload;
  try {
    envelope = JSON.parse(message.Body);
    if (
      typeof envelope?.topic !== 'string' ||
      typeof envelope.payload !== 'string' ||
      !Number.isFinite(envelope.receivedAt)
    ) {
      throw new Error('not an envelope');
    }
    payload = Buffer.from(envelope.payload, 'base64').toString('utf8');
  } catch (err) {
    // Only our own rule writes these, so this is our bug, not a doorbell's.
    // Left alone, it goes to the dead-letter queue after a few deliveries -
    // kept as the evidence, where a delete would destroy it.
    console.error(`Device inbox: unreadable envelope, leaving it for the dead-letter queue: ${err.message}`);
    return KEEP;
  }

  try {
    let match = UP_TOPIC.exec(envelope.topic);
    if (match) return await fromDoorbell(match[1], match[2], envelope, payload);
    match = PRESENCE_TOPIC.exec(envelope.topic);
    if (match) return await presence(match[1] === 'connected', match[2], payload, message);
    return drop(`no route for ${envelope.topic}`);
  } catch (err) {
    console.error(`Device inbox: ${envelope.topic} failed, will try again: ${err.message}`);
    return RETRY;
  }
}

function parseObject(text) {
  try {
    const value = JSON.parse(text);
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

async function fromDoorbell(slug, type, envelope, payload) {
  if (!UP_TYPES.has(type)) return drop(`${slug} sent an unknown type "${type}"`);
  // The policy already makes this impossible. Checked anyway: it is the
  // line between "a doorbell said" and "something said it was a doorbell".
  if (envelope.clientId !== slug) return drop(`${envelope.topic} published by client "${envelope.clientId}"`);

  const frame = parseObject(payload);
  if (!frame) return drop(`${slug}/${type} is not a JSON object`);
  frame.type = type;

  const receivedAt = new Date(envelope.receivedAt);
  const age = Date.now() - receivedAt.getTime();
  if (PERISHABLE.has(type) && age > PERISHABLE_MS) {
    return drop(`${slug}/${type} is ${Math.round(age / 1000)}s old`);
  }

  // One indexed lookup per message, and no cache: the handlers decide
  // things from this document - its faces revision, its update - and a
  // stale copy would decide them wrong.
  const device = await Device.findOne({ deviceId: slug });
  if (!device) return drop(`no doorbell "${slug}"`);

  if (type === 'hello') {
    // What it runs and which list of people it has. Not presence - its
    // connect event says that - and not a replayed viewer cue: IoT Core
    // held that for it, and drops it after thirty seconds on its own.
    const current = await onDeviceHello(device, frame, receivedAt);
    // An older hello than one already recorded says nothing new.
    if (current) await onFacesHello(device, frame, receivedAt);
    return DONE;
  }

  await routeDeviceFrame({ device, deviceKey: String(device._id), receivedAt }, frame);
  return DONE;
}

async function presence(connected, clientId, payload, message) {
  const event = parseObject(payload);
  if (!event || !Number.isInteger(event.versionNumber) || !Number.isFinite(event.timestamp)) {
    return drop(`a presence event for "${clientId}" without a version or time`);
  }

  if (!connected) {
    const wait = SETTLE_MS - (Date.now() - event.timestamp);
    if (wait > 0) {
      await sqs.send(
        new ChangeMessageVisibilityCommand({
          QueueUrl: inboxUrl,
          ReceiptHandle: message.ReceiptHandle,
          VisibilityTimeout: Math.ceil(wait / 1000)
        })
      );
      return KEEP;
    }
  }

  // The console's test client and anything else that is not a doorbell
  // connect too; their events are nobody's business here.
  const device = await Device.findOne({ deviceId: clientId });
  if (!device) return drop(`presence for "${clientId}", which is not a doorbell`);

  const outcome = await applyPresence(device, {
    connected,
    version: event.versionNumber,
    at: new Date(event.timestamp)
  });
  if (outcome === 'connected' || outcome === 'disconnected') {
    const why = event.disconnectReason ? ` (${event.disconnectReason})` : '';
    console.log(`Presence: ${clientId} ${outcome}${why}`);
  }
  return DONE;
}
