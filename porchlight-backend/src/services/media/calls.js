import { EventEmitter } from 'node:events';
import { Device } from '../../models/Device.js';
import { toDevice } from '../../devicelink/send.js';
import { videoConfigured, doorbellVideo, ensureVideo, joinAsViewer } from '../../config/video.js';
import { createViewerSessions } from './viewerSessions.js';
import { releaseFloor } from './talkFloor.js';

/**
 * The live calls through KVS: viewerSessions.js wired to AWS, the doorbells
 * and the talk floor. See viewerSessions.js for what it decides and why.
 *
 * Signaling listens on callsBus to tell the browsers - an emitter rather
 * than a call, because signaling imports this to hand it the browsers'
 * frames, and importing back would be a cycle.
 */

export const callsBus = new EventEmitter();
export const VIEWERS_CHANGED = 'calls:viewers';
export const CALL_LIVE_CHANGED = 'calls:live';

/**
 * Whether a doorbell's calls go through KVS. Per doorbell, by what its hello
 * said it can do: a doorbell on a release from before KVS never says so and
 * stays on LiveKit, which is what makes this server safe to deploy first.
 */
export function usesKvs(device) {
  return videoConfigured && device?.firmware?.kvsCall === true;
}

export const sessions = createViewerSessions({
  join: joinAsViewer,
  // `peer` names the call, not a person: the doorbell keeps one call for
  // however many viewers, and its log has no business naming them.
  requestCall: (device) =>
    toDevice(device, { type: 'viewer-requested', peer: 'kvs', video: doorbellVideo(device.deviceId) }),
  endCall: (device) => toDevice(device, { type: 'call-end' }),
  onViewers: (deviceKey, viewers) => callsBus.emit(VIEWERS_CHANGED, { deviceKey, viewers }),
  onLive: (deviceKey, live) => callsBus.emit(CALL_LIVE_CHANGED, { deviceKey, live }),
  // A viewer who has gone has stopped talking. Only their own session's
  // floor: the same person still talking on another screen keeps it.
  onSessionEnded: ({ deviceKey, userId, clientId }) => {
    releaseFloor(deviceKey, userId, clientId).catch((err) =>
      console.error(`Could not release the talk floor on ${deviceKey}:`, err.message)
    );
  }
});

/**
 * The doorbell's channel ARN, making the channel and stream first if this
 * doorbell has none yet - one certified before KVS, or whose making failed
 * when it was. Saved on the Device, so a warm call costs no lookup.
 */
export async function channelOf(device) {
  if (device.video?.channelArn) return device.video.channelArn;
  const made = await ensureVideo(device.deviceId);
  await Device.updateOne({ _id: device._id }, { $set: { video: made } });
  device.video = made;
  return made.channelArn;
}

/**
 * For certificates.js: a doorbell being issued a certificate gets its
 * channel and stream at the same time. Best-effort - live view makes them
 * if this fails, and a certificate is too important to fail over video.
 */
export async function prepareVideo(device) {
  if (!videoConfigured || !device.deviceId) return;
  try {
    const made = await ensureVideo(device.deviceId);
    await Device.updateOne({ _id: device._id }, { $set: { video: made } });
  } catch (err) {
    console.error(`KVS: could not make ${device.deviceId}'s channel and stream: ${err.name} ${err.message}`);
  }
}
