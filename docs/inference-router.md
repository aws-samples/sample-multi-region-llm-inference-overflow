# This sample and the SageMaker Inference Router

Amazon SageMaker AI cross-Region inference routing (the SageMaker Inference Router, GA November 2026)
sends each request to a real-time or asynchronous endpoint you already run, in the router's Region
first, and moves traffic to other Regions as the local destination's health drops. AWS documentation:
[Route requests across AWS Regions](https://docs.aws.amazon.com/sagemaker/latest/dg/inference-router.html).

When its features fit your workload, start with the managed router: it is a managed service, needs no
code in the callers beyond a different runtime call, and gives private callers one interface endpoint
in the router's Region instead of networking to every Region. This page describes where this sample
adds to it, and how the two can be used together.

## What each one covers

| Need | SageMaker Inference Router | This sample |
|---|---|---|
| Home endpoint returns errors or times out | moves traffic based on the destinations' health | the routers' circuit breaker and outlier detection, and `[workloads.health]` in the controller ([how it works](how-it-works.md)) |
| Move a share of traffic before home fails (planned spill, saturation signal) | no | yes: weights, `spill_at`, ramp |
| Standby has no capacity yet (cold, on-demand, scaled to zero) | routes to destinations that can serve | pre-warms, creates and grows the standby |
| Endpoints on SageMaker HyperPod or Amazon EKS | SageMaker endpoints | yes ([eks.md](eks.md)) |
| Private callers reaching other Regions | one interface endpoint in the router's Region | one endpoint VPC per Region over Transit Gateway ([README](private-callers.md#callers-in-a-vpc-without-internet-access)) |
| Response streaming | see the service documentation | yes |
| Code in the callers | the Inference Router runtime client | this sample's router library (Python, TypeScript, Java) |

## Using the two together

The controller's capacity side and the managed router's request side do not overlap: the controller
keeps a standby warm and large enough in the other Region (pre-warm from 0 to 1, grow it under load,
release it afterwards), and callers send their requests through the managed router, which picks a
healthy destination. Callers that need saturation spill, HyperPod or EKS endpoints, or streaming use
this sample's router instead.

If you put a cross-Region traffic cap on a standby destination, size it from the standby's measured
capacity, and check how requests refused by the cap show in the standby's metrics before you rely on
its autoscaling to react to overflow.
