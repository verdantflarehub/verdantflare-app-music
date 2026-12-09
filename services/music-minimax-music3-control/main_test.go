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
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/list"}`)))
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"music3.generate"`) {
		t.Fatalf("expected music3.generate, got %d %s", w.Code, w.Body.String())
	}
}
