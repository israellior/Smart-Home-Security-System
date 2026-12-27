import { EventEmitter } from 'node:events';

/**
 * Who is allowed to speak into a doorbell right now.
 *
 * Push-to-talk, last press wins: holding the button takes the floor from
 * whoever had it, releasing gives it up. 1-5 viewers, typically one
 * talking - a queue would be machinery for a situation that does not
 * arise, and being cut off mid-sentence is self-regulating among people
 * who know each other.
 *
 * There is no permission to change on a KVS call: AWS mixes every viewer's
 * audio into what the doorbell hears, and nothing in between can mute one
 * of them. The floor is the decision, and the browser opens its microphone
 * only while it holds it and closes it the moment it does not - the
 * talk-floor push says so. That a modified browser could talk without the
 * floor was accepted when KVS was chosen: only members can watch at all.
 *
 * In memory, like presence, and for the same reason: it describes
 * sockets this process is holding. Two app servers would need this
 * keyed per instance - see the note on presence in signaling/index.js.
 */

// Signaling listens here. An emitter rather than a direct call because
// signaling already imports this module to release a floor when a viewer
// disconnects, and importing back the other way would be a cycle.
export const talkFloorBus = new EventEmitter();
export const TALK_FLOOR_CHANGED = 'talk:floor';

// A viewer who closes their laptop mid-turn stops sending audio but
// never tells us. Without an expiry their floor would be held until
// somebody else pressed the button - the stuck-floor failure the
// explicit request-and-release model has and this one should not.
const FLOOR_TTL_MS = 60 * 1000;

// `identity` is the session holding it - a viewer's client ID - one of
// `userId`'s, since the same person can be watching from two places and
// only the one pressing the button should get the microphone.
const floors = new Map(); // deviceKey -> { userId, identity, since, timer }

function clear(deviceKey) {
  const held = floors.get(deviceKey);
  if (held?.timer) clearTimeout(held.timer);
  floors.delete(deviceKey);
}

function announce(deviceKey, userId) {
  talkFloorBus.emit(TALK_FLOOR_CHANGED, { deviceKey, userId });
}

export function whoIsTalking(deviceKey) {
  return floors.get(deviceKey)?.userId || null;
}

/**
 * Take the floor. Whoever held it loses it, and is told so in the same
 * talk-floor push that names the new holder - their browser closes its
 * microphone on it.
 */
export function takeFloor(deviceKey, userId, identity) {
  const held = floors.get(deviceKey);

  if (held && held.identity === identity) {
    // Re-pressing while already holding it just extends the turn.
    clearTimeout(held.timer);
    held.timer = setTimeout(() => releaseFloor(deviceKey, userId, identity), FLOOR_TTL_MS);
    return { userId, alreadyHeld: true };
  }

  // Including when it is the same person on another of their screens:
  // that one loses it like anybody else.
  clear(deviceKey);
  floors.set(deviceKey, {
    userId,
    identity,
    since: new Date(),
    timer: setTimeout(() => releaseFloor(deviceKey, userId, identity), FLOOR_TTL_MS)
  });

  announce(deviceKey, userId);
  return { userId, alreadyHeld: false };
}

/**
 * Give it up. Only the holder can, so a stale release from someone who
 * was cut off cannot silence whoever took it from them.
 *
 * `identity` narrows that to one session when the caller knows it: the
 * late release from a phone must not silence the same person, who has
 * since pressed Talk on their laptop. Without it, any of the holder's
 * sessions may release - which is what a closed tab needs.
 */
export function releaseFloor(deviceKey, userId, identity = null) {
  const held = floors.get(deviceKey);
  if (!held || held.userId !== userId) return false;
  if (identity && held.identity !== identity) return false;

  clear(deviceKey);
  announce(deviceKey, null);
  return true;
}

/** Called when a viewer's socket drops - the common way a turn ends. */
export function releaseIfHeld(deviceKey, userId) {
  if (!userId) return;
  if (floors.get(deviceKey)?.userId !== userId) return;
  releaseFloor(deviceKey, userId);
}

/**
 * Drops the floor whoever is holding it, because the call itself is over.
 *
 * Called when the *doorbell* goes, which is the other way a turn ends and
 * the one that used to leak. A viewer closing a tab releases their own
 * floor through releaseIfHeld; a doorbell dropping mid-call released
 * nothing, so the floor stayed held by whoever had it - through the
 * device's whole reconnect and long after the call was over, blocking
 * everyone else for the full TTL.
 *
 * Separate from releaseIfHeld because the caller genuinely does not know
 * or care who was talking: there is nobody left to talk to. Naming a user
 * id just to satisfy the signature is how the two callers would end up
 * looking like they were doing the same thing.
 */
export function releaseWhoeverHolds(deviceKey) {
  const held = floors.get(deviceKey);
  if (!held) return;
  releaseFloor(deviceKey, held.userId, held.identity);
}
