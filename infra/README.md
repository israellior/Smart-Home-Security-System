# Production

How Porchlight runs in production, how to stand it up from nothing, and
how to operate it afterwards.

```
 doorbell ─┐                                        ┌─> MongoDB Atlas (eu-west-1)
 browser ──┼─ https/wss ─> api.<domain> ─> Caddy ─> API ─┼─> Amazon S3 (clips, faces, OTA)
           │              (EC2, eu-west-1, Elastic IP)   └─> LiveKit Cloud (tokens only)
           └─ https ────> <domain> (CloudFront + S3: the React app)
```

- **API**: one Docker container on one EC2 `t4g.small`, behind Caddy, which
  terminates TLS with Let's Encrypt and proxies the signaling WebSocket.
- **Exactly one instance, on purpose.** The socket registry, the talk
  floor and the claim rate limiter live in process memory. A deploy is
  stop-then-start: a few seconds in which doorbells reconnect (they are
  told why, with close code 1012). Going multi-instance means moving that
  state out first. That is also when ECS behind a load balancer starts
  paying for itself.
- **No SSH.** Nothing listens on port 22. Shell access and deploys both go
  through AWS Systems Manager.
- **No AWS keys anywhere in GitHub.** CI authenticates with OIDC and can
  only assume its role from this repo's `production` environment.
- **Secrets live in SSM Parameter Store**, not in git, Terraform state, or
  the image.

| Path | What |
|---|---|
| `terraform/` | Every AWS resource plus the `api.<domain>` DNS record |
| `server/` | What runs on the box: `compose.yaml`, `Caddyfile`, `deploy.sh` |
| `scripts/put-secret.sh` | Stores one secret in Parameter Store |
| `../.github/workflows/deploy-api.yml` | Build, push, release, verify |

> **Git Bash on Windows** rewrites arguments that start with `/` into
> Windows paths, which breaks every `/porchlight/prod/...` parameter name.
> Run `export MSYS_NO_PATHCONV=1` in any shell you use for the commands
> below. `put-secret.sh` sets it for itself.

---

## Standing it up

Once, in this order. Each step says what it needs from the previous one.

### 1. Accounts (by hand)

- **AWS**: new account, Free Plan. Put MFA on the root user straight
  away, then create an **IAM user** for yourself, with console access,
  its own MFA, and `AdministratorAccess`. Don't use root again.

  **Not IAM Identity Center.** It's the usual advice, but using it for
  account access needs an AWS Organization. Creating one on a Free Plan
  account moves the account to the Paid Plan and expires the credits
  immediately.
- **Cloudflare**: buy the domain. Create an API token with
  *Zone → DNS → Edit* on that one zone and nothing else. Note the zone's
  **Zone ID** from its Overview page.
- **Atlas**: a new project `porchlight-prod`, with an M0 cluster on
  **AWS / eu-west-1**. Leave the IP access list empty for now.
- **LiveKit**: a separate project for production, so dev tokens can
  never join prod rooms.
- **Local tools**: Terraform
  (`winget install Hashicorp.Terraform`), and the
  [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)
  for `aws ssm start-session`.

### 2. Sign the AWS CLI in

The access keys in `~/.aws/credentials` from before are invalid. Move
that file aside, then, with AWS CLI 2.32 or later:

```bash
aws login --profile porchlight --region eu-west-1   # opens the browser; sign in as the IAM user
export AWS_PROFILE=porchlight
aws sts get-caller-identity                         # should print the new account
```

The CLI gets short-lived credentials from your console sign-in and
refreshes them for up to 12 hours. Run `aws login` again after that.
There are no long-lived keys on your machine.

### 3. The Terraform state bucket

The state has to live somewhere before Terraform can run, so this one
bucket is made by hand:

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
STATE_BUCKET=porchlight-tfstate-$ACCOUNT
aws s3api create-bucket --bucket $STATE_BUCKET --region eu-west-1 \
  --create-bucket-configuration LocationConstraint=eu-west-1
aws s3api put-bucket-versioning --bucket $STATE_BUCKET \
  --versioning-configuration Status=Enabled
aws s3api put-public-access-block --bucket $STATE_BUCKET \
  --public-access-block-configuration BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
```

Versioning is what lets you recover from a corrupted or mistaken state.

### 4. Apply

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars   # fill it in
export CLOUDFLARE_API_TOKEN=$(cat cloudflare.token)  # gitignored; the token from step 1
terraform init -backend-config="bucket=$STATE_BUCKET"
terraform plan -out tfplan                     # read it
terraform apply tfplan
```

Commit `.terraform.lock.hcl` afterwards. Then:

```bash
terraform output public_ip          # -> step 5
terraform output github_variables   # -> step 7
```

The instance installs Docker on first boot, which takes a minute or two
after `apply` returns.

### 5. Let the server reach Atlas

In `porchlight-prod` → *Network Access*, add `public_ip` as a `/32`
entry. It's an Elastic IP, so it survives the instance being replaced.
Create a database user, and build the connection string with
`/porchlight` as the database name.

### 6. Secrets

```bash
infra/scripts/put-secret.sh MONGODB_URI
infra/scripts/put-secret.sh CLAIM_CODE_PEPPER --generate   # once, ever - see below
infra/scripts/put-secret.sh LIVEKIT_URL
infra/scripts/put-secret.sh LIVEKIT_API_KEY
infra/scripts/put-secret.sh LIVEKIT_API_SECRET

# Storage: the key of the porchlight-storage IAM user, which Terraform
# made. Create it in the console (IAM -> Users -> porchlight-storage ->
# Security credentials -> Create access key) - never in Terraform, or the
# secret lands in the state. Paste with Shift+Insert in Git Bash.
infra/scripts/put-secret.sh STORAGE_ACCESS_KEY_ID
infra/scripts/put-secret.sh STORAGE_SECRET_ACCESS_KEY

# Web Push: one key pair, made locally, stored as two parameters.
(cd porchlight-backend && npx web-push generate-vapid-keys)
infra/scripts/put-secret.sh VAPID_PUBLIC_KEY    # once, ever - see below
infra/scripts/put-secret.sh VAPID_PRIVATE_KEY
```

`PUBLIC_API_URL`, `CLIENT_ORIGIN`, `STORAGE_BUCKET` and the `COGNITO_*` pair come
from Terraform and follow the domain and the account. A deploy refuses to start while any required value is
missing, and the error names each one.

**The VAPID pair is permanent too.** Every browser that turned
notifications on subscribed with its public half; replace it and they all
go quiet until each person turns notifications on again. The script
refuses to overwrite either without `--force`.

**`CLAIM_CODE_PEPPER` is permanent for this database.** Every claim code
is hashed under it, so replacing it silently invalidates every unclaimed
sticker. The script refuses to overwrite it without `--force`.

### 7. GitHub

*Settings → Environments → New environment* `production`:

- **Deployment branches**: *Selected branches* → `main`. This, together
  with the role's trust policy, is what stops a fork's PR from deploying.
- **Environment variables**: one per key in `terraform output
  github_variables`.

### 8. The web app (CloudFront)

The React build is served from a private S3 bucket behind CloudFront, all
of it in Terraform (`terraform/web.tf`): the bucket and its policy, an ACM
certificate in **us-east-1** (the only region CloudFront takes
certificates from) with its validation record, a CloudFront Function that
gives app routes like `/devices/x` the `index.html`, the security headers,
and the `<domain>` record itself - a CNAME at the apex, which Cloudflare
flattens.

`.github/workflows/deploy-web.yml` builds and publishes on every push to
`main` that touches the frontend. It needs `WEB_BUCKET`,
`WEB_DISTRIBUTION_ID` and `WEB_URL` among the environment variables from
step 7. It sets `VITE_API_URL` from `API_URL` at build time, because Vite
bakes it into the bundle.

### 9. First release

Merge to `main`, or run **Deploy API** by hand from the Actions tab.
Then check:

```bash
curl https://api.<domain>/api/health     # {"ok":true}
```

Open `https://<domain>` and register. This is a new database, so it's a
new account.

### 10. Move porch-2 to production

porch-2's current certificate points at `http://192.168.0.219:4000`. Mint
it again against production, from inside the container, since that's
where the production secrets and the Atlas allowlist are:

```bash
aws ssm start-session --target <INSTANCE_ID>
sudo docker compose --project-directory /opt/porchlight exec api \
  node scripts/mint-device.mjs --device-id porch-2 --name "Front Door" --json
```

Put that JSON on the Pi at `/boot/firmware/porchlight.json` and reboot.
Firstboot runs again whenever a certificate is present, even on a unit
that was provisioned before. Then claim the doorbell in the app with the
new claim code. The file holds a live credential, so delete your copy
once the Pi has consumed it.

### 11. Sign-in email

Sign-in emails - sign-up codes, password resets - are Amazon Cognito's,
and so far go out from Cognito's own sender: about fifty a day, from an
address that isn't ours. The API sends no email.

Our own `no-reply@<domain>` is ready for when that is outgrown. Terraform
has already made the SES identity and its DKIM, MAIL FROM and DMARC
records; SES marks the domain verified once it sees the DKIM CNAMEs,
usually within minutes:

```bash
aws sesv2 get-email-identity --email-identity <domain>   --query '[VerifiedForSendingStatus, DkimAttributes.Status]'   # [true, "SUCCESS"]
```

**A new account is in the SES sandbox**: it can only send *to* addresses
it has verified, so Cognito sending through it would refuse everyone else.
Ask to leave it once, in the console (*SES → Account dashboard → Request
production access*), or:

```bash
aws sesv2 put-account-details --production-access-enabled   --mail-type TRANSACTIONAL --website-url https://<domain>   --use-case-description "Sign-up codes and password resets for users of a home doorbell app. Sent one at a time, only when a user asks; no marketing, no lists."
```

AWS answers within a day. Then point Cognito at it: `email_configuration`
in `cognito.tf`, as `DEVELOPER` with the identity's ARN and `no-reply@`.

---

## Operating it

| Task | How |
|---|---|
| Deploy | Push to `main`. Backend or `infra/server` changes run **Deploy API**; frontend changes run **Deploy web**. |
| Roll back | Actions → an older green **Deploy API** run → *Re-run all jobs*. Images are immutable per commit, so that redeploys exactly that commit. |
| Logs | `aws logs tail /porchlight/prod --follow` (streams `api/<id>` and `caddy/<id>`) |
| Shell | `aws ssm start-session --target <INSTANCE_ID>` |
| Change a secret | `put-secret.sh NAME`, then redeploy. The container is recreated when its env changes. |
| New AMI / rebuild server | The server has termination protection, so lift it first: `aws ec2 modify-instance-attribute --instance-id <id> --no-disable-api-termination`. Then `terraform apply -replace=aws_instance.api`; the new server gets the protection back. The IP, DNS and secrets stay; certificates are re-issued on first start. |

A release that doesn't become healthy within 150 s is rolled back to the
previous image automatically, and the workflow goes red with the failing
container's last log lines.

### Cost

| Item | Monthly |
|---|---|
| EC2 t4g.small | $0 until 2026-12-31 (AWS free trial), about $12 after |
| Public IPv4 (Elastic IP) | about $3.65 |
| EBS 20 GB gp3, ECR, S3, CloudWatch | about $2 |
| CloudFront (always free: 1 TB and 10M requests a month), ACM, Atlas M0, GitHub Actions | $0 |

New-account credits cover all of it for the first months. The budget
alarm emails at 80% of `monthly_budget_usd` (default $20).

### Known gaps

In rough priority order:

1. **No automatic database backups.** Atlas M0 has none. There is a bucket
   for them (`porchlight-db-backups-…`: the server may only write to it, and
   versioning keeps anything it overwrites), and one `mongodump` goes there
   before the database moves to DocumentDB, whose snapshots then take over.
2. **OS patching is manual.** Run `sudo dnf upgrade --releasever=latest -y`
   in a session, or set up SSM Patch Manager.
3. **Downtime per deploy** is a few seconds, longer when Atlas M0 fails TLS
   handshakes on the cold pool. It's inherent to single-instance; see the
   top of this file.
4. **SES bounces and complaints aren't handled.** Nothing sends through
   SES yet. Once Cognito does, a mail that bounces is only logged by SES;
   if the bounce rate ever climbs, SES pauses sending for the account, so
   wire a configuration set's events to SNS before then.
5. **Event alerts are push only.** The email channel for rings and motion
   is still a stub (`channels/email.js`); SES now exists, so it can be
   finished - but it is the right carrier for a daily summary, not for
   every motion.
