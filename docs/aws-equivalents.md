# Runtime components and their AWS equivalents

Each box in the runtime diagram ([architecture.drawio](architecture.drawio), page "Runtime architecture"), what it does, and the AWS service that would replace it.
✅ = already on AWS. "None" = there is no AWS replacement.

Written 2026-11-29.

## The doorbell (Raspberry Pi 4)

| Component | What it does | AWS swap |
|---|---|---|
| **porchlightd** | The C++ daemon at the center of the doorbell. It reads the button and motion sensor, plays the chime and drives the LED. It also queues alerts while offline and starts and watches the Python services. | None. It's your own logic. You could package it as an **AWS IoT Greengrass** component, but Greengrass would only deploy it, not replace it. |
| **Server bridge** | The doorbell's permanent connection to the API (WebSocket plus HTTPS), using a per-device credential. Alerts go up and commands come down. | ✅ Moved (2026-12-02): **AWS IoT Core**, MQTT over TLS with an X.509 certificate per device, which the doorbell asks the API for with its credential. No Device Shadow: the doorbell's hello carries its state. |
| **Live call** | Sends the camera and microphone over WebRTC and plays the viewer's voice through the speaker, with echo cancellation. | **Kinesis Video Streams with WebRTC**. It was built for cameras and doorbells and has a C SDK for the device and two-way audio. See the LiveKit row for the trade-off. |
| **Recorder & on-device vision** | Records 15-second MP4 clips with GStreamer, and runs person detection and face recognition on the Pi (LiteRT). | Better to keep it on the device. **Amazon Rekognition** could do the detection and face matching in the cloud, but then faces leave the house and every ring waits on a network round-trip. |
| **Clip uploader** | Uploads each clip straight to storage on a presigned URL. | **S3** presigned PUT, the same mechanism as now. You could also store video continuously in **Kinesis Video Streams** instead of keeping separate clips. |
| **OTA updater · Wi-Fi setup** | Installs signed A/B updates with RAUC, and raises its own Wi-Fi access point for first-time setup. | OTA: **AWS IoT Jobs** schedules and tracks rollouts, and RAUC still does the install on the Pi. Wi-Fi setup: none, because it happens locally before the doorbell has internet. |
| **Hardware** | The camera, audio board (mic and speaker), motion sensor, button and LED. | None, it's physical. |
| **OS image** | The custom Linux (Buildroot) with A/B partitions and U-Boot. | None. FreeRTOS targets microcontrollers, not a Pi. |

## AWS (already here)

| Component | What it does | AWS swap |
|---|---|---|
| **EC2 t4g.small** | The single server that runs both containers in Docker Compose. | ✅ Already AWS. The managed option would be **ECS on Fargate**. To run more than one copy, you'd first have to move the WebSocket registry and the talk/record turns out of process memory. |
| **Caddy 2** | Terminates TLS with Let's Encrypt certificates and forwards traffic to the API, including WebSockets. | **Application Load Balancer** with **ACM** certificates. An ALB handles WebSockets, and ACM replaces Let's Encrypt. |
| **Porchlight API** | Node.js/Express: the REST API, the WebSocket signaling, accounts, devices, events, issuing LiveKit tokens, Web Push and presigned URLs. | ✅ Already on AWS. If you wanted managed pieces: **Amazon Cognito** instead of the self-built JWT/bcrypt auth, and **API Gateway WebSocket APIs** instead of `/signal`. |
| **Amazon SES** | Sent the account emails (password reset) until Cognito took accounts over; the domain identity stays for Cognito's emails once SES leaves its sandbox. | ✅ AWS |

## The user's phone or browser

| Component | What it does | AWS swap |
|---|---|---|
| **React SPA** | The app itself: live view, activity, settings. Built with Vite. | Runs in the browser. Only its hosting changes (see Workers below). |
| **livekit-client** | Watches the live video and sends the user's voice back. | Changes only if you replace LiveKit: the **KVS WebRTC JS SDK** or the **IVS** web SDK. |
| **MediaPipe Tasks Vision** | The Face ID–style scan in the browser that captures good photos of a person. | None needed. It runs on the phone. Rekognition could check photos on the server, but you'd lose the live guidance during the scan. |
| **MediaRecorder** | Records a clip from the live view. | None. It's a browser API. |
| **Service Worker** | Receives Web Push messages and shows the notification. | None. It's part of the browser. |

## Outside services

| Component | What it does | AWS swap |
|---|---|---|
| **LiveKit Cloud** | A WebRTC SFU: the Pi uploads one stream, and LiveKit sends a copy to each viewer. | Two options. **Kinesis Video Streams WebRTC** is purpose-built for doorbells, but it's peer-to-peer: the Pi sends a separate stream to each viewer (up to 10), so you lose "upload once". **IVS Real-Time Streaming** keeps the SFU model, but its SDKs are aimed at web and mobile, so the Pi side is harder. |
| **MongoDB Atlas** | The database: users, devices, events, people, push subscriptions. It already runs on AWS in eu-west-1. | **Amazon DocumentDB**: MongoDB-compatible, so Mongoose mostly keeps working, but it costs more than the free M0 tier. Or **DynamoDB**, which means rewriting the data layer. |
| **Browser push services** (FCM · Apple · Mozilla) | Deliver Web Push messages to the phone. | **None.** Web Push has to go through the push service of the user's browser vendor. SNS mobile push only works for native apps. |
| **Cloudflare R2** | Stores clips, face photos and OTA bundles. | **Amazon S3** ✅ *moved, November 2026: the `porchlight-storage` bucket, signed with a dedicated IAM user's key.* This was the easiest swap: the backend already talked to R2 through the AWS S3 SDK. The catch is cost: R2 charges nothing for downloads, S3 does. |
| **Cloudflare Workers** | Serves the React app at porchl.stream. | **S3 + CloudFront** ✅ *moved, December 2026: a private bucket behind CloudFront, with an ACM certificate, a CloudFront Function for app routes, and the security headers in a response headers policy.* AWS Amplify Hosting would have been the simpler alternative. |
