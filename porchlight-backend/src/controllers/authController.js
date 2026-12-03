import { User } from '../models/User.js';
import { PushSubscription } from '../models/PushSubscription.js';
import { Membership } from '../models/Membership.js';
import { purgeDevice } from '../services/devices.js';
import { disconnectUser } from '../signaling/index.js';
import { signOutIdentities, deleteIdentities } from '../services/identity.js';

/**
 * You, as this server knows you. Signing in, creating an account and
 * passwords are Amazon Cognito's (infra/terraform/cognito.tf): the app
 * goes to its pages, and every request here carries Cognito's access
 * token, checked in middleware/auth.js. What is left here is the person
 * behind the token - the name others see, sessions, and leaving.
 */

const MAX_NAME = 100;

// Deleting the account asks for a recent sign-in rather than a password:
// someone who signs in with Google or a passkey has none to give.
const RECENT_SIGN_IN_MS = 10 * 60 * 1000;

function publicUser(user) {
  return { id: user._id, name: user.name, email: user.email };
}

export async function me(req, res) {
  const user = await User.findById(req.userId);
  if (!user) {
    return res.status(404).json({ error: 'User not found' });
  }
  return res.json({ user: publicUser(user) });
}

/** Your name: what greetings use, and what people you share with see. */
export async function updateMe(req, res) {
  const { name } = req.body || {};
  if (typeof name !== 'string' || !name.trim()) {
    return res.status(400).json({ error: 'Your name cannot be empty' });
  }
  if (name.trim().length > MAX_NAME) {
    return res.status(400).json({ error: `Name must be at most ${MAX_NAME} characters` });
  }

  const user = await User.findByIdAndUpdate(req.userId, { $set: { name: name.trim() } }, { new: true });
  if (!user) return res.status(404).json({ error: 'User not found' });
  return res.json({ user: publicUser(user) });
}

/**
 * Every session this person has ends, this one included - the answer to
 * "I think someone has my login". Immediately: signedOutAt makes the auth
 * check refuse any token whose sign-in came before it, whatever its own
 * expiry says. Cognito is also told, so the refresh tokens stop working
 * there; that part may fail without anyone staying in.
 *
 * Open signaling sockets are closed too: each was authenticated once,
 * when it opened, and would otherwise outlive the token that opened it.
 * A media token already handed out still lapses on its own, within two
 * minutes.
 *
 * Push subscriptions go too. Each one is a browser that will keep
 * showing this account's doorbell alerts without ever presenting a
 * token, so "everyone else is out" has to include them.
 */
export async function signOutEverywhere(req, res) {
  const user = await User.findByIdAndUpdate(
    req.userId,
    { $set: { signedOutAt: new Date() } },
    { new: true, projection: { cognito: 1 } }
  ).lean();
  await PushSubscription.deleteMany({ user: req.userId });
  disconnectUser(req.userId);
  if (user) await signOutIdentities(user);
  return res.status(204).end();
}

/**
 * Deletes the account, and with it every doorbell it owns - for everyone
 * those doorbells are shared with, clips included, exactly as "Delete
 * this doorbell" would. Doorbells it was only a member of are left, with
 * this person gone from them.
 *
 * Proof it is really them is a sign-in moments ago; the app sends anyone
 * whose is older through the sign-in page again (`reauthenticate`). A 403,
 * not a 401, which the app would read as "this session is over".
 *
 * Cognito first: an account deleted here but still there would come back,
 * empty, at the next sign-in. Then owned doorbells, so a failure partway
 * leaves an account that can try again rather than doorbells whose owner
 * no longer exists.
 */
export async function deleteAccount(req, res) {
  if (Date.now() - req.auth.authTime.getTime() > RECENT_SIGN_IN_MS) {
    return res.status(403).json({ error: 'Sign in again to delete your account', reauthenticate: true });
  }
  const user = await User.findById(req.userId);
  if (!user) return res.status(404).json({ error: 'User not found' });

  try {
    await deleteIdentities(user);
  } catch (err) {
    console.error(`Could not delete ${user._id}'s Cognito identities: ${err.name} ${err.message}`);
    return res.status(503).json({ error: 'Your account could not be deleted right now. Try again in a minute.' });
  }

  const owned = await Membership.find({ user: user._id, role: 'owner' }).populate('device');
  for (const membership of owned) {
    if (membership.device) await purgeDevice(membership.device);
  }

  await Membership.deleteMany({ user: user._id });
  await PushSubscription.deleteMany({ user: user._id });
  await User.deleteOne({ _id: user._id });

  disconnectUser(String(user._id), 'Account deleted');

  return res.status(204).end();
}
