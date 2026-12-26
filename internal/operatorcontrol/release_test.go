package operatorcontrol

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestControlImageVersionMatchesApp(t *testing.T) {
	for _, spec := range []OperatorSpec{Music3Spec(), AceStepSpec(), UVR5Spec(), RVCSpec(), YuE2Spec()} {
		t.Run(spec.AppID, func(t *testing.T) {
			service := spec.AppID + "-control"
			raw, err := os.ReadFile(filepath.Join("..", "..", ".github", "workflows", service+".yml"))
			if err != nil {
				t.Fatal(err)
			}
			for _, want := range []string{"SERVICE: " + service, "VERSION: " + spec.AppVersion} {
				found := false
				for _, line := range strings.Split(string(raw), "\n") {
					if strings.TrimSpace(line) == want {
						found = true
						break
					}
				}
				if !found {
					t.Errorf("control build must declare %q", want)
				}
			}
		})
	}
}
