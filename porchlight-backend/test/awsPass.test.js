import { test } from 'node:test';
import assert from 'node:assert/strict';
import { awsPass, redisSignIn, PASS_SECONDS } from '../src/signaling/awsPass.js';

const EXAMPLE_KEYS = {
  accessKeyId: 'AKIDEXAMPLE',
  secretAccessKey: 'wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY',
  sessionToken: 'session/token+example='
};

// What the Python server's aws_pass signs for the same request, keys and
// moment (porchlight-server/tests/test_redis.py holds it too): two signing
// libraries, one pass.
const PYTHONS_SIGNATURE = '9893efb4b7baf41baa5a1585cfc8651f555a1f2a3ad99e053869046daff8e460';

const fields = (pass) => {
  const [host, query] = pass.split('/?');
  return { host, query: Object.fromEntries(new URLSearchParams(query)) };
};

test('a pass is a request to connect, signed as the Python server signs it', async () => {
  const pass = await awsPass({
    user: 'porchlight-server',
    cache: 'Porchlight',
    region: 'eu-west-1',
    credentials: EXAMPLE_KEYS,
    signingDate: new Date('2026-12-26T08:00:00Z')
  });

  assert.deepEqual(fields(pass), {
    host: 'porchlight',
    query: {
      Action: 'connect',
      User: 'porchlight-server',
      ResourceType: 'ServerlessCache',
      'X-Amz-Algorithm': 'AWS4-HMAC-SHA256',
      'X-Amz-Credential': 'AKIDEXAMPLE/20261226/eu-west-1/elasticache/aws4_request',
      'X-Amz-Date': '20261226T080000Z',
      'X-Amz-Expires': String(PASS_SECONDS),
      'X-Amz-SignedHeaders': 'host',
      'X-Amz-Security-Token': 'session/token+example=',
      'X-Amz-Signature': PYTHONS_SIGNATURE
    }
  });
  assert.equal(PASS_SECONDS, 900);
});

test('without REDIS_IAM_CACHE the address is used as it is, with no sign-in', () => {
  assert.deepEqual(redisSignIn({ REDIS_URL: 'redis://127.0.0.1:26379' }, EXAMPLE_KEYS), {
    url: 'redis://127.0.0.1:26379'
  });
});

test('with REDIS_IAM_CACHE every connection signs in as the address\'s user with a fresh pass', async () => {
  const { url, credentialsProvider } = redisSignIn(
    {
      REDIS_URL: 'rediss://porchlight-api@porchlight-abc.serverless.euw1.cache.amazonaws.com:6379',
      REDIS_IAM_CACHE: 'porchlight',
      AWS_REGION: 'eu-west-1'
    },
    EXAMPLE_KEYS
  );

  // The user goes with the sign-in, not the address, where it would win.
  assert.equal(url, 'rediss://porchlight-abc.serverless.euw1.cache.amazonaws.com:6379');
  assert.equal(credentialsProvider.type, 'async-credentials-provider');
  const { username, password } = await credentialsProvider.credentials();
  assert.equal(username, 'porchlight-api');
  const { host, query } = fields(password);
  assert.equal(host, 'porchlight');
  assert.equal(query.User, 'porchlight-api');
  assert.match(query['X-Amz-Credential'], /^AKIDEXAMPLE\/\d{8}\/eu-west-1\/elasticache\/aws4_request$/);
});

for (const [why, env] of [
  ['no user', { REDIS_URL: 'rediss://cache.example:6379', AWS_REGION: 'eu-west-1' }],
  ['a password', { REDIS_URL: 'rediss://porchlight-api:a-password@cache.example:6379', AWS_REGION: 'eu-west-1' }],
  ['no region', { REDIS_URL: 'rediss://porchlight-api@cache.example:6379' }]
]) {
  test(`signing in with AWS is refused with ${why}`, () => {
    assert.throws(() => redisSignIn({ ...env, REDIS_IAM_CACHE: 'porchlight' }, EXAMPLE_KEYS), /REDIS_IAM_CACHE/);
  });
}
