# Both indexes are immutable. The runtime already contains matching nginx and njs packages.
FROM --platform=$BUILDPLATFORM golang:1.26-bookworm@sha256:3b99e9aac875be108f84977411858dff8155b1ee26f154a4c025139f7b3353ff AS build
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src
COPY supervisor.go .
RUN CGO_ENABLED=0 GOOS="$TARGETOS" GOARCH="$TARGETARCH" GOTOOLCHAIN=local GOPROXY=off \
    go build -trimpath -buildvcs=false -ldflags=-buildid= -o /gateway supervisor.go

FROM nginx:1.30.9@sha256:088bc2f2861b61e57216d337d36b6efc308f17946fb3fcbe547e0e809e562e03
RUN install -d -m 0700 -o 101 -g 101 /run/aots-gateway \
    && install -d -m 0555 /run/aots-gateway/no-spool
COPY --from=build /gateway /usr/local/bin/aots-gateway
COPY nginx.conf gateway.js /etc/aots-gateway/
USER 101:101
EXPOSE 8080
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/aots-gateway"]
