import { createContext, useCallback, useContext, useEffect, useReducer } from 'react';
import { Hub } from 'aws-amplify/utils';
import { fetchAuthSession, signInWithRedirect, signOut, updatePassword } from 'aws-amplify/auth';
import { api, SESSION_ENDED, setTokenSource } from '../api/client';
import { authConfigured, currentAccessToken, rememberReturn } from '../lib/auth';
import { unsubscribe as unsubscribeFromPush } from '../lib/push';

const AuthContext = createContext(null);

// Every request sends the session's access token as it is at that moment -
// Amplify's, refreshed before it runs out. See setTokenSource.
setTokenSource(currentAccessToken);

// The token this app issued itself, before Cognito. Never read again: the
// first visit after the move shows "Sign in" instead.
function forgetOwnToken() {
  try {
    localStorage.removeItem('porchlight-token');
  } catch {
    // Storage unavailable - nothing was kept there either.
  }
}

/**
 * Out, for real: Amplify's tokens cleared, and Cognito's own session ended
 * on its sign-out page, which sends the browser back to the home page.
 *
 * Awaited *before* the app says it is signed out, every time. Amplify
 * clears its tokens only after trying to revoke the refresh token - a
 * moment's network, which fails harmlessly when "sign out everywhere" has
 * revoked it already. Saying "signed out" first shows the sign-in page in
 * that moment, and a press of "Sign in" there finds the tokens still
 * present: Amplify says there is nothing to do, the server refuses them,
 * and the person is stuck. Not thrown: leaving must always end here.
 *
 * One at a time: "sign out everywhere" also makes every request still in
 * flight come back 401 and end the session (endSession) - all of them wait
 * for the one sign-out already under way, rather than a second one finding
 * nothing left, saying so, and showing the sign-in page a moment before
 * the first one's trip to Cognito.
 */
let leaving = null;

function leave() {
  if (!leaving) {
    leaving = signOut()
      .catch(() => {})
      // By now Amplify has sent the browser to Cognito's sign-out page, and
      // only the page unloading stops what runs next. A moment for it to
      // go, so the sign-in page is not shown in between - and if it does
      // not go (nothing to sign out of at Cognito), on as before.
      .then(() => new Promise((resolve) => setTimeout(resolve, 2000)))
      .finally(() => {
        leaving = null;
      });
  }
  return leaving;
}

// Set on the way out to sign in again from scratch (deleting the account
// needs a recent sign-in); the sign-in page carries on from it.
export const FRESH_SIGN_IN = 'porchlight-fresh-sign-in';

// Logged out and never-logged-in are the same state, so they share one
// object. Returning the identical reference also means React can skip a
// re-render when we're already anonymous - safe only because nothing
// ever mutates state in place.
const ANONYMOUS = { status: 'anonymous', token: null, user: null, identity: null };

/**
 * A session is *unverified* until GET /api/auth/me says otherwise, which
 * is why the initial status is 'checking' rather than 'authenticated' -
 * Cognito's tokens are checked, and the person linked, by the server.
 */
function init() {
  return authConfigured ? { status: 'checking', token: null, user: null, identity: null } : ANONYMOUS;
}

/**
 * Pure - no fetches, no storage, no navigation. That's what makes it
 * testable in isolation, and safe under StrictMode, which double-invokes
 * reducers in dev to surface side effects hiding in here.
 *
 * `token` names the session and stays fixed while it lasts, even though
 * Cognito replaces the access token every hour: the effects keyed on it
 * then run once per session, not once an hour, and a live call is not cut
 * off. Requests send the current one regardless - see api/client.js.
 */
function authReducer(state, action) {
  switch (action.type) {
    case 'verified':
      return { status: 'authenticated', token: action.token, user: action.user, identity: action.identity };

    case 'verification_failed':
      return ANONYMOUS;

    case 'profile_updated':
      // Same session, new details - only ever from an authenticated state.
      if (state.status !== 'authenticated') return state;
      return { ...state, user: action.user };

    case 'signed_out':
      // Same resulting state as verification_failed, deliberately a
      // different action: one is the user leaving, the other is a
      // session expiring, and a log of these should tell them apart.
      return ANONYMOUS;

    default:
      throw new Error(`Unknown auth action: ${action.type}`);
  }
}

/**
 * How this person signed in: with Google, or with Cognito itself - a
 * password or a passkey. The account page offers each different things:
 * someone who signs in with Google has no password here to change. Only a
 * sign-in through another provider has `identities` in its ID token.
 */
function identityOf(idToken) {
  const identities = idToken?.payload?.identities;
  const provider = Array.isArray(identities) ? identities[0]?.providerName : null;
  return { provider: provider || null };
}

/**
 * Owns the session and the current user. Every transition goes through
 * authReducer, so the whole sequence is visible from one place.
 */
export function AuthProvider({ children }) {
  const [state, dispatch] = useReducer(authReducer, undefined, init);
  const { status, token, user, identity } = state;

  /**
   * What Amplify holds, checked by the server. On the way back from
   * Cognito's pages Amplify is still exchanging the code for tokens;
   * fetchAuthSession waits for that, and Hub says when it is done in case
   * this looked first.
   */
  const resolve = useCallback(async () => {
    const session = await fetchAuthSession().catch(() => null);
    const access = session?.tokens?.accessToken?.toString();
    if (!access) {
      dispatch({ type: 'verification_failed' });
      return;
    }
    try {
      // The first request of a new Cognito identity is also what links it
      // to its person on the server.
      const { user: found } = await api.me(access);
      // A 200 with no user is not a valid session.
      if (found) {
        dispatch({ type: 'verified', token: access, user: found, identity: identityOf(session.tokens.idToken) });
      } else {
        dispatch({ type: 'verification_failed' });
      }
    } catch {
      dispatch({ type: 'verification_failed' });
    }
  }, []);

  /**
   * A session that is over - refused even with a refreshed token, or one
   * whose refresh token no longer works. Amplify's tokens go too, and
   * Cognito's session with them: otherwise "Sign in" would find them still
   * there, say there is nothing to do, and loop.
   */
  const endSession = useCallback(async () => {
    await leave();
    dispatch({ type: 'verification_failed' });
  }, []);

  useEffect(() => {
    forgetOwnToken();
    if (!authConfigured) return undefined;

    resolve();
    return Hub.listen('auth', ({ payload }) => {
      switch (payload.event) {
        case 'signInWithRedirect':
          resolve();
          break;
        // A code Amplify did not ask for - the way back from adding a
        // passkey - can land here. Whatever session there is stands.
        case 'signInWithRedirect_failure':
          resolve();
          break;
        case 'tokenRefresh_failure':
          endSession();
          break;
        default:
      }
    });
  }, [resolve, endSession]);

  /** Off to Cognito's pages - sign in, or sign up - and back to `returnTo`. */
  const signIn = useCallback(
    async (returnTo = '/') => {
      rememberReturn(returnTo);
      try {
        await signInWithRedirect();
      } catch (err) {
        // Amplify still holds a session: it is the one to use.
        if (err.name === 'UserAlreadyAuthenticatedException') await resolve();
        else throw err;
      }
    },
    [resolve]
  );

  /**
   * Out completely - here and at Cognito - and straight back in through the
   * sign-in page, for what needs a sign-in moments ago (deleting the
   * account). The sign-in page carries on from FRESH_SIGN_IN.
   */
  const signInAgain = useCallback(async (returnTo) => {
    rememberReturn(returnTo);
    try {
      sessionStorage.setItem(FRESH_SIGN_IN, '1');
    } catch {
      // Without it the sign-in page simply waits for the button.
    }
    await leave();
    dispatch({ type: 'signed_out' });
  }, []);

  const updateProfile = useCallback(
    async (fields) => {
      const { user: updated } = await api.updateMe(token, fields);
      dispatch({ type: 'profile_updated', user: updated });
    },
    [token]
  );

  // Cognito's, for someone who signs in with a password. Other sessions
  // carry on; "Sign out everywhere" is there for ending them.
  const changePassword = useCallback(async (oldPassword, newPassword) => {
    await updatePassword({ oldPassword, newPassword });
  }, []);

  // Throws with `reauthenticate` when the sign-in is not recent enough.
  const deleteAccount = useCallback(async () => {
    await api.deleteAccount(token);
    // The server already removed the subscription; this is the browser's half.
    unsubscribeFromPush(null).catch(() => {});
    // Gone at Cognito too; this clears what is left here.
    await leave();
    dispatch({ type: 'signed_out' });
  }, [token]);

  // Signing out also stops this browser getting the account's doorbell
  // alerts - on a shared computer, the next person would otherwise see
  // them. Best effort and not awaited: leaving must never wait on a push
  // service. The token it goes with is taken before the session is.
  const logout = useCallback(async () => {
    const bearer = await currentAccessToken().catch(() => null);
    unsubscribeFromPush(bearer || token).catch(() => {});
    // Cognito's session too, or the next "Sign in" would let anyone at
    // this browser straight back in. Comes back to the home page.
    await leave();
    dispatch({ type: 'signed_out' });
  }, [token]);

  // Every session this account has ends, this tab's included.
  const signOutEverywhere = useCallback(async () => {
    await api.signOutEverywhere(token);
    await leave();
    dispatch({ type: 'signed_out' });
  }, [token]);

  // Any request still refused after a refresh ends the session here too -
  // which is how "sign out everywhere" reaches the other tabs and devices,
  // at their next request rather than their next reload. Only this
  // session's token counts; see SESSION_ENDED in the client.
  useEffect(() => {
    const onSessionEnded = (event) => {
      if (token && event.detail?.token === token) endSession();
    };
    window.addEventListener(SESSION_ENDED, onSessionEnded);
    return () => window.removeEventListener(SESSION_ENDED, onSessionEnded);
  }, [token, endSession]);

  // `loading` is derived, not stored - it was only ever "we have a
  // session we haven't checked yet".
  const loading = status === 'checking';

  return (
    <AuthContext.Provider
      value={{
        status,
        token,
        user,
        identity,
        loading,
        signIn,
        signInAgain,
        updateProfile,
        changePassword,
        deleteAccount,
        logout,
        signOutEverywhere
      }}
    >
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error('useAuth must be used within an AuthProvider');
  return ctx;
}
