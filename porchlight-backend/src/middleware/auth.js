import { FetchError, JwtBaseError, NonRetryableFetchError } from 'aws-jwt-verify/error';
import { accessTokens } from '../config/cognito.js';
import { userForIdentity } from '../services/identity.js';

/**
 * Who a presented token speaks for: { userId, authTime }, or null.
 *
 * The token is Amazon Cognito's access token, checked here against the
 * pool's public keys: its signature, its issuer, that it is an access
 * token, and that it is our app's. Nothing is asked of Cognito per
 * request - only the first time an identity is seen, to link it to its
 * person (services/identity.js). Without Cognito configured nothing is
 * accepted at all.
 *
 * `authTime` is when the person signed in, for what must not be done on an
 * old session (deleting the account).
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
  if (!accessTokens || typeof token !== 'string' || !token) return null;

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

  return { userId: String(user._id), authTime };
}

/** Just the user's id - for the signaling socket, which needs no more. */
export async function verifyUserToken(token) {
  const who = await authenticateToken(token);
  return who ? who.userId : null;
}

// Reads "Authorization: Bearer <token>", verifies it, and attaches the
// user's id as req.userId - and when they signed in as req.auth.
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
