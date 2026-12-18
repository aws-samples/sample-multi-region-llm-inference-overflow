# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
# The in-cluster router check image: the three router ports with the same driver (infra/eks/routers/drive.*).
# Build context: the repository root. Run with XR_LANG=python|typescript|java and the XR_* variables of drive.py.
# Node.js 22.24.0 (22.23.4 or later for CVE-2026-111497), pinned by digest; update both together.
FROM public.ecr.aws/docker/library/node:22.24.0-bookworm-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS ts
WORKDIR /app/ts
COPY clients/typescript/package.json clients/typescript/package-lock.json clients/typescript/tsconfig.json ./
RUN npm ci --ignore-scripts
COPY clients/typescript/src ./src
COPY clients/typescript/test ./test
RUN npx tsc -p . && npm prune --omit=dev

FROM public.ecr.aws/docker/library/maven:3.9-eclipse-temurin-21 AS java
WORKDIR /app/java
COPY clients/java/pom.xml ./
RUN mvn -q -B dependency:go-offline
COPY clients/java/src ./src
RUN mvn -q -B -DskipTests package dependency:copy-dependencies -DoutputDirectory=target/lib
COPY infra/eks/routers/Drive.java ./
RUN javac -cp "target/classes:target/lib/*" -d target/drive Drive.java

FROM public.ecr.aws/docker/library/eclipse-temurin:21-jre-jammy
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv ca-certificates \
 && apt-get clean && rm -rf /var/lib/apt/lists/* \
 && python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir "boto3>=1.43,<2"
COPY --from=ts /usr/local/bin/node /usr/local/bin/node
COPY --from=ts /app/ts /app/ts
COPY --from=java /app/java/target/classes /app/java/classes
COPY --from=java /app/java/target/lib /app/java/lib
COPY --from=java /app/java/target/drive /app/java/drive
COPY src/xr_overflow /app/xr_overflow
COPY infra/eks/routers/drive.py infra/eks/routers/drive.mjs infra/eks/routers/run.sh /app/
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1
USER 10001
HEALTHCHECK NONE
ENTRYPOINT ["/app/run.sh"]
