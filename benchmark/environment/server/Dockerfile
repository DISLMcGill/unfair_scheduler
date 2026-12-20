FROM postgres:17.9-bookworm@sha256:47f917f7409eacd22fc5dfb1dee634e1b55cf0c01d1a7eb701be2227a03e0641 AS base

FROM base AS generator
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl gcc libc6-dev make && rm -rf /var/lib/apt/lists/*
WORKDIR /dbgen
RUN curl -fsSL --retry 3 https://codeload.github.com/electrum/tpch-dbgen/tar.gz/32f1c1b92d1664dba542e927d23d86ffa57aa253 -o src.tar.gz \
 && echo '01d8a4fa0fff4be83a9f43dbdc5a69f560d34f5ff0b4dbff1fc3a5320baf6318  src.tar.gz' | sha256sum -c - \
 && tar -xzf src.tar.gz --strip-components=1 \
 && make MACHINE=LINUX CC="gcc -O2 -fcommon" dbgen

FROM base
RUN apt-get update && apt-get install -y --no-install-recommends \
        iproute2 python3 && rm -rf /var/lib/apt/lists/* \
 && mkdir -p /home/build/benchbase
COPY --from=generator /dbgen/dbgen /dbgen/dists.dss /opt/ufs/
COPY q17.sql postgresql.conf /opt/ufs/
COPY init.sh /docker-entrypoint-initdb.d/10-ufs.sh
COPY entrypoint.sh ufs-db-ready /usr/local/bin/
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["postgres"]
