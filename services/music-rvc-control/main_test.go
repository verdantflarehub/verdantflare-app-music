package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRVCControlToolAndCPUResidentZeroGPU(t *testing.T) {
	srv := newRVCControlServer()
	if srv.Spec.GPUCount != 0 || srv.Spec.DefaultReplicas != 1 {
		t.Fatalf("rvc must be CPU resident with gpuCount=0, got %+v", srv.Spec)
	}
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/list"}`)))
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"rvc.convert"`) {
		t.Fatalf("expected rvc.convert, got %d %s", w.Code, w.Body.String())
	}
}
