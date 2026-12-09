package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestAceStepControlTool(t *testing.T) {
	srv := newAceStepControlServer()
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/list"}`)))
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"acestep.generate"`) {
		t.Fatalf("expected acestep.generate, got %d %s", w.Code, w.Body.String())
	}
}
