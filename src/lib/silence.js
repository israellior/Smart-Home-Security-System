/**
 * An audio track of silence, made with Web Audio - no microphone, no
 * permission prompt, no recording indicator.
 *
 * A KVS viewer needs one. AWS's storage session sends a viewer nothing -
 * no picture, no sound - until that viewer has sent it audio: measured on
 * porch-2, a viewer whose answer offered to send audio but sent none sat
 * connected and empty, and the picture and the doorbell's sound both arrived
 * within two seconds of silence going on its sender. So a viewer sends this
 * whenever it is not talking (lib/kvsViewer.js).
 *
 * Made in the press that starts the live view, before anything is awaited:
 * phone browsers, Safari above all, let a page start Web Audio only from a
 * user's gesture. Returns null where there is no Web Audio at all.
 */
export function makeSilence() {
  const Context = window.AudioContext || window.webkitAudioContext;
  if (!Context) return null;
  const context = new Context();
  const tone = context.createOscillator();
  const mute = context.createGain();
  mute.gain.value = 0;
  const out = context.createMediaStreamDestination();
  tone.connect(mute).connect(out);
  tone.start();
  // Created suspended when the browser did not count this as a gesture.
  if (context.state === 'suspended') context.resume().catch(() => {});
  const track = out.stream.getAudioTracks()[0];
  return {
    track,
    close() {
      track.stop();
      context.close().catch(() => {});
    }
  };
}
