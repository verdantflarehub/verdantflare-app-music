package main

import (
	"log"
	"net/http"
	"os"

	"github.com/verdantflarehub/verdantflare-app-music/internal/operatorcontrol"
)

func newRVCControlServer() *operatorcontrol.Server {
	spec := operatorcontrol.RVCSpec()
	if envID := os.Getenv("VF_APP_ID"); envID != "" {
		spec.AppID = envID
	}
	srv := operatorcontrol.NewServer(spec)
	srv.Runtime = operatorcontrol.NewDefaultRuntimeForwarder(spec.AppID)
	return srv
}

func main() {
	srv := newRVCControlServer()
	addr := os.Getenv("LISTEN_ADDR")
	if addr == "" {
		addr = ":8080"
	}
	log.Printf("%s-control listening on %s (mode=%s, gpuCount=%d)", srv.Spec.AppID, addr, srv.Spec.ExecutionMode, srv.Spec.GPUCount)
	if err := http.ListenAndServe(addr, srv); err != nil {
		log.Fatal(err)
	}
}
