package main

import (
	"log"
	"net/http"
	"os"

	"github.com/verdantflarehub/verdantflare-app-music/internal/operatorcontrol"
)

func newUVR5ControlServer() *operatorcontrol.Server {
	spec := operatorcontrol.UVR5Spec()
	if envID := os.Getenv("VF_APP_ID"); envID != "" {
		spec.AppID = envID
	}
	srv := operatorcontrol.NewServer(spec)
	srv.Runtime = operatorcontrol.NewDefaultRuntimeForwarder(spec.AppID)
	return srv
}

func main() {
	srv := newUVR5ControlServer()
	addr := os.Getenv("LISTEN_ADDR")
	if addr == "" {
		addr = ":8080"
	}
	log.Printf("%s-control listening on %s (mode=%s)", srv.Spec.AppID, addr, srv.Spec.ExecutionMode)
	if err := http.ListenAndServe(addr, srv); err != nil {
		log.Fatal(err)
	}
}
