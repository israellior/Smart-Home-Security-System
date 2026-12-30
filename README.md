<div align="center">

# 🔔 Porchlight

**A Ring-style smart video doorbell, built end to end — from the Raspberry Pi at the door to the phone in your pocket.**

[![Live](https://img.shields.io/badge/live-porchl.stream-2ea44f?style=for-the-badge)](https://porchl.stream)
[![Device repo](https://img.shields.io/badge/device_repo-C%2B%2B%20%C2%B7%20Python-00599C?style=for-the-badge)](https://github.com/israellior/Smart-Home-Security-System-Device)

![React](https://img.shields.io/badge/React-20232A?logo=react&logoColor=61DAFB)
![Python](https://img.shields.io/badge/Python-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)
![MongoDB](https://img.shields.io/badge/MongoDB-47A248?logo=mongodb&logoColor=white)
![WebRTC](https://img.shields.io/badge/WebRTC%20·%20Kinesis%20Video%20Streams-333333?logo=webrtc&logoColor=white)
![AWS](https://img.shields.io/badge/AWS-232F3E?logo=amazonwebservices&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-2496ED?logo=docker&logoColor=white)
![Terraform](https://img.shields.io/badge/Terraform-7B42BC?logo=terraform&logoColor=white)
![GitHub Actions](https://img.shields.io/badge/GitHub_Actions-2088FF?logo=githubactions&logoColor=white)

</div>

<p align="center">
  <img src="docs/screenshots/live-view.png" width="28%" alt="Live view" />
  <img src="docs/screenshots/demo.webp" width="28%" alt="Tapping the light, talking, recording, and the recording landing in Activity" />
  <img src="docs/screenshots/activity.png" width="28%" alt="Activity list" />
</p>
<p align="center"><sub>The app's own screens and CSS, shown with sample data. The camera picture is an illustration.</sub></p>

## What it does

Someone rings the doorbell → every phone on that doorbell gets a notification, with the visitor's name if the doorbell knows them → you open the app, watch them live and talk back, from anywhere.

| | |
|---|---|
| 📹 **Live view and two-way talk** | Video and audio over WebRTC through Amazon Kinesis Video Streams — up to three viewers, one upload from the Pi |
| 🔔 **Instant alerts** | Rings and motion as Web Push notifications, on Android and iPhone (installable PWA) |
| 🧍 **Person detection** | On-device TensorFlow Lite model, so a passing car does not wake your phone |
| 🙂 **Known faces** | Add people with a Face ID–style scan in the app; the doorbell recognizes them and rings by name |
| 🎞️ **Clips and activity** | Every ring and motion records a 15 s clip, and you can record from the live view; filter by rings / motion / recorded / saved, keep the ones that matter |
| 👥 **Shared households** | Owner and member roles, invite by code, per-person notification preferences |
| 🔄 **Remote management** | Move the doorbell to another Wi-Fi network and install signed over-the-air updates, from the app |

## Architecture

```mermaid
flowchart LR
    PI["🔔 Doorbell<br/>Raspberry Pi 4<br/>C++ daemon + Python"]
    APP["📱 React PWA<br/>served by CloudFront"]

    subgraph AWS["AWS · eu-west-1"]
        API["API + worker<br/>Python · FastAPI<br/>REST + WebSocket<br/>ECS Fargate"]
        IOT["AWS IoT Core<br/>MQTT · SQS inbox"]
        S3[("Amazon S3<br/>clips · faces · OTA")]
        DB[("Amazon DocumentDB")]
        KVS["Kinesis Video Streams<br/>WebRTC"]
    end

    PI <-- "MQTT, X.509<br/>alerts · commands" --> IOT
    IOT <-- "queue in · publish out" --> API
    APP <-- "REST · WebSocket · Cognito token" --> API
    API --> DB
    API -. "Web Push" .-> APP
    PI -- "pre-signed upload" --> S3
    APP -- "signed playback" --> S3
    PI == "one video stream up" ==> KVS
    KVS == "a copy to each viewer" ==> APP
```

**Two rules shape everything:**

1. **The API carries no video and no clips.** Video goes through Kinesis Video Streams; clips go straight from the Pi to storage on a pre-signed URL. Apart from small face photos on their way to storage, the server only issues credentials and records facts, so a small server is enough.
2. **Alerts and clips travel on separate channels**, because they fail differently. A doorbell press must arrive in under a second; a 15 s clip is megabytes and can wait. On a single channel, an upload would delay a ring.

## Engineering highlights

- **Idempotent event ingest.** The device retries until it gets an answer, so the same press can arrive twice, and a ring can arrive *after* the motion event it upgrades. Both transports go through one ingest path: a single MongoDB upsert, plus a compare-and-set that only ever raises motion → ring. Duplicates are silent, concurrent upgrades produce exactly one notification, and the event keeps the earliest sensor time regardless of arrival order.
- **Nothing is lost during a deploy.** The device keeps a bounded offline queue (200 alerts, 24 h, 2 s → 60 s backoff). The server answers *nothing* rather than *no* when it cannot write, because silence means "retry" and a rejection means "drop".
- **Security by design.** Accounts in Amazon Cognito — passwords, passkeys, an authenticator app as a second factor, Google — with "sign out everywhere" that ends every session at once, rotating refresh tokens, per-device credentials checked in constant time, role checks on every device route, short-lived tokens for video and clips, and OTA bundles signed so even a compromised server cannot push firmware.
- **Production infrastructure as code.** About 125 resources in Terraform: 114 on AWS, plus the Cloudflare DNS records. The API runs on ECS Fargate behind an Application Load Balancer, one to three copies by CPU, with what they share live in Redis, and a worker beside it for the doorbells' messages. There is no SSH and no server to log in to: the one way into a running copy is ECS Exec, by hand, and nothing of a session is logged. Secrets live in SSM Parameter Store, and CI signs in to AWS with **OIDC**, so there are no AWS keys in GitHub.
- **Automated releases.** GitHub Actions builds the server's image, pushes to ECR, rolls it out on ECS (a new copy healthy before an old one stops), and verifies the deployment from the outside; a second workflow builds the web app, publishes it to S3 behind CloudFront, and checks it the same way.

## Tech stack

| Layer | Technologies |
|---|---|
| Frontend | React, Vite, CSS Modules, Service Worker (PWA), Web Push, MediaPipe (in-browser face scan), WebRTC, Amplify Auth |
| Backend | Python 3.15, FastAPI, pymongo on Amazon DocumentDB, Redis, AWS IoT Core (MQTT) and SQS for the doorbells, WebSocket signaling for the app, Amazon Cognito (managed login, passkeys, TOTP, Google). Rewritten from Node.js and Express in December 2026, route by route behind the load balancer, against 354 contract tests |
| Infrastructure | AWS (ECS Fargate, ALB, ECR, S3, CloudFront, ACM, Cognito, IoT Core, Kinesis Video Streams, SQS, SES, DocumentDB, ElastiCache, IAM, SSM, CloudWatch), Terraform, Docker, Cloudflare (DNS) |
| CI/CD | GitHub Actions with OIDC, Dependabot |
| Device | C++20, Python, GStreamer, TensorFlow Lite, Buildroot — see the [device repo](https://github.com/israellior/Smart-Home-Security-System-Device) |

## Repository layout

| Path | What |
|---|---|
| [`src/`](src) | React app — live view, activity, sharing, faces, push, Wi-Fi and software settings |
| [`porchlight-server/`](porchlight-server) | The API and the worker: REST, WebSocket signaling, the doorbells' link, and the doorbell factory — [server README](porchlight-server/README.md), and its [contract tests](porchlight-server/contract-tests/README.md) |
| [`infra/`](infra) | Terraform and the production runbook — [infra README](infra/README.md) |
| [`.github/workflows/`](.github/workflows) | Build, release and verify pipelines: the server, and the web app |

## Running locally

```bash
# 1. The server (needs a MongoDB; the contract tests' bench has one -
#    see porchlight-server/README.md)
cd porchlight-server
uv sync
MONGODB_URI=mongodb://127.0.0.1:27117/porchlight uv run porchlight api   # http://localhost:8000

# 2. Web app
cd ..
npm install
npm run dev            # http://localhost:5173
```

Register an account, then add a doorbell: **Set up later** creates one with no hardware behind it. To point the app at another backend, copy `.env.example` to `.env.local` and set `VITE_API_URL`.

## What I'd do next

- **PostgreSQL.** The last step of the backend rewrite: the database moves from DocumentDB to Amazon RDS for PostgreSQL.
- **End-to-end tests** for the alert → push → live-view flow, running against a simulated device in CI.

## How it was built

Designed and built by me, from the first commit to production in under 4 weeks, using [Claude Code](https://claude.com/claude-code) as a pair programmer. The design decisions are written down in the device repo's [`DESIGN.md`](https://github.com/israellior/Smart-Home-Security-System-Device/blob/main/DESIGN.md) and [`docs/architecture.md`](https://github.com/israellior/Smart-Home-Security-System-Device/blob/main/docs/architecture.md).

---

<div align="center">
<b>Lior Israel</b> · <a href="https://www.linkedin.com/in/liorisrael1">LinkedIn</a> · <a href="https://github.com/israellior">GitHub</a>
</div>
