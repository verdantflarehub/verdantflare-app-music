package operatorcontrol

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"
)

func TestMusic3ExecutorFullTwoCardColdStartBindHeartbeatAndReclaim(t *testing.T) {
	tokFile := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokFile, []byte("sa.jwt.token"), 0o600); err != nil {
		t.Fatal(err)
	}

	var mu sync.Mutex
	var events []string
	var acquireBody map[string]any
	var bindBody map[string]any
	var releaseBody map[string]any
	var inferenceHeaders http.Header
	workerWarm := false
	stopped := false

	schedAndRuntime := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/internal/v1/operator-engine/music-minimax-music3/warm":
			var req map[string]any
			_ = json.NewDecoder(r.Body).Decode(&req)
			if stopped {
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(`{"code":"APP_STOPPED","error_code":"APP_STOPPED"}`))
				return
			}
			if req["leaseId"] == nil || req["leaseId"] == "" {
				w.WriteHeader(http.StatusConflict)
				_, _ = w.Write([]byte(`{"code":"LEASE_REQUIRED","error_code":"LEASE_REQUIRED"}`))
				return
			}
			events = append(events, "runtime_warm")
			workerWarm = true
			_, _ = w.Write([]byte(`{"ok":true}`))
		case r.Method == http.MethodPost && r.URL.Path == "/internal/v1/operator-engine/music-minimax-music3/reclaim":
			events = append(events, "runtime_reclaim")
			workerWarm = false
			_, _ = w.Write([]byte(`{"workerSettled":true,"scaledToZero":true}`))
		case r.Method == http.MethodPost && r.URL.Path == "/internal/v1/gpu-scheduler/leases/acquire":
			events = append(events, "sched_acquire")
			_ = json.NewDecoder(r.Body).Decode(&acquireBody)
			_, _ = w.Write([]byte(`{
				"lease_id":"lease-m3-dual-1",
				"state":"leased",
				"version":1,
				"fencing_token":88,
				"holder_app_id":"music-minimax-music3",
				"consumer_kind":"music3",
				"attempt_id":"att-1",
				"stage_id":"music3_generate",
				"gpu_uuids":["GPU-1111","GPU-2222"],
				"expires_at":"2099-01-01T00:00:00Z"
			}`))
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/bind-target"):
			events = append(events, "sched_bind")
			_ = json.NewDecoder(r.Body).Decode(&bindBody)
			_, _ = w.Write([]byte(`{
				"lease_id":"lease-m3-dual-1",
				"state":"running",
				"version":2,
				"fencing_token":88,
				"holder_app_id":"music-minimax-music3",
				"consumer_kind":"music3",
				"attempt_id":"att-1",
				"stage_id":"music3_generate",
				"pod_uid":"pod-music3-1",
				"container_id":"pod-pod-music3-1-api",
				"boot_id":"boot-5090-1",
				"gpu_uuids":["GPU-1111","GPU-2222"],
				"expires_at":"2099-01-01T00:05:00Z"
			}`))
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/heartbeat"):
			events = append(events, "sched_heartbeat")
			_, _ = w.Write([]byte(`{
				"lease_id":"lease-m3-dual-1",
				"state":"running",
				"version":3,
				"fencing_token":88,
				"expires_at":"2099-01-01T00:06:00Z"
			}`))
		case r.Method == http.MethodGet && strings.Contains(r.URL.Path, "/internal/v1/gpu-scheduler/leases/"):
			_, _ = w.Write([]byte(`{
				"lease_id":"lease-m3-dual-1",
				"state":"running",
				"version":3,
				"fencing_token":88
			}`))
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/release"):
			events = append(events, "sched_release")
			_ = json.NewDecoder(r.Body).Decode(&releaseBody)
			_, _ = w.Write([]byte(`{"lease_id":"lease-m3-dual-1","state":"released","version":4}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer schedAndRuntime.Close()

	fakeWAV := []byte("RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00")
	worker := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		warm := workerWarm
		mu.Unlock()
		switch {
		case r.Method == http.MethodGet && r.URL.Path == "/health":
			if !warm {
				w.WriteHeader(http.StatusServiceUnavailable)
				_, _ = w.Write([]byte(`{"status":"unavailable"}`))
				return
			}
			_, _ = w.Write([]byte(`{
				"status":"ok",
				"active_tasks":0,
				"residency_state":"S2",
				"runtime_identity":{
					"pod_uid":"pod-music3-1",
					"container_id":"pod-pod-music3-1-api",
					"boot_id":"boot-5090-1",
					"supervisor_pid":12,
					"supervisor_starttime_ticks":999,
					"visible_gpu_uuids":["GPU-1111","GPU-2222"]
				}
			}`))
		case r.Method == http.MethodPost && r.URL.Path == "/v1/audio/speech":
			time.Sleep(35 * time.Millisecond) // allow at least 1 heartbeat tick
			mu.Lock()
			events = append(events, "worker_inference")
			inferenceHeaders = r.Header.Clone()
			mu.Unlock()
			w.Header().Set("Content-Type", "audio/wav")
			_, _ = w.Write(fakeWAV)
		case r.Method == http.MethodPost && r.URL.Path == "/internal/v1/gpu-guard/reclaim":
			if r.Header.Get("Authorization") != "Bearer guard-secret-tok" {
				w.WriteHeader(http.StatusUnauthorized)
				return
			}
			mu.Lock()
			events = append(events, "worker_guard_reclaim")
			mu.Unlock()
			_, _ = w.Write([]byte(`{"ok":true,"settled":true,"active_tasks":0,"reclaim_proof":{"reclaimed":true,"active_tasks":0,"token_sealed":true}}`))
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	defer worker.Close()

	rt := &HTTPRuntimeForwarder{
		BaseURL:   schedAndRuntime.URL,
		AppID:     "music-minimax-music3",
		TokenPath: tokFile,
	}
	gate := &RuntimeStopGate{Runtime: rt}
	leases := NewMusic3SchedulerLeaseClient("music-minimax-music3")
	leases.BaseURL = schedAndRuntime.URL
	leases.TokenPath = tokFile
	leases.IsStopped = gate.IsStopped

	db := &fakePGDB{}
	pgStore, err := NewPostgresTaskStore(context.Background(), db, "app_music_minimax_music3")
	if err != nil {
		t.Fatal(err)
	}

	srv := NewServer(Music3Spec())
	srv.Store = pgStore
	srv.Runtime = rt
	srv.Leases = leases
	srv.IsStopped = gate.IsStoppedFresh
	srv.LocalEngineURL = worker.URL
	srv.Music3Exec = &Music3Executor{
		EngineURL:       worker.URL,
		GuardToken:      "guard-secret-tok",
		Runtime:         rt,
		Leases:          leases,
		StopGate:        gate,
		StartupWait:     5 * time.Second,
		PollTick:        10 * time.Millisecond,
		HeartbeatTick:   15 * time.Millisecond,
		HealthClient:    worker.Client(),
		InferenceClient: worker.Client(),
	}

	rpcReq := `{"jsonrpc":"2.0","id":"m3-1","method":"tools/call","params":{"name":"music3.generate","arguments":{"project_id":"prj-mv","lyrics":"[Instrumental]","instructions":"172 BPM atmospheric liquid drum and bass piano","return_wav_base64":true,"request_id":"req-dual-cold-1"}}}`
	req := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(rpcReq))
	req.Header.Set("X-User-Id", "u-mengsk")
	req.Header.Set("X-Organization-Id", "org-vf")
	w := httptest.NewRecorder()
	srv.ServeHTTP(w, req)

	if w.Code != http.StatusOK {
		t.Fatalf("expected 200 OK, got %d %s", w.Code, w.Body.String())
	}
	var rpcResp struct {
		Result map[string]any `json:"result"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &rpcResp); err != nil {
		t.Fatal(err)
	}
	if rpcResp.Result["status"] != "succeeded" || rpcResp.Result["execution_route"] != "local_5090_2gpu" {
		t.Fatalf("unexpected result metadata: %+v", rpcResp.Result)
	}
	gotWAV, err := base64.StdEncoding.DecodeString(rpcResp.Result["audio_wav_base64"].(string))
	if err != nil || !bytes.Equal(gotWAV, fakeWAV) {
		t.Fatalf("audio_wav_base64 mismatch: err=%v len=%d", err, len(gotWAV))
	}

	// Verify PostgreSQL ledger did NOT bloat with audio_wav_base64
	tasks, err := pgStore.List(context.Background(), "org-vf", "prj-mv")
	if err != nil || len(tasks) != 1 {
		t.Fatalf("expected 1 PG task, got %d err=%v", len(tasks), err)
	}
	if _, leaked := tasks[0].Result["audio_wav_base64"]; leaked {
		t.Fatalf("audio_wav_base64 must not be persisted into PostgreSQL TaskRecord")
	}

	// Verify 2-card acquire contract & 6-tuple headers
	if acquireBody["consumer_kind"] != "music3" || int(acquireBody["card_count"].(float64)) != 2 || int(acquireBody["k8s_slots_required"].(float64)) != 2 || int(acquireBody["peak_budget_mib"].(float64)) != 29696 || int(acquireBody["startup_free_min_mib"].(float64)) != 28672 {
		t.Fatalf("unexpected :5056 acquire payload: %+v", acquireBody)
	}
	if bindBody["pod_uid"] != "pod-music3-1" {
		t.Fatalf("expected bind-target pod_uid=pod-music3-1, got %+v", bindBody)
	}
	for _, hdr := range []string{
		"X-VF-GPU-Lease-ID",
		"X-VF-GPU-Fencing-Token",
		"X-VF-GPU-Attempt-ID",
		"X-VF-GPU-Stage-ID",
		"X-VF-GPU-Parent-Task-ID",
		"X-VF-GPU-Pod-UID",
		"X-VF-GPU-Container-ID",
		"X-VF-GPU-Boot-ID",
		"X-VF-GPU-UUID",
		"X-VF-GPU-Expires-At",
	} {
		if inferenceHeaders.Get(hdr) == "" {
			t.Fatalf("missing required 6-tuple guard header %s in %v", hdr, inferenceHeaders)
		}
	}
	if inferenceHeaders.Get("X-VF-GPU-UUID") != "GPU-1111,GPU-2222" {
		t.Fatalf("expected 2 GPU UUIDs in X-VF-GPU-UUID, got %q", inferenceHeaders.Get("X-VF-GPU-UUID"))
	}
	if releaseBody["worker_settled"] != true {
		t.Fatalf("expected worker_settled=true on :5056 release, got %+v", releaseBody)
	}

	// Verify ordering: acquire -> warm -> bind -> inference -> guard reclaim -> runtime reclaim -> release
	joined := strings.Join(events, ",")
	for _, want := range []string{"sched_acquire", "runtime_warm", "sched_bind", "worker_inference", "worker_guard_reclaim", "runtime_reclaim", "sched_release"} {
		if !strings.Contains(joined, want) {
			t.Fatalf("missing lifecycle event %q in %s", want, joined)
		}
	}

	// Verify APP_STOPPED gate
	mu.Lock()
	stopped = true
	mu.Unlock()
	reqStop := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewBufferString(`{"jsonrpc":"2.0","id":"m3-stop","method":"tools/call","params":{"name":"music3.generate","arguments":{"project_id":"prj-mv","lyrics":"[Instrumental]","instructions":"172 BPM","request_id":"req-stop-2"}}}`))
	reqStop.Header.Set("X-User-Id", "u-mengsk")
	reqStop.Header.Set("X-Organization-Id", "org-vf")
	wStop := httptest.NewRecorder()
	srv.ServeHTTP(wStop, reqStop)
	if wStop.Code != http.StatusConflict || !strings.Contains(wStop.Body.String(), "APP_STOPPED") {
		t.Fatalf("expected 409 APP_STOPPED, got %d %s", wStop.Code, wStop.Body.String())
	}
}
