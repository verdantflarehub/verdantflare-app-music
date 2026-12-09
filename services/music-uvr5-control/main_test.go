package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestUVR5ControlToolAndResidentGPU(t *testing.T) {
	srv := newUVR5ControlServer()
	if srv.Spec.DefaultReplicas != 1 || srv.Spec.GPUCount != 1 {
		t.Fatalf("uvr5 must be resident 1 replica 1 GPU, got %+v", srv.Spec)
	}
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/list"}`)))
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"uvr5.separate"`) {
		t.Fatalf("expected uvr5.separate, got %d %s", w.Code, w.Body.String())
	}
}
