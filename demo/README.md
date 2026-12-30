# Try it with a demo workload

Three commands deploy a demo workload and the controller, provoke a real capacity shortage, and
remove everything again. About an hour end to end on CPU.

    python -m venv .venv && source .venv/bin/activate && pip install -r infra/requirements.txt
    python demo/demo.py up --profile <your-profile>     # ~10 min
    python demo/demo.py run --profile <your-profile>    # ~25 min on CPU
    python demo/demo.py down --profile <your-profile>   # ~5 min

`up` shows what it will create and the estimated cost, then asks you to type `yes` (pass `--yes`
to skip the prompt).

Run them from the repository root. `up` takes the options below. `run`, `status` and `down` need
none of them: they scan all demo Regions for what `up` created, and `run` picks the load profile
from `config.demo.toml` (`--gpu` overrides it). Pass `--profile` to each when you use it. `down`
needs no config file.

## What it creates

| Stack | Region | What |
|---|---|---|
| `XrOverflow-demo-workload-<home>` | `--home-region` (default us-east-1) | the demo workload: execution role, model, endpoint capped at one instance, inference component fixed at one copy |
| `XrOverflow-demo-workload-<region>` | with `--fallbacks cold` / `warm` | a cold standby (0 copies) or a warm one (1 copy) |
| `XrOverflow-demo-controller` | home Region | the controller, live, with its own routing-state table `xr-overflow-demo-routing-state` (the phase and the weights every router reads) |
| on-demand endpoint | a standby Region | created by the controller during the spill, deleted by it afterwards (and by `down`) |

## How the shortage is provoked

The home endpoint runs one copy on one instance. `run` raises the load in steps, in multiples of
what one copy serves: 0.25x (baseline), 0.5x, 0.8x, 1.2x, then 1.5x for at least five minutes and
until the spill has served for five minutes, then back to 0.25x. The controller measures demand
against `per_copy_capacity` (the saturation signal): around 0.5x (by 0.8x at the latest) it crosses
`prewarm_at` and starts creating the overflow endpoint before home is full, and moves traffic there
once it serves. The peak fits home plus one overflow, so neither is overloaded. Back at 0.25x the controller drains and deletes the
overflow.

Each line `run` prints is one 10-second window: the load step, the controller's phase and weights,
requests that succeeded and failed (with error codes), the median latency, and which Region served.
At the end it prints, per step, how many requests were sent, failed, and were served by the overflow.

## Options

| Option | Default | |
|---|---|---|
| `--gpu` | off | vLLM with Qwen2.5-7B-Instruct on an Instance Pool of ml.g6.2xlarge, ml.g6e.2xlarge and ml.g7.2xlarge instead of CPU |
| `--fallbacks` | `on-demand` | any of `on-demand,cold,warm`, comma-separated: the standby kinds |
| `--home-region` | `us-east-1` | one of us-east-1, us-west-2, us-east-2, us-west-1; standbys use the others in that order |
| `--dashboard` | off | host the dashboard behind Amazon Cognito sign-in |
| `--profile` | current credentials | AWS profile |
| `--yes` | off | do not ask before creating billed resources |

`up` prints the command for the local dashboard (its decisions panel needs `--log-group` with the
controller's log group, whose name starts with `XrOverflow-demo-controller-ControllerLogs`). With
`--dashboard` the hosted dashboard's URL is in the `DashboardUrl` output of the
`XrOverflow-demo-controller` stack; its Cognito domain prefix is `xr-overflow-demo-<account>`, so it does not collide with a real
dashboard in the same account.

The default (CPU) profile runs Qwen2.5-0.5B-Instruct on the Hugging Face PyTorch CPU Deep Learning
Container, on `ml.m5.2xlarge`. The model downloads from the Hugging Face Hub when the endpoint
starts, so the endpoints need internet access.

## Cost

`up` prints an estimate before it creates anything. Approximately $0.50/h per running instance on
CPU and $1.50/h on GPU (approximate figures; to be confirmed by a measured run). `status` lists
what runs. Always run `down`.

## Tear down

`down` finds the controller stack `XrOverflow-demo-controller` and the tagged
`XrOverflow-demo-workload-<region>` stacks in every demo Region. It looks at SageMaker endpoints in all four demo Regions of the account
and only deletes ones tagged as created by the demo's controller. It deletes the endpoints the controller created and their leftover
models and endpoint configs, and the log groups SageMaker created for the demo's endpoints
(`/aws/sagemaker/Endpoints/xr-demo-*`, `/aws/sagemaker/InferenceComponents/xr-demo-*`; matched by
name, so do not give your own endpoints names starting with `xr-demo-`). It exits non-zero if anything failed: run it again to retry. With
`--dashboard`, the API access log group is retained by design; delete it yourself if you no longer
need it.

## Prerequisites

- Python 3.11+ with `pip install -r infra/requirements.txt`.
- Node.js. The CDK CLI runs through `npx aws-cdk@2.1153.0`, tested with aws-cdk-lib 2.280. If `up`
  fails with "Cloud assembly schema version mismatch", a newer `aws-cdk-lib` needs a newer CLI: set
  `XR_DEMO_CDK` to your own CDK CLI command (for example `npx -y aws-cdk@latest`).
- The CDK bootstrapped in each Region the demo uses: the home Region and, for the default on-demand
  standby, the next one in the list (us-west-2 when home is us-east-1). Run it from the repository
  root, not from `demo/`:

      npx -y aws-cdk@2.1153.0 bootstrap aws://<account>/us-east-1 aws://<account>/us-west-2 --profile <your-profile>

- SageMaker endpoint quota for the instance type in each Region.
