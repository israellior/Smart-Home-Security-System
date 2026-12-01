import { SQSClient } from '@aws-sdk/client-sqs';
import { IoTClient } from '@aws-sdk/client-iot';
import { IoTDataPlaneClient } from '@aws-sdk/client-iot-data-plane';

/**
 * The doorbells' link through AWS IoT Core: an MQTT connection per doorbell
 * to IoT Core instead of a WebSocket to this process.
 *
 * Up, IoT Core's rules put everything the doorbells say - and their connects
 * and disconnects - into one SQS queue, which devicelink/inbox.js reads.
 * Down, a command is one HTTPS call to the IoT Data API, so any process can
 * reach any doorbell without holding its connection. And a doorbell gets
 * its certificate from here, in exchange for its credential
 * (devicelink/certificates.js). See infra/terraform/iot.tf for the other
 * half.
 *
 * No keys here, as with mail: in production the instance role (see
 * infra/terraform/iam.tf), locally whatever `aws login` left behind.
 *
 * All three values or none. Without them the doorbells' WebSocket still
 * works exactly as before; with only some, part of the link would be
 * missing in a way nothing would notice until a doorbell went quiet - so
 * that refuses to start instead.
 */

const { DEVICE_INBOX_URL, IOT_DATA_ENDPOINT, IOT_DEVICE_POLICY, AWS_REGION } = process.env;

const set = [DEVICE_INBOX_URL, IOT_DATA_ENDPOINT, IOT_DEVICE_POLICY].filter(Boolean).length;
if (set !== 0 && set !== 3) {
  throw new Error(
    'DEVICE_INBOX_URL, IOT_DATA_ENDPOINT and IOT_DEVICE_POLICY go together - set all three, ' +
      'or none. Some without the others is part of a link to the doorbells.'
  );
}

export const iotConfigured = set === 3;

export const inboxUrl = DEVICE_INBOX_URL || null;

// The account's own ATS endpoint, as a host name - which is also what a
// doorbell is handed with its certificate, to connect to.
export const iotEndpoint = iotConfigured ? IOT_DATA_ENDPOINT.replace(/^https:\/\//, '').replace(/\/+$/, '') : null;

// The one policy every doorbell's certificate is attached to (iot.tf).
export const devicePolicy = IOT_DEVICE_POLICY || null;

const region = AWS_REGION || 'eu-west-1';

export const sqs = iotConfigured ? new SQSClient({ region }) : null;

// Publishing to the doorbells (the data plane).
export const iotData = iotConfigured
  ? new IoTDataPlaneClient({ region, endpoint: `https://${iotEndpoint}` })
  : null;

// Issuing and retiring their certificates and things (the control plane).
export const iot = iotConfigured ? new IoTClient({ region }) : null;
