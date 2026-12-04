/**
 * One viewer's side of a doorbell's KVS call: the socket to the doorbell's
 * signaling channel, and the peer connection to AWS's storage session.
 *
 * The server does everything that needs AWS credentials - it signs the URL
 * this socket opens, under a client ID it chose, and it is what tells the
 * storage session to take this viewer on. All this does is answer: each
 * offer that arrives on the socket gets an answer and a peer connection.
 *
 * KVS's signaling protocol is small enough to speak directly - JSON over a
 * WebSocket, each payload base64-encoded JSON - so there is no SDK here.
 *
 * Three things learned the hard way, by the doorbell's side of this:
 *
 *   - **A new offer is a new session.** The first one, the doorbell's own
 *     rejoin (it has to every hour), or the server joining this viewer again
 *     after a drop: each comes from a storage session the last peer
 *     connection was not part of, so each gets a new one.
 *   - **Candidates can arrive before their offer** - the storage session's
 *     usually does. Nothing in a candidate message says which offer it
 *     belongs to, so the last few seconds of them are kept and given to
 *     whichever offer comes next. A candidate given to the wrong session is
 *     harmless; one dropped is a call that never connects.
 *   - **The microphone is attached, never negotiated.** The answer offers to
 *     send audio from the start; talking puts the microphone on the sender
 *     (replaceTrack) and stopping takes it off. No renegotiation, which the
 *     storage session would not do anyway.
 *   - **Something must always be sent.** The storage session sends a viewer
 *     nothing at all - picture or sound - until the viewer has sent it audio
 *     (measured on porch-2: connected and empty until silence went on the
 *     sender, both arriving within two seconds after). So whenever the
 *     microphone is not on the sender, silence is (lib/silence.js).
 */

// How long a candidate is kept for an offer that has not arrived yet.
const CANDIDATE_MEMORY_MS = 10_000;

const encode = (payload) => btoa(JSON.stringify(payload));
const decode = (text) => JSON.parse(atob(text));

export class KvsViewer {
  /**
   * `onTrack(kind, track)` for each track of each session; `onState(state)`
   * with the peer connection's connectionState; `onSocketClosed()` when the
   * socket to the channel closes without close() - AWS closes it after an
   * hour, or when idle, and the caller asks the server for a new URL.
   * `silence` is the track sent while not talking (lib/silence.js); the
   * caller owns it and stops it.
   */
  constructor({ iceServers, silence = null, onTrack, onState, onSocketClosed }) {
    this.iceServers = iceServers;
    this.silence = silence;
    this.onTrack = onTrack;
    this.onState = onState;
    this.onSocketClosed = onSocketClosed;
    this.ws = null;
    this.pc = null;
    this.audioSender = null;
    this.mic = null;
    this.candidates = []; // { candidate, at }
    this.closed = false;
  }

  /** Fresh TURN servers, for the next session. They expire in minutes. */
  setIceServers(iceServers) {
    this.iceServers = iceServers;
  }

  /**
   * Opens the socket to the channel - or replaces it, keeping the peer
   * connection, which never depended on it. Resolves once it is open.
   */
  connect(url) {
    if (this.ws) {
      this.ws.onclose = null;
      this.ws.close();
    }
    return new Promise((resolve, reject) => {
      const ws = new WebSocket(url);
      this.ws = ws;
      let opened = false;
      ws.onopen = () => {
        opened = true;
        resolve();
      };
      ws.onerror = () => {};
      ws.onclose = () => {
        if (this.ws !== ws) return;
        this.ws = null;
        if (!opened) reject(new Error('Could not reach the doorbell’s video channel'));
        else if (!this.closed) this.onSocketClosed?.();
      };
      ws.onmessage = ({ data }) => {
        if (this.ws === ws) this.receive(data).catch((err) => console.warn('KVS:', err.message));
      };
    });
  }

  get socketOpen() {
    return this.ws?.readyState === WebSocket.OPEN;
  }

  send(action, payload) {
    if (!this.socketOpen) return;
    // No recipient: a viewer only ever talks to the master, here the
    // storage session.
    this.ws.send(JSON.stringify({ action, messagePayload: encode(payload) }));
  }

  async receive(data) {
    if (!data) return;
    let msg;
    try {
      msg = JSON.parse(data);
    } catch {
      return;
    }
    if (!msg.messagePayload) return; // a status, nothing to act on
    const payload = decode(msg.messagePayload);
    if (msg.messageType === 'SDP_OFFER') await this.answer(payload);
    else if (msg.messageType === 'ICE_CANDIDATE') await this.candidate(payload);
  }

  async candidate(candidate) {
    const now = Date.now();
    this.candidates = this.candidates.filter((c) => now - c.at < CANDIDATE_MEMORY_MS);
    this.candidates.push({ candidate, at: now });
    if (this.pc?.remoteDescription) await this.pc.addIceCandidate(candidate).catch(() => {});
  }

  async answer(offer) {
    this.pc?.close();
    const pc = new RTCPeerConnection({ iceServers: this.iceServers });
    this.pc = pc;
    this.audioSender = null;
    const current = () => this.pc === pc && !this.closed;

    pc.ontrack = (e) => {
      if (current()) this.onTrack(e.track.kind, e.track);
    };
    pc.onconnectionstatechange = () => {
      if (current()) this.onState(pc.connectionState);
    };
    pc.onicecandidate = ({ candidate }) => {
      if (candidate && current()) this.send('ICE_CANDIDATE', candidate.toJSON());
    };

    await pc.setRemoteDescription(offer);
    if (!current()) return;

    // Sending audio from the first answer: the microphone if talking, and
    // silence otherwise, without which nothing comes back.
    const audio = pc.getTransceivers().find((t) => t.receiver.track.kind === 'audio');
    if (audio) {
      audio.direction = 'sendrecv';
      this.audioSender = audio.sender;
      await audio.sender.replaceTrack(this.mic ?? this.silence);
    }

    const recent = Date.now() - CANDIDATE_MEMORY_MS;
    for (const { candidate, at } of this.candidates) {
      if (at >= recent) await pc.addIceCandidate(candidate).catch(() => {});
    }

    await pc.setLocalDescription(await pc.createAnswer());
    if (current()) this.send('SDP_ANSWER', pc.localDescription.toJSON());
  }

  /** Talking: the microphone onto the sender, now and for any later session. */
  async attachMic(track) {
    this.mic = track;
    if (this.audioSender) await this.audioSender.replaceTrack(track);
  }

  /** Silence back on the sender in its place. */
  async detachMic() {
    this.mic = null;
    if (this.audioSender) await this.audioSender.replaceTrack(this.silence).catch(() => {});
  }

  close() {
    this.closed = true;
    this.mic = null;
    if (this.ws) {
      this.ws.onclose = null;
      this.ws.close();
      this.ws = null;
    }
    this.pc?.close();
    this.pc = null;
  }
}
