# ---------------------------------------------------------------------
# The doorbells' link: AWS IoT Core, replacing the WebSocket to the API.
#
# Only what exists once for the whole fleet lives here. Each doorbell's
# thing and certificate are data, not infrastructure - the same as its
# row in the Device collection - so the factory script creates them when
# the doorbell is made. In Terraform, a fleet of thousands would mean
# thousands of resources and a `terraform apply` for every new doorbell.
# ---------------------------------------------------------------------

locals {
  iot_arn = "arn:aws:iot:${var.region}:${data.aws_caller_identity.current.account_id}"
}

# What any doorbell may do, written once for all of them.
#
# IoT Core fills in ${iot:Connection.Thing.ThingName} on every connection
# with the name of the thing the certificate is attached to, so each
# doorbell is held to its own client ID and its own topics. The `$$` is
# for Terraform: a single `$` would make it try to fill the value in
# itself.
resource "aws_iot_policy" "doorbell" {
  name = "porchlight-doorbell"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # Only under its own name, and only with a certificate that is
        # attached to that thing.
        Effect    = "Allow"
        Action    = "iot:Connect"
        Resource  = "${local.iot_arn}:client/$${iot:Connection.Thing.ThingName}"
        Condition = { Bool = { "iot:Connection.Thing.IsAttached" = "true" } }
      },
      {
        # Sends only up, and only on its own topics.
        Effect   = "Allow"
        Action   = "iot:Publish"
        Resource = "${local.iot_arn}:topic/porchlight/$${iot:Connection.Thing.ThingName}/up/*"
      },
      {
        # Listens only down, and only to its own commands. Subscribe is
        # checked against the filter it asks for, Receive against every
        # message delivered - so both are needed.
        Effect   = "Allow"
        Action   = "iot:Subscribe"
        Resource = "${local.iot_arn}:topicfilter/porchlight/$${iot:Connection.Thing.ThingName}/down/*"
      },
      {
        Effect   = "Allow"
        Action   = "iot:Receive"
        Resource = "${local.iot_arn}:topic/porchlight/$${iot:Connection.Thing.ThingName}/down/*"
      },
    ]
  })
}
