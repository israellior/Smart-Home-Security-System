import {
  AdminDeleteUserCommand,
  AdminUserGlobalSignOutCommand,
  GetUserCommand
} from '@aws-sdk/client-cognito-identity-provider';
import { User } from '../models/User.js';
import { cognito, userPoolId } from '../config/cognito.js';

/**
 * Who a Cognito identity is, here: the bridge between Cognito's users and
 * this server's, which keep everything else - name, memberships, push
 * subscriptions.
 *
 * One person can be several identities in Cognito - Google, and a password
 * with the same address - so a user here holds a list of them (User.cognito).
 * The first time an identity is seen it is linked by its email, and only by
 * an email Cognito says is verified: Google verifies its own, and signing up
 * with a password takes a code sent to the inbox. So only whoever holds the
 * inbox can arrive as the person who owns it.
 */

const NAME_MAX = 100;
// What the auth check needs of a user, and no more.
const FOR_AUTH = { _id: 1, signedOutAt: 1 };

/**
 * The user a verified access token speaks for, linking or creating them on
 * the first request of a new identity. Null when Cognito will not say who
 * this is - the token was revoked meanwhile, or the address is not
 * verified. Throws on anything that may pass (Cognito or the database not
 * answering), so it surfaces as a 500 rather than as being signed out.
 */
export async function userForIdentity({ sub, username }, accessToken) {
  const known = await User.findOne({ 'cognito.sub': sub }, FOR_AUTH).lean();
  if (known) return known;

  // The access token carries no email. Asked once, with the person's own
  // token - which needs no permission of ours, and proves the token is
  // still good at Cognito too.
  let attributes;
  try {
    const answer = await cognito.send(new GetUserCommand({ AccessToken: accessToken }));
    attributes = Object.fromEntries((answer.UserAttributes || []).map((a) => [a.Name, a.Value]));
  } catch (err) {
    if (err.name === 'NotAuthorizedException' || err.name === 'UserNotFoundException') return null;
    throw err;
  }

  const email = String(attributes.email || '').trim().toLowerCase();
  if (!email || attributes.email_verified !== 'true') return null;
  const identity = { sub, username };

  // Twice at most: a request racing this one may link or create first, and
  // the unique indexes (cognito.sub, email) make the loser's write fail -
  // after which looking again finds what the winner made.
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const linked = await User.findOneAndUpdate(
        { email },
        { $addToSet: { cognito: identity } },
        { new: true, projection: FOR_AUTH }
      ).lean();
      if (linked) {
        console.log(`Identity: ${username} linked to user ${linked._id}`);
        return linked;
      }

      const name = String(attributes.name || email.split('@')[0]).trim().slice(0, NAME_MAX);
      const created = await User.create({ name: name || 'Someone', email, cognito: [identity] });
      console.log(`Identity: ${username} is new user ${created._id}`);
      return { _id: created._id, signedOutAt: null };
    } catch (err) {
      if (err.code !== 11000) throw err;
      const raced = await User.findOne({ 'cognito.sub': sub }, FOR_AUTH).lean();
      if (raced) return raced;
    }
  }
  throw new Error(`Identity: could not link ${username}`);
}

/**
 * Ends every session each of this person's identities has at Cognito: their
 * refresh tokens stop working, so no new access token comes from them. Not
 * what makes "sign out everywhere" immediate - User.signedOutAt does that -
 * so a failure here is logged, not thrown: the person is out either way.
 */
export async function signOutIdentities(user) {
  if (!cognito) return;
  for (const { username } of user.cognito || []) {
    try {
      await cognito.send(new AdminUserGlobalSignOutCommand({ UserPoolId: userPoolId, Username: username }));
    } catch (err) {
      if (err.name !== 'UserNotFoundException') {
        console.error(`Identity: could not sign ${username} out at Cognito: ${err.name} ${err.message}`);
      }
    }
  }
}

/**
 * Deletes this person's identities from Cognito. Throws if one cannot be
 * deleted, so the caller stops before deleting them here: an account gone
 * here but still in Cognito would come back, empty, at the next sign-in.
 */
export async function deleteIdentities(user) {
  if (!cognito) return;
  for (const { username } of user.cognito || []) {
    try {
      await cognito.send(new AdminDeleteUserCommand({ UserPoolId: userPoolId, Username: username }));
    } catch (err) {
      if (err.name !== 'UserNotFoundException') throw err;
    }
  }
}
