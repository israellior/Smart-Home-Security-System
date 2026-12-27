import mongoose from 'mongoose';

// One document per physical doorbell. Who can see it is no longer a
// field here - it lives in the Membership collection, so a device can be
// shared with more than one account (a household) and a single account
// can hold more than one doorbell.
const firmwareSchema = new mongoose.Schema(
  {
    version: { type: String, default: null },
    updater: { type: Boolean, default: false },
    // Can be moved to another wi-fi network from the app.
    wifi: { type: Boolean, default: false },
    // Runs its live calls through KVS (porchlight-call) when the server
    // asks it to. One that does not - a release from before KVS - has no
    // live view until it updates.
    kvsCall: { type: Boolean, default: false },
    reportedAt: { type: Date, default: null }
  },
  { _id: false }
);

export const UPDATE_STATES = [
  'sent', // offered; the doorbell has not said anything yet
  'downloading',
  'installing',
  'rebooting',
  'trial', // back up on the new version, not yet past the rollback window
  'done',
  'failed', // never got as far as rebooting into it
  'rolled-back' // booted it, it was not healthy, the doorbell went back
];

const updateSchema = new mongoose.Schema(
  {
    state: { type: String, enum: UPDATE_STATES, required: true },
    version: { type: String, required: true },
    fromVersion: { type: String, default: null },
    error: { type: String, default: null },
    // 0..1 while downloading, so the app can show how far along it is.
    progress: { type: Number, default: null },
    startedAt: { type: Date, required: true },
    // When the state last changed - what a timeout is measured from.
    changedAt: { type: Date, required: true },
    finishedAt: { type: Date, default: null }
  },
  { _id: false }
);

// What a doorbell said about faces in its last hello. Null when it said
// nothing: it cannot recognise anyone, and is never sent the list.
const facesSchema = new mongoose.Schema(
  {
    // Which model makes its codes - a different one means every photo has to
    // be coded again, which the doorbell handles by reporting no revision.
    model: { type: String, default: null },
    // The list it last applied, from its hello or its faces-status.
    revision: { type: Number, default: null },
    reportedAt: { type: Date, default: null }
  },
  { _id: false }
);

// How `connected` was last decided, and what decides the next change.
//
// `via` is the transport the doorbell last connected by. A WebSocket's
// presence is this process's own, and a restart clears it; IoT Core's is
// IoT Core's, and only its own disconnect event may clear it. `version` and
// `at` are that event's versionNumber and time, which devicelink/presence.js
// orders the next one against - null and the time of the hello for the
// WebSocket, which needs neither.
const presenceSchema = new mongoose.Schema(
  {
    via: { type: String, enum: ['ws', 'iot'], required: true },
    version: { type: Number, default: null },
    at: { type: Date, required: true }
  },
  { _id: false }
);

const deviceSchema = new mongoose.Schema(
  {
    name: { type: String, required: true, trim: true, default: 'Front Door' },
    location: { type: String, trim: true, default: '' },
    sensitivity: {
      type: String,
      enum: ['low', 'standard', 'high'],
      default: 'standard'
    },
    // Notification preferences used to live here. They moved to
    // Membership, because they belong to a person's relationship with a
    // doorbell rather than to the doorbell itself - see
    // scripts/migrate-notification-prefs.mjs.
    //
    // Whether the hardware is connected *right now*. Written by whichever
    // way it connects: the signaling socket's hello and close, or IoT
    // Core's connect and disconnect events - see `presence` below.
    connected: { type: Boolean, default: false },
    presence: { type: presenceSchema, default: null },
    // The code another user types to join this device - a flatmate, a
    // neighbour, someone who feeds the cat.
    //
    // Optional, and that is the A6 change: a share code is no longer a
    // factory artifact. It used to be minted with the hardware and
    // printed alongside the credential, which made the code that grants
    // permanent access to a camera something anyone could read off the
    // back of a case. Now the owner generates one inside the app when
    // they actually want to share, revokes it by unsetting this, and
    // rotates it by generating another. Nothing prints it.
    //
    // The one-time code that ships on the hardware is claimCodeHash
    // below, and the two must never be conflated - see
    // utils/claimCode.js for what that would cost.
    //
    // Uniqueness is a partial index rather than `unique: true` here, for
    // the reason spelled out under deviceId: a plain unique index
    // collides on the *second* device with no share code.
    shareCode: { type: String, default: undefined },

    // --- Hardware identity ---------------------------------------------
    //
    // Everything above describes a doorbell as the app knows it.
    // Everything below is about a real Pi, and is written once by
    // scripts/mint-device.mjs when the hardware is built.
    //
    // A device does not enrol itself over the network and takes no part
    // in deciding who owns it. It is provisioned with a credential,
    // boots, authenticates and reports - whether or not anyone has
    // claimed it yet. Ownership is a separate question, answered by
    // Membership.

    // The device's own name for itself - "porch-1". Distinct from `name`,
    // which a user can rename to "Back Gate" on a whim. This one appears
    // in URLs, in the alert payloads the daemon sends, and inside the
    // credential, so it is a lowercase slug and it does not change.
    deviceId: { type: String, default: undefined },

    // SHA-256 of the device's credential secret. Never the plaintext:
    // that is printed once at mint time and is unrecoverable afterwards,
    // so a dump of this collection does not let anyone speak as a
    // doorbell. See utils/deviceCredential.js for why SHA-256, not bcrypt.
    credentialHash: { type: String, default: null },

    provisionedAt: { type: Date, default: null },

    // The certificate it connects to IoT Core with, issued in exchange for
    // the credential (devicelink/certificates.js), and when. One live
    // certificate per doorbell; the time is what holds issuing to one every
    // ten minutes.
    iotCertificateId: { type: String, default: null },
    iotCertificateIssuedAt: { type: Date, default: null },

    // Its KVS signaling channel and stream, both porchlight-<deviceId>, made
    // by this server (config/video.js) and kept here so a viewer joining
    // costs no lookup. Null until made - with its first certificate, or its
    // first live view.
    video: {
      type: new mongoose.Schema({ channelArn: String, streamArn: String }, { _id: false }),
      default: null
    },

    // When the hardware last authenticated against us. Deliberately not
    // named lastSeenAt: Membership.lastSeenAt is a *person's* read
    // watermark, and two fields with one name across two collections is
    // how the wrong one ends up in a query.
    lastContactAt: { type: Date, default: null },

    // --- Claiming -------------------------------------------------------
    //
    // The one-time code that turns a boxed doorbell into somebody's
    // doorbell. Generated at mint time, printed on the sticker, shown on
    // the setup page, and consumed by the first successful claim.
    //
    // Keyed hash, not a bare digest: a six-character code has about
    // thirty bits in it, so an unsalted SHA-256 column is readable
    // straight out of a database dump by anyone willing to spend a minute
    // on it. utils/claimCode.js has the full argument.
    claimCodeHash: { type: String, default: null },

    // When the code was spent. Non-null is what makes a second person
    // holding the same photograph get "that code has already been used"
    // rather than a second membership. Kept rather than just clearing the
    // hash, because "already claimed" and "never had a code" want
    // different answers, and support needs to know which happened.
    claimedAt: { type: Date, default: null },

    // --- Software ------------------------------------------------------
    // See services/updates/index.js for how these move.

    // What the doorbell reported in its last hello: the RAUC bundle
    // version that put its running system there (null for the system
    // flashed at the factory), and whether it has the updater at all - a
    // doorbell on a release from before updates ignores the update frame,
    // so it is never sent one.
    firmware: { type: firmwareSchema, default: null },

    // The network this doorbell raises when it has none of its own - the
    // one to join to give it a new one. Reported in its hello, and kept,
    // because the one time it is needed the doorbell is offline and cannot
    // be asked. Broadcast in the clear by the doorbell; not a secret.
    setupSsid: { type: String, default: null },

    // Updates install themselves between 3 and 4 in the morning, the
    // doorbell's local time, unless an owner turns this off. `timeZone` is
    // an IANA name taken from the first member's browser that sees it unset.
    autoUpdate: { type: Boolean, default: true },
    timeZone: { type: String, default: null },

    // The update in flight, or the last one to finish.
    update: { type: updateSchema, default: null },

    // A release that rolled back on this doorbell. Not offered again
    // automatically - every night would be another five-minute outage and
    // another rollback - until a newer one is published. Update now can
    // still ask for it.
    failedVersion: { type: String, default: null },

    // When motion last pushed a notification - see MOTION_COOLDOWN_MS in
    // services/notifications/index.js. On the device rather than in
    // memory so the claim is one atomic write that any number of API
    // processes agree on.
    motionAlertedAt: { type: Date, default: null },

    // --- Faces ---------------------------------------------------------
    // See services/faces.js. The people are in the Person collection.

    // Goes up by one every time the list of people or their photos
    // changes. The doorbell reports the one it last applied, and anything
    // else means it is sent the list again.
    facesRevision: { type: Number, default: 0 },
    faces: { type: facesSchema, default: null }
  },
  { timestamps: true }
);

// Partial rather than sparse. A sparse unique index skips documents where
// the field is *missing*, but not ones where it is explicitly null - and
// every device without hardware behind it would collide on null the
// moment two of them were written. Filtering on $type: 'string' indexes
// exactly the provisioned devices and ignores the rest.
deviceSchema.index(
  { deviceId: 1 },
  { unique: true, partialFilterExpression: { deviceId: { $type: 'string' } } }
);

// Same shape, same reason. A share code is now absent on most devices -
// every doorbell nobody has shared - so `unique: true` on the path would
// fail on the second one of those.
//
// NOTE: this replaces a plain unique index that older deployments still
// carry. Mongo will not redefine `shareCode_1` in place, so the old one
// has to be dropped first: scripts/migrate-claim-codes.mjs does that.
deviceSchema.index(
  { shareCode: 1 },
  { unique: true, partialFilterExpression: { shareCode: { $type: 'string' } } }
);

// The claim lookup. Unique so that two devices minted with the same
// random code is a duplicate-key error the mint retries, rather than two
// doorbells one code can claim - the index is the guarantee, the 887
// million values only make it rare.
deviceSchema.index(
  { claimCodeHash: 1 },
  { unique: true, partialFilterExpression: { claimCodeHash: { $type: 'string' } } }
);

/**
 * Four states, because `connected` is a boolean and a doorbell that has
 * never been plugged in looks exactly like one that is unplugged.
 *
 * That distinction is the whole of what a customer stares at during
 * setup. They type a claim code and then watch a screen until something
 * changes, and `connected: false` cannot tell *it has not been plugged in
 * yet* from *it was, and something went wrong* - which are the two
 * halves of that wait, and have completely different next actions.
 *
 *   unprovisioned    no hardware exists for this doorbell    mint one
 *   never-connected  provisioned, has never reported in      check power and wi-fi,
 *                                                           check the card got the
 *                                                           right credential
 *   offline          has reported in before, not now         wait, or check power
 *   online           a socket is open right now              nothing
 *
 * Derived rather than stored: every input is already here, and a stored
 * copy is a thing that can disagree with them.
 */
export function deviceStatus(device) {
  if (!device.deviceId) return 'unprovisioned';
  if (device.connected) return 'online';
  return device.lastContactAt ? 'offline' : 'never-connected';
}

// Applies to every serialization path - res.json(), a populated
// sub-document, an array - rather than relying on each controller to
// remember. _id is kept deliberately: the frontend uses device._id.
//
// credentialHash is stripped here for the same reason User strips its
// Cognito identities in its schema rather than in a controller: this holds no
// matter how a device document reaches a response, and a handler added
// later cannot forget it. It is not useful to a client even hashed.
deviceSchema.set('toJSON', {
  transform(doc, ret) {
    delete ret.__v;
    delete ret.credentialHash;
    // Same rule as the credential: a hash of a secret is still a secret,
    // and this one is short enough that handing it out would matter.
    delete ret.claimCodeHash;
    // Attached here, not in a controller, so it is on the device however
    // the document reaches a response - and so a handler added later
    // cannot serve a doorbell with no status on it.
    ret.status = deviceStatus(doc);
    return ret;
  }
});

export const Device = mongoose.model('Device', deviceSchema);
