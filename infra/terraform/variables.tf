variable "region" {
  description = "Where everything runs: the servers, DocumentDB, Redis, S3 and IoT Core."
  type        = string
  default     = "eu-west-1"
}

variable "domain" {
  description = "The apex domain bought on Cloudflare, e.g. porchlight.dev. The API lives at api.<domain> and the app at the apex."
  type        = string
}

variable "cloudflare_zone_id" {
  description = "Cloudflare dashboard -> the domain -> Overview -> Zone ID (right-hand column)."
  type        = string
}

variable "github_repository" {
  description = "owner/name. Only workflows from this repo's 'production' environment can assume the deploy role."
  type        = string
  default     = "israellior/Smart-Home-Security-System"
}

# GitHub's OIDC subject names the owner and repository by name *and* by
# immutable ID: repo:owner@<owner id>/name@<repo id>:environment:production.
# The IDs are what make the trust unforgeable - rename or delete the repo
# and recreate one with the same name, and the new one gets a new ID, so
# its workflows cannot assume this role. Both are public:
#   curl https://api.github.com/repos/<owner>/<name>  ->  .owner.id, .id
variable "github_owner_id" {
  type    = number
  default = 272283128
}

variable "github_repository_id" {
  type    = number
  default = 1354714682
}

variable "alert_email" {
  description = "Receives the budget's alerts and the alarms (alerts.tf)."
  type        = string
}

variable "monthly_budget_usd" {
  description = "Alert at 80% of this spent, or 100% forecast. Counted before credits."
  type        = number
  # 20 until DocumentDB (2026-12-05), whose serverless floor alone is about
  # $33 a month; 45 after it. 60 from 2026-12-20, when the budget started
  # counting before credits: ~$53 a month once the EC2 free trial ends
  # (2026-12-31). Raised as each step of the backend rewrite is priced:
  # 100 with the load balancer (step 4, phase B; ~$27 a month), which
  # covers the Python service of phase C (~$11) too: ~$91 in all. 120
  # with the Python worker (step 4, module 8; ~$11 a month for one copy).
  default = 120
}

variable "server_image_tag" {
  description = "The image the Python server's task definition names: a commit SHA in the porchlight-server ECR repository."
  type        = string
  # Only the service's first start uses it. Every release after that is
  # the deploy workflow's, which copies the task definition with its own
  # image (server.tf, "Who owns what"). Set once, to the first image the
  # workflow pushed, before the service was created.
  default = "fcb536b797e036fd9a9b795d7b820557b33a7db7"
}

variable "worker_copies" {
  description = "How many copies of the Python worker run (0-2): it reads the doorbells' messages and runs the update round."
  type        = number
  # 1 since step 4's module 8 (2026-12-28), alone since Node stopped
  # reading (2026-12-29). Nothing else reads: 0 leaves the doorbells'
  # messages unread (alerts.tf's device_inbox_stuck says so), and is only
  # for stopping a worker that misbehaves.
  default = 1

  validation {
    condition     = contains([0, 1, 2], var.worker_copies)
    error_message = "0, 1 or 2: one copy is far more than today's messages need."
  }
}
