import { useEffect, useState } from 'react';
import { Navigate } from 'react-router-dom';
import { Hub } from 'aws-amplify/utils';
import { useAuth } from '../context/AuthContext';
import { AuthLayout } from '../components/AuthLayout';
import { SubmitButton } from '../components/AuthForm';
import { cameFromPasskey, clearPasskeyMark, readReturn } from '../lib/auth';
import styles from './Auth.module.css';

/**
 * Where Cognito's pages send the browser back to (/auth/callback).
 *
 * Usually with a code from a sign-in this tab started: Amplify exchanges it
 * for tokens on its own, and Hub says when that is done - success or not.
 * Sometimes from adding a passkey, with a code nobody asked for: there is
 * nothing to finish, and the session this tab had stands. Either way, once
 * the session is known, on to where the trip out began.
 */
export function AuthCallback() {
  const { status, signIn } = useAuth();
  const [returnTo] = useState(readReturn);
  const [finishing, setFinishing] = useState(() => {
    const code = new URLSearchParams(window.location.search).has('code');
    return code && !cameFromPasskey();
  });

  useEffect(() => clearPasskeyMark(), []);

  useEffect(() => {
    if (!finishing) return undefined;
    const done = () => setFinishing(false);
    const stop = Hub.listen('auth', ({ payload }) => {
      if (payload.event === 'signInWithRedirect' || payload.event === 'signInWithRedirect_failure') done();
    });
    // Should Hub have spoken before this page was here to hear it.
    const timer = setTimeout(done, 15_000);
    return () => {
      stop();
      clearTimeout(timer);
    };
  }, [finishing]);

  if (status === 'authenticated') return <Navigate to={returnTo} replace />;

  if (finishing || status === 'checking') {
    return <AuthLayout title="Signing you in…" subtitle="One moment." />;
  }

  return (
    <AuthLayout title="That didn't finish" subtitle="Signing in was interrupted. Try again.">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          signIn(returnTo);
        }}
      >
        <SubmitButton>Try again</SubmitButton>
        <p className={styles.note}>If it keeps happening, close this tab and open the app again.</p>
      </form>
    </AuthLayout>
  );
}
