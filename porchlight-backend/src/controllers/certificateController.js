import { issueCertificate, CertificateRefused } from '../devicelink/certificates.js';

/**
 * A doorbell asking for its IoT Core certificate: its own signing request
 * in, the certificate and where to connect out. Behind requireDevice, so the
 * credential has been checked and names the doorbell in the path - a
 * doorbell can only ever be issued its own.
 *
 * The answers the bridge acts on:
 *   200  { certificate, endpoint }  - connect with it
 *   400  the request is malformed   - a bug on the doorbell; asking again will not help
 *   401  (from requireDevice)       - the credential is gone: deleted or re-minted. Permanent.
 *   429  Retry-After                - one was issued moments ago
 *   503                             - ours, and may pass: ask again later
 */
export async function issueIotCertificate(req, res) {
  try {
    return res.json(await issueCertificate(req.hardware, req.body?.csr));
  } catch (err) {
    if (err instanceof CertificateRefused) {
      if (err.retryAfter) res.set('Retry-After', String(err.retryAfter));
      return res.status(err.status).json({ error: err.message });
    }
    console.error(`IoT: no certificate for ${req.hardware.deviceId}: ${err.name} ${err.message}`);
    return res.status(503).json({ error: 'A certificate cannot be issued right now; ask again later' });
  }
}
