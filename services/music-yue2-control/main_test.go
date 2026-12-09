package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestYuE2ControlTool(t *testing.T) {
	srv := newYuE2ControlServer()
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/list"}`)))
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"yue2.generate"`) {
		t.Fatalf("expected yue2.generate, got %d %s", w.Code, w.Body.String())
	}
}
