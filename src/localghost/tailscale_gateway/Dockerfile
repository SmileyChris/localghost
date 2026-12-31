# This stage runs on the processor of the machine that builds, and compiles for the
# image's. Docker's old builder says nothing of either, so there it is the same one.
FROM --platform=${BUILDPLATFORM:-linux} golang:1.26.3-alpine AS build

WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY main.go identity.go ./
ARG TARGETOS TARGETARCH
ENV CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH
RUN go build -trimpath -ldflags="-s -w" -o /localghost-tailscale-gateway .
# The image is passed on, and the licences of Go and of the libraries in the program
# ask that it comes with them.
RUN set -o pipefail \
  && mkdir -p /licenses/go && cp /usr/local/go/LICENSE /usr/local/go/PATENTS /licenses/go \
  && cd /go/pkg/mod \
  && go list -C /src -deps -f '{{with .Module}}{{.Dir}}{{end}}' . \
  | sort -u | sed -n "s|^$PWD/||p" \
  | xargs -I{} find {} -type f \( -name 'LICENSE*' -o -name 'NOTICE*' -o -name PATENTS \) \
  | cpio -pd /licenses

FROM scratch
LABEL org.opencontainers.image.source=https://github.com/SmileyChris/localghost
COPY --from=build /licenses /licenses
COPY --from=build /localghost-tailscale-gateway /localghost-tailscale-gateway
# Docker initializes named-volume roots as UID 0. The gateway needs to create
# tsnet's encrypted node state there, but receives no host mounts or Linux
# capabilities and runs with a read-only root filesystem.
ENTRYPOINT ["/localghost-tailscale-gateway"]
