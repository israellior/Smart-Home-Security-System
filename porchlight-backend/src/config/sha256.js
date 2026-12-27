import { createHash, createHmac } from 'node:crypto';

/**
 * SHA-256 for AWS's request signer (@smithy/signature-v4), from Node's own
 * crypto rather than one more package: the interface is four methods. For
 * live video's links (video.js) and Redis's pass (signaling/awsPass.js).
 */
export class Sha256 {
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
