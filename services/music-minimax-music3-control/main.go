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
	rt := operatorcontrol.NewDefaultRuntimeForwarder(spec.AppID)
	gate := &operatorcontrol.RuntimeStopGate{Runtime: rt}
	leases := operatorcontrol.NewMusic3SchedulerLeaseClient(spec.AppID)
	leases.IsStopped = gate.IsStopped
	srv.Runtime = rt
	srv.Leases = leases
	srv.IsStopped = gate.IsStoppedFresh
	srv.LocalEngineURL = os.Getenv("MUSIC3_ENGINE_URL")
	srv.Music3Exec = operatorcontrol.NewMusic3ExecutorFromEnv(rt, leases, gate)
	return srv
}

func main() {
	operatorcontrol.RunMain(newMusic3ControlServer())
}
