/**
 * Who is watching each doorbell through KVS, and what its call should do
 * about it.
 *
 * With LiveKit the room knew who was in it, so the doorbell's script could
 * see the last viewer leave and end the call itself. In KVS Multi-viewer the
 * doorbell's only peer is AWS's storage session, which tells it nothing about
 * viewers - so this keeps the list, and decides three things from it:
 *
 *   - when to join a viewer to the storage session: once its socket to the
 *     channel is open (its first `watching`) and the doorbell has said it is
 *     live, because a viewer joined before either is connected and dropped;
 *   - when to keep the doorbell's call going: `viewer-requested` again every
 *     minute while anyone is watching (the doorbell stops a call two and a
 *     half minutes after the last one it was sent);
 *   - when to end it: `call-end`, a short while after the last viewer goes.
 *
 * A session is one viewer's connection, not a person - the same person on a
 * phone and a laptop is two, because AWS counts connections, and allows
 * three.
 *
 * In memory, like the talk floor: it describes connections this process is
 * holding. A restart loses it and the browsers rebuild it - each renews over
 * its own socket, which reconnects, and a renewal of a session this process
 * does not know opens it again (see renew).
 *
 * Everything outside - AWS, the doorbell, the browsers - comes in through the
 * functions passed to createViewerSessions, so this file has no I/O of its
 * own and the tests drive it with fake timers.
 */

export const MAX_VIEWERS = 3;

// A new session has this long to say its first `watching`: the browser is
// opening its socket to the channel, which takes a second or two.
export const FIRST_WORD_MS = 30_000;
// Then this long between renewals. The browser renews every thirty seconds
// once it has a picture, so two may go missing.
export const SILENCE_MS = 75_000;
// A session whose socket to us closed. Long enough for that socket to come
// back - a blip on our side must not cost a working picture - and short
// enough that a closed tab stops being "watching" soon.
export const SOCKET_GRACE_MS = 15_000;
// `viewer-requested` again, while anyone is watching. Three of these fit in
// the doorbell's two and a half minutes, so two can be lost.
export const KEEPALIVE_MS = 60_000;
// After the last viewer leaves, before `call-end`: a reload comes straight
// back into the running call instead of waiting five seconds for a new one.
export const LINGER_MS = 10_000;
// Between two join calls for one viewer. Joining takes about two seconds to
// show a picture, so asking again sooner only gets in its way.
export const REJOIN_GAP_MS = 6_000;
// Between asking a doorbell whose call ended to start another. The call may
// have ended because it cannot run at all, and asking every second for that
// is a process started and killed every second.
export const RESTART_GAP_MS = 15_000;

export class TooManyViewers extends Error {
  constructor() {
    super('Three people are already watching this doorbell. Try again when one of them leaves.');
  }
}

// A doorbell's call ended or was never heard of: whatever it reports live
// next is a new storage session.
const NO_SESSION = Symbol('none');

/**
 * `join(channelArn, clientId)`, `requestCall(device)` and `endCall(device)`
 * reach AWS and the doorbell, and may reject. `onViewers(deviceKey, list)`
 * and `onLive(deviceKey, live)` tell the browsers; `onSessionEnded({
 * deviceKey, userId, clientId, why })` is for the talk floor.
 */
export function createViewerSessions({
  join,
  requestCall,
  endCall,
  onViewers = () => {},
  onLive = () => {},
  onSessionEnded = () => {},
  log = console
}) {
  const calls = new Map(); // deviceKey -> call

  const unref = (timer) => {
    timer?.unref?.();
    return timer;
  };

  function viewersOf(deviceKey) {
    const call = calls.get(deviceKey);
    if (!call) return [];
    const people = new Map();
    for (const s of call.sessions.values()) people.set(s.userId, { userId: s.userId, name: s.name });
    return [...people.values()];
  }

  function count(deviceKey) {
    return calls.get(deviceKey)?.sessions.size ?? 0;
  }

  function isLive(deviceKey) {
    return calls.get(deviceKey)?.live ?? false;
  }

  function sessionOf(deviceKey, clientId, userId) {
    const s = calls.get(deviceKey)?.sessions.get(clientId);
    return s && s.userId === String(userId) ? s : null;
  }

  function ask(call) {
    call.lastRequestAt = Date.now();
    Promise.resolve()
      .then(() => requestCall(call.device))
      .catch((err) => log.warn(`Could not ask ${call.device.deviceId} for its call: ${err.message}`));
  }

  function setExpiry(call, s, ms, why) {
    clearTimeout(s.expiry);
    s.expiry = unref(setTimeout(() => end(call, s, why), ms));
  }

  function maybeJoin(call, s) {
    if (!call.live || !s.ready || !s.wantsJoin || s.joining) return;
    s.joining = true;
    s.wantsJoin = false;
    s.lastJoinAt = Date.now();
    Promise.resolve()
      .then(() => join(call.channelArn, s.clientId))
      .catch((err) =>
        // Tried again on its next renewal, which comes every few seconds
        // while it has no picture.
        log.warn(`Could not join a viewer to ${call.device.deviceId}'s call: ${err.name} ${err.message}`)
      )
      .finally(() => {
        s.joining = false;
      });
  }

  function setLive(call, live) {
    if (call.live === live) return;
    call.live = live;
    onLive(call.deviceKey, live);
  }

  function end(call, s, why) {
    if (call.sessions.get(s.clientId) !== s) return;
    clearTimeout(s.expiry);
    call.sessions.delete(s.clientId);
    onSessionEnded({ deviceKey: call.deviceKey, userId: s.userId, clientId: s.clientId, why });
    onViewers(call.deviceKey, viewersOf(call.deviceKey));
    if (call.sessions.size > 0) return;

    clearInterval(call.keepalive);
    call.keepalive = null;
    clearTimeout(call.linger);
    call.linger = unref(
      setTimeout(() => {
        if (calls.get(call.deviceKey) !== call || call.sessions.size > 0) return;
        calls.delete(call.deviceKey);
        Promise.resolve()
          .then(() => endCall(call.device))
          .catch((err) => log.warn(`Could not end ${call.device.deviceId}'s call: ${err.message}`));
      }, LINGER_MS)
    );
  }

  function callFor(device, channelArn) {
    const deviceKey = String(device._id);
    let call = calls.get(deviceKey);
    if (!call) {
      call = {
        deviceKey,
        device,
        channelArn,
        sessions: new Map(),
        live: false,
        doorbellSession: NO_SESSION,
        keepalive: null,
        linger: null,
        lastRequestAt: 0
      };
      calls.set(deviceKey, call);
    }
    // The freshest copy the caller has.
    call.device = device;
    call.channelArn = channelArn;
    clearTimeout(call.linger);
    call.linger = null;
    if (!call.keepalive) call.keepalive = unref(setInterval(() => ask(call), KEEPALIVE_MS));
    return call;
  }

  function addSession(call, { clientId, userId, name }) {
    const s = {
      clientId,
      userId: String(userId),
      name,
      socket: null,
      ready: false,
      connected: false,
      wantsJoin: true,
      joining: false,
      lastJoinAt: 0,
      expiry: null
    };
    call.sessions.set(clientId, s);
    return s;
  }

  return {
    MAX_VIEWERS,
    viewersOf,
    count,
    isLive,

    /** Whether `clientId` is one of `userId`'s sessions on this doorbell. */
    belongsTo(deviceKey, clientId, userId) {
      return Boolean(sessionOf(deviceKey, clientId, userId));
    },

    /**
     * A new viewer: asks the doorbell for its call. Throws TooManyViewers at
     * three. `clientId` is the server's, already signed into the viewer's URL.
     */
    open(device, { channelArn, clientId, userId, name }) {
      if (count(String(device._id)) >= MAX_VIEWERS) throw new TooManyViewers();
      const call = callFor(device, channelArn);
      const s = addSession(call, { clientId, userId, name });
      setExpiry(call, s, FIRST_WORD_MS, 'never-connected');
      ask(call);
      onViewers(call.deviceKey, viewersOf(call.deviceKey));
      return { clientId };
    },

    /**
     * The same viewer asking for a fresh URL - AWS closed its socket to the
     * channel. True if the session is still theirs.
     */
    reissue(deviceKey, clientId, userId) {
      const call = calls.get(deviceKey);
      const s = sessionOf(deviceKey, clientId, userId);
      if (!call || !s) return false;
      setExpiry(call, s, s.ready ? SILENCE_MS : FIRST_WORD_MS, s.ready ? 'silent' : 'never-connected');
      return true;
    },

    /**
     * `watching`, from the viewer's browser over its socket to us: its socket
     * to the channel is open, and whether it has a picture. Its first one is
     * what makes it joinable. One without a picture, a while after the last
     * join, is joined again - the safety net for a join that went nowhere and
     * for a viewer the storage session dropped.
     *
     * A session this process does not know - it restarted - is opened again
     * under the same client ID, if `device` is given and there is room: the
     * browser's picture never depended on us. Returns false if it is not (or
     * is no longer) a session, and the browser should stop.
     */
    renew(deviceKey, clientId, userId, socket, { connected = false, device = null, channelArn = null, name } = {}) {
      let call = calls.get(deviceKey);
      let s = sessionOf(deviceKey, clientId, userId);
      if (!s) {
        if (call?.sessions.has(clientId)) return false; // somebody else's
        if (!device || !channelArn || count(deviceKey) >= MAX_VIEWERS) return false;
        call = callFor(device, channelArn);
        s = addSession(call, { clientId, userId, name: name || 'Someone' });
        ask(call);
        onViewers(deviceKey, viewersOf(deviceKey));
      }
      s.socket = socket;
      s.ready = true;
      s.connected = Boolean(connected);
      if (s.connected) s.wantsJoin = false;
      else if (!s.joining && Date.now() - s.lastJoinAt >= REJOIN_GAP_MS) s.wantsJoin = true;
      setExpiry(call, s, SILENCE_MS, 'silent');
      maybeJoin(call, s);
      return true;
    },

    /** The viewer left, and said so. */
    leave(deviceKey, clientId, userId) {
      const call = calls.get(deviceKey);
      const s = sessionOf(deviceKey, clientId, userId);
      if (call && s) end(call, s, 'left');
    },

    /** A browser's socket to us closed: its sessions get a short grace. */
    socketClosed(socket) {
      for (const call of calls.values()) {
        for (const s of call.sessions.values()) {
          if (s.socket !== socket) continue;
          s.socket = null;
          setExpiry(call, s, SOCKET_GRACE_MS, 'socket-closed');
        }
      }
    },

    /** Someone removed from the doorbell: their sessions end now. */
    endSessionsOf(deviceKey, userId) {
      const call = calls.get(deviceKey);
      if (!call) return;
      for (const s of [...call.sessions.values()]) {
        if (s.userId === String(userId)) end(call, s, 'removed');
      }
    },

    /** The doorbell was deleted: nothing to end and nobody to tell it to. */
    forget(deviceKey) {
      const call = calls.get(deviceKey);
      if (!call) return;
      calls.delete(deviceKey);
      clearInterval(call.keepalive);
      clearTimeout(call.linger);
      for (const s of call.sessions.values()) {
        clearTimeout(s.expiry);
        onSessionEnded({ deviceKey, userId: s.userId, clientId: s.clientId, why: 'deleted' });
      }
      call.sessions.clear();
      onViewers(deviceKey, []);
    },

    /**
     * `call-status` from the doorbell: `live` with the id of its storage
     * session, `down` while it rejoins, `ended` when the call process exits.
     *
     * A doorbell nobody here is watching is left alone, even when live: after
     * a restart its viewers are on their way back, and its own deadline ends
     * a call nobody renews.
     */
    doorbellStatus(deviceKey, { state, session = null }) {
      const call = calls.get(deviceKey);
      if (!call) return;

      if (state === 'live') {
        // A new storage session drops every viewer of the last one - they
        // were peers of a session that is gone - so all of them join again.
        // Not on the first one this process hears of, though: after a
        // restart a viewer with a picture is already on it.
        if (session !== call.doorbellSession) {
          const known = call.doorbellSession !== NO_SESSION;
          call.doorbellSession = session;
          for (const s of call.sessions.values()) {
            if (known || !s.connected) {
              s.wantsJoin = true;
              s.lastJoinAt = 0;
            }
          }
        }
        setLive(call, true);
        for (const s of call.sessions.values()) maybeJoin(call, s);
        return;
      }

      setLive(call, false);
      if (state === 'ended') {
        call.doorbellSession = NO_SESSION;
        for (const s of call.sessions.values()) {
          s.connected = false;
          s.wantsJoin = true;
          s.lastJoinAt = 0;
        }
        if (call.sessions.size > 0 && Date.now() - call.lastRequestAt >= RESTART_GAP_MS) ask(call);
      }
    },

    /** For tests and shutdown. */
    clear() {
      for (const key of [...calls.keys()]) {
        const call = calls.get(key);
        clearInterval(call.keepalive);
        clearTimeout(call.linger);
        for (const s of call.sessions.values()) clearTimeout(s.expiry);
      }
      calls.clear();
    }
  };
}
