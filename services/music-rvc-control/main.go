package main

import (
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
	operatorcontrol.RunMain(newRVCControlServer())
}
