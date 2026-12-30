# Production

How Porchlight runs in production, how to stand it up from nothing, and
how to operate it afterwards.

```
 doorbell ─┐                                         ┌─> DocumentDB (private subnets)
 browser ──┼─ https/wss ─> api.<domain> ─> ALB ─> api ─┼─> Redis (ElastiCache Serverless)
           │                    (ECS Fargate, eu-west-1) ├─> Amazon S3 (clips, faces, OTA)
           │                                         └─> Kinesis Video Streams (live view)
 doorbell ─── MQTT ─> IoT Core ─> SQS inbox ─> worker (ECS Fargate)
 browser ──── https ─> <domain> (CloudFront + S3: the React app)
```

- **The API** is the Python server (`porchlight-server`) on ECS Fargate,
  behind an Application Load Balancer that ends TLS with an ACM
  certificate. One to three copies, by CPU; a release rolls, a new copy
  healthy before an old one stops. What the copies share live (the
  browsers' news, the live calls, the turns, the leases) is in Redis.
- **The worker** is the same image with another command: one copy, which
  reads what the doorbells say through IoT Core's inbox queue and runs the
  update round.
- **No SSH, and no instance.** The one way into a running copy is ECS
  Exec, by hand, with your own AWS sign-in; it is there for the doorbell
  factory (step 10), and nothing of a session is logged.
- **No AWS keys anywhere in GitHub.** The deploys authenticate with OIDC
  and can only assume their role from this repo's `production`
  environment.
- **Secrets live in SSM Parameter Store**, not in git, Terraform state, or
  the image.

Until 2026-12-30 the API was a Node server (`porchlight-backend`) on one
EC2 instance behind Caddy; `docs/backend-rewrite-plan.md` tells how it
moved, module by module.

| Path | What |
|---|---|
| `terraform/` | Every AWS resource plus the Cloudflare DNS records |
| `scripts/put-secret.sh` | Stores one secret in Parameter Store |
| `scripts/docdb_iam_user.py` | Makes a role's database user (step 5) |
| `../.github/workflows/deploy-server.yml` | Build the server's image, release the api and the worker, check |
| `../.github/workflows/deploy-web.yml` | Build the web app, publish it, check |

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
- **Local tools**: Terraform
  (`winget install Hashicorp.Terraform`), [uv](https://docs.astral.sh/uv/)
  (`winget install astral-sh.uv`), and the
  [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)
  for ECS Exec (`aws ecs execute-command`).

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
terraform output docdb_uri          # -> step 6, MONGODB_URI
terraform output github_variables   # -> step 7
```

The server's services wait for their first image (step 9): until then
ECS keeps trying to start a copy, and the apply waits for the api's
service to be steady. On a new account, push the first image first
(`server_image_tag` in `variables.tf` says how it was done here).

### 5. The database's users

Terraform made the database: DocumentDB Serverless (`database.tf`), in
private subnets that only the server's copies can reach. Nobody logs in to
it with a password. The api and the worker each log in as their IAM role,
so each role needs a database user, made once with the admin login (which
AWS keeps in Secrets Manager):

```bash
uv run --no-project --with pymongo python infra/scripts/docdb_iam_user.py porchlight-server-task
uv run --no-project --with pymongo python infra/scripts/docdb_iam_user.py porchlight-worker-task
```

The connection string is `terraform output docdb_uri`, and it holds no
secret. See porchlight-server/README.md.

### 6. Secrets

```bash
infra/scripts/put-secret.sh MONGODB_URI
infra/scripts/put-secret.sh CLAIM_CODE_PEPPER --generate   # once, ever - see below
infra/scripts/put-secret.sh RELEASE_TOKEN --generate       # what the build machine publishes with

# Storage: the key of the porchlight-storage IAM user, which Terraform
# made. Create it in the console (IAM -> Users -> porchlight-storage ->
# Security credentials -> Create access key) - never in Terraform, or the
# secret lands in the state. Paste with Shift+Insert in Git Bash.
infra/scripts/put-secret.sh STORAGE_ACCESS_KEY_ID
infra/scripts/put-secret.sh STORAGE_SECRET_ACCESS_KEY

# Web Push: one key pair, made locally, stored as two parameters.
npx --yes web-push generate-vapid-keys
infra/scripts/put-secret.sh VAPID_PUBLIC_KEY    # once, ever - see below
infra/scripts/put-secret.sh VAPID_PRIVATE_KEY
```

Everything else the server needs is in its task definitions
(`server.tf`, `worker.tf`), from the resources Terraform made, and follows
the domain and the account. A copy whose secret is missing doesn't start,
and ECS's event names the parameter.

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

Merge to `main`, or run **Deploy server** by hand from the Actions tab.
Then check:

```bash
curl https://api.<domain>/api/health     # {"ok":true}
```

Open `https://<domain>` and register. This is a new database, so it's a
new account.

### 10. Mint a doorbell

A doorbell's credential is made only by the factory, `porchlight mint`
(`porchlight-server/src/porchlight/factory.py`), and never over the
network. It runs inside a running copy of the api, through ECS Exec,
because that's where the database, the claim codes' key and the server's
address are:

```bash
TASK=$(aws ecs list-tasks --cluster porchlight --service-name porchlight-server \
  --query 'taskArns[0]' --output text)
aws ecs execute-command --cluster porchlight --task "$TASK" --container api --interactive \
  --command 'porchlight mint --device-id porch-3 --name "Front Door" --json'
```

It prints the doorbell's birth certificate, and nothing of the session is
logged (`server.tf`, the cluster's `execute_command_configuration`). Copy
the JSON from the terminal into the Pi's `/boot/firmware/porchlight.json`
and boot it: firstboot installs the credential and deletes the file. Then
claim the doorbell in the app with its claim code. The JSON holds a live
credential, so delete every copy of it once the Pi has consumed it.

`--force` re-mints a doorbell (its old credential stops working at once,
and its IoT Core certificates are retired); `--help` lists the rest. A
batch (`--batch N --prefix porch`) writes files, which would stay in the
container, so in production mint one at a time.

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
| Deploy | Push to `main`. Server changes run **Deploy server** (the api, then the worker); frontend changes run **Deploy web**. A change to a task definition in Terraform goes out with the next release, or with *Run workflow*. |
| Roll back | Actions → an older green **Deploy server** run → *Re-run all jobs*. Images are immutable per commit, so that releases exactly that commit. A release whose copies keep failing is rolled back by ECS on its own, and the workflow goes red. |
| Logs | `aws logs tail /porchlight/prod --follow` (streams `server/api/<task>` and `worker/worker/<task>`) |
| Shell | ECS Exec, as in step 10, with `--command sh`. |
| Mint a doorbell | Step 10. |
| Change a secret | `put-secret.sh NAME`, then run **Deploy server**: a copy reads its secrets when it starts. |

### Cost

About $91 a month, before credits (from each file's own estimate):

| Item | Monthly |
|---|---|
| DocumentDB Serverless (its 0.5 DCU floor) | about $33 |
| The load balancer: its hours, a fraction of an LCU, two public IPv4 addresses | about $27 |
| The api, one copy (0.25 vCPU, 0.5 GB on Graviton, and its public IPv4) | about $11, more while autoscaling adds copies |
| The worker, one copy | about $11 |
| Redis (ElastiCache Serverless, its 100 MB floor) | about $7 |
| S3, ECR, CloudWatch, SQS, IoT Core, KVS | a few dollars, with use |
| CloudFront (always free: 1 TB and 10M requests a month), ACM, GitHub Actions | $0 |

New-account credits cover it for the first months. The budget alarm
emails at 80% of `monthly_budget_usd` spent, or 100% forecast, counted
before credits.

### Known gaps

In rough priority order:

1. **SES bounces and complaints aren't handled.** Nothing sends through
   SES yet. Once Cognito does, a mail that bounces is only logged by SES;
   if the bounce rate ever climbs, SES pauses sending for the account, so
   wire a configuration set's events to SNS before then.
2. **Event alerts are push only.** An email channel for rings and motion
   would go through SES, but it is the right carrier for a daily summary,
   not for every motion.
