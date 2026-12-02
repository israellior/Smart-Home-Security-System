import { Amplify } from 'aws-amplify';
// Finishes a sign-in when the browser comes back from Cognito's pages with
// a code: exchanges it for tokens, before anything asks for them.
import 'aws-amplify/auth/enable-oauth-listener';
import { fetchAuthSession } from 'aws-amplify/auth';

/**
 * Accounts are Amazon Cognito's: signing in, signing up, passwords,
 * passkeys and the authenticator app all happen on Cognito's own pages
 * ("managed login") at auth.porchl.stream, which send the browser back
 * here with tokens. Amplify keeps them, and replaces the access token
 * before it runs out - every hour - with the refresh token, for thirty
 * days. See infra/terraform/cognito.tf.
 *
 * Three build-time values, all or none (deploy-web.yml passes them in).
 * Without them the app can show its pages but nobody can sign in.
 */
const USER_POOL_ID = import.meta.env.VITE_COGNITO_USER_POOL_ID;
const CLIENT_ID = import.meta.env.VITE_COGNITO_CLIENT_ID;
const DOMAIN = import.meta.env.VITE_COGNITO_DOMAIN;

export const authConfigured = Boolean(USER_POOL_ID && CLIENT_ID && DOMAIN);

// Where Cognito sends the browser back to - each must be on the app
// client's list (cognito.tf), character for character.
export const CALLBACK_PATH = '/auth/callback';
const origin = window.location.origin;

if (authConfigured) {
  Amplify.configure({
    Auth: {
      Cognito: {
        userPoolId: USER_POOL_ID,
        userPoolClientId: CLIENT_ID,
        loginWith: {
          oauth: {
            domain: DOMAIN,
            // aws.cognito.signin.user.admin: managing your own passkeys,
            // authenticator app and password from the account page.
            scopes: ['openid', 'email', 'profile', 'aws.cognito.signin.user.admin'],
            redirectSignIn: [`${origin}${CALLBACK_PATH}`],
            redirectSignOut: [`${origin}/`],
            responseType: 'code'
          }
        }
      }
    }
  });
}

/**
 * The session's access token as it is now - refreshed first if it has run
 * out, or if asked to. Null when there is no session.
 */
export async function currentAccessToken({ forceRefresh = false } = {}) {
  if (!authConfigured) return null;
  const { tokens } = await fetchAuthSession({ forceRefresh });
  return tokens?.accessToken?.toString() ?? null;
}

/**
 * Cognito's own page for adding a passkey. It has to be Cognito's: a
 * passkey belongs to the domain it is made on, and ours are made for
 * auth.porchl.stream, which a page on porchl.stream cannot make one for.
 * It needs the sign-in session Cognito keeps there, and asks for one if
 * it has gone. It comes back through the sign-in callback.
 */
export function addPasskeyUrl() {
  const query = new URLSearchParams({
    client_id: CLIENT_ID,
    redirect_uri: `${origin}${CALLBACK_PATH}`,
    response_type: 'code',
    scope: 'openid email profile aws.cognito.signin.user.admin'
  });
  return `https://${DOMAIN}/passkeys/add?${query}`;
}

// ---------------------------------------------------------------------
// Where to go after the sign-in page. Kept for the one tab, across the
// trip to Cognito and back - sessionStorage, so another tab's sign-in
// never lands somewhere this one was going.
// ---------------------------------------------------------------------

const RETURN_KEY = 'porchlight-return-to';
const PASSKEY_KEY = 'porchlight-adding-passkey';

export function rememberReturn(path) {
  try {
    sessionStorage.setItem(RETURN_KEY, path);
  } catch {
    // Storage unavailable: the sign-in lands on the home page.
  }
}

// Read, not taken: a render may run twice. Every trip out sets it afresh.
export function readReturn() {
  try {
    const path = sessionStorage.getItem(RETURN_KEY);
    // Only a path inside this app - never somewhere else entirely.
    return path && path.startsWith('/') && !path.startsWith('//') ? path : '/';
  } catch {
    return '/';
  }
}

/**
 * Off to Cognito's page to add a passkey, and back to `returnTo`. Marked,
 * so the callback knows the code it comes back with is not a sign-in this
 * tab started - there is nothing to wait for, and the session stands.
 */
export function goAddPasskey(returnTo) {
  rememberReturn(returnTo);
  try {
    sessionStorage.setItem(PASSKEY_KEY, '1');
  } catch {
    // Without the mark the callback waits a little longer, then carries on.
  }
  window.location.assign(addPasskeyUrl());
}

// Read and cleared separately: a render may run twice, an effect cleans up.
export function cameFromPasskey() {
  try {
    return sessionStorage.getItem(PASSKEY_KEY) === '1';
  } catch {
    return false;
  }
}

export function clearPasskeyMark() {
  try {
    sessionStorage.removeItem(PASSKEY_KEY);
  } catch {
    // Nothing to clear.
  }
}
