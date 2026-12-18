# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
# The test caller's check image (infra/caller_eks.py): netcheck, then router calls. Build context: the repository root.
FROM public.ecr.aws/docker/library/python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app
RUN pip install --no-cache-dir "boto3>=1.43,<2"
COPY src/xr_overflow /app/xr_overflow
COPY infra/eks/check.py /app/check.py
USER 10001
HEALTHCHECK NONE
ENTRYPOINT ["python", "/app/check.py"]
