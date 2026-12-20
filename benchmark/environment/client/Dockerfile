FROM maven:3.9.9-eclipse-temurin-21@sha256:3a4ab3276a087bf276f79cae96b1af04f53731bec53fb2e651aca79e4b10211e AS build
WORKDIR /src
# Keep the benchmark, PostgreSQL DDL, JDBC driver and log format together.
ARG BENCHBASE_REV=46fc66f39de7f598de917220bbe12f1651943e3a
RUN git init . \
    && git fetch --depth 1 https://github.com/cmu-db/benchbase.git "$BENCHBASE_REV" \
    && git checkout --detach FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "$BENCHBASE_REV" \
    && mvn -B -ntp -P postgres -DskipTests clean package \
    && tar -xzf target/benchbase-postgres.tgz \
    && test -s benchbase-postgres/benchbase.jar

FROM eclipse-temurin:21-jre-noble@sha256:db4cf61361c5cea7f09b6bbfecfc909f5be488e00f8fb03a17c4426df1e05a25
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-psycopg2 iproute2 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /home/build/benchbase
COPY --from=build /src/benchbase-postgres/ benchbase-postgres/
# BenchBase looks this up relative to the Java process's working directory.
COPY --from=build /src/config/plugin.xml config/plugin.xml
COPY client.py tpcc.xml /opt/ufs/
RUN install -d -o 1000 -g 1000 -m 0700 config/postgres results
USER 1000:1000
HEALTHCHECK --interval=30s --timeout=5s --start-period=2s \
    CMD ["python3", "/opt/ufs/client.py", "ready"]
ENTRYPOINT ["python3", "/opt/ufs/client.py"]
CMD ["serve"]
