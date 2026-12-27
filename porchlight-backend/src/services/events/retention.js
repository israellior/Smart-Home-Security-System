import { RETENTION_MS } from '../../models/Event.js';

/**
 * Activity keeps what nobody saved for a week (RETENTION_MS in Event.js).
 *
 * The hourly sweep that deletes the rest - the row, its clip in the bucket
 * and the Clip record - is the Python server's since 2026-12-27, when events
 * moved there (porchlight-server/src/porchlight/events/_retention.py, the
 * same order and guards this file's sweep had). What stays is the cutoff,
 * for listEvents while Node keeps its events routes as the way back.
 */

/** The oldest `receivedAt` an unsaved row may have and still be shown. */
export function retentionCutoff(now = Date.now()) {
  return new Date(now - RETENTION_MS);
}
