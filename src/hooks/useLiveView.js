import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import { useAuth } from '../context/AuthContext';
import { useDeviceLive } from '../components/DeviceLayout';
import { makeSilence } from '../lib/silence';
import { useLiveKitCall } from './useLiveKitCall';
import { useKvsCall } from './useKvsCall';

/**
 * One live connection to one doorbell's camera and microphone.
 *
 * Returns refs to attach to a <video> and an <audio>, the connection phase,
 * who is watching, and a push-to-talk pair. Nothing starts until start() is
 * called, because opening a camera feed is a decision, not a side effect of
 * visiting a page.
 *
 * Two engines behind one face, until LiveKit goes: POST /live says which
 * this doorbell runs (`via`), and the answer is handed to that one -
 * useKvsCall for a doorbell on KVS, useLiveKitCall for one on a release
 * from before. Both return the same shape, so nothing that shows a live
 * view knows which it is.
 *
 * The refs are made here and lent to both, so whichever is running has
 * the elements to attach to from its first track.
 */

export function useLiveView(token, deviceId) {
  const { user } = useAuth();
  const signal = useDeviceLive();
  const videoRef = useRef(null);
  const audioRef = useRef(null);

  const kit = useLiveKitCall(token, deviceId, { videoRef, audioRef });
  const kvs = useKvsCall(token, deviceId, { videoRef, audioRef, signal, me: user?.id ?? null });

  const [via, setVia] = useState(null);
  // Asking the server - before either engine has anything to do.
  const [asking, setAsking] = useState(false);
  const [askError, setAskError] = useState(null);
  // Bumped by anything that makes an answer still on its way stale.
  const attempt = useRef(0);

  useEffect(() => {
    attempt.current += 1;
    setVia(null);
    setAsking(false);
    setAskError(null);
  }, [deviceId]);

  const { begin: beginKit, detach: detachKit, stop: stopKit } = kit;
  const { begin: beginKvs, detach: detachKvs, stop: stopKvs } = kvs;

  const start = useCallback(async () => {
    const mine = ++attempt.current;
    // Before anything is awaited, while this is still the press: a KVS
    // viewer has to send audio before anything comes back, and phones start
    // Web Audio only from a gesture. Not needed on LiveKit, and closed then.
    const silence = makeSilence();
    setAskError(null);
    setAsking(true);
    let grant;
    try {
      // Asking is also what wakes the doorbell, so this is the moment the
      // call starts, whichever way it goes.
      grant = await api.startLive(token, deviceId);
    } catch (err) {
      silence?.close();
      if (attempt.current === mine) {
        setAsking(false);
        setAskError(err.message);
      }
      return;
    }
    if (attempt.current !== mine) {
      silence?.close();
      return;
    }
    setAsking(false);
    if (grant.via === 'kvs') {
      setVia('kvs');
      beginKvs(grant, silence);
    } else {
      silence?.close();
      setVia('livekit');
      beginKit(grant);
    }
  }, [token, deviceId, beginKit, beginKvs]);

  const stop = useCallback(async () => {
    attempt.current += 1;
    setAsking(false);
    setAskError(null);
    await (via === 'kvs' ? stopKvs() : stopKit());
  }, [via, stopKit, stopKvs]);

  /**
   * Ask again. Cheap and idempotent on both sides - the server hands out a
   * new way in and asks the doorbell again, and a doorbell already in a call
   * stays in it - so this is a plain teardown and restart.
   */
  const retry = useCallback(async () => {
    detachKit();
    detachKvs();
    await start();
  }, [detachKit, detachKvs, start]);

  // begin and detach are this hook's business, not the page's.
  const { begin, detach, ...active } = via === 'kvs' ? kvs : kit;
  const face = { ...active, videoRef, audioRef, start, retry, stop };

  if (asking) {
    return { ...face, phase: 'connecting', error: null, isIdle: false, isConnecting: true, isLive: false };
  }
  if (askError) {
    return { ...face, phase: 'error', error: askError, isIdle: false, isConnecting: false, isLive: false };
  }
  return face;
}
