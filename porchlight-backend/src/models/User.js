import mongoose from 'mongoose';

const userSchema = new mongoose.Schema(
  {
    name: { type: String, required: true, trim: true },
    email: { type: String, required: true, unique: true, lowercase: true, trim: true },
    // Only for this server's own sign-in, which goes when everyone is on
    // Cognito. Someone who arrives through Cognito has none here: Cognito
    // keeps their password, if they have one at all.
    passwordHash: { type: String },
    // Stamped into every token this server issues. Bumping it is "sign out
    // everywhere" for those tokens. See verifyUserToken in middleware/auth.js.
    tokenVersion: { type: Number, default: 0 },
    // Who this person is in Cognito. A list, because the same person signing
    // in with Google and with a password is two identities there, both
    // pointing here (services/identity.js). `username` is what Cognito's
    // admin calls take; `sub` is what its tokens carry.
    cognito: {
      type: [{ sub: { type: String, required: true }, username: { type: String, required: true }, _id: false }],
      default: undefined
    },
    // "Sign out everywhere", for Cognito's tokens: any whose sign-in came
    // before this is refused, whatever its own expiry says.
    signedOutAt: { type: Date }
  },
  { timestamps: true }
);

// One person per Cognito identity: the first request with a new `sub` links
// it, and two racing to link it to two people cannot both win. Sparse,
// because nobody had one before Cognito.
userSchema.index({ 'cognito.sub': 1 }, { unique: true, sparse: true });

/**
 * Structural guarantee that a password hash can never reach a response,
 * whatever route sends it. authController's publicUser() still shapes the
 * auth responses deliberately, but this is the backstop for every other
 * path - notably .populate('user'), which the device members list uses:
 * without this, populating a User would hand the whole document,
 * passwordHash included, straight to res.json().
 */
userSchema.set('toJSON', {
  transform(doc, ret) {
    delete ret.passwordHash;
    delete ret.tokenVersion;
    delete ret.cognito;
    delete ret.signedOutAt;
    delete ret.__v;
    return ret;
  }
});

export const User = mongoose.model('User', userSchema);
