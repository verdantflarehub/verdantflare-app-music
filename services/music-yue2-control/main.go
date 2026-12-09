package main

import (
	"os"

	"github.com/verdantflarehub/verdantflare-app-music/internal/operatorcontrol"
)

func newYuE2ControlServer() *operatorcontrol.Server {
	spec := operatorcontrol.YuE2Spec()
	if envID := os.Getenv("VF_APP_ID"); envID != "" {
		spec.AppID = envID
	}
	srv := operatorcontrol.NewServer(spec)
	srv.Runtime = operatorcontrol.NewDefaultRuntimeForwarder(spec.AppID)
	return srv
}

func main() {
	operatorcontrol.RunMain(newYuE2ControlServer())
}
