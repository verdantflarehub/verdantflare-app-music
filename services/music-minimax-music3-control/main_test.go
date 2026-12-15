package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestMusic3ControlToolAndTwoGPUConfig(t *testing.T) {
	srv := newMusic3ControlServer()
	if srv.Spec.GPUCount != 2 {
		t.Fatalf("music3 must request 2 GPUs, got %d", srv.Spec.GPUCount)
	}
	if srv.Spec.AppVersion != "0.1.8" {
		t.Fatalf("expected Music3 AppVersion 0.1.8, got %s", srv.Spec.AppVersion)
	}
	if srv.Leases == nil || srv.Music3Exec == nil || srv.IsStopped == nil {
		t.Fatalf("expected Leases, Music3Exec, and IsStopped to be wired on music-minimax-music3-control")
	}
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/list"}`)))
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"music3.generate"`) {
		t.Fatalf("expected music3.generate, got %d %s", w.Code, w.Body.String())
	}
}
