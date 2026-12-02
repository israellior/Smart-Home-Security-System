import mongoose from 'mongoose';
import { verifyUserToken } from '../middleware/auth.js';
import { Device } from '../models/Device.js';
import { Membership } from '../models/Membership.js';

/**
 * Turns a browser's `hello` into "this socket may watch that doorbell", or
 * refuses.
 *
 * A browser presents a user's JWT and has its membership checked here, at
 * connect time. That check is half of what makes "removing someone revokes
 * their access immediately" true - the other half is that media tokens are
 * short lived, so an already-open socket cannot outlive the access that
 * justified it by more than a token's lifetime.
 *
 * Only browsers: a doorbell's hello is refused before it gets here (see
 * handleHello). Doorbells connect through AWS IoT Core, where their
 * certificate is who they are.
 *
 * Returns { device, userId } on success, or { error } for a refusal.
 * Anything transient throws instead, and the caller must not answer as if
 * it were a refusal.
 *
 * A refusal may also carry { retryable: true }, which the caller turns into
 * close code 1013 rather than 4002. Nothing here sets it today: every
 * refusal below - an expired or revoked JWT, a doorbell that does not
 * exist or is not yours - is permanent for this connection attempt, and
 * reconnecting with a fresh token is the client's job.
 */
export async function authenticate({ deviceId, token }) {
  if (typeof token !== 'string' || !token) return { error: 'A token is required' };

  // The same check requireAuth makes, tokenVersion included, so a token
  // revoked by "sign out everywhere" cannot open a socket either. A
  // database error throws, which the caller treats as transient.
  const userId = await verifyUserToken(token);
  if (!userId) return { error: 'Invalid or expired token' };

  // `deviceId` here is the Mongo id the app already holds, not the hardware
  // slug - the browser has never seen a slug, and a doorbell with no
  // hardware paired does not have one.
  if (!mongoose.isValidObjectId(deviceId)) return { error: 'Device not found' };

  // Same 404-shaped answer for "no such device" and "not yours", for the
  // same reason requireDeviceAccess gives one: distinguishing them lets
  // someone probe which device ids are real.
  const membership = await Membership.findOne({ device: deviceId, user: userId });
  if (!membership) return { error: 'Device not found' };

  const device = await Device.findById(deviceId);
  if (!device) return { error: 'Device not found' };

  return { device, userId };
}
