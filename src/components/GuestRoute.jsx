import { Navigate, Outlet, useLocation } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';

/**
 * Where to go once signed in: the page ProtectedRoute turned you away
 * from, or home. Only ever a path inside this app - it comes from router
 * state, never from the URL, so a crafted link cannot use the login page
 * to send someone elsewhere.
 */
export function returnPath(state) {
  const from = state?.from;
  if (!from?.pathname) return '/';
  return `${from.pathname}${from.search || ''}${from.hash || ''}`;
}

/**
 * The mirror of ProtectedRoute, for /login: once you are signed in it has
 * nothing to offer, so you go on to where you were headed.
 *
 * A sign-in itself comes back through /auth/callback, which sends you on
 * to where the trip to Cognito's pages began.
 *
 * A stored token that is still being checked shows the form rather than
 * a blank page: most of the time the token turns out to be stale, and
 * when it is good the redirect follows a moment later.
 */
export function GuestRoute() {
  const { status } = useAuth();
  const location = useLocation();

  if (status === 'authenticated') {
    return <Navigate to={returnPath(location.state)} replace />;
  }

  return <Outlet />;
}
