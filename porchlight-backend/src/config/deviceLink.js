import { SQSClient } from '@aws-sdk/client-sqs';
import { IoTDataPlaneClient } from '@aws-sdk/client-iot-data-plane';

/**
 * The doorbells' link through AWS IoT Core: an MQTT connection per doorbell
 * to IoT Core instead of a WebSocket to this process.
 *
 * Up, IoT Core's rules put everything the doorbells say - and their connects
 * and disconnects - into one SQS queue, which devicelink/inbox.js reads.
 * Down, a command is one HTTPS call to the IoT Data API, so any process can
 * reach any doorbell without holding its connection. See
 * infra/terraform/iot.tf for the other half.
 *
 * No keys here, as with mail: in production the instance role (see
 * infra/terraform/iam.tf), locally whatever `aws login` left behind.
 *
 * Both values or neither. Without them the doorbells' WebSocket still works
 * exactly as before; with only one, half the link would be missing in a way
 * nothing would notice until a doorbell went quiet - so that refuses to
 * start instead.
 */

const { DEVICE_INBOX_URL, IOT_DATA_ENDPOINT, AWS_REGION } = process.env;

if (Boolean(DEVICE_INBOX_URL) !== Boolean(IOT_DATA_ENDPOINT)) {
  throw new Error(
    'DEVICE_INBOX_URL and IOT_DATA_ENDPOINT go together - set both, or neither. ' +
      'One without the other is half a link to the doorbells.'
  );
}

export const iotConfigured = Boolean(DEVICE_INBOX_URL);

export const inboxUrl = DEVICE_INBOX_URL || null;

const region = AWS_REGION || 'eu-west-1';

export const sqs = iotConfigured ? new SQSClient({ region }) : null;

// The account's own ATS endpoint, with or without the scheme.
export const iotData = iotConfigured
  ? new IoTDataPlaneClient({
      region,
      endpoint: IOT_DATA_ENDPOINT.startsWith('https://') ? IOT_DATA_ENDPOINT : `https://${IOT_DATA_ENDPOINT}`
    })
  : null;
