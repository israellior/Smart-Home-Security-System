import { useEffect, useState } from 'react';
import { useLocation } from 'react-router-dom';
import { useAuth, FRESH_SIGN_IN } from '../context/AuthContext';
import { AuthLayout } from '../components/AuthLayout';
import { FormError, SubmitButton } from '../components/AuthForm';
import { returnPath } from '../components/GuestRoute';
import { authConfigured, readReturn } from '../lib/auth';
import styles from './Auth.module.css';

/**
 * The way in. Signing in and creating an account both happen on Cognito's
 * own pages - with a password, a passkey or Google - so this is one button,
 * and where it goes afterwards is the page you were turned away from.
 */
export function Login() {
  const { signIn } = useAuth();
  const location = useLocation();
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  const go = async (returnTo) => {
    setError(null);
    setBusy(true);
    try {
      await signIn(returnTo);
    } catch (err) {
      setError(err.message || 'The sign-in page could not be opened');
      setBusy(false);
    }
  };

  // Back here from signing out to sign in again from scratch - deleting the
  // account needs a recent sign-in - so straight on, without the button.
  useEffect(() => {
    let fresh = false;
    try {
      fresh = sessionStorage.getItem(FRESH_SIGN_IN) === '1';
      sessionStorage.removeItem(FRESH_SIGN_IN);
    } catch {
      // Then it waits for the button, which works the same.
    }
    if (fresh) go(readReturn());
    // Once, on arrival.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const submit = (e) => {
    e.preventDefault();
    go(returnPath(location.state));
  };

  return (
    <AuthLayout title="Welcome" subtitle="Sign in to see who's been at your door.">
      <FormError>{error}</FormError>
      {authConfigured ? (
        <form onSubmit={submit}>
          <SubmitButton busy={busy} busyLabel="Opening sign-in…">
            Sign in or create an account
          </SubmitButton>
          <p className={styles.note}>With a password, a passkey or Google.</p>
        </form>
      ) : (
        <FormError>Sign-in is not set up for this copy of the app.</FormError>
      )}
    </AuthLayout>
  );
}
