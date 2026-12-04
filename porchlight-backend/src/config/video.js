import { createHash, createHmac, randomBytes } from 'node:crypto';
import {
  KinesisVideoClient,
  CreateSignalingChannelCommand,
  DescribeSignalingChannelCommand,
  DeleteSignalingChannelCommand,
  CreateStreamCommand,
  DescribeStreamCommand,
  DeleteStreamCommand,
  DescribeMediaStorageConfigurationCommand,
  UpdateMediaStorageConfigurationCommand,
  GetSignalingChannelEndpointCommand
} from '@aws-sdk/client-kinesis-video';
import { KinesisVideoSignalingClient, GetIceServerConfigCommand } from '@aws-sdk/client-kinesis-video-signaling';
import {
  KinesisVideoWebRTCStorageClient,
  JoinStorageSessionAsViewerCommand
} from '@aws-sdk/client-kinesis-video-webrtc-storage';
import { SignatureV4 } from '@smithy/signature-v4';

/**
 * Live video through Amazon Kinesis Video Streams WebRTC, in its
 * Multi-viewer ("storage session") mode.
 *
 * Each doorbell has one signaling channel and one stream, both named
 * porchlight-<deviceId>. The doorbell joins its channel as the master with
 * credentials from its own IoT certificate (infra/terraform/video.tf), and
 * AWS's storage session copies its picture out to up to three viewers and
 * mixes their voices back to it.
 *
 * The browser holds no AWS credentials. This server, after checking
 * membership, signs the browser a two-minute URL to the channel under a
 * client ID it chose, hands it TURN servers, and makes the one call a viewer
 * cannot make for itself: JoinStorageSessionAsViewer, which is what gets the
 * storage session to send that client an offer.
 *
 * A signed URL carries this server's access key ID and session token, never
 * its secret key. It is good for one request - connecting to that channel
 * under that client ID - for two minutes, and cannot sign anything else.
 *
 * No keys here either: the instance role in production (iam.tf), locally
 * whatever `aws login` left behind.
 */

const { VIDEO_CREDENTIALS_ENDPOINT, VIDEO_ROLE_ALIAS, AWS_REGION } = process.env;

// Both or neither, as with the device link: a doorbell handed half of where
// to get its credentials fails far away, in a log nobody is reading.
if (Boolean(VIDEO_CREDENTIALS_ENDPOINT) !== Boolean(VIDEO_ROLE_ALIAS)) {
  throw new Error(
    'VIDEO_CREDENTIALS_ENDPOINT and VIDEO_ROLE_ALIAS go together - set both, or neither.'
  );
}

export const videoConfigured = Boolean(VIDEO_CREDENTIALS_ENDPOINT && VIDEO_ROLE_ALIAS);

const region = AWS_REGION || 'eu-west-1';

// How long a signed URL is good for. Only the connect needs it: once the
// socket is open it stays open, so a short window costs nothing.
const URL_TTL_SECONDS = 120;

// The least KVS keeps. Nothing reads the stream - recordings are not shown
// in the app - but Multi-viewer needs one to exist, with some retention.
const RETENTION_HOURS = 1;

// Endpoints belong to a channel and do not move, so asking once an hour is
// plenty, and it takes a call off every viewer's way in.
const ENDPOINT_TTL_MS = 60 * 60 * 1000;

const kv = videoConfigured ? new KinesisVideoClient({ region }) : null;

/** The channel's and the stream's name for a doorbell. */
export function videoName(deviceId) {
  return `porchlight-${deviceId}`;
}

/**
 * Where the doorbell is to connect, for `viewer-requested`. Names, not
 * ARNs: the doorbell's role reaches only porchlight-<its thing>, and the
 * SDK looks the rest up itself.
 */
export function doorbellVideo(deviceId) {
  return {
    channel: videoName(deviceId),
    region,
    credentialsEndpoint: VIDEO_CREDENTIALS_ENDPOINT,
    roleAlias: VIDEO_ROLE_ALIAS
  };
}

/** A client ID for one viewer session: random, and naming nobody. */
export function newClientId() {
  return `viewer-${randomBytes(9).toString('hex')}`;
}

const CLIENT_ID = /^viewer-[0-9a-f]{18}$/;
export function isClientId(value) {
  return typeof value === 'string' && CLIENT_ID.test(value);
}

/**
 * Makes sure a doorbell's stream and channel exist and are linked, and
 * returns { channelArn, streamArn }. Adopts whatever is already there under
 * the name - made by an earlier call that failed halfway, or by hand.
 * Throws on anything AWS says other than "not found" or "already exists".
 */
export async function ensureVideo(deviceId) {
  if (!kv) throw new Error('Live video through KVS is not configured');
  const name = videoName(deviceId);
  const streamArn = await ensureStream(name);
  const channelArn = await ensureChannel(name);

  const { MediaStorageConfiguration: storage } = await kv.send(
    new DescribeMediaStorageConfigurationCommand({ ChannelARN: channelArn })
  );
  if (storage?.Status !== 'ENABLED' || storage?.StreamARN !== streamArn) {
    await kv.send(
      new UpdateMediaStorageConfigurationCommand({
        ChannelARN: channelArn,
        MediaStorageConfiguration: { StreamARN: streamArn, Status: 'ENABLED' }
      })
    );
  }
  return { channelArn, streamArn };
}

async function ensureStream(name) {
  const describe = async () =>
    (await kv.send(new DescribeStreamCommand({ StreamName: name }))).StreamInfo.StreamARN;
  try {
    return await describe();
  } catch (err) {
    if (err.name !== 'ResourceNotFoundException') throw err;
  }
  try {
    return (
      await kv.send(new CreateStreamCommand({ StreamName: name, DataRetentionInHours: RETENTION_HOURS }))
    ).StreamARN;
  } catch (err) {
    // Made by a request a moment ahead of this one.
    if (err.name !== 'ResourceInUseException') throw err;
    return describe();
  }
}

async function ensureChannel(name) {
  const describe = async () =>
    (await kv.send(new DescribeSignalingChannelCommand({ ChannelName: name }))).ChannelInfo.ChannelARN;
  try {
    return await describe();
  } catch (err) {
    if (err.name !== 'ResourceNotFoundException') throw err;
  }
  try {
    return (
      await kv.send(
        new CreateSignalingChannelCommand({ ChannelName: name, ChannelType: 'SINGLE_MASTER' })
      )
    ).ChannelARN;
  } catch (err) {
    if (err.name !== 'ResourceInUseException') throw err;
    return describe();
  }
}

/**
 * Deletes a doorbell's channel and stream, for a doorbell deleted. Storage
 * is unlinked first, so neither delete finds the other still holding on.
 * Each step is best-effort against "not found": a half-made pair goes too.
 */
export async function deleteVideo(deviceId) {
  if (!kv || !deviceId) return;
  const name = videoName(deviceId);
  const gone = (err) => err.name === 'ResourceNotFoundException';

  let channel = null;
  try {
    channel = (await kv.send(new DescribeSignalingChannelCommand({ ChannelName: name }))).ChannelInfo;
  } catch (err) {
    if (!gone(err)) throw err;
  }
  if (channel) {
    endpointCache.delete(channel.ChannelARN);
    try {
      await kv.send(
        new UpdateMediaStorageConfigurationCommand({
          ChannelARN: channel.ChannelARN,
          MediaStorageConfiguration: { Status: 'DISABLED' }
        })
      );
    } catch (err) {
      if (!gone(err)) throw err;
    }
    await kv
      .send(new DeleteSignalingChannelCommand({ ChannelARN: channel.ChannelARN, CurrentVersion: channel.Version }))
      .catch((err) => {
        if (!gone(err)) throw err;
      });
  }

  let stream = null;
  try {
    stream = (await kv.send(new DescribeStreamCommand({ StreamName: name }))).StreamInfo;
  } catch (err) {
    if (!gone(err)) throw err;
  }
  if (stream) {
    await kv
      .send(new DeleteStreamCommand({ StreamARN: stream.StreamARN, CurrentVersion: stream.Version }))
      .catch((err) => {
        if (!gone(err)) throw err;
      });
  }
}

const endpointCache = new Map(); // channelArn -> { wss, https, webrtc, at }
const signalingClients = new Map(); // https endpoint -> client
const storageClients = new Map(); // webrtc endpoint -> client

async function endpoints(channelArn) {
  const cached = endpointCache.get(channelArn);
  if (cached && Date.now() - cached.at < ENDPOINT_TTL_MS) return cached;
  const { ResourceEndpointList } = await kv.send(
    new GetSignalingChannelEndpointCommand({
      ChannelARN: channelArn,
      SingleMasterChannelEndpointConfiguration: { Protocols: ['WSS', 'HTTPS', 'WEBRTC'], Role: 'VIEWER' }
    })
  );
  const by = Object.fromEntries(ResourceEndpointList.map((e) => [e.Protocol, e.ResourceEndpoint]));
  const found = { wss: by.WSS, https: by.HTTPS, webrtc: by.WEBRTC, at: Date.now() };
  endpointCache.set(channelArn, found);
  return found;
}

function clientFor(cache, endpoint, Client) {
  let client = cache.get(endpoint);
  if (!client) {
    client = new Client({ region, endpoint });
    cache.set(endpoint, client);
  }
  return client;
}

/**
 * What a browser needs to connect as `clientId`: { url, iceServers,
 * expiresAt }. The TURN credentials in iceServers are AWS's own, short-lived
 * and meant for the viewer - but still never logged.
 */
export async function viewerGrant(channelArn, clientId) {
  if (!kv) throw new Error('Live video through KVS is not configured');
  const eps = await endpoints(channelArn);
  const [turn, url] = await Promise.all([
    clientFor(signalingClients, eps.https, KinesisVideoSignalingClient).send(
      new GetIceServerConfigCommand({ ChannelARN: channelArn, ClientId: clientId })
    ),
    presign(eps.wss, channelArn, clientId)
  ]);
  return {
    url,
    iceServers: [
      { urls: `stun:stun.kinesisvideo.${region}.amazonaws.com:443` },
      ...(turn.IceServerList ?? []).map((s) => ({ urls: s.Uris, username: s.Username, credential: s.Password }))
    ],
    expiresAt: new Date(Date.now() + URL_TTL_SECONDS * 1000).toISOString()
  };
}

/**
 * Tells the doorbell's storage session to take `clientId` on - it sends that
 * client an offer through the channel. Only useful while the doorbell is
 * live and the viewer's socket is open: a viewer joined before either is
 * dropped, which is why calls.js decides when.
 */
export async function joinAsViewer(channelArn, clientId) {
  const eps = await endpoints(channelArn);
  await clientFor(storageClients, eps.webrtc, KinesisVideoWebRTCStorageClient).send(
    new JoinStorageSessionAsViewerCommand({ channelArn, clientId })
  );
}

// SHA-256 for the signer, from Node's own crypto rather than one more
// package: the interface is four methods.
class Sha256 {
  constructor(secret) {
    this.secret = secret;
    this.reset();
  }
  update(data) {
    this.hash.update(data);
  }
  digest() {
    return Promise.resolve(new Uint8Array(this.hash.digest()));
  }
  reset() {
    this.hash = this.secret ? createHmac('sha256', this.secret) : createHash('sha256');
  }
}

async function presign(wssEndpoint, channelArn, clientId) {
  const signer = new SignatureV4({ credentials: kv.config.credentials, region, service: 'kinesisvideo', sha256: Sha256 });
  const host = new URL(wssEndpoint);
  const signed = await signer.presign(
    {
      method: 'GET',
      protocol: 'wss:',
      hostname: host.hostname,
      path: host.pathname || '/',
      headers: { host: host.hostname },
      query: { 'X-Amz-ChannelARN': channelArn, 'X-Amz-ClientId': clientId }
    },
    { expiresIn: URL_TTL_SECONDS }
  );
  const query = Object.entries(signed.query)
    .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
    .join('&');
  return `wss://${host.hostname}${signed.path}?${query}`;
}
