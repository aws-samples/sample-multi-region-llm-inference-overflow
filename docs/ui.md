# Operations dashboard (read-only)

```
PYTHONPATH=src python -m xr_overflow.ui config.toml --table-region us-east-1
# open http://127.0.0.1:8765
```

A local web page for operators.

![Dashboard during a spill to two Regions, one growing and one blocked (example data)](ui-spilling.png)

Light and dark themes follow the system setting. The **Theme** button switches between auto, light and dark, and the browser remembers the choice ([dark example](ui-spilling-dark.png)).

Per workload it shows a row of key figures: phase, how long since the controller last wrote,
home utilization, overflow share, overflow Regions, and next action. Below them are four tabs:

- **Overview:**
  - **Traffic split:** the routing weights routers use now.
  - **Load:** utilization of home, and of home plus overflow, against the `close_at`, `prewarm_at`
    and `spill_at` marks.
  - **Spill state:** the first overflow, extra Regions, hunts, growth in progress, Regions blocked
    from growing and until when, retiring Regions, home down, and the last failed growth with its
    reason.
  - **If the controller ran now:** the controller's own decision logic, run on a copy of the state
    and not applied.
  - **Trends** over 3 hours, 24 hours or 7 days (the browser remembers the choice). Hover over a
    chart to read every series at that time:
    - **Demand and capacity:** concurrent requests in flight, against home capacity and home plus
      overflow capacity;
    - **Running copies or instances per Region,** stacked;
    - **Latency seen by callers,** p90 per Region (the router's `RequestLatency`), and **time to
      first byte**. These need routers that publish metrics (`Router(..., metrics_namespace=
      "XrOverflow/Router")`). Without them, the chart shows SageMaker's `ModelLatency` p90 instead,
      and home utilization takes the second slot;
    - **Overflow share** and **overflow Regions.**
    For `kind = "eks"` Regions (EKS and HyperPod) there is no SageMaker latency: the chart "Model
    queue (vLLM running + waiting)" shows the model's own queue summed over its pods instead, from
    the CloudWatch agent's Prometheus scraping, the same series the controller's saturation signal
    reads. Caller latency still comes from the routers' metrics when they publish them.

    Lines break where data is missing, for example while the controller is stopped. A legend
    value that is not current shows its time.
- **Regions:** every Region's endpoint as the controller observes it now: role, status, running
  and desired copies or instances, instance type, concurrency per copy, capacity, weight, and flags
  such as capacity or quota failures, a missing version tag, `Failed`, `Updating`, or the last
  failure reason.
- **Decisions:** this workload's controller actions and failed actions (see below).
- **Configuration:** the configuration as the controller loaded it:
  - **Endpoints and fallback order:** each Region's rank, endpoint, component or variant and `min`,
    and its **instance types in priority order** (an Instance Pool):
    - on-demand endpoints: from the blueprint or the Region's override;
    - endpoints that already exist (home, warm, cold): from their deployed endpoint config;
    - and its **network**: for on-demand endpoints, the Region's VPC (subnets, security groups) from
      the blueprint and whether network isolation is on. Endpoints you create yourself show "set on
      your endpoint", because their network is on your model, not in the config.
  - **Blueprint:** image, model data, role, instance types, AMI, timeouts, `max_instances`,
    scaling metric, the Regions with a VPC, and network isolation. The container **environment shows variable names only**, because values can
    hold tokens.
  - **Spill signals:** saturation thresholds and per-type capacity, the trigger metric, the model
    version tag and the allowed Regions.
  - **Callers' network:** each `[[caller_networks]]` entry: the callers' Region and CIDRs, the mode,
    how the other Regions are reached (endpoint VPC and Transit Gateway per Region, or the firewall
    allow list) and the stacks. The endpoint URLs the routers use are stack outputs, set on the
    callers, so they are not shown.
  - **Timing and limits:** every setting, its value, whether it is the default, and what it does.

![Configuration tab (example data)](ui-configuration.png)

**Hover** over any underlined label, key figure, column header or threshold mark for an
explanation. Keyboard focus shows it too.

The **Decisions** tab lists every action and every failed action from the controller's log
group, for the last 2 hours:
- The list scrolls after 10 rows. The column widths are fixed, so only the action text wraps.
- **Load earlier** fetches the next 50 older decisions (`GET /api/decisions?before=<time>`,
  read-only like the rest). Each click searches back up to 7 days, and the log group keeps 30.
- Loaded rows, and your scroll position, stay across refreshes.

**Time zone:** every time on the page (dates include the year) uses the zone chosen in the header.
The list has the browser's own zone (the default) and UTC, then one line per zone group, for example
"(UTC+01:00) Amsterdam, Berlin, Paris, Rome, Zurich, Stockholm". Each line is backed by a real zone,
so daylight saving time is applied, and the offset shown is today's. The choice is kept in this
browser's `localStorage`, next to the theme.

The header shows **Last refresh**, under the Refresh button and in the selected time zone: when
the data on the page was read. The page refreshes every 20 seconds. The server reads AWS at most every 15 seconds (`--refresh`),
however many tabs are open.

## Read-only and local by design

- **It cannot change anything.** It makes only Get, Describe, List and Filter calls, with your
  credentials. It does not write the table or call a SageMaker or Application Auto Scaling
  write API. The server answers `GET` and `HEAD` only; every other method returns 405.
- **It listens on 127.0.0.1 only.** There is no option to change that. To use it from another
  machine, open an SSH tunnel to the machine that runs it:
  `ssh -L 8765:127.0.0.1:8765 <host>`, then open http://127.0.0.1:8765 locally.
  It has no login of its own, so do not put it behind a public listener. A shared, hosted version
  would need your organization's authentication in front of it.
- **Browser protections:** requests whose `Host` is not `127.0.0.1:<port>` or `localhost:<port>`
  are refused, which blocks DNS rebinding. Pages from other sites cannot read the data: there are no
  CORS headers, and `Content-Security-Policy` allows only the page's own script. Every value from
  AWS is shown as text, not as HTML.

## Permissions

Run it with a role that can only read. This policy covers every call it makes. Narrow
`Resource` to your table, endpoints and log group where you can.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "dynamodb:GetItem",
     "Resource": "arn:aws:dynamodb:*:<account>:table/xr-overflow-state"},
    {"Effect": "Allow", "Action": ["sagemaker:DescribeEndpoint", "sagemaker:DescribeInferenceComponent",
                                    "sagemaker:DescribeEndpointConfig", "sagemaker:ListTags"],
     "Resource": "*"},
    {"Effect": "Allow", "Action": ["application-autoscaling:DescribeScalingActivities",
                                    "application-autoscaling:DescribeScalableTargets",
                                    "cloudwatch:GetMetricData", "logs:DescribeLogGroups"],
     "Resource": "*"},
    {"Effect": "Allow", "Action": "logs:FilterLogEvents",
     "Resource": "arn:aws:logs:*:<account>:log-group:XrOverflow-ControllerLogs*"}
  ]
}
```

The dashboard calls `sagemaker:DescribeEndpointConfig`, to show each endpoint's instance types; the hosted dashboard's role has it on every endpoint config in the workloads' Regions.

## Options

| Option | Default | Meaning |
|---|---|---|
| `--table` | `xr-overflow-state` | state table |
| `--table-region` | required | Region of the table replica to read |
| `--metrics-region` | the table Region | Region of the controller's metrics and log group |
| `--log-group` | found by prefix `XrOverflow-ControllerLogs` | controller log group |
| `--router-metrics-region` | the metrics Region | Region where routers publish `XrOverflow/Router` metrics (hosted: `-c dashboard_router_metrics_region=...`) |
| `--port` | 8765 | local socket (bound to 127.0.0.1) |
| `--refresh` | 15 | seconds between AWS reads, at least 5 |

A workload whose reads fail (for example, access denied) shows an error at the top. The other
workloads still render.

## Hosted, behind Amazon Cognito sign-in (optional)

Deploy the same page with the controller stack, for operators who do not run it locally:

```
cd infra && cdk deploy -c dashboard=true [-c dashboard_mfa=required|optional|off] \
    [-c dashboard_domain_prefix=<prefix>] [-c dry_run=false]
```

The stack outputs `DashboardUrl` (`https://<id>.cloudfront.net/`), `DashboardUserPoolId` and
`DashboardOperatorsGroup` (`xr-overflow-operators`). Without `-c dashboard=true` none of it is
created. `dashboard_domain_prefix` is the Cognito sign-in domain prefix. It must be unique in the
Region, and the default is `xr-overflow-ops-<account>`.

```
browser --HTTPS--> CloudFront --- /, /app.js, ... ---------> S3 bucket: private, read only by CloudFront
                              \-- /api/snapshot + token ---> API Gateway HTTP API: Cognito JWT authorizer
                                                             --> Lambda: operators group? then read-only
```

- **Sign-in:** the Cognito sign-in page, with the authorization code flow and PKCE. The app client
  has no secret. Nobody can sign up; an administrator creates each user.
- **MFA** (`dashboard_mfa`): `required` is the default, and users enroll an authenticator app at
  first sign-in. With `optional`, the sign-in page does not ask for it: a user signs in with a
  password unless they added an authenticator with the Cognito API (`associate-software-token`,
  `verify-software-token`, `set-user-mfa-preference`). `off` is password only. Without MFA, a
  known or reused password is enough to read the dashboard. It still cannot change anything, but
  consider an AWS WAF IP allow list. Changing the setting updates the user pool in place, and
  users are kept.
- **Authentication** happens at API Gateway, which checks the token's signature, issuer, expiry and
  app client before the Lambda runs. A missing, forged or expired token gets `401` with
  `www-authenticate: Bearer`. So does a token from another app client of the same pool.
- **Authorization** happens in the Lambda: only members of `xr-overflow-operators` get data. Everyone
  else gets `403`.
- **Read-only:** the API has three routes, `GET /api/snapshot`, `GET /api/decisions` and `GET /api/metrics`, all behind the authorizer. CloudFront allows only GET and HEAD.
  The Lambda role can only read the state item, the configured endpoints and components, scaling
  activities, metrics and the controller's log group.
- **The static page holds no data.** It is public code, but it is served only through CloudFront: the
  bucket blocks all public access and allows only CloudFront's origin access control.
- **Headers:** a strict `Content-Security-Policy` (scripts from the site only; requests only to the
  site and the Cognito domain), `Strict-Transport-Security`, `X-Frame-Options: DENY` and
  `no-referrer`. The access token stays in the tab's `sessionStorage` for at most 60 minutes and is
  sent only to the site's `/api/`.
- **Limits and audit:** API Gateway throttles at 5 requests per second (burst 10). Every API request
  is logged with the Cognito user name and status, for one year. The Lambda caches AWS reads for
  15 s.

### Add an operator

```
POOL=<DashboardUserPoolId>
aws cognito-idp admin-create-user --user-pool-id $POOL --username alice@example.com \
    --user-attributes Name=email,Value=alice@example.com Name=email_verified,Value=true
aws cognito-idp admin-add-user-to-group --user-pool-id $POOL --username alice@example.com \
    --group-name xr-overflow-operators
```

Cognito emails a temporary password. At first sign-in the user sets a password of at least
14 characters, and enrolls an authenticator app when MFA is `required`. To send no email, create
the user with `--message-action SUPPRESS` and set the password yourself:

```
aws cognito-idp admin-create-user --user-pool-id $POOL --username alice@example.com --message-action SUPPRESS \
    --user-attributes Name=email,Value=alice@example.com Name=email_verified,Value=true
aws cognito-idp admin-set-user-password --user-pool-id $POOL --username alice@example.com \
    --password '<at least 14 characters>' --permanent
```

Pass the password to the user over a channel your organization approves for secrets. To revoke access, remove the user from the group,
or disable or delete them, and run `aws cognito-idp admin-user-global-sign-out`. The group is read
from the user's access token, and API Gateway does not check revocation. A token already issued
therefore keeps working until it expires, at most 60 minutes later.

### Before production

The defaults are a restrictive starting point. For production, add these deploy options:

| Option | Does |
|---|---|
| `-c dashboard_domain_name=ops.example.com -c dashboard_certificate_arn=arn:aws:acm:us-east-1:...` | your domain (alias, sign-in callback) and certificate, with minimum TLS 1.2. The default `*.cloudfront.net` certificate allows older TLS. Point a DNS alias at the distribution. |
| `-c dashboard_waf=true` | AWS WAF web ACL on the distribution: AWS managed common and known-bad-inputs rule groups, and a limit of 300 requests per 5 minutes per IP. The stack must be in us-east-1. |
| `-c dashboard_allowed_cidrs=203.0.113.0/24,2001:db8::/32` | an IP allow list (implies WAF). Other addresses are blocked before the sign-in page and the API; allowed ones still go through the rules. |
| `-c dashboard_access_logs=true` | CloudFront standard logs to a new private bucket, kept 365 days. |

Tested in the sandbox: with an allow list that excluded the tester, CloudFront returned 403 for the
page and the API. With the tester's address added, the page loaded and the API returned Cognito's
401. The first minute after the change still gave some 403s while the edge locations updated.

Not included yet:
- **Federation:** a company identity provider (SAML or OIDC) in the user pool, with a rule for
  which federated users are operators.
- **Threat protection** (Cognito Plus feature plan), if your policy requires it.

Tested in the sandbox (16 November):
- Anonymous requests got `401`, from CloudFront and from the API Gateway URL directly.
- So did a forged token, and a token from another app client of the same pool (`the token does not
  have a valid audience`).
- `POST` got `403` from CloudFront.
- The bucket refused direct reads (`403`).
- A signed-in user with MFA but outside the group got the `403` message.
- After the user was added to the group, the page loaded with data. The browser reported no
  console errors.
