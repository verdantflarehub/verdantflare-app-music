package main

import (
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
	operatorcontrol.RunMain(newMusic3ControlServer())
}
