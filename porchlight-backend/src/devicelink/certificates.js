import { setTimeout as sleep } from 'node:timers/promises';
import {
  CreateCertificateFromCsrCommand,
  DescribeThingCommand,
  CreateThingCommand,
  DeleteThingCommand,
  AttachPolicyCommand,
  DetachPolicyCommand,
  ListAttachedPoliciesCommand,
  AttachThingPrincipalCommand,
  DetachThingPrincipalCommand,
  ListThingPrincipalsCommand,
  UpdateCertificateCommand,
  DeleteCertificateCommand
} from '@aws-sdk/client-iot';
import { Device } from '../models/Device.js';
import { iot, iotEndpoint, devicePolicy } from '../config/deviceLink.js';
import { prepareVideo } from '../services/media/calls.js';

/**
 * A doorbell's identity at IoT Core: its certificate, issued here in
 * exchange for its credential.
 *
 * The doorbell makes its own key and sends only a signing request, so the
 * private key never leaves it - not to us, not to AWS, not onto the card.
 * This signs the request through IoT Core, makes sure the doorbell's thing
 * exists, and attaches both: the thing, because the device policy allows a
 * connection only under the name of the thing its certificate belongs to;
 * the policy, because it is what a certificate may do at all.
 *
 * The credential stays the root of trust. It is minted only by
 * scripts/mint-device.mjs and replaced only by re-flashing; a certificate
 * is derived from it, and anything that takes the credential away - the
 * doorbell deleted, or re-minted - retires the certificate too. A stolen
 * credential gains nothing here it did not already have: it already speaks
 * for the doorbell on every other path.
 *
 * One live certificate per doorbell. Each new one retires the last, but
 * only once it is attached and working, so a failure halfway leaves the old
 * one in place. And at most one every ISSUE_EVERY_MS, so a doorbell stuck
 * asking - or someone asking with its credential - cannot mint a pile of
 * them.
 */

export const ISSUE_EVERY_MS = 10 * 60 * 1000;

// A P-256 or RSA-2048 request is well under a kilobyte or two.
const MAX_CSR_CHARS = 4096;
const CSR_PEM = /^-----BEGIN CERTIFICATE REQUEST-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE REQUEST-----\r?\n?$/;

/** A refusal with an HTTP status, for the controller to pass on as is. */
export class CertificateRefused extends Error {
  constructor(status, message, retryAfter = null) {
    super(message);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

/**
 * Issues `device` a certificate for the signing request `csr`. Returns
 * { certificate, endpoint }: the PEM to connect with, and where to connect.
 * Throws CertificateRefused for an answer the doorbell should act on as
 * given, anything else for a failure that may pass.
 */
export async function issueCertificate(device, csr) {
  if (!iot) throw new CertificateRefused(503, 'This server does not connect doorbells through IoT Core');
  if (typeof csr !== 'string' || csr.length > MAX_CSR_CHARS || !CSR_PEM.test(csr.trim() + '\n')) {
    throw new CertificateRefused(400, 'Expected a PEM certificate signing request in `csr`');
  }

  // The claim on issuing, in the write itself, so two requests at once
  // cannot both get one.
  const now = new Date();
  const previous = device.iotCertificateIssuedAt ?? null;
  const claimed = await Device.findOneAndUpdate(
    {
      _id: device._id,
      $or: [
        { iotCertificateIssuedAt: null },
        { iotCertificateIssuedAt: { $lte: new Date(now.getTime() - ISSUE_EVERY_MS) } }
      ]
    },
    { $set: { iotCertificateIssuedAt: now } }
  );
  if (!claimed) {
    const since = previous ? now - previous : 0;
    const wait = Math.max(1, Math.ceil((ISSUE_EVERY_MS - since) / 1000));
    throw new CertificateRefused(429, 'This doorbell was issued a certificate moments ago', wait);
  }
  // Our failure is no reason for the doorbell to wait out the ten minutes.
  const giveBack = () =>
    Device.updateOne({ _id: device._id, iotCertificateIssuedAt: now }, { $set: { iotCertificateIssuedAt: previous } }).catch(
      () => {}
    );

  const thingName = device.deviceId;
  let issued;
  try {
    issued = await iot.send(new CreateCertificateFromCsrCommand({ certificateSigningRequest: csr, setAsActive: true }));
  } catch (err) {
    await giveBack();
    if (err.name === 'InvalidRequestException') {
      throw new CertificateRefused(400, `The signing request was refused: ${err.message}`);
    }
    throw err;
  }

  try {
    await ensureThing(thingName);
    await iot.send(new AttachPolicyCommand({ policyName: devicePolicy, target: issued.certificateArn }));
    await iot.send(new AttachThingPrincipalCommand({ thingName, principal: issued.certificateArn }));
  } catch (err) {
    // A certificate that is active but not attached is good for nothing
    // and must not be left lying about, live.
    await retire(issued.certificateArn, thingName).catch((e) =>
      console.error(`IoT: could not retire half-issued certificate for ${thingName}: ${e.name} ${e.message}`)
    );
    await giveBack();
    throw err;
  }

  await Device.updateOne({ _id: device._id }, { $set: { iotCertificateId: issued.certificateId } });

  // Only now the old ones: the doorbell holds a working certificate before
  // its last one stops working.
  const retired = await retireAll(thingName, { keep: issued.certificateArn });
  console.log(
    `IoT: certificate ${issued.certificateId.slice(0, 10)}... issued to ${thingName}` +
      (retired ? `, ${retired} older one(s) retired` : '')
  );

  // Its KVS channel and stream, the certificate being what reaches them.
  // Not awaited: the doorbell is waiting on its certificate, and a channel
  // that failed to be made here is made at its first live view.
  if (!device.video?.channelArn) prepareVideo(device);

  return { certificate: issued.certificatePem, endpoint: iotEndpoint };
}

/**
 * Retires every certificate of a doorbell's thing - all but `keep` - and,
 * with deleteThing, the thing itself. For a doorbell deleted or re-minted:
 * whatever its credential was exchanged for goes with the credential.
 * Returns how many certificates it retired. Best-effort per certificate:
 * one that will not go is logged and the rest still are.
 */
export async function retireAll(thingName, { keep = null, deleteThing = false } = {}) {
  if (!iot || !thingName) return 0;
  let retired = 0;
  for (const arn of await certificatesOf(thingName)) {
    if (arn === keep) continue;
    try {
      await retire(arn, thingName);
      retired++;
    } catch (err) {
      console.error(`IoT: could not retire ${arn.split('/').pop().slice(0, 10)}... of ${thingName}: ${err.name} ${err.message}`);
    }
  }
  if (deleteThing) {
    await settled(() => iot.send(new DeleteThingCommand({ thingName })), 'ResourceNotFoundException');
  }
  return retired;
}

async function certificatesOf(thingName) {
  const found = [];
  let nextToken;
  try {
    do {
      const page = await iot.send(new ListThingPrincipalsCommand({ thingName, nextToken }));
      found.push(...(page.principals ?? []).filter((arn) => arn.includes(':cert/')));
      nextToken = page.nextToken;
    } while (nextToken);
  } catch (err) {
    if (err.name === 'ResourceNotFoundException') return [];
    throw err;
  }
  return found;
}

async function ensureThing(thingName) {
  try {
    await iot.send(new DescribeThingCommand({ thingName }));
  } catch (err) {
    if (err.name !== 'ResourceNotFoundException') throw err;
    try {
      await iot.send(new CreateThingCommand({ thingName }));
    } catch (e) {
      // Made by a request a moment ahead of this one.
      if (e.name !== 'ResourceAlreadyExistsException') throw e;
    }
  }
}

/**
 * One certificate, out of service for good. Deactivated first: from that
 * moment it cannot be used to connect, whatever happens to the rest. Then
 * detached from its thing and its policies, which AWS requires before a
 * delete - and which it applies a moment late, hence settled().
 */
async function retire(certificateArn, thingName) {
  const certificateId = certificateArn.split('/').pop();
  await iot.send(new UpdateCertificateCommand({ certificateId, newStatus: 'INACTIVE' }));
  await iot.send(new DetachThingPrincipalCommand({ thingName, principal: certificateArn })).catch((err) => {
    if (err.name !== 'ResourceNotFoundException') throw err;
  });
  const { policies = [] } = await iot.send(new ListAttachedPoliciesCommand({ target: certificateArn }));
  for (const { policyName } of policies) {
    await iot.send(new DetachPolicyCommand({ policyName, target: certificateArn }));
  }
  await settled(() => iot.send(new DeleteCertificateCommand({ certificateId })), 'ResourceNotFoundException');
}

/**
 * Runs `call` until AWS stops saying the thing is still attached - its
 * detaches take a few seconds to be seen. `gone` is the error that means
 * there was nothing to do.
 */
async function settled(call, gone) {
  for (let attempt = 1; ; attempt++) {
    try {
      return await call();
    } catch (err) {
      if (err.name === gone) return undefined;
      const stillAttached = err.name === 'DeleteConflictException' || err.name === 'InvalidRequestException';
      if (!stillAttached || attempt >= 5) throw err;
      await sleep(1500 * attempt);
    }
  }
}
