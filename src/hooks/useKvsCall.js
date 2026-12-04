import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from '../api/client';
import { KvsViewer } from '../lib/kvsViewer';
import { micErrorMessage, noMicrophoneMessage } from '../lib/micError';

/**
 * A live view through Amazon KVS: useLiveView's engine for doorbells that
 * run their calls there (POST /live answered `via: 'kvs'`).
 *
 * The doorbell joins its own signaling channel; AWS's storage session copies
 * its picture to up to three viewers and mixes their voices back to it. The
 * server signed this viewer's URL under a client ID it chose (the session),
 * and joins it to the storage session once two things are true: this
 * browser's socket to the channel is open, and the doorbell is live. So the
 * engine's half is small - answer the offers that come (lib/kvsViewer.js),
 * and keep telling the server, over the app's own socket, that it is still
 * watching and whether it has a picture:
 *
 *   `watching { clientId, connected }` - every five seconds until there is a
 *   picture, every thirty after. The server joins a viewer again when one
 *   without a picture says so a while after its last join, which is how a
 *   dropped viewer, or a join that went nowhere, comes back. Said again the
 *   moment the app's socket reconnects, so the session follows it.
 *
 *   `leave { clientId }` - on End, on leaving the page, on closing it. The
 *   server ends the doorbell's call ten seconds after the last viewer goes.
 *
 * Talking needs no permission flipped anywhere: the server keeps the floor,
 * and this attaches the microphone only while holding it - and detaches it
 * the moment the floor says someone else has it.
 *
 * Takes the <video> and <audio> refs from useLiveView, which owns them, so
 * a track always has somewhere to go whichever engine is running.
 */

const IDLE = 'idle';
const CONNECTING = 'connecting';
const LIVE = 'live';
const ERROR = 'error';

// As for LiveKit (see useLiveKitCall): past the far end of a healthy start -
// the recorder handing over the camera, porchlight-call starting (about
// five seconds), the join (about two) - and short of "the app is broken".
const ANSWER_TIMEOUT_MS = 18_000;

// How often `watching` is said: while waiting for a picture, and once there
// is one. The server forgets a session after 75 s of silence.
const WATCHING_WAITING_MS = 5_000;
const WATCHING_CONNECTED_MS = 30_000;

// A fresh URL and TURN servers for the same session. TURN credentials last
// minutes, and the next offer - the doorbell's hourly rejoin, say - needs
// working ones the moment it arrives.
const REFRESH_MS = 4 * 60_000;

export function useKvsCall(token, deviceId, { videoRef, audioRef, signal, me }) {
  const [phase, setPhase] = useState(IDLE);
  const [error, setError] = useState(null);
  const [deviceOnline, setDeviceOnline] = useState(null);
  const [videoTrack, setVideoTrack] = useState(null);
  const [remoteAudio, setRemoteAudio] = useState([]);
  const [mic, setMic] = useState(null);
  const [unanswered, setUnanswered] = useState(false);
  const [doorbellJoined, setDoorbellJoined] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);

  // What the engine's own functions read, kept current every render, so
  // they can be made once and still see the latest of each.
  const ctx = useRef({});
  ctx.current = { token, deviceId, signal, phase };

  // The call in progress: { clientId, viewer, connected, pendingVideo, mic,
  // held, floorSeen, timers }. Replaced by every begin and cleared by
  // detach, so anything finishing after an await checks it is still current.
  const call = useRef(null);

  const detach = useCallback(() => {
    const c = call.current;
    call.current = null;
    if (c) {
      clearTimeout(c.watchTimer);
      clearTimeout(c.answerTimer);
      clearTimeout(c.socketTimer);
      clearInterval(c.refreshTimer);
      c.mic?.stop();
      c.viewer.close();
      c.silence?.close();
      // Ends the session at once, and with it any floor it held.
      ctx.current.signal?.send({ type: 'leave', clientId: c.clientId });
    }
    if (videoRef.current?.srcObject) videoRef.current.srcObject = null;
    if (audioRef.current?.srcObject) audioRef.current.srcObject = null;
    setPhase(IDLE);
    setMic(null);
    setVideoTrack(null);
    setRemoteAudio([]);
    setUnanswered(false);
    setDoorbellJoined(false);
    setReconnecting(false);
  }, [videoRef, audioRef]);

  const engine = useMemo(() => {
    function sendWatching(c) {
      if (call.current !== c) return;
      ctx.current.signal.send({ type: 'watching', clientId: c.clientId, connected: c.connected });
      clearTimeout(c.watchTimer);
      c.watchTimer = setTimeout(() => sendWatching(c), c.connected ? WATCHING_CONNECTED_MS : WATCHING_WAITING_MS);
    }

    function waitForAnswer(c) {
      clearTimeout(c.answerTimer);
      c.answerTimer = setTimeout(() => {
        if (call.current === c) setUnanswered(true);
      }, ANSWER_TIMEOUT_MS);
    }

    function end(c, message) {
      if (call.current !== c) return;
      detach();
      setError(message);
      setPhase(ERROR);
    }

    function onTrack(c, kind, track) {
      if (call.current !== c) return;
      if (kind === 'video') {
        // Shown once it is connected: a track arrives with the offer,
        // seconds before anything is drawn on it.
        c.pendingVideo = track;
        if (videoRef.current) videoRef.current.srcObject = new MediaStream([track]);
      } else if (kind === 'audio') {
        if (audioRef.current) {
          audioRef.current.srcObject = new MediaStream([track]);
          audioRef.current.play().catch(() => {});
        }
        setRemoteAudio([track]);
      }
    }

    function onState(c, state) {
      if (call.current !== c) return;
      if (state === 'connected') {
        c.connected = true;
        clearTimeout(c.answerTimer);
        setUnanswered(false);
        setReconnecting(false);
        setDoorbellJoined(true);
        setVideoTrack(c.pendingVideo);
        sendWatching(c);
      } else if (state === 'disconnected') {
        // Often back by itself in a second or two; the last frame stays up.
        c.connected = false;
        setReconnecting(true);
        waitForAnswer(c);
        sendWatching(c);
      } else if (state === 'failed') {
        // Gone. Saying so is what gets the server to join this viewer again.
        c.connected = false;
        setReconnecting(false);
        setVideoTrack(null);
        waitForAnswer(c);
        sendWatching(c);
      }
    }

    /** A fresh grant for the same session, from POST /live with its client ID. */
    async function renewGrant(c) {
      const { token: t, deviceId: d } = ctx.current;
      const grant = await api.startLive(t, d, { clientId: c.clientId });
      if (call.current !== c) return null;
      if (grant.via !== 'kvs') {
        // The doorbell went back to software from before KVS.
        end(c, 'The live view changed. Open it again.');
        return null;
      }
      // The server opens a new session if the old one had ended; the new one
      // is joined like any other, and its offer replaces the connection.
      c.clientId = grant.clientId;
      c.viewer.setIceServers(grant.iceServers);
      setDeviceOnline(grant.deviceOnline);
      return grant;
    }

    // Refusals that waiting will not change: full, removed, deleted.
    const final = (err) => [403, 404, 409].includes(err?.status);

    async function refresh(c) {
      try {
        await renewGrant(c);
      } catch (err) {
        if (final(err)) end(c, err.message);
        // Anything else: the old TURN servers are good a while yet.
      }
    }

    /** The socket to the channel closed under us: a new URL, same session. */
    async function reopen(c) {
      if (call.current !== c) return;
      try {
        const grant = await renewGrant(c);
        if (!grant) return;
        await c.viewer.connect(grant.url);
        if (call.current !== c) return;
        c.socketAttempt = 0;
        sendWatching(c);
      } catch (err) {
        if (call.current !== c) return;
        if (final(err)) return end(c, err.message);
        const wait = Math.min(30_000, 1000 * 2 ** c.socketAttempt++) * (0.5 + Math.random() * 0.5);
        c.socketTimer = setTimeout(() => reopen(c), wait);
      }
    }

    /**
     * `silence` is the track sent while not talking, made by useLiveView in
     * the press itself (lib/silence.js); this call owns it from here.
     */
    async function begin(grant, silence) {
      if (call.current) detach();
      const c = {
        clientId: grant.clientId,
        silence,
        connected: false,
        pendingVideo: null,
        mic: null,
        held: false,
        floorSeen: false,
        socketAttempt: 0
      };
      c.viewer = new KvsViewer({
        iceServers: grant.iceServers,
        silence: silence?.track ?? null,
        onTrack: (kind, track) => onTrack(c, kind, track),
        onState: (state) => onState(c, state),
        onSocketClosed: () => reopen(c)
      });
      call.current = c;

      setError(null);
      setUnanswered(false);
      setReconnecting(false);
      setDoorbellJoined(Boolean(grant.callLive));
      setDeviceOnline(grant.deviceOnline);
      setPhase(CONNECTING);
      waitForAnswer(c);
      c.refreshTimer = setInterval(() => refresh(c), REFRESH_MS);

      try {
        await c.viewer.connect(grant.url);
      } catch (err) {
        end(c, err.message);
        return;
      }
      if (call.current !== c) return;
      setPhase(LIVE);
      // The first word: the socket is open, so the server may join us.
      sendWatching(c);
    }

    /*
     * Push to talk. As on LiveKit: the microphone is asked for while the
     * press is still a press, alongside the floor rather than after it, and
     * whichever half succeeded is undone if the other did not or the button
     * was let go meanwhile.
     */
    async function startTalking() {
      const c = call.current;
      if (!c || ctx.current.phase !== LIVE) return;
      setError(null);
      if (!navigator.mediaDevices?.getUserMedia) {
        setError(noMicrophoneMessage());
        return;
      }
      const { token: t, deviceId: d } = ctx.current;
      c.held = true;
      const identity = c.clientId;
      const [micResult, floorResult] = await Promise.allSettled([
        navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
        }),
        api.takeTalk(t, d, identity)
      ]);
      const track = micResult.value?.getAudioTracks()[0];
      const giveUp = () => {
        track?.stop();
        if (floorResult.status === 'fulfilled') api.releaseTalk(t, d, identity).catch(() => {});
        if (call.current === c) setMic(null);
      };

      if (micResult.status === 'rejected' || floorResult.status === 'rejected') {
        giveUp();
        if (call.current === c) {
          setError(
            micResult.status === 'rejected' ? micErrorMessage(micResult.reason) : floorResult.reason.message
          );
        }
        return;
      }
      if (!c.held || call.current !== c) return giveUp();

      c.mic = track;
      c.floorSeen = false;
      try {
        await c.viewer.attachMic(track);
      } catch (err) {
        c.mic = null;
        giveUp();
        setError(err.message);
        return;
      }
      // Let go while it was being attached: stopTalking has already taken
      // it off and given the floor back.
      if (!c.held) {
        c.viewer.detachMic();
        return;
      }
      setMic(track);
    }

    async function stopTalking() {
      const c = call.current;
      if (!c) return;
      c.held = false;
      const track = c.mic;
      c.mic = null;
      c.floorSeen = false;
      // Taken off and stopped rather than muted: a muted track keeps the
      // microphone open, and the phone's indicator on.
      if (track) {
        await c.viewer.detachMic();
        track.stop();
      }
      setMic(null);
      const { token: t, deviceId: d } = ctx.current;
      await api.releaseTalk(t, d, c.clientId).catch(() => {});
    }

    return { begin, end, sendWatching, startTalking, stopTalking };
  }, [detach, videoRef, audioRef]);

  // Leaving the page or switching doorbells ends the call, as on LiveKit.
  useEffect(() => detach, [detach]);
  useEffect(() => {
    detach();
  }, [deviceId, detach]);

  // A closed tab says `leave` if it can, so the doorbell is not kept up for
  // the session's grace.
  useEffect(() => {
    const onHide = () => {
      const c = call.current;
      if (c) ctx.current.signal?.send({ type: 'leave', clientId: c.clientId });
    };
    window.addEventListener('pagehide', onHide);
    return () => window.removeEventListener('pagehide', onHide);
  }, []);

  // The app's socket came back: the session goes with it straight away.
  useEffect(() => {
    const c = call.current;
    if (c && ctx.current.phase === LIVE) engine.sendWatching(c);
  }, [signal.epoch, engine]);

  // The server will not have this session back.
  useEffect(() => {
    const c = call.current;
    if (c && signal.watchEnded?.clientId === c.clientId) {
      engine.end(c, 'The live view ended. Try again to keep watching.');
    }
  }, [signal.watchEnded, engine]);

  // The doorbell's call coming up is the middle step of a start.
  useEffect(() => {
    const c = call.current;
    if (c && !c.connected) setDoorbellJoined(signal.callLive);
  }, [signal.callLive]);

  // The floor went to somebody else, or ran out: the microphone comes off.
  // Only once this session has been seen holding it - the push saying so
  // can arrive after the grant's own answer.
  useEffect(() => {
    const c = call.current;
    if (!c?.mic) return;
    if (signal.talker === me) {
      c.floorSeen = true;
      return;
    }
    if (c.floorSeen) engine.stopTalking();
  }, [signal.talker, me, engine]);

  const stop = useCallback(async () => {
    const c = call.current;
    if (c?.mic) await api.releaseTalk(token, deviceId, c.clientId).catch(() => {});
    detach();
  }, [token, deviceId, detach]);

  const viewers = useMemo(() => {
    if (phase === IDLE || phase === ERROR) return [];
    return (signal.viewers || [])
      .map((v) => ({ userId: v.userId, name: v.name || 'Someone', isMe: v.userId === me }))
      .sort((a, b) => b.isMe - a.isMe || a.name.localeCompare(b.name));
  }, [phase, signal.viewers, me]);

  const audioTracks = useMemo(() => (mic ? [...remoteAudio, mic] : remoteAudio), [mic, remoteAudio]);

  return {
    phase,
    error,
    deviceOnline,
    hasVideo: videoTrack !== null,
    unanswered,
    doorbellJoined,
    reconnecting,
    viewers,
    talking: mic !== null,
    videoTrack,
    audioTracks,
    begin: engine.begin,
    detach,
    stop,
    startTalking: engine.startTalking,
    stopTalking: engine.stopTalking,
    isIdle: phase === IDLE,
    isConnecting: phase === CONNECTING,
    isLive: phase === LIVE
  };
}
