package operatorcontrol

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type recordingLeaseClient struct {
	acquires []LeaseAcquireRequest
	releases []string
	failErr  error
}

func (c *recordingLeaseClient) Acquire(_ context.Context, req LeaseAcquireRequest) (LeaseGrant, error) {
	c.acquires = append(c.acquires, req)
	if c.failErr != nil {
		return LeaseGrant{}, c.failErr
	}
	return LeaseGrant{
		LeaseID:      "lease-" + req.AppID + "-1",
		GPUCount:     req.GPUCount,
		FencingToken: 42,
	}, nil
}

func (c *recordingLeaseClient) Release(_ context.Context, leaseID string) error {
	c.releases = append(c.releases, leaseID)
	return nil
}

type recordingRuntime struct {
	calls []struct {
		method string
		sub    string
		body   string
	}
}

func (r *recordingRuntime) Forward(_ context.Context, method, sub string, body []byte) (int, []byte, error) {
	r.calls = append(r.calls, struct {
		method string
		sub    string
		body   string
	}{method, sub, string(body)})
	return http.StatusOK, []byte(`{"ok":true,"worker_settled":true}`), nil
}

func TestMusic3TwoCardGPULeaseAndChengduBridgeFallback(t *testing.T) {
	localHits := 0
	var seenLeaseHdr string
	localEngine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/audio/speech" && r.Method == http.MethodPost {
			localHits++
			seenLeaseHdr = r.Header.Get("X-Vf-Gpu-Lease-Id")
			_, _ = w.Write([]byte("RIFF-fake-wav-local-5090"))
			return
		}
		w.WriteHeader(http.StatusNotFound)
	}))
	defer localEngine.Close()

	chengduHealthHits := 0
	chengduSpeechHits := 0
	chengduBridge := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/health":
			chengduHealthHits++
			_, _ = w.Write([]byte(`{"ready":true,"cluster":"chengdu"}`))
		case r.Method == http.MethodPost && r.URL.Path == "/v1/audio/speech":
			chengduSpeechHits++
			_, _ = w.Write([]byte("RIFF-fake-wav-chengdu-bridge"))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer chengduBridge.Close()

	leases := &recordingLeaseClient{}
	srv := NewServer(Music3Spec())
	srv.Leases = leases
	t.Setenv("MUSIC3_HANDOFF_DIR", t.TempDir())
	srv.LocalEngineURL = localEngine.URL
	srv.ChengduBridgeURL = chengduBridge.URL

	// 1. Local 5090 path MUST request 2 GPU cards (card_count=2, k8s_slots_required=2, peak_budget_mib=29696)
	bodyLocal := `{"jsonrpc":"2.0","id":"1","method":"tools/call","params":{"name":"music3.generate","arguments":{"project_id":"prj-m1","lyrics":"[Verse]\n星河长明","instructions":"124 BPM synthwave","request_id":"req-local-2gpu"}}}`
	req1 := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(bodyLocal))
	req1.Header.Set("X-User-Id", "u1")
	req1.Header.Set("X-Organization-Id", "org-1")
	w1 := httptest.NewRecorder()
	srv.ServeHTTP(w1, req1)
	if w1.Code != http.StatusOK {
		t.Fatalf("local music3.generate failed: %d %s", w1.Code, w1.Body.String())
	}
	if len(leases.acquires) != 1 || leases.acquires[0].GPUCount != 2 || leases.acquires[0].K8sSlotsRequired != 2 || leases.acquires[0].PeakBudgetMiB != 29696 {
		t.Fatalf("expected 2-GPU lease request (29696 MiB), got %+v", leases.acquires)
	}
	if localHits != 1 || seenLeaseHdr != "lease-music-minimax-music3-1" || len(leases.releases) != 1 {
		t.Fatalf("expected local engine called with lease header and released: hits=%d hdr=%q releases=%v", localHits, seenLeaseHdr, leases.releases)
	}
	if !strings.Contains(w1.Body.String(), `"execution_route":"local_5090_2gpu"`) || !strings.Contains(w1.Body.String(), `"gpu_count":2`) {
		t.Fatalf("unexpected local response: %s", w1.Body.String())
	}

	for _, tc := range []struct {
		user, body string
		status     int
	}{
		{"u1", bodyLocal, 200},
		{"u2", bodyLocal, 409},
		{"u1", strings.Replace(bodyLocal, `"request_id"`, `"return_wav_base64":true,"request_id"`, 1), 400},
	} {
		req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(tc.body))
		req.Header.Set("X-User-Id", tc.user)
		req.Header.Set("X-Organization-Id", "org-1")
		out := httptest.NewRecorder()
		srv.ServeHTTP(out, req)
		if out.Code != tc.status || strings.Contains(out.Body.String(), "base64") || localHits != 1 {
			t.Fatalf("unsafe replay status=%d hits=%d", out.Code, localHits)
		}
	}

	// 2. When local 5090 2-card lease is busy, fallback automatically routes via Chengdu cross-cluster bridge
	leases.failErr = errors.New("LEASE_BUSY")
	bodyBridge := `{"jsonrpc":"2.0","id":"2","method":"tools/call","params":{"name":"music3.generate","arguments":{"project_id":"prj-m1","lyrics":"[Chorus]\n远山回响","instructions":"cinematic strings","request_id":"req-chengdu-fallback"}}}`
	req2 := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(bodyBridge))
	req2.Header.Set("X-User-Id", "u1")
	req2.Header.Set("X-Organization-Id", "org-1")
	w2 := httptest.NewRecorder()
	srv.ServeHTTP(w2, req2)
	if w2.Code != http.StatusOK {
		t.Fatalf("chengdu bridge fallback failed: %d %s", w2.Code, w2.Body.String())
	}
	if chengduHealthHits != 1 || chengduSpeechHits != 1 {
		t.Fatalf("expected chengdu bridge GET /health and POST /v1/audio/speech, got health=%d speech=%d", chengduHealthHits, chengduSpeechHits)
	}
	if !strings.Contains(w2.Body.String(), `"execution_route":"chengdu_bridge"`) {
		t.Fatalf("expected execution_route=chengdu_bridge, got %s", w2.Body.String())
	}
}

func TestUVR5ResidentGPUAndManualScale0And1(t *testing.T) {
	leases := &recordingLeaseClient{}
	rt := &recordingRuntime{}
	srv := NewServer(UVR5Spec())
	srv.Leases = leases
	srv.Runtime = rt

	if srv.Spec.DefaultReplicas != 1 || srv.Spec.ExecutionMode != ModeResidentGPU || srv.Spec.GPUCount != 1 {
		t.Fatalf("UVR5 must preserve resident 1-replica 1-GPU mode: %+v", srv.Spec)
	}

	// Resident task dispatch does NOT scale down to 0
	req := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/call","params":{"name":"uvr5.separate","arguments":{"project_id":"prj-1","audio_asset_id":"vfa1_019b1234-4321-7123-8123-123456789abc","request_id":"uvr-1"}}}`))
	req.Header.Set("X-User-Id", "u1")
	req.Header.Set("X-Organization-Id", "org-1")
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, req)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"resident_gpu_1card"`) {
		t.Fatalf("uvr5.separate failed: %d %s", w.Code, w.Body.String())
	}

	// Manual scale to 0 (reclaim) + manual start (warm) via Engine Monitor
	reqReclaim := httptest.NewRequest(http.MethodPost, "/api/v1/engine/reclaim", bytes.NewBufferString(`{}`))
	reqReclaim.Header.Set("X-User-Id", "admin")
	reqReclaim.Header.Set("X-Organization-Id", "org-1")
	reqReclaim.Header.Set("X-App-Manage", "true")
	wRec := httptest.NewRecorder()
	srv.ServeHTTP(wRec, reqReclaim)
	if wRec.Code != http.StatusOK {
		t.Fatalf("uvr5 manual reclaim failed: %d %s", wRec.Code, wRec.Body.String())
	}

	reqWarm := httptest.NewRequest(http.MethodPost, "/api/v1/engine/warm", bytes.NewBufferString(`{}`))
	reqWarm.Header.Set("X-User-Id", "admin")
	reqWarm.Header.Set("X-Organization-Id", "org-1")
	reqWarm.Header.Set("X-App-Manage", "true")
	wWarm := httptest.NewRecorder()
	srv.ServeHTTP(wWarm, reqWarm)
	if wWarm.Code != http.StatusOK || len(leases.acquires) != 1 || leases.acquires[0].GPUCount != 1 {
		t.Fatalf("uvr5 manual warm failed: %d acquires=%+v", wWarm.Code, leases.acquires)
	}
}

func TestRVCCPUModeZeroGPULeaseRequests(t *testing.T) {
	leases := &recordingLeaseClient{failErr: errors.New("RVC MUST NEVER CALL :5056 GPU SCHEDULER")}
	rt := &recordingRuntime{}
	srv := NewServer(RVCSpec())
	srv.Leases = leases
	srv.Runtime = rt

	if srv.Spec.GPUCount != 0 || srv.Spec.ExecutionMode != ModeResidentCPU || srv.Spec.DefaultReplicas != 1 {
		t.Fatalf("RVC must preserve CPU resident gpuCount=0 mode: %+v", srv.Spec)
	}

	// 1. rvc.convert MCP call -> 0 GPU lease requests
	req := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/call","params":{"name":"rvc.convert","arguments":{"project_id":"prj-1","audio_asset_id":"vfa1_019b1234-4321-7123-8123-123456789abc","model_id":"mengsk-demo-v1","request_id":"rvc-1"}}}`))
	req.Header.Set("X-User-Id", "u1")
	req.Header.Set("X-Organization-Id", "org-1")
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, req)
	if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), `"gpu_count":0`) || !strings.Contains(w.Body.String(), `"resident_cpu_0gpu"`) {
		t.Fatalf("rvc.convert failed: %d %s", w.Code, w.Body.String())
	}

	// 2. Engine Monitor status/logs/warm/reclaim -> forwarded to Runtime with 0 GPU lease requests!
	for _, act := range []struct{ method, path string }{
		{http.MethodGet, "/api/v1/engine/status"},
		{http.MethodGet, "/api/v1/engine/logs?container=api"},
		{http.MethodPost, "/api/v1/engine/warm"},
		{http.MethodPost, "/api/v1/engine/reclaim"},
	} {
		r := httptest.NewRequest(act.method, act.path, bytes.NewBufferString(`{}`))
		r.Header.Set("X-User-Id", "admin")
		r.Header.Set("X-Organization-Id", "org-1")
		r.Header.Set("X-App-Manage", "true")
		rec := httptest.NewRecorder()
		srv.ServeHTTP(rec, r)
		if rec.Code != http.StatusOK {
			t.Fatalf("RVC runtime %s %s failed: %d %s", act.method, act.path, rec.Code, rec.Body.String())
		}
	}
	if len(leases.acquires) != 0 {
		t.Fatalf("RVC MUST make 0 :5056 GPU lease requests, got %d", len(leases.acquires))
	}
	if len(rt.calls) != 4 || !strings.Contains(rt.calls[2].body, `"gpuCount":0`) {
		t.Fatalf("expected 4 Runtime calls with gpuCount:0 on warm, got %+v", rt.calls)
	}
}

func TestAllFiveMusicOperatorsToolsACLAndStopGate(t *testing.T) {
	specs := []OperatorSpec{Music3Spec(), AceStepSpec(), UVR5Spec(), RVCSpec(), YuE2Spec()}
	for _, spec := range specs {
		t.Run(spec.AppID, func(t *testing.T) {
			stopped := false
			srv := NewServer(spec)
			srv.IsStopped = func(context.Context) bool { return stopped }

			wList := httptest.NewRecorder()
			srv.ServeHTTP(wList, httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"1","method":"tools/list"}`)))
			if wList.Code != http.StatusOK || !strings.Contains(wList.Body.String(), spec.Tool.Name) {
				t.Fatalf("tools/list failed for %s: %d %s", spec.AppID, wList.Code, wList.Body.String())
			}

			stopped = true
			callBytes, _ := json.Marshal(map[string]any{
				"jsonrpc": "2.0", "id": "2", "method": "tools/call",
				"params": map[string]any{"name": spec.Tool.Name, "arguments": map[string]any{"project_id": "prj-1"}},
			})
			reqStop := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(callBytes))
			reqStop.Header.Set("X-User-Id", "u1")
			reqStop.Header.Set("X-Organization-Id", "org-1")
			wStop := httptest.NewRecorder()
			srv.ServeHTTP(wStop, reqStop)
			if wStop.Code != http.StatusConflict || !strings.Contains(wStop.Body.String(), "APP_STOPPED") {
				t.Fatalf("%s expected 409 APP_STOPPED, got %d %s", spec.AppID, wStop.Code, wStop.Body.String())
			}
		})
	}
}

func TestOperatorAudioInputs(t *testing.T) {
	const fixed = "vfa1_019b1234-4321-7123-8123-123456789abc"
	if unsupportedMedia(map[string]any{"audio_asset_ids": []any{fixed}, "voice_prefix_asset_id": fixed}) {
		t.Fatal("fixed rejected")
	}
	for _, params := range []map[string]any{
		{"audio_asset_ids": []any{fixed, "art_old"}},
		{"voice_prefix_asset_id": "https://invalid.example/file"},
		{"audio_asset_id": "art_native"},
		{"options": map[string]any{"audio_wav_base64": "AA=="}},
		{"return_wav_base64": false},
	} {
		if !unsupportedMedia(params) {
			t.Fatal("legacy media accepted")
		}
	}
}
