# Both base indexes are immutable; update the runtime packages during the build.
FROM --platform=$BUILDPLATFORM golang:1.26-bookworm@sha256:3b99e9aac875be108f84977411858dff8155b1ee26f154a4c025139f7b3353ff AS build
ARG TARGETOS
ARG TARGETARCH
WORKDIR /src
COPY supervisor.go .
RUN CGO_ENABLED=0 GOOS="$TARGETOS" GOARCH="$TARGETARCH" GOTOOLCHAIN=local GOPROXY=off \
    go build -trimpath -buildvcs=false -ldflags=-buildid= -o /gateway supervisor.go

FROM nginx:1.30.9-alpine@sha256:83cc137be6094da4a311e2882a048eb15d463ff06250f4c05dd611d27468bdce
RUN apk upgrade --no-cache \
    && install -d -m 0700 -o 101 -g 101 /run/aots-gateway \
    && install -d -m 0555 /run/aots-gateway/no-spool
COPY --from=build /gateway /usr/local/bin/aots-gateway
COPY nginx.conf gateway.js /etc/aots-gateway/
USER 101:101
EXPOSE 8080
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/aots-gateway"]
