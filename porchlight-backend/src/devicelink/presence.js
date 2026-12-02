import { Device } from '../models/Device.js';
import { deviceConnected, deviceDisconnected } from '../signaling/index.js';

/**
 * Whether a doorbell on IoT Core is connected, from the connect and
 * disconnect events IoT Core publishes for every client.
 *
 * Those events are not tidy. They can arrive out of order and twice, and
 * their timestamps are approximate. What orders them is `versionNumber`:
 * it rises with every connection of a client, and a connection's connect
 * and disconnect carry the same one. It also goes back to 0 once a client
 * has been away for about an hour.
 *
 * So an event replaces what is stored only if it is newer:
 *
 *   - Close in time to what is stored (within RESET_GAP_MS), the version
 *     decides: higher wins, and on the same version the disconnect wins -
 *     the same connection ending. This is the case that matters most: a
 *     doorbell that reconnects gets its old connection thrown out, and that
 *     old connection's disconnect can land after the new connect - even
 *     with a later timestamp. Its lower version is what says it is old.
 *   - Far apart in time, time decides. A counter that resets after an hour
 *     away cannot order a doorbell's yesterday against its today, and a
 *     doorbell back from two hours unplugged connects as version 0.
 *
 * A duplicate is not newer by either rule, so it changes nothing. The rule
 * is the filter of one update, so it holds with any number of consumers
 * handling events at once.
 */

// Wide enough for any reordering the queue does, which is seconds; narrow
// enough that it never reaches the hour after which the counter resets.
const RESET_GAP_MS = 30 * 60 * 1000;

/**
 * Applies one connect or disconnect. Returns what it did: 'connected' or
 * 'disconnected' when the doorbell's state changed, 'unchanged' when the
 * event was newer but said what was already true, 'stale' when it was not
 * newer. Throws on a database error, for the inbox to try again.
 */
export async function applyPresence(device, { connected, version, at }) {
  const near = {
    $gte: new Date(at.getTime() - RESET_GAP_MS),
    $lte: new Date(at.getTime() + RESET_GAP_MS)
  };
  const newer = [
    // Nothing from IoT Core yet: never connected (or last seen on the
    // WebSocket, before IoT Core).
    { 'presence.via': { $ne: 'iot' } },
    // What is stored is from long before this.
    { 'presence.at': { $lt: near.$gte } },
    // Close together: a later connection.
    { 'presence.at': near, 'presence.version': { $lt: version } },
    // Close together, the same connection, and this is it ending.
    ...(connected ? [] : [{ 'presence.at': near, 'presence.version': version, connected: true }])
  ];

  const before = await Device.findOneAndUpdate(
    { _id: device._id, $or: newer },
    {
      $set: {
        connected,
        presence: { via: 'iot', version, at },
        // The doorbell made contact. Disconnects leave it alone: it is when
        // the doorbell was last heard from, not when it was last lost.
        ...(connected && { lastContactAt: at })
      }
    },
    { new: false }
  );

  if (!before) return 'stale';
  if (before.connected === connected) return 'unchanged';

  const deviceKey = String(device._id);
  if (connected) deviceConnected(deviceKey);
  else deviceDisconnected(deviceKey);
  return connected ? 'connected' : 'disconnected';
}
