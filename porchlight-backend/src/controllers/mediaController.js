import {
  mediaConfigured,
  mintMediaToken,
  publisherIdentity,
  isViewerIdentityOf
} from '../config/media.js';
import { User } from '../models/User.js';
import { Device } from '../models/Device.js';
import { takeFloor, releaseFloor, whoIsTalking } from '../services/media/talkFloor.js';
import { requestViewer } from '../signaling/index.js';
import { isOnline } from '../devicelink/send.js';
import { videoConfigured, viewerGrant, newClientId, isClientId } from '../config/video.js';
import { TooManyViewers } from '../services/media/viewerSessions.js';
import { sessions, usesKvs, channelOf } from '../services/media/calls.js';

/**
 * Live video and two-way talk.
 *
 * This server hands out the way in and decides who may speak. It carries
 * no media. Two ways in, chosen per doorbell (usesKvs) until LiveKit goes:
 *
 *   - KVS: the doorbell joins its own channel, AWS's storage session copies
 *     its picture out to up to three viewers, and this server signs each
 *     viewer's URL and joins it to the session (config/video.js,
 *     services/media/calls.js).
 *   - LiveKit: the Pi publishes one stream to LiveKit and LiveKit copies it
 *     out, with both ends connecting outward.
 */

function unavailable(res) {
  return res.status(503).json({ error: 'Live video is not configured on this server' });
}

/**
 * The doorbell's own two tokens, fetched with its credential. No user is
 * involved.
 *
 * Two endpoints rather than one with a `role` parameter, deliberately: a
 * parameter is a thing that can be passed wrong, and these two have
 * deliberately different rights. There is no path through the publisher
 * endpoint that mints a subscriber.
 */
/**
 * No presence check on either of these, and that is deliberate - leave it
 * that way.
 *
 * The media script has no connection to us and never did. A call can be
 * running, and reconnecting to LiveKit with a fresh token per attempt,
 * during a window where the doorbell's MQTT connection is down and
 * isOnline is false. A presence check here would turn a recoverable wobble
 * into a dead call.
 *
 * Which also makes these the only device-authenticated traffic during a
 * reconnect, so they are where a clock problem shows up first: every token
 * carries nbf = mint time, and a server clock a minute ahead of LiveKit's
 * makes every one of them not-yet-valid with every endpoint still
 * returning 200. See checkClockSkew in config/media.js.
 */
export async function getPublisherToken(req, res) {
  if (!mediaConfigured) return unavailable(res);
  return res.json(await mintMediaToken('publisher', { deviceId: req.hardware.deviceId }));
}

export async function getListenerToken(req, res) {
  if (!mediaConfigured) return unavailable(res);
  return res.json(await mintMediaToken('listener', { deviceId: req.hardware.deviceId }));
}

/**
 * A person's token to watch. Behind requireDeviceAccess, so membership
 * is already proven - this can only ever mint for a doorbell the caller
 * belongs to.
 *
 * That check plus a two-minute token is what makes "removing someone
 * revokes their access immediately" true: they cannot mint another, and
 * the one they hold dies on its own.
 */
export async function getViewerToken(req, res) {
  const { device } = req;
  if (!device.deviceId) {
    return res.status(409).json({ error: 'No hardware is provisioned for this doorbell yet' });
  }
  if (usesKvs(device)) return startKvsView(req, res);
  if (!mediaConfigured) return unavailable(res);

  const deviceKey = String(device._id);
  // The name rides in the token so everyone else on the call can see who
  // is watching without asking us: LiveKit hands it to every participant
  // with the join. A snapshot, which is fine for something that lives two
  // minutes and names a person to people who know them.
  const me = await User.findById(req.userId, { name: 1 }).lean();
  const grant = await mintMediaToken('viewer', {
    deviceId: device.deviceId,
    userId: req.userId,
    name: me?.name || 'Someone'
  });

  // Nudge the doorbell: stop recording, bring up the call. Done here
  // rather than relying on the browser's own socket, because asking for
  // a token *is* the intent to watch. The cue is one-way and the device
  // may already be in the room, so a failure to deliver it is reported,
  // not thrown.
  const online = isOnline(device);
  // Sent whether or not the doorbell is there: one that is away is held
  // the cue for thirty seconds, and gets it if it is back by then - see
  // devicelink/send.js. A doorbell whose bridge is mid-backoff is typically
  // back in a second or two, so the usual outcome is a call that starts on
  // its own and a viewer who never learns anything went wrong.
  await requestViewer(device, req.userId);

  return res.json({
    via: 'livekit',
    ...grant,
    // So the UI can say "your doorbell is offline" instead of showing a
    // black rectangle and letting the viewer conclude it is broken.
    deviceOnline: online,
    // What the viewer has to wait for, and the reason it is sent rather
    // than assembled in the browser.
    //
    // `deviceOnline: true` is not a promise that a call will start.
    // requestViewer reports whether IoT Core took the cue; it cannot
    // report whether anything read it, and between a doorbell losing power
    // and IoT Core noticing (keepalive, up to 45 seconds) the cue is
    // published to a doorbell that is not there. So the UI keys "live" on
    // this participant appearing or a video track arriving - never on the
    // token it already holds.
    publisherIdentity: publisherIdentity(device.deviceId),
    talkingUserId: whoIsTalking(deviceKey)
  });
}

/**
 * The KVS way in: a viewer session, and what its browser needs to connect -
 * a URL signed for two minutes under a client ID this server chose, and TURN
 * servers. Opening the session asks the doorbell for its call; joining the
 * viewer to it waits for the browser's `watching` and the doorbell's `live`
 * (services/media/calls.js).
 *
 * `clientId` in the body is the same viewer asking again for a fresh URL,
 * because AWS closed its socket to the channel. It must be one of the
 * caller's own sessions here; anything else is a new session.
 */
async function startKvsView(req, res) {
  const { device, userId } = req;
  const deviceKey = String(device._id);

  let channelArn;
  try {
    channelArn = await channelOf(device);
  } catch (err) {
    console.error(`KVS: no channel for ${device.deviceId}: ${err.name} ${err.message}`);
    return res.status(503).json({ error: 'Live video could not be set up for this doorbell. Try again in a moment.' });
  }

  const asked = req.body?.clientId;
  const again = isClientId(asked) && sessions.reissue(deviceKey, asked, userId);
  // Refused before anything is signed, so a full call costs AWS nothing.
  if (!again && sessions.count(deviceKey) >= sessions.MAX_VIEWERS) {
    return res.status(409).json({ error: new TooManyViewers().message, full: true });
  }

  const clientId = again ? asked : newClientId();
  let grant;
  try {
    grant = await viewerGrant(channelArn, clientId);
  } catch (err) {
    console.error(`KVS: could not sign a viewer in to ${device.deviceId}: ${err.name} ${err.message}`);
    // The channel the Device names is gone - deleted by hand, say. Forget
    // it, and the next attempt makes or finds the right one.
    if (err.name === 'ResourceNotFoundException') {
      await Device.updateOne({ _id: device._id }, { $set: { video: null } });
    }
    return res.status(503).json({ error: 'Live video could not be started. Try again in a moment.' });
  }

  if (!again) {
    const me = await User.findById(userId, { name: 1 }).lean();
    try {
      sessions.open(device, { channelArn, clientId, userId, name: me?.name || 'Someone' });
    } catch (err) {
      // Somebody else took the last place while this was being signed.
      if (err instanceof TooManyViewers) return res.status(409).json({ error: err.message, full: true });
      throw err;
    }
  }

  return res.json({
    via: 'kvs',
    clientId,
    ...grant,
    // As on LiveKit, `deviceOnline: true` promises nothing: the UI waits
    // for a picture, never for this.
    deviceOnline: isOnline(device),
    callLive: sessions.isLive(deviceKey),
    viewers: sessions.viewersOf(deviceKey),
    talkingUserId: whoIsTalking(deviceKey)
  });
}

/**
 * Which session is pressing the talk button, and whether it is on LiveKit -
 * or null if `identity` is none of this person's. The browser names its own
 * session because only it knows which of a person's screens is pressing.
 */
function talkSession(req) {
  const identity = req.body?.identity;
  const deviceKey = String(req.device._id);
  if (isClientId(identity) && sessions.belongsTo(deviceKey, identity, req.userId)) {
    return { identity, liveKit: false };
  }
  if (mediaConfigured && isViewerIdentityOf(identity, req.userId)) return { identity, liveKit: true };
  return null;
}

/**
 * Take the microphone. Push-to-talk, last press wins - whoever held it
 * loses it, with the revoke before the grant so two microphones are
 * never live at once.
 *
 * Permissions change on the session that is already up rather than
 * through a new token, so pressing the button does not cost a reconnect.
 *
 * A 200 here means the viewer really may publish now. If the grant did
 * not land this answers 502 and leaves the floor free, because the
 * browser treats success as permission to open the microphone.
 */
export async function takeTalk(req, res) {
  if (!mediaConfigured && !videoConfigured) return unavailable(res);
  const { device } = req;
  if (!device.deviceId) {
    return res.status(409).json({ error: 'No hardware is provisioned for this doorbell yet' });
  }

  // Which of this person's sessions is pressing the button. A browser from
  // before identities were per session sends none, and the honest fix for
  // that is a reload - as it is for a KVS session that has ended.
  const session = talkSession(req);
  if (!session) {
    return res.status(400).json({ error: 'Leave the live view and open it again to talk' });
  }

  let result;
  try {
    result = await takeFloor(String(device._id), device.deviceId, req.userId, session.identity, {
      liveKit: session.liveKit
    });
  } catch (err) {
    // Caught here rather than left to the central handler, which reports
    // every error as the same generic 500. The browser is about to try
    // to publish on the strength of this response, so it needs to be
    // told what went wrong - a talk button that fails silently is how
    // this went unnoticed in the first place.
    console.error(`Talk floor grant failed on ${device.deviceId}:`, err.message);
    return res.status(502).json({ error: err.message });
  }

  return res.json({ talkingUserId: result.userId, alreadyHeld: result.alreadyHeld });
}

export async function releaseTalk(req, res) {
  if (!mediaConfigured && !videoConfigured) return unavailable(res);

  const deviceKey = String(req.device._id);
  // Only the holder can release, so a stale release from someone who was
  // already cut off cannot silence whoever took the floor from them. A KVS
  // session that has already ended is still the caller's to name: its
  // floor went with it, and the release finds nothing.
  const asked = req.body?.identity;
  const identity =
    isViewerIdentityOf(asked, req.userId) || isClientId(asked) ? asked : null;
  const released = await releaseFloor(deviceKey, req.userId, identity);
  return res.json({ released, talkingUserId: whoIsTalking(deviceKey) });
}
