import { PublishCommand } from '@aws-sdk/client-iot-data-plane';
import { iotData } from '../config/deviceLink.js';
import * as registry from '../signaling/registry.js';

/**
 * Everything the server says to a doorbell goes through toDevice - the
 * viewer cue, alert acknowledgements, updates, faces, wi-fi, and being
 * deleted. One function, so which way a message travels is decided once.
 *
 * Two ways, for as long as doorbells are moving from one to the other:
 *
 *   - A doorbell holding a WebSocket to this process is sent the frame on
 *     it, exactly as before.
 *   - Any other doorbell is published to on porchlight/<slug>/down/<type>
 *     through the IoT Data API: an HTTPS call, no connection of our own,
 *     and IoT Core delivers it to the doorbell's subscription.
 *
 * A reply goes back the way its message came without anyone choosing: a
 * frame from a socket is answered while that socket is registered here,
 * and a message from the inbox has no socket here to find.
 *
 * The JSON is the same either way - the frames the bridge already knows.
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
  'event-ack': { whenOffline: true, expiry: null },
  removed: { whenOffline: true, expiry: null },
  update: { whenOffline: false, expiry: 10 * 60 },
  'faces-sync': { whenOffline: false, expiry: 10 * 60 },
  'wifi-scan': { whenOffline: false, expiry: 60 },
  'wifi-join': { whenOffline: false, expiry: 60 }
};

/**
 * Is the hardware there right now. A socket to this process says so for a
 * doorbell still on the WebSocket; for one on IoT Core, its connects and
 * disconnects (devicelink/presence.js) have kept `connected` true while it
 * is. Takes the Device as the caller holds it - so a fresh one.
 */
export function isOnline(device) {
  if (registry.isDeviceOnline(String(device._id))) return true;
  return device.presence?.via === 'iot' && device.connected === true;
}

function sendOnSocket(socket, message) {
  if (socket.readyState !== socket.OPEN) return false;
  try {
    socket.send(JSON.stringify(message));
    return true;
  } catch {
    // Died between the check and the write; its close handler cleans up.
    return false;
  }
}

/**
 * A list of people is one frame on the socket but can be ~170KB at the
 * limits, past MQTT's 128KB. On IoT Core it goes one person per message,
 * each saying which part of how many, and the bridge puts the list back
 * together by `part` - IoT Core does not promise to deliver them in order.
 * An empty list is still one part: it is how everyone is deleted.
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
 * reason is 'offline' or 'error', as the callers already expected from the
 * socket.
 *
 * `sent` means it was handed over - written to the socket, or accepted by
 * IoT Core - not that the doorbell has read it. The same was always true of
 * the socket.
 *
 * `online: true` is for a caller that has just heard from the doorbell, so
 * knows better than a `connected` that its connect event may not have set
 * yet - the inbox does not promise order.
 */
export async function toDevice(device, message, { online } = {}) {
  const rule = COMMANDS[message.type];
  // A programming error, not a delivery failure: every command needs a row.
  if (!rule) throw new Error(`toDevice: no delivery rule for "${message.type}"`);

  const socket = registry.deviceSocket(String(device._id));
  if (socket) {
    return sendOnSocket(socket, message) ? { sent: true } : { sent: false, reason: 'offline' };
  }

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
