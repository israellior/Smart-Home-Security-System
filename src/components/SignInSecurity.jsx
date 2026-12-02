import { useCallback, useEffect, useState } from 'react';
import QRCode from 'qrcode';
import {
  deleteWebAuthnCredential,
  fetchMFAPreference,
  listWebAuthnCredentials,
  setUpTOTP,
  updateMFAPreference,
  verifyTOTPSetup
} from 'aws-amplify/auth';
import { useAuth } from '../context/AuthContext';
import { goAddPasskey } from '../lib/auth';
import { Field, PasswordInput, Requirement } from './AuthForm';
import settings from '../pages/Settings.module.css';
import styles from '../pages/Account.module.css';

const MIN_PASSWORD = 8;
// Where adding a passkey on Cognito's page comes back to.
const BACK_HERE = '/account#security';

/**
 * How you sign in, and what guards it - all Cognito's, managed from here
 * with your own session (the aws.cognito.signin.user.admin scope).
 *
 * Someone who signs in with Google has none of it here: Google keeps their
 * password and their two-step verification.
 */
export function SignInSecurity() {
  const { identity } = useAuth();

  return (
    <>
      <p className={settings.sectionLabel} id="security">
        Sign-in and security
      </p>
      {identity?.provider ? (
        <div className={settings.fieldGroup}>
          <p className={styles.small}>
            You sign in with {identity.provider}. Your password and two-step verification are kept
            by {identity.provider} — change them in your {identity.provider} account.
          </p>
        </div>
      ) : (
        <>
          <Passkeys />
          <AuthenticatorApp />
          <Password />
        </>
      )}
    </>
  );
}

function errorText(err) {
  if (err?.name === 'LimitExceededException' || err?.name === 'TooManyRequestsException') {
    return 'Too many tries. Wait a few minutes and try again.';
  }
  return err?.message || 'Something went wrong.';
}

/**
 * Made on Cognito's own sign-in page, not here: a passkey belongs to the
 * domain it is made on, and ours belong to auth.porchl.stream. Listed and
 * removed here.
 */
function Passkeys() {
  const [keys, setKeys] = useState(null);
  const [removing, setRemoving] = useState(null);
  const [error, setError] = useState(null);

  const load = useCallback(async () => {
    try {
      const { credentials } = await listWebAuthnCredentials();
      setKeys(credentials || []);
    } catch (err) {
      setKeys([]);
      setError(errorText(err));
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  const remove = async (credentialId) => {
    setRemoving(credentialId);
    setError(null);
    try {
      await deleteWebAuthnCredential({ credentialId });
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setRemoving(null);
    }
  };

  return (
    <div className={settings.fieldGroup}>
      <p className={settings.fieldLabel}>Passkeys</p>
      <p className={settings.fieldHelp}>
        Sign in with your fingerprint, face or screen lock instead of a password.
      </p>

      {keys === null ? (
        <p className={styles.small}>Loading…</p>
      ) : keys.length === 0 ? (
        <p className={styles.small}>None yet.</p>
      ) : (
        <ul className={styles.keyList}>
          {keys.map((key) => (
            <li key={key.credentialId} className={styles.actionRow}>
              <div>
                <p className={styles.keyName}>{key.friendlyCredentialName || 'Passkey'}</p>
                {key.createdAt && (
                  <p className={styles.small}>Added {new Date(key.createdAt).toLocaleDateString()}</p>
                )}
              </div>
              <button
                type="button"
                className={styles.quietBtn}
                disabled={removing === key.credentialId}
                onClick={() => remove(key.credentialId)}
              >
                {removing === key.credentialId ? 'Removing…' : 'Remove'}
              </button>
            </li>
          ))}
        </ul>
      )}

      {error && <p className={styles.error}>{error}</p>}
      <button type="button" className={styles.button} onClick={() => goAddPasskey(BACK_HERE)}>
        Add a passkey
      </button>
      <p className={`${styles.small} ${styles.afterButton}`}>
        Opens the sign-in page, where your browser makes it. You may be asked to sign in first.
      </p>
    </div>
  );
}

/**
 * A second step after the password: a six-digit code from an app. Set up
 * with a QR code - or, on the phone the app is on, a link that opens it.
 */
function AuthenticatorApp() {
  const { user } = useAuth();
  const [on, setOn] = useState(null);
  const [setup, setSetup] = useState(null);
  const [code, setCode] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);

  useEffect(() => {
    fetchMFAPreference()
      .then((pref) => setOn(Boolean(pref.enabled?.includes('TOTP'))))
      .catch((err) => {
        setOn(false);
        setMessage({ tone: 'error', text: errorText(err) });
      });
  }, []);

  const start = async () => {
    setBusy(true);
    setMessage(null);
    try {
      const details = await setUpTOTP();
      const uri = details.getSetupUri('Porchlight', user?.email).toString();
      const qr = await QRCode.toDataURL(uri, { margin: 1, width: 200 });
      setSetup({ uri, qr, secret: details.sharedSecret });
    } catch (err) {
      setMessage({ tone: 'error', text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  const verify = async (e) => {
    e.preventDefault();
    setBusy(true);
    setMessage(null);
    try {
      await verifyTOTPSetup({ code: code.trim() });
      await updateMFAPreference({ totp: 'PREFERRED' });
      setOn(true);
      setSetup(null);
      setCode('');
      setMessage({ tone: 'ok', text: 'On. Signing in with your password will ask for a code from the app.' });
    } catch (err) {
      setMessage({
        tone: 'error',
        text:
          err?.name === 'CodeMismatchException' || err?.name === 'EnableSoftwareTokenMFAException'
            ? "That code isn't right. Try the one the app shows now."
            : errorText(err)
      });
    } finally {
      setBusy(false);
    }
  };

  const turnOff = async () => {
    setBusy(true);
    setMessage(null);
    try {
      await updateMFAPreference({ totp: 'DISABLED' });
      setOn(false);
      setMessage({ tone: 'ok', text: 'Off.' });
    } catch (err) {
      setMessage({ tone: 'error', text: errorText(err) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={settings.fieldGroup}>
      <div className={styles.actionRow}>
        <div>
          <p className={settings.fieldLabel}>Authenticator app</p>
          <p className={styles.small}>
            {on === null
              ? 'Checking…'
              : on
                ? 'On — signing in with your password also asks for a code from the app.'
                : 'A code from an app like Google Authenticator or 1Password, after your password.'}
          </p>
        </div>
        {on === true && (
          <button type="button" className={styles.quietBtn} disabled={busy} onClick={turnOff}>
            Turn off
          </button>
        )}
        {on === false && !setup && (
          <button type="button" className={styles.button} disabled={busy} onClick={start}>
            {busy ? 'Starting…' : 'Set up'}
          </button>
        )}
      </div>

      {setup && (
        <form className={styles.totpSetup} onSubmit={verify}>
          <p className={styles.small}>Scan this with the app, then type the code it shows.</p>
          <img className={styles.qr} src={setup.qr} alt="QR code for your authenticator app" width="200" height="200" />
          <p className={styles.small}>
            On this phone? <a href={setup.uri}>Open it in your authenticator app</a>. Or type in{' '}
            <code className={styles.secret}>{setup.secret}</code>
          </p>
          <div className={styles.inline}>
            <input
              className={settings.textInput}
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="[0-9]{6}"
              maxLength={6}
              placeholder="123456"
              aria-label="Code from the app"
              value={code}
              onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))}
            />
            <button type="submit" className={styles.button} disabled={busy || code.length !== 6}>
              {busy ? 'Checking…' : 'Turn on'}
            </button>
          </div>
          <button type="button" className={styles.cancelBtn} disabled={busy} onClick={() => setSetup(null)}>
            Cancel
          </button>
        </form>
      )}
      <Message message={message} />
    </div>
  );
}

/**
 * Only for someone who has a password with Cognito. Other sessions carry
 * on - "Sign out everywhere" below is for ending them.
 */
function Password() {
  const { changePassword } = useAuth();
  const [current, setCurrent] = useState('');
  const [next, setNext] = useState('');
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState(null);

  const ready = current.length > 0 && next.length >= MIN_PASSWORD;

  const save = async (e) => {
    e.preventDefault();
    setBusy(true);
    setMessage(null);
    try {
      await changePassword(current, next);
      setCurrent('');
      setNext('');
      setMessage({ tone: 'ok', text: 'Password changed.' });
    } catch (err) {
      setMessage({
        tone: 'error',
        text: err?.name === 'NotAuthorizedException' ? "That password isn't right." : errorText(err)
      });
    } finally {
      setBusy(false);
    }
  };

  return (
    <form className={`${settings.fieldGroup} ${styles.passwordForm}`} onSubmit={save}>
      <p className={settings.fieldLabel}>Password</p>
      {/* Lets a password manager tie the new password to this account. */}
      <input type="text" name="username" autoComplete="username" hidden readOnly />
      <Field id="current-password" label="Current password">
        <PasswordInput
          id="current-password"
          autoComplete="current-password"
          required
          value={current}
          onChange={(e) => setCurrent(e.target.value)}
        />
      </Field>
      <Field
        id="new-password"
        label="New password"
        hint={
          <Requirement id="new-password-rule" met={next.length >= MIN_PASSWORD}>
            At least {MIN_PASSWORD} characters
          </Requirement>
        }
      >
        <PasswordInput
          id="new-password"
          describedBy="new-password-rule"
          autoComplete="new-password"
          minLength={MIN_PASSWORD}
          required
          value={next}
          onChange={(e) => setNext(e.target.value)}
        />
      </Field>
      <p className={settings.fieldHelp}>
        Your other phones and computers stay signed in — use “Sign out everywhere” below to end them.
      </p>
      <button type="submit" className={styles.button} disabled={!ready || busy}>
        {busy ? 'Changing…' : 'Change password'}
      </button>
      <Message message={message} />
    </form>
  );
}

function Message({ message }) {
  if (!message) return null;
  return (
    <p className={message.tone === 'error' ? styles.error : styles.ok} role="status">
      {message.text}
    </p>
  );
}
