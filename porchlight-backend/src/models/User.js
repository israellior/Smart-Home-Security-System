import mongoose from 'mongoose';

/**
 * A person, as this server knows them: the name others see, and who they
 * are in Amazon Cognito. Passwords, passkeys and the authenticator app are
 * Cognito's - nothing here can sign anyone in.
 */
const userSchema = new mongoose.Schema(
  {
    name: { type: String, required: true, trim: true },
    email: { type: String, required: true, unique: true, lowercase: true, trim: true },
    // Who this person is in Cognito. A list, because the same person signing
    // in with Google and with a password is two identities there, both
    // pointing here (services/identity.js). `username` is what Cognito's
    // admin calls take; `sub` is what its tokens carry.
    cognito: {
      type: [{ sub: { type: String, required: true }, username: { type: String, required: true }, _id: false }],
      default: undefined
    },
    // "Sign out everywhere": any token whose sign-in came before this is
    // refused, whatever its own expiry says.
    signedOutAt: { type: Date }
  },
  { timestamps: true }
);

// One person per Cognito identity: the first request with a new `sub` links
// it, and two racing to link it to two people cannot both win. Sparse, for
// someone added before they first sign in.
userSchema.index({ 'cognito.sub': 1 }, { unique: true, sparse: true });

/**
 * What never reaches a response, whatever route sends it - notably
 * .populate('user'), which the device members list uses: without this,
 * populating a User would hand the whole document straight to res.json().
 */
userSchema.set('toJSON', {
  transform(doc, ret) {
    delete ret.cognito;
    delete ret.signedOutAt;
    delete ret.__v;
    return ret;
  }
});

export const User = mongoose.model('User', userSchema);
