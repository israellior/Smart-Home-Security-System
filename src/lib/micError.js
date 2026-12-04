/*
 * Microphone trouble, in words a person can act on. Shared by both live-view
 * engines (useLiveKitCall, useKvsCall).
 */

/**
 * What to tell someone whose microphone did not open.
 *
 * The browser's own wording is no help. WebKit's NotAllowedError says
 * "possibly because the user denied permission" to people who were never
 * asked, and the usual real cause on a phone is an in-app browser - a link
 * opened from Gmail, WhatsApp or the Google app - that has no microphone
 * permission to hand out.
 */
export function micErrorMessage(err) {
  switch (err?.name) {
    case 'NotAllowedError':
      // The Google app's built-in browser (GSA in its user agent) refuses
      // without ever showing a prompt, so "allow it in your browser
      // settings" would send people looking for a setting the page never
      // offered them.
      if (/\bGSA\//.test(navigator.userAgent)) {
        return 'The Google app blocked the microphone. Open this page in Safari to talk, or turn on Microphone for Google in your iPhone Settings.';
      }
      return 'The microphone was blocked. Allow it for this site in your browser settings. If this page opened inside another app, open it in Safari or Chrome instead.';
    case 'NotFoundError':
      return 'No microphone was found on this device.';
    case 'NotReadableError':
      return 'The microphone is in use by another app.';
    default:
      return err?.message || 'The microphone could not be opened.';
  }
}

/**
 * Why there is no microphone to open at all. getUserMedia exists only in a
 * secure context: served over plain http from anything but localhost - a LAN
 * address, say - the page has no microphone while the video carries on
 * working, because receiving media has no such restriction.
 */
export function noMicrophoneMessage() {
  return window.isSecureContext
    ? 'This browser will not give the page a microphone.'
    : `No microphone: ${window.location.origin} is not a secure origin. Reach the app over https, or on localhost.`;
}
