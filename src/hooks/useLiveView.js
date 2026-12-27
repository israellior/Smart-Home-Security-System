import { useCallback, useEffect, useRef, useState } from 'react';
import { api } from '../api/client';
import { useAuth } from '../context/AuthContext';
import { useDeviceLive } from '../components/DeviceLayout';
import { makeSilence } from '../lib/silence';
import { useKvsCall } from './useKvsCall';

/**
 * One live connection to one doorbell's camera and microphone.
 *
 * Returns refs to attach to a <video> and an <audio>, the connection phase,
 * who is watching, and a push-to-talk pair. Nothing starts until start() is
 * called, because opening a camera feed is a decision, not a side effect of
 * visiting a page.
 *
 * POST /live opens a viewer session, and its answer is handed to useKvsCall,
 * which runs the call. This hook owns the asking - the phase while the
 * server answers, and its error if it refuses - and the refs, so the call
 * has elements to attach to from its first track.
 */

export function useLiveView(token, deviceId) {
  const { user } = useAuth();
  const signal = useDeviceLive();
  const videoRef = useRef(null);
  const audioRef = useRef(null);

  const kvs = useKvsCall(token, deviceId, { videoRef, audioRef, signal, me: user?.id ?? null });

  // Asking the server - before the call has anything to do.
  const [asking, setAsking] = useState(false);
  const [askError, setAskError] = useState(null);
  // Bumped by anything that makes an answer still on its way stale.
  const attempt = useRef(0);

  useEffect(() => {
    attempt.current += 1;
    setAsking(false);
    setAskError(null);
  }, [deviceId]);

  const { begin: beginKvs, detach: detachKvs, stop: stopKvs } = kvs;

  const start = useCallback(async () => {
    const mine = ++attempt.current;
    // Before anything is awaited, while this is still the press: a KVS
    // viewer has to send audio before anything comes back, and phones start
    // Web Audio only from a gesture.
    const silence = makeSilence();
    setAskError(null);
    setAsking(true);
    let grant;
    try {
      // Asking is also what wakes the doorbell, so this is the moment the
      // call starts.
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
    beginKvs(grant, silence);
  }, [token, deviceId, beginKvs]);

  const stop = useCallback(async () => {
    attempt.current += 1;
    setAsking(false);
    setAskError(null);
    await stopKvs();
  }, [stopKvs]);

  /**
   * Ask again. Cheap and idempotent on both sides - the server hands out a
   * new way in and asks the doorbell again, and a doorbell already in a call
   * stays in it - so this is a plain teardown and restart.
   */
  const retry = useCallback(async () => {
    detachKvs();
    await start();
  }, [detachKvs, start]);

  // begin and detach are this hook's business, not the page's.
  const { begin, detach, ...active } = kvs;
  const face = { ...active, videoRef, audioRef, start, retry, stop };

  if (asking) {
    return { ...face, phase: 'connecting', error: null, isIdle: false, isConnecting: true, isLive: false };
  }
  if (askError) {
    return { ...face, phase: 'error', error: askError, isIdle: false, isConnecting: false, isLive: false };
  }
  return face;
}
