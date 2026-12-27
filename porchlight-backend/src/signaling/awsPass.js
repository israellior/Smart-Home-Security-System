import { SignatureV4 } from '@smithy/signature-v4';
import { fromNodeProviderChain } from '@aws-sdk/credential-providers';
import { Sha256 } from '../config/sha256.js';

/**
 * Signing in to Redis (ElastiCache Serverless) with this server's AWS role,
 * as it signs in to the database: IAM authentication. No password exists.
 * Each new connection shows a pass made then, good for 15 minutes: a
 * request to connect, presigned with AWS's Signature Version 4 for the
 * elasticache service, without its scheme. The Python server makes the
 * same (porchlight/shared/redis.py), and both tests hold one pass, so the
 * two stay the same.
 */

/** How long a pass is good for: ElastiCache's longest. */
export const PASS_SECONDS = 15 * 60;

export async function awsPass({ user, cache, region, credentials, signingDate = new Date() }) {
  // The cache's name is the host, lower case, as ElastiCache checks it.
  const host = cache.toLowerCase();
  const signer = new SignatureV4({ credentials, region, service: 'elasticache', sha256: Sha256 });
  const signed = await signer.presign(
    {
      method: 'GET',
      protocol: 'http:',
      hostname: host,
      path: '/',
      headers: { host },
      query: { Action: 'connect', User: user, ResourceType: 'ServerlessCache' }
    },
    { expiresIn: PASS_SECONDS, signingDate }
  );
  const query = Object.entries(signed.query)
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
    .join('&');
  return `${host}/?${query}`;
}

/**
 * The address news.js gives the cluster, and how it signs in.
 *
 * Without REDIS_IAM_CACHE, REDIS_URL as it is: the bench's Redis takes
 * anyone. With it (the cache's name), REDIS_URL names this server's Redis
 * user and no password, and every connection signs in as that user with a
 * fresh pass. ElastiCache ends such a connection after 12 hours; the
 * client reconnects by itself, signs in afresh and subscribes again.
 *
 * Throws for settings that can't work. `credentials` stand in for the
 * instance role's (the SDK finds those, and renews them), for tests.
 */
export function redisSignIn(env, credentials = fromNodeProviderChain()) {
  const url = env.REDIS_URL;
  const cache = env.REDIS_IAM_CACHE;
  if (!cache) return { url };

  const parsed = new URL(url);
  const user = decodeURIComponent(parsed.username);
  const region = env.AWS_REGION;
  if (!user || parsed.password || !region) {
    throw new Error(
      'REDIS_IAM_CACHE takes REDIS_URL with a user and no password (rediss://<user>@<address>:6379), and AWS_REGION'
    );
  }
  // The client takes a user from the address or from the sign-in, and the
  // address's would win over a pass.
  parsed.username = '';
  return {
    url: parsed.toString(),
    credentialsProvider: {
      type: 'async-credentials-provider',
      credentials: async () => ({
        username: user,
        password: await awsPass({ user, cache, region, credentials })
      })
    }
  };
}
