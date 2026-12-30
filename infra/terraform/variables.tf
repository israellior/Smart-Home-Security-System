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
  description = "Receives budget alerts and Let's Encrypt expiry notices."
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

variable "api_via_load_balancer" {
  description = "Point api.<domain> at the load balancer (true) or straight at the server's Elastic IP (false, the way back)."
  type        = bool
  # true since 2026-12-20, after the ALB was checked end to end on the
  # API's name. false is the way back: Caddy's own HTTPS site on the
  # Elastic IP stays up for exactly that (its certificate can't renew
  # while the name points at the ALB; it lasts until 2027-02-25).
  #
  # Changing it is not a plain apply. A to CNAME is a replacement in the
  # Cloudflare provider (delete, then create), and in the gap a resolver
  # can cache "no such name" for up to 30 minutes. Change the record's
  # type and content in place with one Cloudflare API call (PATCH on the
  # record), then set this and check the plan shows no change.
  default = true
}

variable "instance_type" {
  description = "Graviton (arm64). t4g.small is on AWS's free trial through 2026-12-31."
  type        = string
  default     = "t4g.small"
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

variable "push_to_python_percent" {
  description = "The share of /api/push/* requests (0-100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, phase D: 10 on 2026-12-20 to check the split (36 of 400 test
  # requests went to Python), then 100. 0 is the way back while Node
  # still has the routes (server.tf, push_routes).
  default = 100

  validation {
    condition     = var.push_to_python_percent >= 0 && var.push_to_python_percent <= 100 && floor(var.push_to_python_percent) == var.push_to_python_percent
    error_message = "A whole number from 0 to 100."
  }
}

variable "events_to_python_percent" {
  description = "The share of events and clips requests (0-100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, module 3: 0 while the Python server was tried through the test
  # header (2026-12-27: the same 401s as Node on every event and clip
  # route), then 100. Either server may take any one request (the contract
  # tests run them mixed), so a share could be tried first. 0 is the way
  # back while Node still has the routes (server.tf, event_routes).
  default = 100

  validation {
    condition     = var.events_to_python_percent >= 0 && var.events_to_python_percent <= 100 && floor(var.events_to_python_percent) == var.events_to_python_percent
    error_message = "A whole number from 0 to 100."
  }
}

variable "faces_to_python_percent" {
  description = "The share of faces requests (0-100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, module 4: 0 while the Python server was tried through the
  # test header (2026-12-28: the same 401s as Node on all seven faces
  # routes), then 100. Either server may take any one request (the
  # contract tests run them mixed). 0 is the way back while Node still
  # has the routes (server.tf, face_routes).
  default = 100

  validation {
    condition     = var.faces_to_python_percent >= 0 && var.faces_to_python_percent <= 100 && floor(var.faces_to_python_percent) == var.faces_to_python_percent
    error_message = "A whole number from 0 to 100."
  }
}

variable "commands_to_python_percent" {
  description = "The share of the doorbell command requests (Update now, Wi-Fi; 0-100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, module 5: 0 while the Python server was tried through the
  # test header (2026-12-28: the same 401s as Node on all three, with
  # and without a slash at the end), then 100. Either server may take
  # any one request (the contract tests run them mixed). 0 is the way
  # back while Node still has the routes (server.tf, command_routes).
  default = 100

  validation {
    condition     = var.commands_to_python_percent >= 0 && var.commands_to_python_percent <= 100 && floor(var.commands_to_python_percent) == var.commands_to_python_percent
    error_message = "A whole number from 0 to 100."
  }
}

variable "doorbells_to_python_percent" {
  description = "The share of the doorbell requests (the app's main screen; 0-100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, module 6: 0 while the Python server was tried through the
  # test header (2026-12-28: the same 401s as Node on all 15 paths, with
  # and without a slash at the end), then 100. Either server may take
  # any one request (the contract tests run them mixed). 0 is the way
  # back while Node still has the routes (server.tf, doorbell_routes and
  # doorbell_details).
  default = 100

  validation {
    condition     = var.doorbells_to_python_percent >= 0 && var.doorbells_to_python_percent <= 100 && floor(var.doorbells_to_python_percent) == var.doorbells_to_python_percent
    error_message = "A whole number from 0 to 100."
  }
}

variable "accounts_to_python_percent" {
  description = "The share of the account requests, deleting a doorbell and removing a member (0-100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, module 7: 0 while the Python server was tried through the test
  # header (2026-12-28: the same 401s as Node on all 12 paths, with and
  # without a slash at the end), then 100. Either server may take any one
  # request (the contract tests run them mixed). 0 is the way back while
  # Node still has the routes (server.tf, removal_routes and account_routes).
  default = 100

  validation {
    condition     = var.accounts_to_python_percent >= 0 && var.accounts_to_python_percent <= 100 && floor(var.accounts_to_python_percent) == var.accounts_to_python_percent
    error_message = "A whole number from 0 to 100."
  }
}

variable "hardware_to_python_percent" {
  description = "The share of the doorbell's own calls (/self, /iot-certificate; 0-100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, module 8: 0 while the Python server was tried through the test
  # header (2026-12-28: the same 401s as Node on both, with and without a
  # slash at the end, and with a made-up credential), then 100. Either
  # server may take any one request (the contract tests run them mixed). 0
  # is the way back while Node still has the routes (server.tf,
  # hardware_routes).
  default = 100

  validation {
    condition     = var.hardware_to_python_percent >= 0 && var.hardware_to_python_percent <= 100 && floor(var.hardware_to_python_percent) == var.hardware_to_python_percent
    error_message = "A whole number from 0 to 100."
  }
}

variable "screens_to_python_percent" {
  description = "The share of the screens' socket (/signal) and the live view's routes (/live, /talk, /record, /recordings; 0 or 100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, module 9: 0 while the Python server is tried through the test
  # header, then 100. Not a split: a doorbell's live call and its turns are
  # kept by whichever server has its screens, and Node and Python don't
  # share theirs. 0 and a Node restart is the way back while Node still has
  # the routes (server.tf, screens_routes).
  default = 100

  validation {
    condition     = contains([0, 100], var.screens_to_python_percent)
    error_message = "0 or 100: Node and Python each keep their own calls and turns, so a split would show two."
  }
}

variable "worker_copies" {
  description = "How many copies of the Python worker run (0-2): it reads the doorbells' messages and runs the update round."
  type        = number
  # Step 4, module 8: 0 until it was released, then 1 beside Node's reader
  # from 2026-12-28 (each message is handled once, by either), then 1 alone
  # once Node's inbox_reader says python. 0 is the way back while Node can
  # still read.
  default = 1

  validation {
    condition     = contains([0, 1, 2], var.worker_copies)
    error_message = "0, 1 or 2: one copy is far more than today's messages need."
  }
}

variable "inbox_reader" {
  description = "Who reads the doorbells' messages and runs the update round on the Node side: node (Node does, beside any worker) or python (Node leaves both to the Python worker). Node reads it when it starts."
  type        = string
  # Step 4, module 8: node until the worker had run beside Node's reader,
  # then python and a Node restart (config.tf, inbox_reader) from
  # 2026-12-29. node and a restart is the way back.
  default = "python"

  validation {
    condition     = contains(["node", "python"], var.inbox_reader)
    error_message = "node or python."
  }
}

variable "releases_to_python_percent" {
  description = "The share of /api/releases requests (0 or 100) the load balancer sends to the Python server; the rest go to Node."
  type        = number
  # Step 4, module 2: 0 while the Python server was tried through the test
  # header (2026-12-22: its 401s without the token, so the token is wired),
  # then 100. 0 is the way back while Node still has the routes (server.tf,
  # release_routes).
  default = 100

  validation {
    condition     = contains([0, 100], var.releases_to_python_percent)
    error_message = "0 or 100: publishing is too rare to split."
  }
}
