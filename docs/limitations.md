# Limitations and trade-offs

What the sample does not do, and what to weigh before using it. Back to the [README](../README.md).

## Limitations and trade-offs

- **A second Region is a second chance at capacity, not an assurance of capacity.** Shortages of a GPU family are
  often correlated across Regions. For capacity that must be there at all times, use a capacity
  reservation in the home Region. Mixing instance families across Regions helps more than adding Regions.
- **Cold and on-demand standbys take minutes.** In our tests an on-demand SageMaker AI endpoint
  served 7 to 10 minutes after the hunt began when capacity was available, and waking a cold
  inference component was not faster. On EKS a pod on a new GPU node was Ready in about 2.5 to 7
  minutes, depending on the image, the weights and a kernel cache ([docs/eks.md](eks.md)).
  Requests during that window still depend on the home Region. Keep one warm fallback
  (`min = 1`) if you cannot accept that, at the cost of an instance that runs all the time.
- **No lazy image loading for SageMaker AI endpoints.** The vLLM DLCs also come with a `-soci` tag (Seekable OCI,
  which starts a container before the whole image is pulled). `CreateModel` rejects it for
  endpoints: `Unsupported manifest media type application/vnd.oci.image.index.v1+json`. AWS
  documents SOCI for SageMaker Studio, [training jobs](https://docs.aws.amazon.com/sagemaker/latest/dg/train-soci-indexed-images.html)
  and [processing jobs](https://docs.aws.amazon.com/sagemaker/latest/dg/processing-job-soci-indexed-images.html),
  not for hosting. The 10 GB
  image pull stays in every cold and on-demand start (round 12 of the test report).
- **A SageMaker AI endpoint cannot start empty.** `CreateEndpointConfig` requires `InitialInstanceCount >= 1`
  even with `MinInstanceCount = 0`, so creating a cold fallback needs capacity once.
- **An abandoned SageMaker AI create keeps running until it settles.** `DeleteEndpoint` is rejected
  while an endpoint is `Creating`. If the hunt ends first, the endpoint is billed until it is `InService` or
  `Failed` and the controller's retry deletes it.
- **Closing can be premature without the saturation signal.** Once traffic spills, the home Region
  looks healthier. `cooldown_minutes` and `clean_windows` damp flapping. With
  `[workloads.saturation]`, demand includes the overflow's load, so this does not happen.
- **The instance cap is per config.** `[limits] max_total_instances` covers the workloads of one
  controller deployment. Several deployments in one account each have their own cap, and the
  account's SageMaker quotas are the shared backstop: the controller cannot change them, and
  SageMaker refuses anything above them.
- **`per_copy_capacity` must be right.** Utilization, the overflow share and growth all depend on it.
  Measure it with `xr_overflow.capacity` for each model, container setting and instance type (on
  EKS and HyperPod, with a load tool against one replica: [docs/eks.md](eks.md#tooling)).
- **Workloads do not coordinate.** Two workloads hunting the same instance type in the same Region
  compete for it.
- **Polling, not events.** Application Auto Scaling has no push event for failed activities, so
  detection lags by up to one poll interval. A trigger metric adds CloudWatch's own delay (about 1–2
  minutes for 60-second metrics).
- **Data transfer.** Requests served cross-Region incur inter-Region data transfer charges.
- **Error failover is statistical, not per request.** A request that fails on the model is not
  retried unless you opt in (`retry_model_errors`, for idempotent work): the model may have run it.
  The routers move the Region's share once its failure rate stands out (seconds, per process) and the
  controller follows with the weights (`[workloads.health]`, 1–3 minutes); a probe share keeps testing
  the Region, so a few percent of requests still reach it while it fails.
- **Accounts.** SageMaker AI endpoints must be in the controller's account. EKS and HyperPod
  clusters can be in another account (`role_arn` on the endpoint entry).
- **Clusters are not created on demand.** On EKS and HyperPod, on-demand means a Deployment on a
  cluster that already exists ([docs/eks.md](eks.md#limits)).
