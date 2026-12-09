package main

import (
	"log"
	"net/http"
	"os"

	"github.com/verdantflarehub/verdantflare-app-music/internal/operatorcontrol"
)

func newMusic3ControlServer() *operatorcontrol.Server {
	spec := operatorcontrol.Music3Spec()
	if envID := os.Getenv("VF_APP_ID"); envID != "" {
		spec.AppID = envID
	}
	srv := operatorcontrol.NewServer(spec)
	srv.Runtime = operatorcontrol.NewDefaultRuntimeForwarder(spec.AppID)
	srv.LocalEngineURL = os.Getenv("MUSIC3_ENGINE_URL")
	return srv
}

func main() {
	srv := newMusic3ControlServer()
	addr := os.Getenv("LISTEN_ADDR")
	if addr == "" {
		addr = ":8080"
	}
	log.Printf("%s-control listening on %s (gpuCount=%d)", srv.Spec.AppID, addr, srv.Spec.GPUCount)
	if err := http.ListenAndServe(addr, srv); err != nil {
		log.Fatal(err)
	}
}
