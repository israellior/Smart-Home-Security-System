import { useCallback, useEffect, useRef, useState } from 'react';
import { signalUrl, backoffDelay, CLOSE_UNAUTHORIZED } from '../api/signal';
import { currentAccessToken } from '../lib/auth';

/**
 * One live connection to one doorbell.
 *
 * Returns whether the hardware is on the other end right now, and the
 * most recent event pushed to us. Callers merge `lastEvent` into their
 * own list rather than being handed a callback, because a callback
 * captured at connect time goes stale the moment the component
 * re-renders - and the fix for that (a ref) is the same amount of code in
 * every caller instead of none.
 *
 * `connected` is null until the socket says otherwise, so a caller can
 * tell "not connected" from "we don't know yet" and avoid flashing the
 * wrong status on load.
 */
export function useDeviceSignal(token, deviceId) {
  const [connected, setConnected] = useState(null);
  const [lastEvent, setLastEvent] = useState(null);
  // A clip that finished uploading, kept apart from lastEvent on purpose:
  // it fills in an alert that is already listed, and anything counting
  // unread events off lastEvent must not count it as a new one.
  const [lastClip, setLastClip] = useState(null);
  // A row somebody saved or unsaved - the whole event as it now stands.
  // Apart from lastEvent for the same reason as lastClip: it is not news.
  const [lastSaved, setLastSaved] = useState(null);
  // Who is recording the live view, `{ userId, name }` or null. Pushed on
  // every change, so only one person is ever offered the Rec button.
  const [recorder, setRecorder] = useState(null);
  // The doorbell's software as the server last described it - version,
  // the update in flight, automatic or not. Null until something changes;
  // the device record carries the state as it was when the page loaded.
  const [software, setSoftware] = useState(null);
  // Whose voice is coming out of the doorbell - a user id, or null.
  const [talker, setTalker] = useState(null);
  // The doorbell's Wi-Fi signal in dBm, as it last reported it. Null when
  // it has not said, is not on Wi-Fi, or is not connected at all.
  const [rssi, setRssi] = useState(null);
  // The network it is on, with the signal. Null for the same reasons.
  const [ssid, setSsid] = useState(null);
  // A Wi-Fi scan's results, and the last word on a move to another network.
  const [wifiNetworks, setWifiNetworks] = useState(null);
  const [wifiStatus, setWifiStatus] = useState(null);
  // The saved faces changed - somebody added or removed one, or the doorbell
  // finished learning them. Carries no list: whoever shows faces fetches it
  // again. A fresh object each time, so the same revision twice still counts.
  const [facesChanged, setFacesChanged] = useState(null);
  // Who has a KVS live view of this doorbell open, `[{ userId, name }]`,
  // once each, and whether its call is up - both from the server, which is
  // the only one that knows. A LiveKit doorbell's viewers come from its room.
  const [viewers, setViewers] = useState([]);
  const [callLive, setCallLive] = useState(false);
  // The server has no live-view session by this client id any more and
  // will not open it again, `{ clientId, at }`.
  const [watchEnded, setWatchEnded] = useState(null);
  // Counts the socket's hellos: a live view says `watching` again at once on
  // a new one, so its session is never left on the socket that closed.
  const [epoch, setEpoch] = useState(0);

  // The open socket, once its hello has been accepted - frames before that
  // are dropped by the server.
  const ready = useRef(null);

  /** A frame to the server, if the socket is up. False if it was not sent. */
  const send = useCallback((frame) => {
    const socket = ready.current;
    if (!socket || socket.readyState !== WebSocket.OPEN) return false;
    socket.send(JSON.stringify(frame));
    return true;
  }, []);

  useEffect(() => {
    if (!token || !deviceId) return undefined;

    // Cleared on every (re)subscribe, so switching doorbells cannot carry
    // the previous one's last event or presence across. Without this,
    // navigating from a connected doorbell to a disconnected one would
    // show the new one as connected until its socket disagreed.
    setConnected(null);
    setLastEvent(null);
    setLastClip(null);
    setLastSaved(null);
    setRecorder(null);
    setTalker(null);
    setRssi(null);
    setSsid(null);
    setWifiNetworks(null);
    setWifiStatus(null);
    setSoftware(null);
    setFacesChanged(null);
    setViewers([]);
    setCallLive(false);
    setWatchEnded(null);
    ready.current = null;

    let socket = null;
    let retryTimer = null;
    let attempt = 0;
    let abandoned = false;

    function open() {
      const opened = new WebSocket(signalUrl());
      socket = opened;

      // The session's access token as it is now. The `token` this hook is
      // given names the session and can be hours old - Cognito replaces the
      // access token every hour, and a reconnect long after would otherwise
      // say hello with one that ran out, and be refused for good.
      opened.onopen = async () => {
        const current = (await currentAccessToken().catch(() => null)) || token;
        if (opened.readyState === WebSocket.OPEN) {
          opened.send(JSON.stringify({ type: 'hello', role: 'browser', deviceId, token: current }));
        }
      };

      socket.onmessage = (message) => {
        let frame;
        try {
          frame = JSON.parse(message.data);
        } catch (err) {
          return;
        }

        switch (frame.type) {
          case 'hello-ok':
            // Only now is the connection actually usable, so the backoff
            // resets here rather than in onopen: a socket that opens and
            // is immediately rejected has not succeeded at anything, and
            // resetting there would retry it at full speed forever.
            attempt = 0;
            ready.current = opened;
            setEpoch((n) => n + 1);
            setConnected(Boolean(frame.connected));
            setRecorder(frame.recorder ?? null);
            setTalker(frame.talker ?? null);
            setViewers(Array.isArray(frame.viewers) ? frame.viewers : []);
            setCallLive(frame.callLive === true);
            setRssi(frame.rssi ?? null);
            setSsid(frame.ssid ?? null);
            break;
          case 'presence':
            setConnected(Boolean(frame.connected));
            // The signal belonged to the connection that just went. A
            // doorbell coming back reports it again within moments.
            if (!frame.connected) {
              setRssi(null);
              setSsid(null);
            }
            break;
          case 'link':
            setRssi(frame.rssi ?? null);
            setSsid(frame.ssid ?? null);
            break;
          case 'wifi-networks':
            setWifiNetworks({ networks: frame.networks || [], current: frame.current ?? null, at: Date.now() });
            break;
          case 'wifi-status':
            setWifiStatus(frame);
            break;
          case 'talk-floor':
            setTalker(frame.userId ?? null);
            break;
          case 'software': {
            const { type, ...rest } = frame;
            setSoftware(rest);
            break;
          }
          case 'event':
            setLastEvent(frame.event);
            break;
          case 'clip':
            setLastClip({ eventId: frame.eventId, clip: frame.clip });
            break;
          case 'event-saved':
            setLastSaved(frame.event);
            break;
          case 'record-floor':
            setRecorder(frame.recorder ?? null);
            break;
          case 'faces-changed':
            setFacesChanged({ revision: frame.revision ?? null, at: Date.now() });
            break;
          case 'viewers':
            setViewers(Array.isArray(frame.viewers) ? frame.viewers : []);
            break;
          case 'call-live':
            setCallLive(frame.live === true);
            break;
          case 'watch-ended':
            setWatchEnded({ clientId: frame.clientId, at: Date.now() });
            break;
          default:
            break;
        }
      };

      socket.onclose = (closeEvent) => {
        if (ready.current === opened) ready.current = null;
        setConnected(null);
        setRssi(null);
        setSsid(null);
        if (abandoned) return;

        // A rejected credential is a permanent answer - the same rule the
        // device side follows. Reconnecting cannot make it true, so this
        // stops rather than looping.
        if (closeEvent.code === CLOSE_UNAUTHORIZED) return;

        retryTimer = setTimeout(open, backoffDelay(attempt));
        attempt += 1;
      };

      // Without this the browser logs an uncaught error for what is a
      // routine event - a server restart, a laptop lid closing. onclose
      // follows and does the actual recovery.
      socket.onerror = () => {};
    }

    open();

    return () => {
      abandoned = true;
      clearTimeout(retryTimer);
      // 1000 = a normal closure. Anything else and the server would treat
      // a page navigation as an abnormal drop.
      if (socket && socket.readyState <= WebSocket.OPEN) socket.close(1000, 'Navigated away');
    };
  }, [token, deviceId]);

  return {
    connected,
    lastEvent,
    lastClip,
    lastSaved,
    recorder,
    talker,
    rssi,
    ssid,
    wifiNetworks,
    wifiStatus,
    software,
    facesChanged,
    viewers,
    callLive,
    watchEnded,
    epoch,
    send
  };
}
