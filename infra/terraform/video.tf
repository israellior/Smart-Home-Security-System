# ---------------------------------------------------------------------
# Live video: Amazon KVS WebRTC, in Multi-viewer (storage session) mode.
#
# The doorbell sends one stream to AWS's storage session, which copies it
# out to every viewer. Each doorbell has its own signaling channel and
# stream, porchlight-<deviceId>; like its thing and certificate they are
# data, made by the API when the doorbell gets its certificate, not
# resources here. What lives here exists once for the whole fleet.
#
# A doorbell has no AWS keys. It presents the IoT certificate it already
# uses for MQTT to IoT Core's credentials provider, names the role alias
# below, and gets an hour of this role's credentials - held, through the
# thing name IoT fills in, to its own channel and its own stream.
# ---------------------------------------------------------------------

locals {
  video_role_alias = "porchlight-doorbell-video"
  # Written out rather than read from the alias: the alias names the role
  # and the role's trust names the alias, and Terraform cannot create a
  # circle.
  video_role_alias_arn = "${local.iot_arn}:rolealias/${local.video_role_alias}"
  kvs_arn              = "arn:aws:kinesisvideo:${var.region}:${data.aws_caller_identity.current.account_id}"
}

resource "aws_iam_role" "doorbell_video" {
  name        = "porchlight-doorbell-video"
  description = "Doorbells, through the IoT credentials provider: their own KVS channel and stream"
  # Assumed only by IoT's credentials provider, only for this account, and
  # only through this alias - the confused-deputy conditions AWS documents
  # for the credentials provider.
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "credentials.iot.amazonaws.com" }
      Action    = "sts:AssumeRole"
      Condition = {
        StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id }
        ArnLike      = { "aws:SourceArn" = local.video_role_alias_arn }
      }
    }]
  })
}

# ${credentials-iot:ThingName} is the name of the thing the presented
# certificate is attached to, filled in by IoT on every request. Tested
# 2026-12-03 on channel ARNs as well as stream ARNs, which AWS's guide does
# not show: its own channel allowed, another doorbell's AccessDenied.
resource "aws_iam_role_policy" "doorbell_video" {
  name = "own-channel-and-stream"
  role = aws_iam_role.doorbell_video.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        # The master's side of a storage session: find the channel and its
        # endpoints and TURN servers, connect as master, join the session.
        Sid    = "OwnChannel"
        Effect = "Allow"
        Action = [
          "kinesisvideo:DescribeSignalingChannel",
          "kinesisvideo:DescribeMediaStorageConfiguration",
          "kinesisvideo:GetSignalingChannelEndpoint",
          "kinesisvideo:GetIceServerConfig",
          "kinesisvideo:ConnectAsMaster",
          "kinesisvideo:JoinStorageSession",
        ]
        Resource = "${local.kvs_arn}:channel/porchlight-$${credentials-iot:ThingName}/*"
      },
      {
        # What AWS's guide lists for the master's stream in ingestion mode.
        Sid      = "OwnStream"
        Effect   = "Allow"
        Action   = ["kinesisvideo:DescribeStream", "kinesisvideo:GetDataEndpoint", "kinesisvideo:PutMedia"]
        Resource = "${local.kvs_arn}:stream/porchlight-$${credentials-iot:ThingName}/*"
      },
      {
        # The all-day stream, `porchlight-<thing>.watch` (step 3 of
        # docs/ai-platform-plan.md): the doorbell's video, all day, kept 7
        # days, for the looking in AWS. The doorbell makes it on first start
        # (kvssink describes it, and creates it when it is missing), so the
        # server is not involved. The dot cannot be in a device id
        # ([a-z0-9][a-z0-9-]{1,31}), so no thing's call stream above can be
        # another's watch stream, or the other way round.
        Sid    = "OwnWatchStream"
        Effect = "Allow"
        Action = [
          "kinesisvideo:CreateStream", "kinesisvideo:DescribeStream",
          "kinesisvideo:GetDataEndpoint", "kinesisvideo:PutMedia",
        ]
        Resource = "${local.kvs_arn}:stream/porchlight-$${credentials-iot:ThingName}.watch/*"
      },
    ]
  })
}

# An hour: a call is on demand and the SDK renews before expiry, so this
# bounds what a credential taken off a doorbell is worth, not a call.
resource "aws_iot_role_alias" "doorbell_video" {
  alias               = local.video_role_alias
  role_arn            = aws_iam_role.doorbell_video.arn
  credential_duration = 3600
}
