# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Model profiles for the demo workload: CPU (default) and GPU."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Profile:
    name: str
    image: str                       # {region} is replaced per Region
    environment: dict[str, str]
    instance_types: tuple[str, ...]  # more than one = Instance Pool
    ami: str | None
    compute: dict                    # inference component ComputeResourceRequirements
    per_copy_capacity: float
    body: dict = field(default_factory=dict)
    content_type: str = "application/json"
    hourly_usd: float = 0.0          # one instance, for the cost estimate (approximate)
    request_seconds: float = 1.0     # p50 of one request at low load (measured), for the load rate


# Measured on ml.m5.2xlarge (December 2026): endpoint and inference component InService in about 140 s each;
# p50 8.9 s at 1-4 concurrent requests, 18 s at 8. ml.c7i is not supported for inference-component endpoints.
# The model downloads from the Hugging Face Hub when the container starts, so the endpoint needs internet access.
CPU = Profile(
    name="cpu",
    image="763104351884.dkr.ecr.{region}.amazonaws.com/huggingface-pytorch-inference:2.6.0-transformers5.5.3-cpu-py312-ubuntu22.04-v2.1",
    environment={"HF_MODEL_ID": "Qwen/Qwen2.5-0.5B-Instruct", "HF_TASK": "text-generation"},
    instance_types=("ml.m5.2xlarge",),
    ami=None,
    compute={"NumberOfCpuCoresRequired": 6, "MinMemoryRequiredInMb": 8192},
    per_copy_capacity=4,
    body={"inputs": "Write a haiku about overflow.", "parameters": {"max_new_tokens": 64}},
    hourly_usd=0.5,
    request_seconds=8.9,
)

GPU = Profile(
    name="gpu",
    image="763104351884.dkr.ecr.{region}.amazonaws.com/vllm:0.32.0-gpu-py312-cu130-ubuntu24.04-sagemaker",
    environment={"SM_VLLM_MODEL": "Qwen/Qwen2.5-7B-Instruct", "SM_VLLM_SERVED_MODEL_NAME": "qwen",
                 "SM_VLLM_MAX_MODEL_LEN": "4096", "SM_VLLM_MAX_NUM_SEQS": "8",
                 "SM_VLLM_MAX_NUM_QUEUED_REQS": "12"},
    instance_types=("ml.g6.2xlarge", "ml.g6e.2xlarge", "ml.g7.2xlarge"),
    ami="al2023-ami-sagemaker-inference-gpu-4-1",
    compute={"NumberOfAcceleratorDevicesRequired": 1, "MinMemoryRequiredInMb": 8192},
    per_copy_capacity=8,
    body={"model": "qwen", "max_tokens": 128,
          "messages": [{"role": "user", "content": "Write a haiku about overflow."}]},
    hourly_usd=1.5,
    request_seconds=2.7,  # 128 tokens, measured with an Instance Pool endpoint on 2026-12-02
)

PROFILES = {"cpu": CPU, "gpu": GPU}
