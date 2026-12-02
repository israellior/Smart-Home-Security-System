import jwt from 'jsonwebtoken';
import { FetchError, JwtBaseError, NonRetryableFetchError } from 'aws-jwt-verify/error';
import { User } from '../models/User.js';
import { accessTokens, cognitoIssuer } from '../config/cognito.js';
import { userForIdentity } from '../services/identity.js';

/**
 * Who a presented token speaks for: { userId, kind, authTime }, or null.
 *
 * Two kinds while the app moves to Amazon Cognito, told apart by who issued
 * them - Cognito's carry its `iss`, this server's own carry none:
 *
 *   - Cognito's access token, checked here against the pool's public keys:
 *     its signature, its issuer, that it is an access token, and that it
 *     is our app's. Nothing is asked of Cognito per request.
 *   - This server's own JWT, as before, until everyone has moved.
 *
 * `authTime` is when the person signed in - Cognito's tokens only - for
 * what must not be done on an old session (deleting the account).
 *
 * Database errors, and not reaching Cognito's keys, are left to throw: a
 * blip must surface as a 500, never as a 401 - see deviceAuth.js for why
 * that distinction is load-bearing on the signaling socket, and it signs
 * nobody out here either.
 *
 * Shared by requireAuth and the browser side of the signaling socket, so
 * the two can never disagree about whether a token is still good.
 */
export async function authenticateToken(token) {
  if (typeof token !== 'string' || !token) return null;
  // Unverified, and only to see who issued it; each path verifies its own.
  const claims = jwt.decode(token);
  if (cognitoIssuer && claims?.iss === cognitoIssuer) return authenticateCognito(token);
  return authenticateOwn(token);
}

async function authenticateCognito(token) {
  let payload;
  try {
    payload = await accessTokens.verify(token);
  } catch (err) {
    // Every error the library throws is a JwtBaseError, fetching the keys
    // included - and that one is ours, not the token's.
    if (err instanceof FetchError || err instanceof NonRetryableFetchError) throw err;
    if (err instanceof JwtBaseError) return null;
    throw err;
  }

  const user = await userForIdentity(payload, token);
  if (!user) return null;

  // "Sign out everywhere": a session that began before it is over, whatever
  // the token's own expiry says. auth_time is the sign-in itself, and a
  // token refreshed from that session keeps it.
  const authTime = new Date(payload.auth_time * 1000);
  if (user.signedOutAt && authTime < user.signedOutAt) return null;

  return { userId: String(user._id), kind: 'cognito', authTime };
}

/**
 * This server's own token. A valid signature is not enough on its own: the
 * token also carries the user's tokenVersion from when it was issued, and
 * it is only good while that still matches. "Sign out everywhere" bumps
 * the version, which is what lets a stolen token be killed before its
 * seven days are up - without that, a signed token is unrevocable by
 * construction.
 *
 * Tokens from before versions existed carry no `ver`, and read as 0, the
 * same as a user who has never signed out everywhere. So adding this
 * logged nobody out. The cost is one indexed read by _id per request.
 */
async function authenticateOwn(token) {
  let payload;
  try {
    payload = jwt.verify(token, process.env.JWT_SECRET, { algorithms: ['HS256'] });
  } catch (err) {
    return null;
  }

  const user = await User.findById(payload.sub, { tokenVersion: 1 }).lean();
  if (!user) return null;
  if ((payload.ver ?? 0) !== (user.tokenVersion ?? 0)) return null;
  return { userId: String(payload.sub), kind: 'own', authTime: null };
}

/** Just the user's id - for the signaling socket, which needs no more. */
export async function verifyUserToken(token) {
  const who = await authenticateToken(token);
  return who ? who.userId : null;
}

// Reads "Authorization: Bearer <token>", verifies it, and attaches the
// user's id as req.userId - and what kind of session it is as req.auth.
// Any route that needs a logged-in user wraps its handler with this.
export async function requireAuth(req, res, next) {
  const header = req.headers.authorization || '';
  const [scheme, token] = header.split(' ');

  if (scheme !== 'Bearer' || !token) {
    return res.status(401).json({ error: 'Missing or malformed Authorization header' });
  }

  const who = await authenticateToken(token);
  if (!who) {
    return res.status(401).json({ error: 'Invalid or expired token' });
  }

  req.userId = who.userId;
  req.auth = who;
  next();
}
