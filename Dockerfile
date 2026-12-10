# NOT BUILT OR TESTED in this development environment -- no Docker daemon
# is available here (confirmed directly: `docker` is not installed). This
# is a complete, reviewed Dockerfile ready to build once you have Docker.

# --- Build stage ---
FROM eclipse-temurin:21-jdk AS build
WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends protobuf-compiler maven \
    && rm -rf /var/lib/apt/lists/*
COPY pom.xml .
COPY proto proto
COPY src src
RUN mvn -q -DskipTests compile
# A clean, minimal runtime classpath -- just the resolved dependency jars,
# not the whole local repository.
RUN mvn -q dependency:copy-dependencies -DoutputDirectory=target/lib -DincludeScope=runtime

# --- Runtime stage ---
FROM eclipse-temurin:21-jre
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --no-create-home --shell /usr/sbin/nologin protobuf-transfer
WORKDIR /app
COPY --from=build /build/target/classes classes
COPY --from=build /build/target/lib lib
RUN mkdir -p /app/data /app/logs && chown -R protobuf-transfer:protobuf-transfer /app

USER protobuf-transfer
ENV APP_LOG_PATH=/app/logs/application.log
EXPOSE 9000 9001 8080 9443

ENTRYPOINT ["java", "-cp", "/app/classes:/app/lib/*", "com.nithish.filetransfer.TransferServer"]
CMD ["9000", "/app/data", "8080", "9001"]
