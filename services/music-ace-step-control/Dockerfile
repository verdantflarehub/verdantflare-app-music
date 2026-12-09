FROM golang:1.24-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
COPY internal/operatorcontrol ./internal/operatorcontrol
COPY services/music-ace-step-control ./services/music-ace-step-control
RUN CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags="-s -w" -o /out/control ./services/music-ace-step-control

FROM gcr.io/distroless/static:nonroot
COPY --from=build /out/control /control
USER 65532:65532
EXPOSE 8080
ENTRYPOINT ["/control"]
