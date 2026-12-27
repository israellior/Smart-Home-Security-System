import { User } from '../models/User.js';
import { Device } from '../models/Device.js';
import { takeFloor, releaseFloor, whoIsTalking } from '../services/media/talkFloor.js';
import { isOnline } from '../devicelink/send.js';
import { videoConfigured, viewerGrant, newClientId, isClientId } from '../config/video.js';
import { TooManyViewers } from '../services/media/viewerSessions.js';
import { sessions, canCall, channelOf } from '../services/media/calls.js';

/**
 * Live video and two-way talk, through KVS WebRTC.
 *
 * This server hands out the way in and decides who may speak. It carries
 * no media: the doorbell joins its own channel, AWS's storage session
 * copies its picture out to up to three viewers, and this server signs
 * each viewer's URL and joins it to the session (config/video.js,
 * services/media/calls.js).
 */

function unavailable(res) {
  return res.status(503).json({ error: 'Live video is not configured on this server' });
}

/**
 * The way in to a doorbell's call: a viewer session, and what its browser
 * needs to connect - a URL signed for two minutes under a client ID this
 * server chose, and TURN servers. Opening the session asks the doorbell for
 * its call; joining the viewer to it waits for the browser's `watching` and
 * the doorbell's `live` (services/media/calls.js).
 *
 * Behind requireDeviceAccess, so membership is already proven - this can
 * only ever sign a viewer in to a doorbell the caller belongs to. That
 * check plus a two-minute URL is what makes "removing someone revokes their
 * access immediately" true: they cannot get another, and removing them ends
 * the session they had.
 *
 * `clientId` in the body is the same viewer asking again for a fresh URL,
 * because AWS closed its socket to the channel. It must be one of the
 * caller's own sessions here; anything else is a new session.
 */
export async function getViewerToken(req, res) {
  const { device, userId } = req;
  if (!device.deviceId) {
    return res.status(409).json({ error: 'No hardware is provisioned for this doorbell yet' });
  }
  if (!videoConfigured) return unavailable(res);
  // A doorbell on a release from before KVS never said it can take these
  // calls, and since LiveKit went it has no other kind. Its nightly update
  // brings it to one that can.
  if (!canCall(device)) {
    return res
      .status(409)
      .json({ error: 'This doorbell needs a software update before it can show live video' });
  }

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
    // So the UI can say "your doorbell is offline" instead of showing a
    // black rectangle. `true` promises nothing, though: between a doorbell
    // losing power and IoT Core noticing (keepalive, up to 45 seconds) the
    // cue goes to a doorbell that is not there. The UI waits for a picture,
    // never for this.
    deviceOnline: isOnline(device),
    callLive: sessions.isLive(deviceKey),
    viewers: sessions.viewersOf(deviceKey),
    talkingUserId: whoIsTalking(deviceKey)
  });
}

/**
 * Which of this person's sessions is pressing the talk button - its client
 * ID - or null if `identity` is none of theirs. The browser names its own
 * session because only it knows which of a person's screens is pressing.
 */
function talkSession(req) {
  const identity = req.body?.identity;
  const deviceKey = String(req.device._id);
  return isClientId(identity) && sessions.belongsTo(deviceKey, identity, req.userId) ? identity : null;
}

/**
 * Take the microphone. Push-to-talk, last press wins - whoever held it
 * loses it.
 *
 * There is no permission to change on a KVS call: AWS mixes every viewer's
 * audio into what the doorbell hears. The floor is the decision, and the
 * browser opens its microphone only while it holds it - see
 * services/media/talkFloor.js.
 */
export async function takeTalk(req, res) {
  if (!videoConfigured) return unavailable(res);
  const { device } = req;
  if (!device.deviceId) {
    return res.status(409).json({ error: 'No hardware is provisioned for this doorbell yet' });
  }

  // A session that has ended has no floor to take, and the honest fix for
  // that is opening the live view again.
  const identity = talkSession(req);
  if (!identity) {
    return res.status(400).json({ error: 'Leave the live view and open it again to talk' });
  }

  const result = takeFloor(String(device._id), req.userId, identity);
  return res.json({ talkingUserId: result.userId, alreadyHeld: result.alreadyHeld });
}

export async function releaseTalk(req, res) {
  if (!videoConfigured) return unavailable(res);

  const deviceKey = String(req.device._id);
  // Only the holder can release, so a stale release from someone who was
  // already cut off cannot silence whoever took the floor from them. A
  // session that has already ended is still the caller's to name: its floor
  // went with it, and the release finds nothing.
  const asked = req.body?.identity;
  const released = releaseFloor(deviceKey, req.userId, isClientId(asked) ? asked : null);
  return res.json({ released, talkingUserId: whoIsTalking(deviceKey) });
}
