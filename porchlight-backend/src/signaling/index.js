import { WebSocketServer } from 'ws';
import { Device } from '../models/Device.js';
import { Membership } from '../models/Membership.js';
import { User } from '../models/User.js';
import { ingestEvent, REJECTED } from '../services/events/ingestEvent.js';
import {
  eventBus,
  EVENT_INGESTED,
  CLIP_STORED,
  EVENT_SAVED
} from '../services/events/eventBus.js';
import { authenticate } from './authenticate.js';
import {
  talkFloorBus,
  TALK_FLOOR_CHANGED,
  whoIsTalking,
  releaseIfHeld,
  releaseWhoeverHolds
} from '../services/media/talkFloor.js';
import {
  recordingFloorBus,
  RECORDING_FLOOR_CHANGED,
  whoIsRecording,
  releaseRecordingIfHeld
} from '../services/media/recordingFloor.js';
import { handleUpdateStatus } from '../services/updates/index.js';
import { relayNetworks, relayStatus } from '../services/wifi.js';
import { handleFacesStatus, visitorNames } from '../services/faces.js';
import { toDevice, isOnline } from '../devicelink/send.js';
import { isClientId } from '../config/video.js';
import {
  sessions,
  usesKvs,
  channelOf,
  callsBus,
  VIEWERS_CHANGED,
  CALL_LIVE_CHANGED
} from '../services/media/calls.js';
import * as registry from './registry.js';
import {
  HARDWARE_ROLES,
  ROLE_BROWSER,
  CLOSE_UNAUTHORIZED,
  CLOSE_NO_HELLO,
  CLOSE_TRY_LATER,
  CLOSE_WRONG_WAY
} from './registry.js';

/**
 * The signaling socket: the app's live line to this server.
 *
 * It carries new events, clips, presence, the Wi-Fi signal and who is
 * watching, talking or recording out to anyone with a doorbell open, and a
 * KVS viewer's `watching` and `leave` in (services/media/calls.js). It does
 * not carry media, nor the call's own signaling: that goes between the
 * browser and AWS (or LiveKit), and this server is never in that path.
 *
 * Browsers only. The doorbells connect through AWS IoT Core: what they say
 * arrives through devicelink/inbox.js and is decided on by routeDeviceFrame
 * below, and what is said to them leaves through devicelink/send.js.
 */

// A socket that connects and says nothing is either broken or probing.
const HELLO_TIMEOUT_MS = 10_000;
const MAX_FRAME_BYTES = 64 * 1024;

// A phone that loses its network does not close its socket - the TCP
// connection simply stops answering, and without this it would be counted
// as watching, and pushed to, indefinitely. Ping/pong is what clears it.
const HEARTBEAT_INTERVAL_MS = 30_000;

/**
 * How many pings may go unanswered before the socket is terminated.
 *
 * Two, not one: a phone on a poor connection can answer one late, and a
 * false terminate costs a reconnect and a fresh hello. Counting to two
 * costs at most thirty extra seconds of pushing to a browser that has gone.
 */
const MISSED_PINGS_BEFORE_TERMINATE = 2;

// Identifies one viewer to the device, per the viewer-requested frame in
// docs/server-brief.md. Process-local and never persisted - it names a
// connection, not a person.
let nextPeerId = 1;

function send(socket, payload) {
  if (socket.readyState !== socket.OPEN) return false;
  try {
    socket.send(JSON.stringify(payload));
    return true;
  } catch (err) {
    // A socket that died between the readyState check and the write.
    // Nothing useful to do, and the close handler will clean up.
    return false;
  }
}

/**
 * One frame to every browser with this doorbell open. For news from the
 * Python server (signaling/news.js); everything here sends its own.
 */
export function tellBrowsers(deviceKey, payload) {
  for (const socket of registry.browserSockets(deviceKey)) send(socket, payload);
}

function broadcastPresence(deviceKey, connected) {
  for (const socket of registry.browserSockets(deviceKey)) {
    send(socket, { type: 'presence', connected });
  }
}

/**
 * What follows a doorbell coming online: IoT Core's connect event
 * (devicelink/presence.js).
 *
 * The old signal reading goes first. A new connection reports its own
 * straight after, and the old one's must not stand in its way: a reconnect
 * that replaced its predecessor may not have had its disconnect applied,
 * and its first report would land inside LINK_MIN_INTERVAL_MS of the last.
 */
export function deviceConnected(deviceKey) {
  links.delete(deviceKey);
  broadcastPresence(deviceKey, true);
}

/** And going offline - IoT Core's disconnect event. */
export function deviceDisconnected(deviceKey) {
  broadcastPresence(deviceKey, false);
  // A signal strength for a doorbell that is not there would be a claim
  // about a connection that no longer exists.
  links.delete(deviceKey);

  // The call is over from the doorbell's side whether or not the viewers
  // know yet - webrtc-video.py exits when the room empties or when it
  // cannot rejoin, and the daemon learns that from a pidfd, not from us.
  // So the floor goes with it. Without this a device dropping mid-call
  // left the microphone held by whoever had it, through the whole
  // reconnect and long after there was anybody to talk to.
  releaseWhoeverHolds(deviceKey);
}

/**
 * How strong the doorbell's Wi-Fi is, as it last reported.
 *
 * In memory, because it describes a connection rather than a doorbell: it
 * means nothing once the doorbell has disconnected, and is reported again
 * soon after it connects. Nothing reads it after the fact, so there is
 * nothing to persist.
 *
 * `rssi` is dBm, or null for a doorbell that is not on Wi-Fi at all -
 * a cable, or an interface the kernel does not report on.
 */
const links = new Map(); // deviceKey -> { rssi, at }

// The bridge sends on a change of a few dB, at most every half minute.
// Anything faster than this is not a doorbell reporting its signal, and
// each frame fans out to every browser watching.
const LINK_MIN_INTERVAL_MS = 5_000;

function handleLink({ deviceKey }, frame) {
  const rssi = frame.rssi;
  if (rssi !== null && !(Number.isFinite(rssi) && rssi >= -120 && rssi <= 0)) return;
  // The network's name, from bridges that send it. At most 32 bytes in
  // 802.11; anything else is not a network name.
  const ssid =
    typeof frame.ssid === 'string' && frame.ssid && Buffer.byteLength(frame.ssid) <= 32
      ? frame.ssid
      : null;

  const now = Date.now();
  const last = links.get(deviceKey);
  if (last && now - last.at < LINK_MIN_INTERVAL_MS) return;

  const value = rssi === null ? null : Math.round(rssi);
  links.set(deviceKey, { rssi: value, ssid, at: now });
  for (const browser of registry.browserSockets(deviceKey)) {
    send(browser, { type: 'link', rssi: value, ssid });
  }
}

/**
 * Tells the doorbell somebody wants to watch: stop recording and bring
 * up the call. Exported because the live-view endpoint is the natural
 * place to trigger it - a viewer who has asked for a token is a viewer
 * who is about to join, whether or not their browser socket is up.
 *
 * Sent even to a doorbell that is offline: IoT Core holds the cue in its
 * session for thirty seconds, so one that is back by then still gets it -
 * see devicelink/send.js. A doorbell mid-reconnect is typically back in a
 * second or two, and the viewer never learns anything went wrong.
 */
export async function requestViewer(device, peer) {
  const { sent } = await toDevice(device, { type: 'viewer-requested', peer });
  return sent;
}

/**
 * Tells hardware whose Device record has been deleted.
 *
 * The one refusal in this system that is genuinely permanent. Without it
 * the doorbell stays connected to IoT Core and goes on believing it is
 * fine: no fault LED, nothing in any log at the house. `removed` is held
 * in its session, so one that is away gets it when it is back, and its
 * bridge turns it into the fault pattern. Its certificate is still good
 * until the provisioning side retires it; anything it says meanwhile is
 * dropped by the inbox, which finds no doorbell by that name.
 */
export async function disconnectHardware(device, reason = 'Device removed') {
  await toDevice(device, { type: 'removed', reason });
  links.delete(String(device._id));
}

/**
 * Someone removed from a doorbell: their sockets on it close, and their
 * viewer sessions end, now. 4002, the code a browser does not reconnect on -
 * its next hello would be refused anyway. A KVS picture they already have
 * is AWS's, not ours to cut; it goes when the call does, or when they leave.
 */
export function disconnectMember(deviceKey, userId) {
  sessions.endSessionsOf(deviceKey, userId);
  for (const socket of registry.browserSockets(deviceKey)) {
    if (String(socket.ctx?.userId) === String(userId)) socket.close(CLOSE_UNAUTHORIZED, 'Removed from this doorbell');
  }
}

/**
 * Closes every socket a person has open, for "sign out everywhere".
 *
 * 4002 because it is the truth - the token that socket was opened with no
 * longer verifies - and because it is the code a browser does not
 * reconnect on. Anything retryable would have it reconnect straight into
 * a refusal.
 */
export function disconnectUser(userId, reason = 'Signed out') {
  for (const socket of registry.browserSocketsOfUser(userId)) {
    socket.close(CLOSE_UNAUTHORIZED, reason);
  }
}

export function attachSignaling(server) {
  // maxPayload because the default is 100 MiB, and a socket may send
  // before it has said who it is: without a cap, anyone on the internet
  // could hand this process a 100 MiB frame to buffer and JSON.parse,
  // repeatedly, inside the hello window. The largest real frame is a
  // hello carrying a JWT, around a kilobyte - there is no SDP on this
  // socket - so 64 KiB is generous. ws closes an oversized sender with
  // 1009.
  const wss = new WebSocketServer({ server, path: '/signal', maxPayload: MAX_FRAME_BYTES });

  wss.on('connection', (socket) => {
    socket.ctx = null;
    socket.missedPings = 0;
    socket.on('pong', () => {
      socket.missedPings = 0;
    });

    const helloTimer = setTimeout(() => {
      if (!socket.ctx) socket.close(CLOSE_NO_HELLO, 'No hello');
    }, HELLO_TIMEOUT_MS);

    socket.on('message', async (raw) => {
      let frame;
      try {
        frame = JSON.parse(raw.toString());
      } catch (err) {
        return; // Not JSON. Nothing to answer and nothing to say.
      }
      if (!frame || typeof frame.type !== 'string') return;

      if (!socket.ctx) {
        if (frame.type !== 'hello') return;
        clearTimeout(helloTimer);
        await handleHello(socket, frame);
        return;
      }

      await routeFrame(socket, frame);
    });

    socket.on('close', () => {
      clearTimeout(helloTimer);
      handleClose(socket);
    });

    // Without a listener, an ECONNRESET on a socket is an unhandled
    // 'error' event, which in Node takes the process down with it.
    socket.on('error', (err) => {
      console.error('Signaling socket error:', err.message);
    });
  });

  const heartbeat = setInterval(() => {
    for (const socket of wss.clients) {
      if (socket.missedPings >= MISSED_PINGS_BEFORE_TERMINATE) {
        // terminate, not close: a peer that has stopped answering pings
        // will not complete a closing handshake either.
        socket.terminate();
        continue;
      }
      // Counted up before the ping, not reset by it. A pong clears this
      // back to zero, so the count is "pings sent since the last answer"
      // - which is the thing being tolerated.
      socket.missedPings++;
      socket.ping();
    }
  }, HEARTBEAT_INTERVAL_MS);

  // Node keeps the process alive for a pending timer, so an interval that
  // runs forever would stop the server from ever shutting down cleanly.
  heartbeat.unref();
  wss.on('close', () => clearInterval(heartbeat));

  // An event to everyone watching its doorbell, with the visitor's name when
  // the doorbell recognised someone - as the activity list has it. The name
  // is a query, so the frame goes out after it, but it always goes out: a
  // name is a nicety, and the row is the news.
  function pushEvent(device, event, type) {
    const json = event.toJSON();
    visitorNames(device._id, [json])
      .then(([name]) => {
        if (name) json.visitor = name;
      })
      .catch((err) => console.error(`Visitor name for a ${type} push failed:`, err.message))
      .finally(() => {
        for (const socket of registry.browserSockets(String(device._id))) send(socket, { type, event: json });
      });
  }

  eventBus.on(EVENT_INGESTED, ({ device, event }) => {
    // This runs inside ingestEvent's call stack, so a throw here would
    // fail the ingest that succeeded - and an alert that was stored but
    // unacknowledged gets sent again forever. Push is strictly
    // best-effort; storing was the job that mattered.
    try {
      pushEvent(device, event, 'event');
    } catch (err) {
      console.error('Live event push failed:', err.message);
    }
  });

  // A clip landing for an alert already on someone's screen. Keyed by the
  // device's eventId, which is what the activity list matches clips on.
  eventBus.on(CLIP_STORED, ({ device, eventId, clip }) => {
    try {
      const payload = { type: 'clip', eventId, clip };
      for (const socket of registry.browserSockets(String(device._id))) send(socket, payload);
    } catch (err) {
      console.error('Clip-ready push failed:', err.message);
    }
  });

  // A row saved or unsaved, so everyone else's Activity shows it - and
  // shows its "deleted in two days" going away - without a reload.
  eventBus.on(EVENT_SAVED, ({ device, event }) => {
    try {
      pushEvent(device, event, 'event-saved');
    } catch (err) {
      console.error('Save push failed:', err.message);
    }
  });

  // Who holds the microphone, pushed to everyone watching so the UI can
  // show it rather than each viewer guessing from whether they hear
  // themselves.
  talkFloorBus.on(TALK_FLOOR_CHANGED, ({ deviceKey, userId }) => {
    try {
      const payload = { type: 'talk-floor', userId };
      for (const socket of registry.browserSockets(deviceKey)) send(socket, payload);
    } catch (err) {
      console.error('Talk floor broadcast failed:', err.message);
    }
  });

  // Who is watching through KVS, once each - the names LiveKit's room used
  // to hand every participant. And whether the doorbell's call is up, so a
  // waiting screen can say which part it is waiting for.
  callsBus.on(VIEWERS_CHANGED, ({ deviceKey, viewers }) => {
    for (const socket of registry.browserSockets(deviceKey)) send(socket, { type: 'viewers', viewers });
  });
  callsBus.on(CALL_LIVE_CHANGED, ({ deviceKey, live }) => {
    for (const socket of registry.browserSockets(deviceKey)) send(socket, { type: 'call-live', live });
  });

  // Who is recording - pushed so everyone else's Rec button says so, and
  // frees up the moment they stop.
  recordingFloorBus.on(RECORDING_FLOOR_CHANGED, ({ deviceKey, recorder }) => {
    try {
      const payload = { type: 'record-floor', recorder };
      for (const socket of registry.browserSockets(deviceKey)) send(socket, payload);
    } catch (err) {
      console.error('Recording floor broadcast failed:', err.message);
    }
  });

  console.log('Signaling attached at /signal');
  return wss;
}

async function handleHello(socket, frame) {
  // A doorbell from before IoT Core, still saying hello here. Refused before
  // anything is looked up, and with CLOSE_WRONG_WAY rather than 4002: its
  // credential is fine, only the way in has moved, and 4002 would stop it
  // for good with its fault pattern lit.
  if (HARDWARE_ROLES.includes(frame.role)) {
    send(socket, { type: 'hello-error', error: 'Doorbells connect through AWS IoT Core' });
    socket.close(CLOSE_WRONG_WAY, 'Doorbells connect through AWS IoT Core');
    return;
  }

  let result;
  try {
    result =
      frame.role === ROLE_BROWSER ? await authenticate(frame) : { error: `Unknown role "${frame.role}"` };
  } catch (err) {
    // A database blip is not a rejection, and answering as if it were
    // would tell the app its token is bad. 1013 "try again later" says the
    // opposite of CLOSE_UNAUTHORIZED, which is exactly the distinction that
    // matters: the app reconnects on one and not on the other.
    console.error('Signaling authentication failed transiently:', err.message);
    socket.close(CLOSE_TRY_LATER, 'Try again later');
    return;
  }

  if (result.error) {
    send(socket, { type: 'hello-error', error: result.error });
    // authenticate() marks a refusal `retryable` when waiting could fix
    // it, and that becomes 1013 - so that the first temporary refusal is a
    // decision somebody makes rather than a default they inherit.
    socket.close(
      result.retryable ? CLOSE_TRY_LATER : CLOSE_UNAUTHORIZED,
      result.retryable ? 'Try again later' : 'Unauthorized'
    );
    return;
  }

  const { device, userId } = result;
  const deviceKey = String(device._id);

  socket.ctx = { device, deviceKey, userId, peerId: nextPeerId++ };
  registry.add(deviceKey, socket);

  send(socket, {
    type: 'hello-ok',
    role: ROLE_BROWSER,
    deviceId: device.deviceId || null,
    device: deviceKey,
    peer: socket.ctx.peerId,
    // So the app renders the right state immediately instead of assuming
    // offline until the next transition. `device` is fresh - it was read
    // to authenticate this socket a moment ago.
    connected: isOnline(device),
    // Who is recording, for the same reason: a viewer arriving mid-recording
    // should see the button taken, not find out by pressing it. Who is
    // talking and how good the doorbell's Wi-Fi is, likewise, so neither
    // waits for its next change to be shown.
    recorder: whoIsRecording(deviceKey),
    talker: whoIsTalking(deviceKey),
    viewers: sessions.viewersOf(deviceKey),
    callLive: sessions.isLive(deviceKey),
    rssi: links.get(deviceKey)?.rssi ?? null,
    ssid: links.get(deviceKey)?.ssid ?? null
  });
}

async function routeFrame(socket, frame) {
  if (frame.type === 'watching') return handleWatching(socket, frame);
  if (frame.type === 'leave') return handleLeave(socket, frame);
  if (frame.type === 'watch') return handleWatch(socket);
  if (frame.type === 'ping') return void send(socket, { type: 'pong' });
  // Nothing else: a browser has no business inventing doorbell presses.
}

// How often one socket may ask to open again a session this process does
// not know. Each costs lookups, and a browser renewing a session that ended
// asks once and is told so.
const ADOPT_EVERY_MS = 5_000;

/**
 * A KVS viewer's `watching { clientId, connected }`: its socket to the
 * channel is open, and whether it has a picture. Sent every few seconds
 * until it does, then every thirty. See viewerSessions.renew.
 *
 * A session this process does not know - it restarted since - is opened
 * again under the same client ID, if the person is still a member, the
 * doorbell is still on KVS, and there is room. Otherwise the browser is told
 * `watch-ended`, and stops.
 */
async function handleWatching(socket, frame) {
  const { deviceKey, userId } = socket.ctx;
  const { clientId } = frame;
  if (!isClientId(clientId)) return;
  const connected = frame.connected === true;
  if (sessions.renew(deviceKey, clientId, userId, socket, { connected })) return;

  const now = Date.now();
  if (socket.lastAdoptAt && now - socket.lastAdoptAt < ADOPT_EVERY_MS) return;
  socket.lastAdoptAt = now;

  let adopted = false;
  try {
    const [device, member] = await Promise.all([
      Device.findById(deviceKey),
      Membership.exists({ device: deviceKey, user: userId })
    ]);
    if (device && member && usesKvs(device)) {
      const channelArn = await channelOf(device);
      const me = await User.findById(userId, { name: 1 }).lean();
      adopted = sessions.renew(deviceKey, clientId, userId, socket, {
        connected,
        device,
        channelArn,
        name: me?.name
      });
    }
  } catch (err) {
    console.error(`Could not take back a viewer session on ${deviceKey}:`, err.message);
    return; // ours, and it may pass: the next renewal asks again
  }
  if (!adopted) send(socket, { type: 'watch-ended', clientId });
}

function handleLeave(socket, frame) {
  const { deviceKey, userId } = socket.ctx;
  if (isClientId(frame.clientId)) sessions.leave(deviceKey, frame.clientId, userId);
}

/**
 * What a doorbell's message means. It arrives through the inbox
 * (devicelink/inbox.js); `from` is the doorbell as
 * { device, deviceKey, receivedAt }, where receivedAt is when it said it -
 * a message can be handled some time after.
 *
 * Throws when the failure is ours and may pass, and the inbox leaves the
 * message to be tried again. Unknown types are ignored, not answered.
 *
 * Not the hello: the inbox handles that itself (onDeviceHello,
 * onFacesHello), because the certificate already said who it is.
 */
export async function routeDeviceFrame(from, frame) {
  switch (frame.type) {
    case 'event':
      return handleEvent(from, frame);
    case 'link':
      // The daemon's bridge, which is the process on the network.
      return handleLink(from, frame);
    case 'wifi-networks':
      return relayNetworks(from.device, frame);
    case 'wifi-status':
      return relayStatus(from.device, frame);
    case 'update-status':
      return handleUpdateStatus(from.device, frame, from.receivedAt);
    case 'faces-status':
      return handleFacesStatus(from.device, frame);
    case 'call-status':
      return handleCallStatus(from, frame);
    default:
      return;
  }
}

const CALL_STATES = new Set(['live', 'down', 'ended']);

/**
 * The doorbell's KVS call: `live` with the id of its storage session, `down`
 * while it rejoins, `ended` when the call process has exited. It says `live`
 * again in answer to every `viewer-requested` while it is, which is what
 * lets a restarted server find out without waiting for a change.
 */
function handleCallStatus({ deviceKey }, frame) {
  if (!CALL_STATES.has(frame.state)) return;
  const session = typeof frame.session === 'string' && frame.session.length <= 64 ? frame.session : null;
  sessions.doorbellStatus(deviceKey, { state: frame.state, session });
}

/**
 * RULE 3, and the single most consequential behaviour in this file: if
 * storing the alert fails, this throws and nothing is sent. Not an ack,
 * not an error frame, not a close. An unacknowledged alert is one the
 * device keeps retrying, which is exactly what should happen when the
 * failure was ours and temporary. Answering `ok: false` there would make
 * the doorbell discard a real visitor permanently because our database
 * hiccuped.
 */
async function handleEvent({ device }, frame) {
  const { eventId, kind, at, meta } = frame;

  const result = await ingestEvent({ device, eventId, kind, at, meta });

  if (result.outcome === REJECTED) {
    // Permanent, and the device is meant to drop it. Only reached for
    // things that will still be wrong next time - an unknown kind, an
    // unparseable timestamp.
    await toDevice(device, { type: 'event-ack', eventId, kind, ok: false, error: result.reason });
    return;
  }

  // Acknowledges the kind that was *sent*, not the kind now stored. The
  // device dedupes its own outbox by (eventId, kind), so a motion
  // acknowledged as "ring" because a later press upgraded the record
  // would leave the motion looking unsent forever.
  //
  // An ack that cannot be delivered needs nothing more: the doorbell sends
  // the alert again, it is stored as the duplicate it is, and acknowledged
  // again.
  await toDevice(device, { type: 'event-ack', eventId, kind, ok: true });
}

async function handleWatch(socket) {
  const { deviceKey, peerId } = socket.ctx;

  // Read fresh: the Device on this browser's socket is from when it
  // connected, and the doorbell may have come and gone since.
  const device = await Device.findById(deviceKey);
  if (!device) return;

  // LiveKit's cue. On a KVS doorbell it would start the LiveKit script for
  // a viewer who is not on LiveKit; no current app sends `watch` at all.
  if (usesKvs(device)) {
    send(socket, { type: 'watch-error', error: 'Open the live view again' });
    return;
  }

  // Sent either way - a doorbell that is back within thirty seconds still
  // gets it, and the call starts without the button being pressed again.
  await requestViewer(device, peerId);

  if (!isOnline(device)) {
    // The honest answer: not connected *right now*.
    send(socket, { type: 'watch-error', error: 'That doorbell is not connected right now' });
    return;
  }

  // The device stops any recording first, then hands the call to the
  // media script. Deliberately not an offer: with LiveKit there is no SDP
  // on this socket in either direction, and the cue stays a cue.
  send(socket, { type: 'watch-requested', peer: peerId });
}

function handleClose(socket) {
  const ctx = socket.ctx;
  if (!ctx) return;

  const { deviceKey, userId } = ctx;
  const removed = registry.remove(deviceKey, socket);
  // Its KVS sessions get a short grace rather than ending: this socket
  // coming back must not cost a picture that never depended on it.
  sessions.socketClosed(socket);

  // A viewer whose socket drops has stopped talking whether they said so
  // or not - closing the tab mid-sentence is the ordinary way a turn
  // ends. Without this the floor would sit held until someone else
  // pressed the button.
  if (removed) {
    // Unless they are still here on another screen. Closing the laptop
    // they were not talking on must not cut off the phone they are
    // talking on; and if it was the phone that closed, nothing is lost by
    // waiting - the floor expires on its own, and the next press takes it
    // from whoever holds it anyway.
    const stillHere = registry
      .browserSockets(deviceKey)
      .some((other) => String(other.ctx?.userId) === String(userId));
    if (!stillHere) releaseIfHeld(deviceKey, userId);
    // The same for a recording: a closed tab has stopped recording.
    releaseRecordingIfHeld(deviceKey, userId && String(userId));
  }
}
