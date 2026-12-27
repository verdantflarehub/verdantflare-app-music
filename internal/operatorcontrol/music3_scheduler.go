package operatorcontrol

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"
)

var ErrAppStopped = errors.New("APP_STOPPED")

// RuntimeStopGate probes Runtime's authoritative IsAppStopped gate via empty-lease warm
// (returns 409 APP_STOPPED when stopped vs 409 LEASE_REQUIRED when running, without waking 0-replica pods).
type RuntimeStopGate struct {
	Runtime RuntimeForwarder
	TTL     time.Duration

	mu      sync.Mutex
	checked time.Time
	stopped bool
}

func (g *RuntimeStopGate) MarkStopped() {
	if g == nil {
		return
	}
	g.mu.Lock()
	g.stopped = true
	g.checked = time.Now()
	g.mu.Unlock()
}

func (g *RuntimeStopGate) IsStopped(ctx context.Context) bool {
	return g.check(ctx, false)
}

func (g *RuntimeStopGate) IsStoppedFresh(ctx context.Context) bool {
	return g.check(ctx, true)
}

func (g *RuntimeStopGate) check(ctx context.Context, bypassCache bool) bool {
	if g == nil || g.Runtime == nil {
		return false
	}
	ttl := g.TTL
	if ttl <= 0 {
		ttl = 2 * time.Second
	}
	if !bypassCache {
		g.mu.Lock()
		if !g.checked.IsZero() && time.Since(g.checked) < ttl {
			st := g.stopped
			g.mu.Unlock()
			return st
		}
		g.mu.Unlock()
	}

	code, body, err := g.Runtime.Forward(ctx, http.MethodPost, "warm", []byte(`{}`))
	g.mu.Lock()
	defer g.mu.Unlock()
	if err == nil {
		var resp struct {
			ErrorCode string `json:"error_code"`
			Code      string `json:"code"`
		}
		_ = json.Unmarshal(body, &resp)
		ec := firstNonEmptyStr(resp.ErrorCode, resp.Code)
		if code == http.StatusConflict && ec == "APP_STOPPED" {
			g.stopped = true
		} else if (code == http.StatusConflict && ec == "LEASE_REQUIRED") || (code >= 200 && code < 300) {
			g.stopped = false
		}
		g.checked = time.Now()
	}
	return g.stopped
}

type RuntimeIdentity struct {
	PodUID                   string   `json:"pod_uid"`
	ContainerID              string   `json:"container_id"`
	BootID                   string   `json:"boot_id"`
	SupervisorPID            int      `json:"supervisor_pid"`
	SupervisorStarttimeTicks uint64   `json:"supervisor_starttime_ticks"`
	VisibleGPUUUIDs          []string `json:"visible_gpu_uuids"`
}

type WorkerHealthDoc struct {
	Status          string          `json:"status"`
	ActiveTasks     int             `json:"active_tasks"`
	ResidencyState  string          `json:"residency_state"`
	RuntimeIdentity RuntimeIdentity `json:"runtime_identity"`
}

type SchedulerLeaseDetail struct {
	LeaseID        string   `json:"lease_id"`
	State          string   `json:"state"`
	Version        int64    `json:"version"`
	FencingToken   int64    `json:"fencing_token"`
	HolderAppID    string   `json:"holder_app_id"`
	HolderTaskID   string   `json:"holder_task_id"`
	ConsumerKind   string   `json:"consumer_kind"`
	AttemptID      string   `json:"attempt_id"`
	StageID        string   `json:"stage_id"`
	PodUID         string   `json:"pod_uid,omitempty"`
	ContainerID    string   `json:"container_id,omitempty"`
	BootID         string   `json:"boot_id,omitempty"`
	GPUUUID        string   `json:"gpu_uuid,omitempty"`
	GPUUUIDs       []string `json:"gpu_uuids,omitempty"`
	ExpiresAt      string   `json:"expires_at,omitempty"`
	BlockingReason string   `json:"blocking_reason,omitempty"`
}

func (d SchedulerLeaseDetail) Granted() bool {
	switch strings.ToLower(strings.TrimSpace(d.State)) {
	case "leased", "running", "granted":
		return d.LeaseID != ""
	}
	return false
}

func (d SchedulerLeaseDetail) GrantHeaders() map[string]string {
	if d.LeaseID == "" {
		return nil
	}
	ck := firstNonEmptyStr(d.ConsumerKind, "music3")
	att := firstNonEmptyStr(d.AttemptID, "att-1")
	stg := firstNonEmptyStr(d.StageID, "music3_generate")
	app := firstNonEmptyStr(d.HolderAppID, "music-minimax-music3")
	tokStr := strconv.FormatInt(d.FencingToken, 10)
	h := map[string]string{
		"X-VF-GPU-Lease-ID":      d.LeaseID,
		"X-VF-GPU-Fencing-Token": tokStr,
		"X-VF-GPU-Attempt-ID":    att,
		"X-VF-GPU-Stage-ID":      stg,
		"X-VF-GPU-Consumer-Kind": ck,
		"X-VF-GPU-Holder-App-ID": app,
		"X-VF-Fencing-Token":     tokStr,
		"X-VF-Attempt-ID":        att,
		"X-VF-Stage-ID":          stg,
		"X-VF-Consumer-Kind":     ck,
		"X-VF-Holder-App-ID":     app,
	}
	if d.HolderTaskID != "" {
		h["X-VF-GPU-Parent-Task-ID"] = d.HolderTaskID
	}
	if d.PodUID != "" {
		h["X-VF-GPU-Pod-UID"] = d.PodUID
	}
	if d.ContainerID != "" {
		h["X-VF-GPU-Container-ID"] = d.ContainerID
	}
	if d.BootID != "" {
		h["X-VF-GPU-Boot-ID"] = d.BootID
	}
	gpuCSV := strings.Join(d.GPUUUIDs, ",")
	if gpuCSV == "" {
		gpuCSV = d.GPUUUID
	}
	if gpuCSV != "" {
		h["X-VF-GPU-UUID"] = gpuCSV
	}
	if d.ExpiresAt != "" {
		h["X-VF-GPU-Expires-At"] = d.ExpiresAt
	}
	return h
}

// HTTPSchedulerLeaseClient talks to Station Runtime :5056 using the projected operator ServiceAccount JWT.
type HTTPSchedulerLeaseClient struct {
	BaseURL           string
	HolderAppID       string
	ConsumerKind      string
	StageID           string
	CardCount         int
	PeakBudgetMiB     int
	StartupFreeMinMiB int
	PriorityClass     string
	TokenPath         string
	TTLSeconds        int
	PollInterval      time.Duration
	QueueTimeout      time.Duration
	HTTPClient        *http.Client
	IsStopped         func(ctx context.Context) bool
}

func NewMusic3SchedulerLeaseClient(appID string) *HTTPSchedulerLeaseClient {
	tokenPath := strings.TrimSpace(os.Getenv("OPERATOR_ENGINE_TOKEN_PATH"))
	if tokenPath == "" {
		tokenPath = "/var/run/secrets/verdantflare/operator-engine/token"
	}
	baseURL := firstNonEmptyStr(
		strings.TrimSpace(os.Getenv("STATION_GPU_SCHEDULER_URL")),
		strings.TrimSpace(os.Getenv("STATION_RUNTIME_URL")),
	)
	if strings.TrimSpace(appID) == "" {
		appID = "music-minimax-music3"
	}
	return &HTTPSchedulerLeaseClient{
		BaseURL:           strings.TrimRight(baseURL, "/"),
		HolderAppID:       appID,
		ConsumerKind:      "music3",
		StageID:           "music3_generate",
		CardCount:         2,
		PeakBudgetMiB:     29696,
		StartupFreeMinMiB: 28672,
		PriorityClass:     "exclusive_batch",
		TokenPath:         tokenPath,
		TTLSeconds:        240,
		PollInterval:      2 * time.Second,
		QueueTimeout:      15 * time.Minute,
		HTTPClient:        &http.Client{Timeout: 15 * time.Second},
	}
}

func (c *HTTPSchedulerLeaseClient) Configured() bool {
	return c != nil && strings.TrimSpace(c.BaseURL) != ""
}

func (c *HTTPSchedulerLeaseClient) Acquire(ctx context.Context, req LeaseAcquireRequest) (LeaseGrant, error) {
	slots := req.K8sSlotsRequired
	if slots <= 0 {
		slots = max(1, req.GPUCount)
	}
	det, err := c.AcquireDetailed(ctx, req.TaskID, slots, nil)
	if err != nil {
		return LeaseGrant{}, err
	}
	cards := c.CardCount
	if req.GPUCount > 0 {
		cards = req.GPUCount
	}
	return LeaseGrant{
		LeaseID:      det.LeaseID,
		GPUCount:     max(1, cards),
		FencingToken: det.FencingToken,
	}, nil
}

func (c *HTTPSchedulerLeaseClient) Release(ctx context.Context, leaseID string) error {
	_, err := c.ReleaseDetailedWithResult(ctx, SchedulerLeaseDetail{LeaseID: leaseID, FencingToken: 1}, true, "operator_release", nil, "")
	return err
}

func (c *HTTPSchedulerLeaseClient) do(ctx context.Context, method, subPath string, body any) (SchedulerLeaseDetail, int, error) {
	rawTok, err := os.ReadFile(c.TokenPath)
	if err != nil {
		return SchedulerLeaseDetail{}, http.StatusUnauthorized, errors.New("UNAUTHENTICATED: projected sa token unavailable")
	}
	var rdr io.Reader
	if body != nil {
		b, mErr := json.Marshal(body)
		if mErr != nil {
			return SchedulerLeaseDetail{}, 0, mErr
		}
		rdr = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, method, strings.TrimRight(c.BaseURL, "/")+subPath, rdr)
	if err != nil {
		return SchedulerLeaseDetail{}, 0, err
	}
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(rawTok)))
	req.Header.Set("X-GPU-Holder-App-Id", c.HolderAppID)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	cli := c.HTTPClient
	if cli == nil {
		cli = &http.Client{Timeout: 15 * time.Second}
	}
	resp, err := cli.Do(req)
	if err != nil {
		return SchedulerLeaseDetail{}, 0, err
	}
	defer resp.Body.Close()
	respBytes, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if resp.StatusCode >= 400 {
		var errDoc struct {
			ErrorCode string `json:"error_code"`
			Code      string `json:"code"`
			Message   string `json:"message"`
		}
		_ = json.Unmarshal(respBytes, &errDoc)
		code := firstNonEmptyStr(errDoc.ErrorCode, errDoc.Code, fmt.Sprintf("SCHEDULER_HTTP_%d", resp.StatusCode))
		if code == "APP_STOPPED" {
			return SchedulerLeaseDetail{}, resp.StatusCode, ErrAppStopped
		}
		if errDoc.Message != "" {
			return SchedulerLeaseDetail{}, resp.StatusCode, fmt.Errorf("%s: %s", code, errDoc.Message)
		}
		return SchedulerLeaseDetail{}, resp.StatusCode, errors.New(code)
	}
	var det SchedulerLeaseDetail
	if err := json.Unmarshal(respBytes, &det); err != nil {
		return SchedulerLeaseDetail{}, resp.StatusCode, err
	}
	det.ConsumerKind = firstNonEmptyStr(c.ConsumerKind, "music3")
	if det.HolderAppID == "" {
		det.HolderAppID = c.HolderAppID
	}
	return det, resp.StatusCode, nil
}

func (c *HTTPSchedulerLeaseClient) AcquireDetailed(ctx context.Context, taskID string, k8sSlots int, preIdent *RuntimeIdentity) (SchedulerLeaseDetail, error) {
	ttl := c.TTLSeconds
	if ttl <= 0 {
		ttl = 240
	}
	att := "att-" + taskID
	if len(att) > 32 {
		att = att[:32]
	}
	ck := firstNonEmptyStr(c.ConsumerKind, "music3")
	stage := firstNonEmptyStr(c.StageID, "music3_generate")
	cards := c.CardCount
	if cards <= 0 {
		cards = 2
	}
	peak := c.PeakBudgetMiB
	if peak <= 0 {
		peak = 29696
	}
	startupMin := c.StartupFreeMinMiB
	if startupMin <= 0 {
		startupMin = 28672
	}
	priority := firstNonEmptyStr(c.PriorityClass, "exclusive_batch")

	body := map[string]any{
		"idempotency_key":      fmt.Sprintf("%s:%s:%s:%s:%s:acquire", c.HolderAppID, ck, taskID, att, stage),
		"holder_app_id":        c.HolderAppID,
		"consumer_kind":        ck,
		"task_id":              taskID,
		"attempt_id":           att,
		"stage_id":             stage,
		"card_count":           cards,
		"k8s_slots_required":   k8sSlots,
		"peak_budget_mib":      peak,
		"startup_free_min_mib": startupMin,
		"priority_class":       priority,
		"ttl_seconds":          ttl,
	}
	if preIdent != nil {
		if preIdent.PodUID != "" {
			body["pod_uid"] = preIdent.PodUID
		}
		if preIdent.ContainerID != "" {
			body["container_id"] = preIdent.ContainerID
		}
		if preIdent.BootID != "" {
			body["boot_id"] = preIdent.BootID
		}
		if len(preIdent.VisibleGPUUUIDs) > 0 {
			body["candidate_gpu_uuids"] = preIdent.VisibleGPUUUIDs
		}
	}
	det, _, err := c.do(ctx, http.MethodPost, "/internal/v1/gpu-scheduler/leases/acquire", body)
	if err != nil {
		return SchedulerLeaseDetail{}, err
	}
	poll := c.PollInterval
	if poll <= 0 {
		poll = 2 * time.Second
	}
	qTimeout := c.QueueTimeout
	if qTimeout <= 0 {
		qTimeout = 15 * time.Minute
	}
	deadline := time.Now().Add(qTimeout)
	for !det.Granted() {
		st := strings.ToLower(strings.TrimSpace(det.State))
		if st != "queued" && st != "draining" {
			return SchedulerLeaseDetail{}, fmt.Errorf("GPU_LEASE_REJECTED: lease ended in state %s", det.State)
		}
		if c.IsStopped != nil && c.IsStopped(ctx) {
			_, _ = c.ReleaseDetailedWithResult(ctx, det, false, "abort_unstarted", nil, "")
			return SchedulerLeaseDetail{}, ErrAppStopped
		}
		if time.Now().After(deadline) {
			_, _ = c.ReleaseDetailedWithResult(ctx, det, false, "abort_unstarted", nil, "")
			return SchedulerLeaseDetail{}, errors.New("GPU_QUEUE_TIMEOUT: timed out waiting for 2-card GPU lease")
		}
		select {
		case <-ctx.Done():
			_, _ = c.ReleaseDetailedWithResult(ctx, det, false, "abort_unstarted", nil, "")
			return SchedulerLeaseDetail{}, ctx.Err()
		case <-time.After(poll):
		}
		det, _, err = c.do(ctx, http.MethodGet, "/internal/v1/gpu-scheduler/leases/"+url.PathEscape(det.LeaseID), nil)
		if err != nil {
			return SchedulerLeaseDetail{}, err
		}
	}
	det.AttemptID = firstNonEmptyStr(det.AttemptID, att)
	det.StageID = firstNonEmptyStr(det.StageID, stage)
	det.HolderTaskID = firstNonEmptyStr(det.HolderTaskID, taskID)
	return det, nil
}

func (c *HTTPSchedulerLeaseClient) BindTarget(ctx context.Context, cur SchedulerLeaseDetail, ident RuntimeIdentity) (SchedulerLeaseDetail, error) {
	if ident.PodUID == "" || ident.ContainerID == "" || ident.BootID == "" {
		return cur, nil
	}
	ttl := c.TTLSeconds
	if ttl <= 0 {
		ttl = 240
	}
	body := map[string]any{
		"idempotency_key":  fmt.Sprintf("bind:%s:%d:%s", cur.LeaseID, cur.FencingToken, ident.PodUID),
		"fencing_token":    cur.FencingToken,
		"expected_version": cur.Version,
		"ttl_seconds":      ttl,
		"pod_uid":          ident.PodUID,
		"container_id":     ident.ContainerID,
		"boot_id":          ident.BootID,
	}
	if len(ident.VisibleGPUUUIDs) > 0 {
		body["actual_gpu_uuids"] = ident.VisibleGPUUUIDs
	} else if len(cur.GPUUUIDs) > 0 {
		body["actual_gpu_uuids"] = cur.GPUUUIDs
	} else if cur.GPUUUID != "" {
		body["actual_gpu_uuids"] = []string{cur.GPUUUID}
	}
	updated, _, err := c.do(ctx, http.MethodPost, "/internal/v1/gpu-scheduler/leases/"+url.PathEscape(cur.LeaseID)+"/bind-target", body)
	if err != nil {
		return cur, err
	}
	updated.AttemptID = firstNonEmptyStr(updated.AttemptID, cur.AttemptID)
	updated.StageID = firstNonEmptyStr(updated.StageID, cur.StageID)
	updated.HolderTaskID = firstNonEmptyStr(updated.HolderTaskID, cur.HolderTaskID)
	updated.PodUID = firstNonEmptyStr(updated.PodUID, ident.PodUID, cur.PodUID)
	updated.ContainerID = firstNonEmptyStr(updated.ContainerID, ident.ContainerID, cur.ContainerID)
	updated.BootID = firstNonEmptyStr(updated.BootID, ident.BootID, cur.BootID)
	updated.GPUUUID = firstNonEmptyStr(updated.GPUUUID, cur.GPUUUID)
	if len(updated.GPUUUIDs) == 0 {
		if len(ident.VisibleGPUUUIDs) > 0 {
			updated.GPUUUIDs = ident.VisibleGPUUUIDs
		} else {
			updated.GPUUUIDs = cur.GPUUUIDs
		}
	}
	return updated, nil
}

func (c *HTTPSchedulerLeaseClient) Heartbeat(ctx context.Context, cur SchedulerLeaseDetail) (SchedulerLeaseDetail, error) {
	ttl := c.TTLSeconds
	if ttl <= 0 {
		ttl = 240
	}
	body := map[string]any{
		"idempotency_key": fmt.Sprintf("hb:%s:%d:%d", cur.LeaseID, cur.FencingToken, time.Now().UnixNano()),
		"fencing_token":   cur.FencingToken,
		"ttl_seconds":     ttl,
	}
	updated, _, err := c.do(ctx, http.MethodPost, "/internal/v1/gpu-scheduler/leases/"+url.PathEscape(cur.LeaseID)+"/heartbeat", body)
	if err != nil {
		return cur, err
	}
	updated.AttemptID = firstNonEmptyStr(updated.AttemptID, cur.AttemptID)
	updated.StageID = firstNonEmptyStr(updated.StageID, cur.StageID)
	updated.HolderTaskID = firstNonEmptyStr(updated.HolderTaskID, cur.HolderTaskID)
	updated.PodUID = firstNonEmptyStr(updated.PodUID, cur.PodUID)
	updated.ContainerID = firstNonEmptyStr(updated.ContainerID, cur.ContainerID)
	updated.BootID = firstNonEmptyStr(updated.BootID, cur.BootID)
	updated.GPUUUID = firstNonEmptyStr(updated.GPUUUID, cur.GPUUUID)
	if len(updated.GPUUUIDs) == 0 {
		updated.GPUUUIDs = cur.GPUUUIDs
	}
	return updated, nil
}

func (c *HTTPSchedulerLeaseClient) GetDetailed(ctx context.Context, leaseID string) (SchedulerLeaseDetail, error) {
	if strings.TrimSpace(leaseID) == "" {
		return SchedulerLeaseDetail{}, nil
	}
	det, _, err := c.do(ctx, http.MethodGet, "/internal/v1/gpu-scheduler/leases/"+url.PathEscape(leaseID), nil)
	return det, err
}

func (c *HTTPSchedulerLeaseClient) ReleaseDetailedWithResult(ctx context.Context, cur SchedulerLeaseDetail, settled bool, mode string, proof map[string]any, idemSuffix string) (SchedulerLeaseDetail, error) {
	if cur.LeaseID == "" {
		return SchedulerLeaseDetail{}, nil
	}
	idem := fmt.Sprintf("rel:%s:%d", cur.LeaseID, cur.FencingToken)
	if idemSuffix != "" {
		idem += ":" + idemSuffix
	}
	body := map[string]any{
		"idempotency_key": idem,
		"fencing_token":   max(int64(1), cur.FencingToken),
		"worker_settled":  settled,
	}
	if cur.Version > 0 {
		body["expected_version"] = cur.Version
	}
	if cur.PodUID != "" {
		body["pod_uid"] = cur.PodUID
	}
	if cur.ContainerID != "" {
		body["container_id"] = cur.ContainerID
	}
	if cur.BootID != "" {
		body["boot_id"] = cur.BootID
	}
	if mode != "" {
		body["reclaim_mode"] = mode
	}
	if proof != nil {
		body["reclaim_proof"] = proof
		if pid, ok := proof["supervisor_pid"].(float64); ok && pid > 0 {
			body["supervisor_pid"] = int(pid)
		}
		if ticks, ok := proof["supervisor_starttime_ticks"].(float64); ok && ticks > 0 {
			body["supervisor_starttime_ticks"] = uint64(ticks)
		}
	}
	det, _, err := c.do(ctx, http.MethodPost, "/internal/v1/gpu-scheduler/leases/"+url.PathEscape(cur.LeaseID)+"/release", body)
	return det, err
}

func isLeaseTerminalReleased(det SchedulerLeaseDetail, err error) bool {
	if err != nil {
		return false
	}
	switch strings.ToLower(strings.TrimSpace(det.State)) {
	case "released", "expired":
		return true
	}
	return false
}

// Music3Executor manages 2-GPU :5056 lease acquisition, operator-engine warm/reclaim (0 <-> 1),
// 6-tuple target binding, heartbeats, and full-song MiniMax-Music3 inference.
type Music3Executor struct {
	EngineURL       string
	GuardToken      string
	Runtime         RuntimeForwarder
	Leases          *HTTPSchedulerLeaseClient
	StopGate        *RuntimeStopGate
	StartupWait     time.Duration
	PollTick        time.Duration
	HeartbeatTick   time.Duration
	HealthClient    *http.Client
	InferenceClient *http.Client

	slotMu sync.Mutex
}

func NewMusic3ExecutorFromEnv(rt RuntimeForwarder, leases *HTTPSchedulerLeaseClient, gate *RuntimeStopGate) *Music3Executor {
	guardTok := firstNonEmptyStr(
		strings.TrimSpace(os.Getenv("MUSIC_RUNTIME_TOKEN")),
		strings.TrimSpace(os.Getenv("STATION_GPU_SCHEDULER_TOKEN")),
	)
	return &Music3Executor{
		EngineURL:       strings.TrimRight(strings.TrimSpace(os.Getenv("MUSIC3_ENGINE_URL")), "/"),
		GuardToken:      guardTok,
		Runtime:         rt,
		Leases:          leases,
		StopGate:        gate,
		StartupWait:     420 * time.Second,
		PollTick:        1 * time.Second,
		HeartbeatTick:   20 * time.Second,
		HealthClient:    &http.Client{Timeout: 5 * time.Second},
		InferenceClient: &http.Client{Timeout: 20 * time.Minute},
	}
}

func (e *Music3Executor) probeHealth(ctx context.Context) (*WorkerHealthDoc, bool) {
	base := strings.TrimRight(strings.TrimSpace(e.EngineURL), "/")
	if base == "" {
		return nil, false
	}
	cli := e.HealthClient
	if cli == nil {
		cli = &http.Client{Timeout: 5 * time.Second}
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, base+"/health", nil)
	if err != nil {
		return nil, false
	}
	resp, err := cli.Do(req)
	if err != nil {
		return nil, false
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusServiceUnavailable {
		return nil, false
	}
	var doc WorkerHealthDoc
	if err := json.NewDecoder(io.LimitReader(resp.Body, 128<<10)).Decode(&doc); err != nil {
		return nil, false
	}
	return &doc, resp.StatusCode == http.StatusOK
}

func validWarmingIdentity(id RuntimeIdentity) bool {
	return strings.TrimSpace(id.PodUID) != "" &&
		strings.TrimSpace(id.ContainerID) != "" &&
		strings.TrimSpace(id.BootID) != ""
}

func sameBoundIdentity(a, b RuntimeIdentity) bool {
	return strings.TrimSpace(a.PodUID) == strings.TrimSpace(b.PodUID) &&
		strings.TrimSpace(a.ContainerID) == strings.TrimSpace(b.ContainerID) &&
		strings.TrimSpace(a.BootID) == strings.TrimSpace(b.BootID)
}

func (e *Music3Executor) reclaimWorkerGuard(ctx context.Context, lease SchedulerLeaseDetail) (map[string]any, bool) {
	base := strings.TrimRight(strings.TrimSpace(e.EngineURL), "/")
	if base == "" || lease.LeaseID == "" {
		return nil, false
	}
	body, _ := json.Marshal(map[string]any{
		"lease_id":      lease.LeaseID,
		"fencing_token": lease.FencingToken,
	})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, base+"/internal/v1/gpu-guard/reclaim", bytes.NewReader(body))
	if err != nil {
		return nil, false
	}
	req.Header.Set("Content-Type", "application/json")
	if strings.TrimSpace(e.GuardToken) != "" {
		req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(e.GuardToken))
	}
	cli := e.HealthClient
	if cli == nil {
		cli = &http.Client{Timeout: 5 * time.Second}
	}
	resp, err := cli.Do(req)
	if err != nil {
		return nil, false
	}
	defer resp.Body.Close()
	var doc struct {
		Settled      bool           `json:"settled"`
		ReclaimProof map[string]any `json:"reclaim_proof"`
	}
	_ = json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&doc)
	if doc.ReclaimProof != nil {
		settled := doc.Settled
		if r, ok := doc.ReclaimProof["reclaimed"].(bool); ok && r {
			settled = true
		}
		return doc.ReclaimProof, settled
	}
	return nil, resp.StatusCode == http.StatusOK
}

func (e *Music3Executor) reclaimRuntimeToZero(ctx context.Context, leaseID string) bool {
	if e == nil || e.Runtime == nil {
		return false
	}
	poll := e.PollTick
	if poll <= 0 {
		poll = 500 * time.Millisecond
	}
	wait := 60 * time.Second
	if e.StartupWait > 0 && e.StartupWait < wait {
		wait = e.StartupWait
	}
	reqBody := []byte(`{}`)
	if strings.TrimSpace(leaseID) != "" {
		reqBody, _ = json.Marshal(map[string]any{"leaseId": leaseID})
	}
	deadline := time.Now().Add(wait)
	for {
		st, resp, err := e.Runtime.Forward(ctx, http.MethodPost, "reclaim", reqBody)
		if err == nil && st >= 200 && st < 300 {
			var doc struct {
				WorkerSettled      bool `json:"workerSettled"`
				WorkerSettledSnake bool `json:"worker_settled"`
				ScaledToZero       bool `json:"scaledToZero"`
				ScaledToZeroSnake  bool `json:"scaled_to_zero"`
			}
			if json.Unmarshal(resp, &doc) != nil ||
				doc.WorkerSettled || doc.WorkerSettledSnake || doc.ScaledToZero || doc.ScaledToZeroSnake ||
				len(bytes.TrimSpace(resp)) <= 2 {
				return true
			}
		}
		if time.Now().After(deadline) {
			return false
		}
		select {
		case <-ctx.Done():
			return false
		case <-time.After(min(poll, time.Second)):
		}
	}
}

func (e *Music3Executor) settleLeaseAfterRuntimeReclaim(ctx context.Context, cur SchedulerLeaseDetail, runtimeSettled bool, proof map[string]any) {
	if e == nil || e.Leases == nil || cur.LeaseID == "" {
		return
	}
	if fresh, gErr := e.Leases.GetDetailed(ctx, cur.LeaseID); gErr == nil && fresh.LeaseID == cur.LeaseID {
		if isLeaseTerminalReleased(fresh, nil) {
			return
		}
		if fresh.FencingToken == cur.FencingToken {
			cur.Version = fresh.Version
		}
	}
	det, relErr := e.Leases.ReleaseDetailedWithResult(ctx, cur, runtimeSettled || proof != nil, "container_exited", nil, "container-exited")
	if !isLeaseTerminalReleased(det, relErr) {
		if fresh, gErr := e.Leases.GetDetailed(ctx, cur.LeaseID); gErr == nil && fresh.LeaseID == cur.LeaseID && fresh.FencingToken == cur.FencingToken {
			cur.Version = fresh.Version
		}
		_, _ = e.Leases.ReleaseDetailedWithResult(ctx, cur, true, "warm_idle_settled", proof, "reclaim-settled")
	}
}

func (e *Music3Executor) Execute(ctx context.Context, srv *Server, rec TaskRecord) (route string, gpuUsed int, result map[string]any, err error) {
	poll := e.PollTick
	if poll <= 0 {
		poll = time.Second
	}
	for !e.slotMu.TryLock() {
		if e.StopGate != nil && e.StopGate.IsStopped(ctx) {
			return "local_5090_2gpu", 2, nil, ErrAppStopped
		}
		select {
		case <-ctx.Done():
			return "local_5090_2gpu", 2, nil, ctx.Err()
		case <-time.After(min(poll, 500*time.Millisecond)):
		}
	}
	defer e.slotMu.Unlock()

	if e.StopGate != nil && e.StopGate.IsStoppedFresh(ctx) {
		return "local_5090_2gpu", 2, nil, ErrAppStopped
	}

	execCtx, cancelExec := context.WithTimeout(context.WithoutCancel(ctx), 25*time.Minute)
	defer cancelExec()

	hd, workerReady := e.probeHealth(execCtx)
	var lease SchedulerLeaseDetail
	hasLease := false
	if e.Leases != nil && e.Leases.Configured() {
		slots := 2
		var preIdent *RuntimeIdentity
		if workerReady && hd != nil && hd.RuntimeIdentity.PodUID != "" {
			slots = 0
			preIdent = &hd.RuntimeIdentity
		}
		acq, lErr := e.Leases.AcquireDetailed(execCtx, rec.TaskID, slots, preIdent)
		if lErr != nil {
			if errors.Is(lErr, ErrAppStopped) || strings.Contains(lErr.Error(), "APP_STOPPED") {
				if e.StopGate != nil {
					e.StopGate.MarkStopped()
				}
				return "local_5090_2gpu", 2, nil, ErrAppStopped
			}
			bridgeURL := strings.TrimRight(strings.TrimSpace(srv.ChengduBridgeURL), "/")
			if bridgeURL != "" {
				res, bErr := srv.invokeMusic3ChengduBridge(ctx, bridgeURL, rec)
				return "chengdu_bridge", 0, res, bErr
			}
			return "local_5090_2gpu", 2, nil, lErr
		}
		lease = acq
		hasLease = true
	}

	var leaseMu sync.Mutex
	hbCtx, stopHB := context.WithCancel(execCtx)
	hbDone := make(chan struct{})
	if hasLease && e.Leases != nil {
		hbTick := e.HeartbeatTick
		if hbTick <= 0 {
			hbTick = 20 * time.Second
		}
		go func() {
			defer close(hbDone)
			t := time.NewTicker(hbTick)
			defer t.Stop()
			for {
				select {
				case <-hbCtx.Done():
					return
				case <-t.C:
					leaseMu.Lock()
					if upd, hErr := e.Leases.Heartbeat(execCtx, lease); hErr == nil && upd.LeaseID != "" {
						lease = upd
					}
					leaseMu.Unlock()
				}
			}
		}()
	} else {
		close(hbDone)
	}

	settled := false
	defer func() {
		stopHB()
		<-hbDone
		if hasLease && e.Leases != nil {
			leaseMu.Lock()
			cur := lease
			leaseMu.Unlock()

			reclaimProof, guardSettled := e.reclaimWorkerGuard(execCtx, cur)
			if guardSettled {
				settled = true
			}
			// sgl-omni holds static 2-GPU weights until Deployment scales to 0; always reclaim to zero before/with lease settlement.
			runtimeSettled := e.reclaimRuntimeToZero(execCtx, cur.LeaseID)
			if runtimeSettled {
				settled = true
			}
			relMode := "container_exited"
			if cur.PodUID == "" && !runtimeSettled {
				relMode = "abort_unstarted"
			} else if !runtimeSettled && reclaimProof != nil {
				relMode = "warm_idle_settled"
			}
			var relProof map[string]any
			if relMode != "container_exited" {
				relProof = reclaimProof
			}
			if fresh, gErr := e.Leases.GetDetailed(execCtx, cur.LeaseID); gErr == nil && fresh.LeaseID == cur.LeaseID && fresh.FencingToken == cur.FencingToken {
				cur.Version = fresh.Version
			}
			relDet, relErr := e.Leases.ReleaseDetailedWithResult(execCtx, cur, settled, relMode, relProof, "")
			if !isLeaseTerminalReleased(relDet, relErr) {
				e.settleLeaseAfterRuntimeReclaim(execCtx, cur, runtimeSettled, reclaimProof)
			}
		}
	}()

	// Install lease cleanup before persisting the running state. A failed
	// write must never reach worker warm-up or inference.
	if srv.Store != nil {
		rec.Status = "running"
		rec.Result = map[string]any{
			"lease_id":      lease.LeaseID,
			"fencing_token": lease.FencingToken,
		}
		rec.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
		writeCtx, cancelWrite := context.WithTimeout(execCtx, 5*time.Second)
		writeErr := srv.Store.Update(writeCtx, rec)
		cancelWrite()
		if writeErr != nil {
			return "local_5090_2gpu", 2, nil, errTaskWrite
		}
	}

	bindLease := func(ident RuntimeIdentity) error {
		leaseMu.Lock()
		defer leaseMu.Unlock()
		bound, bErr := e.Leases.BindTarget(execCtx, lease, ident)
		if bErr != nil && strings.Contains(bErr.Error(), "LEASE_VERSION_CONFLICT") {
			if fresh, readErr := e.Leases.GetDetailed(execCtx, lease.LeaseID); readErr == nil && fresh.Granted() && fresh.LeaseID == lease.LeaseID && fresh.FencingToken == lease.FencingToken {
				lease.Version = fresh.Version
				bound, bErr = e.Leases.BindTarget(execCtx, lease, ident)
			}
		}
		if bErr == nil {
			lease = bound
		}
		return bErr
	}

	var earlyBound bool
	var boundIdent RuntimeIdentity

	if !workerReady {
		if e.StopGate != nil && e.StopGate.IsStoppedFresh(execCtx) {
			return "local_5090_2gpu", 2, nil, ErrAppStopped
		}
		if e.Runtime != nil && lease.LeaseID != "" {
			warmBody, _ := json.Marshal(map[string]any{"leaseId": lease.LeaseID})
			st, resp, wErr := e.Runtime.Forward(execCtx, http.MethodPost, "warm", warmBody)
			if wErr != nil || st >= 400 {
				msg := string(resp)
				if wErr != nil {
					msg = wErr.Error()
				}
				if st == http.StatusConflict && strings.Contains(msg, "APP_STOPPED") {
					if e.StopGate != nil {
						e.StopGate.MarkStopped()
					}
					return "local_5090_2gpu", 2, nil, ErrAppStopped
				}
				settled = true
				return "local_5090_2gpu", 2, nil, fmt.Errorf("RUNTIME_WARM_FAILED: %s", msg)
			}
		}
		waitDur := e.StartupWait
		if waitDur <= 0 {
			waitDur = 420 * time.Second
		}
		deadline := time.Now().Add(waitDur)
		for !workerReady {
			if time.Now().After(deadline) {
				return "local_5090_2gpu", 2, nil, errors.New("RUNTIME_NOT_READY: music-minimax-music3 worker startup timed out")
			}
			select {
			case <-time.After(poll):
			case <-execCtx.Done():
				return "local_5090_2gpu", 2, nil, execCtx.Err()
			}
			hd, workerReady = e.probeHealth(execCtx)
			// Bind :5056 target immediately on warming 503 identity evidence so 2-GPU SGLang weight load (>60s)
			// never trips Station Runtime's 60s UnboundBindDeadline.
			if !earlyBound && hasLease && e.Leases != nil && hd != nil && validWarmingIdentity(hd.RuntimeIdentity) {
				if bErr := bindLease(hd.RuntimeIdentity); bErr != nil {
					return "local_5090_2gpu", 2, nil, fmt.Errorf("LEASE_BIND_FAILED: %w", bErr)
				}
				earlyBound = true
				boundIdent = hd.RuntimeIdentity
			}
		}
	}

	if hasLease && e.Leases != nil && hd != nil && validWarmingIdentity(hd.RuntimeIdentity) {
		if !earlyBound {
			if bErr := bindLease(hd.RuntimeIdentity); bErr != nil {
				return "local_5090_2gpu", 2, nil, fmt.Errorf("LEASE_BIND_FAILED: %w", bErr)
			}
		} else if !sameBoundIdentity(boundIdent, hd.RuntimeIdentity) {
			return "local_5090_2gpu", 2, nil, errors.New("LEASE_BIND_FAILED: worker runtime_identity changed during cold start")
		}
	}

	leaseMu.Lock()
	curLease := lease
	leaseMu.Unlock()

	baseURL := strings.TrimRight(strings.TrimSpace(e.EngineURL), "/")
	if baseURL == "" {
		baseURL = strings.TrimRight(strings.TrimSpace(srv.LocalEngineURL), "/")
	}
	if baseURL == "" {
		return "local_5090_2gpu", 2, nil, errors.New("MUSIC3_ENGINE_URL_NOT_CONFIGURED")
	}

	res, wavBytes, iErr := srv.invokeMusic3Raw(execCtx, baseURL, rec.Params, curLease.GrantHeaders(), e.InferenceClient)
	if iErr != nil {
		return "local_5090_2gpu", 2, nil, iErr
	}
	if curLease.LeaseID != "" {
		res["lease_id"] = curLease.LeaseID
		res["fencing_token"] = curLease.FencingToken
	}
	if err := publishWAV(rec, res, wavBytes); err != nil {
		return "local_5090_2gpu", 2, nil, err
	}
	return "local_5090_2gpu", 2, res, nil
}

func firstNonEmptyStr(vals ...string) string {
	for _, v := range vals {
		if strings.TrimSpace(v) != "" {
			return strings.TrimSpace(v)
		}
	}
	return ""
}
