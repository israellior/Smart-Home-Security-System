import { CognitoJwtVerifier } from 'aws-jwt-verify';
import { CognitoIdentityProviderClient } from '@aws-sdk/client-cognito-identity-provider';

/**
 * Accounts in Amazon Cognito: who people are, and how they prove it -
 * passwords, passkeys, the authenticator app, Google. Signing in happens on
 * Cognito's own pages; what comes back is an access token, which this
 * server checks itself (middleware/auth.js) against the pool's public keys.
 * Everything else about a person stays in Mongo, linked by Cognito's `sub`
 * (services/identity.js). See infra/terraform/cognito.tf.
 *
 * No keys here: in production the instance role, locally whatever
 * `aws login` left behind - and only for signing someone out everywhere
 * and deleting them. Checking a token needs no AWS credentials at all.
 *
 * Both values or neither. Without them only this server's own tokens are
 * accepted, as before; with one, tokens from a pool nobody named would be
 * checked against nothing - so that refuses to start instead.
 */

const { COGNITO_USER_POOL_ID, COGNITO_CLIENT_ID } = process.env;

if (Boolean(COGNITO_USER_POOL_ID) !== Boolean(COGNITO_CLIENT_ID)) {
  throw new Error(
    'COGNITO_USER_POOL_ID and COGNITO_CLIENT_ID go together - set both, or neither.'
  );
}

export const cognitoConfigured = Boolean(COGNITO_USER_POOL_ID);

// A pool's id begins with its region: eu-west-1_AbCdEfGhI.
const region = cognitoConfigured ? COGNITO_USER_POOL_ID.split('_')[0] : null;

/** What `iss` says in every token this pool signs - how one is told apart. */
export const cognitoIssuer = cognitoConfigured
  ? `https://cognito-idp.${region}.amazonaws.com/${COGNITO_USER_POOL_ID}`
  : null;

export const userPoolId = COGNITO_USER_POOL_ID || null;

/**
 * Access tokens only, and only our app's: an ID token is for the app to
 * read, not for calling an API with, and a token for another client of the
 * pool is not one this server issued a session for. The pool's keys are
 * fetched once and cached; a token signed with a key not yet seen makes it
 * look again, at most every so often.
 */
export const accessTokens = cognitoConfigured
  ? CognitoJwtVerifier.create({
      userPoolId: COGNITO_USER_POOL_ID,
      tokenUse: 'access',
      clientId: COGNITO_CLIENT_ID
    })
  : null;

export const cognito = cognitoConfigured ? new CognitoIdentityProviderClient({ region }) : null;
