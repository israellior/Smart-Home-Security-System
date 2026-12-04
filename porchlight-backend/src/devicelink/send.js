import { PublishCommand } from '@aws-sdk/client-iot-data-plane';
import { iotData } from '../config/deviceLink.js';

/**
 * Everything the server says to a doorbell goes through toDevice - the
 * viewer cue, alert acknowledgements, updates, faces, wi-fi, and being
 * deleted. Each is published on porchlight/<slug>/down/<type> through the
 * IoT Data API: an HTTPS call, no connection of our own, and IoT Core
 * delivers it to the doorbell's subscription.
 */

/**
 * Per command: whether it goes to a doorbell that is offline, and for how
 * long IoT Core may hold it for one (seconds; null is as long as the
 * doorbell's session lasts, an hour).
 *
 * Held, because a doorbell's MQTT session outlives its connection: a QoS 1
 * message published while it is away is kept and delivered when it comes
 * back - unless it expires first. The expiry is what keeps a late message
 * from doing harm: a viewer cue ten minutes old would start the camera for
 * nobody, and an update offered at 3am must not arrive at breakfast.
 *
 * Not sent at all to an offline doorbell: the ones whose caller says
 * "offline" to a person waiting (wi-fi), or that the doorbell asks for again
 * itself when it is back (faces, on its hello), or that the schedule only
 * makes to doorbells that are online anyway (updates).
 */
const COMMANDS = {
  'viewer-requested': { whenOffline: true, expiry: 30 },
  // Not to a doorbell that is away: its call ends on its own deadline,
  // two and a half minutes after the last viewer-requested.
  'call-end': { whenOffline: false, expiry: 30 },
  'event-ack': { whenOffline: true, expiry: null },
  removed: { whenOffline: true, expiry: null },
  update: { whenOffline: false, expiry: 10 * 60 },
  'faces-sync': { whenOffline: false, expiry: 10 * 60 },
  'wifi-scan': { whenOffline: false, expiry: 60 },
  'wifi-join': { whenOffline: false, expiry: 60 }
};

/**
 * Is the hardware there right now: its connects and disconnects
 * (devicelink/presence.js) keep `connected` true while it is. A `connected`
 * that IoT Core did not set - one left over from the WebSocket - says
 * nothing. Takes the Device as the caller holds it - so a fresh one.
 */
export function isOnline(device) {
  return device.presence?.via === 'iot' && device.connected === true;
}

/**
 * A list of people can be ~170KB at the limits, past MQTT's 128KB, so it
 * goes one person per message, each saying which part of how many, and the
 * bridge puts the list back together by `part` - IoT Core does not promise
 * to deliver them in order. An empty list is still one part: it is how
 * everyone is deleted.
 */
function inParts({ revision, people }) {
  if (people.length === 0) return [{ type: 'faces-sync', revision, part: 1, parts: 1, people: [] }];
  return people.map((person, i) => ({
    type: 'faces-sync',
    revision,
    part: i + 1,
    parts: people.length,
    people: [person]
  }));
}

/**
 * Sends one message to one doorbell. Never throws: `{ sent, reason }`, where
 * reason is 'offline' or 'error'.
 *
 * `sent` means IoT Core accepted it, not that the doorbell has read it.
 *
 * `online: true` is for a caller that has just heard from the doorbell, so
 * knows better than a `connected` that its connect event may not have set
 * yet - the inbox does not promise order.
 */
export async function toDevice(device, message, { online } = {}) {
  const rule = COMMANDS[message.type];
  // A programming error, not a delivery failure: every command needs a row.
  if (!rule) throw new Error(`toDevice: no delivery rule for "${message.type}"`);

  if (!iotData || !device.deviceId) return { sent: false, reason: 'offline' };
  if (!rule.whenOffline && !(online ?? isOnline(device))) return { sent: false, reason: 'offline' };

  const messages = message.type === 'faces-sync' ? inParts(message) : [message];
  try {
    for (const each of messages) {
      await iotData.send(
        new PublishCommand({
          topic: `porchlight/${device.deviceId}/down/${message.type}`,
          qos: 1,
          payload: Buffer.from(JSON.stringify(each)),
          ...(rule.expiry && { messageExpiry: rule.expiry })
        })
      );
    }
    return { sent: true };
  } catch (err) {
    // Never the payload: a wi-fi password travels in one.
    console.error(`Could not publish ${message.type} to ${device.deviceId}: ${err.name} ${err.message}`);
    return { sent: false, reason: 'error' };
  }
}
