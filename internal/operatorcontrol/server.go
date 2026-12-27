// Package operatorcontrol implements the shared lightweight CPU-only control plane
// for VerdantFlare Music Operator Apps, preserving special execution semantics:
//   - music-minimax-music3 (music3.generate): 2-card GPU lease (gpuCount=2, 29696 MiB) + Chengdu cross-cluster bridge
//   - music-uvr5 (uvr5.separate): resident-gpu (1 replica occupying 1 GPU card, manual scale 0/1 supported)
//   - music-rvc (rvc.convert): resident-cpu (gpuCount=0, 0 GPU lease calls, Runtime operator-engine status/logs/scale)
//   - music-ace-step (acestep.generate) & music-yue2 (yue2.generate): single-pod on-demand 1-GPU
package operatorcontrol

import (
	"bytes"
	"context"
	"crypto/sha256"
	_ "embed"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net/http"
	"os"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

//go:embed dashboard.html
var embeddedDashboardHTML string

const maxLogBytes = 64 << 10
const maxEventsCount = 50

const (
	ModeOnDemandGPU = "on-demand-gpu"
	ModeResidentGPU = "resident-gpu"
	ModeResidentCPU = "resident-cpu"
)

var (
	reBearer    = regexp.MustCompile(`(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+`)
	reSecretKV  = regexp.MustCompile(`(?i)((?:token|password|passwd|secret|cookie|set-cookie|api[_-]?key)\s*[:=]\s*)([^\s,;'"&]+)`)
	reSignedURL = regexp.MustCompile(`(?i)([?&](?:X-Amz-Signature|X-Amz-Credential|Signature|sig|token|access_token)=)[^&\s'"]+`)
)

func SanitizeAndCapLogs(raw string) string {
	s := reBearer.ReplaceAllString(raw, "${1}[REDACTED]")
	s = reSecretKV.ReplaceAllString(s, "${1}[REDACTED]")
	s = reSignedURL.ReplaceAllString(s, "${1}[REDACTED]")
	b := []byte(s)
	if len(b) > maxLogBytes {
		b = b[len(b)-maxLogBytes:]
	}
	return string(b)
}

type ToolSpec struct {
	Name           string
	Description    string
	InputSchema    map[string]any
	RequiredFields []string
}

type OperatorSpec struct {
	AppID           string
	AppVersion      string
	ServiceName     string
	DisplayName     string
	Subtitle        string
	ExecutionMode   string // ModeOnDemandGPU, ModeResidentGPU, ModeResidentCPU
	GPUCount        int    // 2 for music3, 1 for uvr5/acestep/yue2, 0 for rvc
	PeakBudgetMiB   int
	PriorityClass   string
	DefaultReplicas int // 1 for uvr5 & rvc, 0 for music3/acestep/yue2
	Tool            ToolSpec
	Tools           []ToolSpec
}

func (s OperatorSpec) EffectiveServiceName() string {
	if strings.TrimSpace(s.ServiceName) != "" {
		return strings.TrimSpace(s.ServiceName)
	}
	return strings.TrimSpace(s.AppID) + "-control"
}

func (s OperatorSpec) EffectiveTools() []ToolSpec {
	if len(s.Tools) > 0 {
		return s.Tools
	}
	if strings.TrimSpace(s.Tool.Name) != "" {
		return []ToolSpec{s.Tool}
	}
	return nil
}

type TaskRecord struct {
	TaskID         string         `json:"taskId"`
	AppID          string         `json:"appId"`
	Source         string         `json:"source"`
	UserID         string         `json:"userId"`
	OrganizationID string         `json:"organizationId"`
	ProjectID      string         `json:"projectId"`
	IdempotencyKey string         `json:"idempotencyKey,omitempty"`
	ParamsDigest   string         `json:"paramsDigest,omitempty"`
	Status         string         `json:"status"`
	ExecutionRoute string         `json:"executionRoute,omitempty"`
	GPUCount       int            `json:"gpuCount"`
	Params         map[string]any `json:"params,omitempty"`
	Result         map[string]any `json:"result,omitempty"`
	CreatedAt      string         `json:"createdAt"`
	UpdatedAt      string         `json:"updatedAt"`
}

type RuntimeForwarder interface {
	Forward(ctx context.Context, method, subPath string, body []byte) (int, []byte, error)
}

type LeaseAcquireRequest struct {
	AppID            string `json:"holder_app_id"`
	TaskID           string `json:"task_id"`
	GPUCount         int    `json:"card_count"`
	K8sSlotsRequired int    `json:"k8s_slots_required"`
	PeakBudgetMiB    int    `json:"peak_budget_mib"`
	PriorityClass    string `json:"priority_class"`
}

type LeaseGrant struct {
	LeaseID      string `json:"lease_id"`
	GPUCount     int    `json:"card_count"`
	FencingToken int64  `json:"fencing_token"`
}

type LeaseClient interface {
	Acquire(ctx context.Context, req LeaseAcquireRequest) (LeaseGrant, error)
	Release(ctx context.Context, leaseID string) error
}

type Server struct {
	Spec                OperatorSpec
	AppVersion          string
	StudioToken         string
	Store               TaskStore
	Runtime             RuntimeForwarder
	Leases              LeaseClient
	IsStopped           func(ctx context.Context) bool
	LocalEngineURL      string
	ChengduBridgeURL    string
	PreferChengduBridge bool
	HTTPClient          *http.Client
	Music3Exec          *Music3Executor

	mu    sync.Mutex
	seq   int
	tasks []TaskRecord
}

func Music3Spec() OperatorSpec {
	return OperatorSpec{
		AppID:           "music-minimax-music3",
		AppVersion:      "0.2.12",
		DisplayName:     "MiniMax Music 3",
		Subtitle:        "双物理卡全曲原创生成算子应用，支持双卡算力调度与成都跨集群受控桥接。",
		ExecutionMode:   ModeOnDemandGPU,
		GPUCount:        2,
		PeakBudgetMiB:   29696,
		PriorityClass:   "exclusive_batch",
		DefaultReplicas: 0,
		Tool: ToolSpec{
			Name:           "music3.generate",
			Description:    "Generate a full-length song via MiniMax Music 3 (2-card GPU lease or Chengdu cross-cluster bridge).",
			RequiredFields: []string{"project_id", "lyrics", "instructions"},
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"project_id":            map[string]any{"type": "string"},
					"lyrics":                map[string]any{"type": "string"},
					"instructions":          map[string]any{"type": "string"},
					"candidate_number":      map[string]any{"type": "integer"},
					"seed":                  map[string]any{"type": "integer"},
					"max_duration_seconds":  map[string]any{"type": "number"},
					"prefer_chengdu_bridge": map[string]any{"type": "boolean"},
					"request_id":            map[string]any{"type": "string"},
				},
				"required": []string{"project_id", "lyrics", "instructions"},
			},
		},
	}
}

func AceStepSpec() OperatorSpec {
	return OperatorSpec{
		AppID:           "music-ace-step",
		AppVersion:      "0.2.8",
		DisplayName:     "Music ACE-Step 1.5",
		Subtitle:        "条件音频局部区间重绘与对唱伴奏生成算子应用。",
		ExecutionMode:   ModeOnDemandGPU,
		GPUCount:        1,
		PeakBudgetMiB:   12288,
		PriorityClass:   "shared_slice",
		DefaultReplicas: 0,
		Tool: ToolSpec{
			Name:           "acestep.generate",
			Description:    "Run conditioned audio repaint or duet layer generation via ACE-Step 1.5.",
			RequiredFields: []string{"project_id", "instructions"},
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"project_id":        map[string]any{"type": "string"},
					"mode":              map[string]any{"type": "string"},
					"audio_asset_id":    map[string]any{"type": "string", "pattern": fixedAudioPattern},
					"plan_asset_id":     map[string]any{"type": "string"},
					"start_seconds":     map[string]any{"type": "number"},
					"end_seconds":       map[string]any{"type": "number"},
					"instructions":      map[string]any{"type": "string"},
					"lyrics":            map[string]any{"type": "string"},
					"vocal_language":    map[string]any{"type": "string"},
					"preservation_mode": map[string]any{"type": "string"},
					"edit_strength":     map[string]any{"type": "number"},
					"crossfade_seconds": map[string]any{"type": "number"},
					"seed":              map[string]any{"type": "integer"},
					"request_id":        map[string]any{"type": "string"},
				},
				"required": []string{"project_id", "instructions"},
			},
		},
	}
}

func UVR5Spec() OperatorSpec {
	return OperatorSpec{
		AppID:           "music-uvr5",
		AppVersion:      "0.2.8",
		DisplayName:     "Music UVR5 RoFormer",
		Subtitle:        "伴奏与干声高保真分轨算子应用（常驻 1 副本占 1 卡，支持手动伸缩）。",
		ExecutionMode:   ModeResidentGPU,
		GPUCount:        1,
		PeakBudgetMiB:   6144,
		PriorityClass:   "shared_slice",
		DefaultReplicas: 1,
		Tool: ToolSpec{
			Name:           "uvr5.separate",
			Description:    "Separate audio artifact into instrumental and dry vocal stems via resident UVR5 MelBand RoFormer.",
			RequiredFields: []string{"project_id", "audio_asset_id"},
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"project_id":     map[string]any{"type": "string"},
					"audio_asset_id": map[string]any{"type": "string", "pattern": fixedAudioPattern},
					"request_id":     map[string]any{"type": "string"},
				},
				"required": []string{"project_id", "audio_asset_id"},
			},
		},
	}
}

func RVCSpec() OperatorSpec {
	return OperatorSpec{
		AppID:           "music-rvc",
		AppVersion:      "0.2.13",
		DisplayName:     "Music RVC v2",
		Subtitle:        "干声音色转换与声学训练集预处理算子应用（CPU 常驻，零 GPU 租约开销）。",
		ExecutionMode:   ModeResidentCPU,
		GPUCount:        0,
		PeakBudgetMiB:   0,
		PriorityClass:   "cpu_resident",
		DefaultReplicas: 1,
		Tool: ToolSpec{
			Name:           "rvc.convert",
			Description:    "Convert dry vocal timbre or prepare/train RVC voice models on CPU-resident RVC service (0 GPU lease).",
			RequiredFields: []string{"project_id"},
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"project_id":      map[string]any{"type": "string"},
					"action":          map[string]any{"type": "string", "enum": []string{"convert", "train", "prepare"}},
					"audio_asset_id":  map[string]any{"type": "string", "pattern": fixedAudioPattern},
					"audio_asset_ids": map[string]any{"type": "array", "items": map[string]any{"type": "string", "pattern": fixedAudioPattern}},
					"model_id":        map[string]any{"type": "string"},
					"pitch_shift":     map[string]any{"type": "integer"},
					"f0_method":       map[string]any{"type": "string"},
					"index_rate":      map[string]any{"type": "number"},
					"filter_radius":   map[string]any{"type": "integer"},
					"rms_mix_rate":    map[string]any{"type": "number"},
					"protect":         map[string]any{"type": "number"},
					"epochs":          map[string]any{"type": "integer"},
					"batch_size":      map[string]any{"type": "integer"},
					"request_id":      map[string]any{"type": "string"},
				},
				"required": []string{"project_id"},
			},
		},
	}
}

func YuE2Spec() OperatorSpec {
	return OperatorSpec{
		AppID:           "music-yue2",
		AppVersion:      "0.2.8",
		DisplayName:     "Music YuE2",
		Subtitle:        "总谱条件化翻唱编曲与导唱扒谱算子应用。",
		ExecutionMode:   ModeOnDemandGPU,
		GPUCount:        1,
		PeakBudgetMiB:   15360,
		PriorityClass:   "shared_slice",
		DefaultReplicas: 0,
		Tool: ToolSpec{
			Name:           "yue2.generate",
			Description:    "Generate score-conditioned cover arrangement via YuE2-3B + YuE2-Vae.",
			RequiredFields: []string{"project_id", "score_asset_id", "lyrics", "instructions"},
			InputSchema: map[string]any{
				"type": "object",
				"properties": map[string]any{
					"project_id":            map[string]any{"type": "string"},
					"score_asset_id":        map[string]any{"type": "string"},
					"lyrics":                map[string]any{"type": "string"},
					"instructions":          map[string]any{"type": "string"},
					"vocal_language":        map[string]any{"type": "string"},
					"cot":                   map[string]any{"type": "string"},
					"voice_prefix_asset_id": map[string]any{"type": "string", "pattern": fixedAudioPattern},
					"max_duration_seconds":  map[string]any{"type": "number"},
					"seed":                  map[string]any{"type": "integer"},
					"request_id":            map[string]any{"type": "string"},
				},
				"required": []string{"project_id", "score_asset_id", "lyrics", "instructions"},
			},
		},
	}
}

func NewServer(spec OperatorSpec) *Server {
	return &Server{
		Spec:                spec,
		ChengduBridgeURL:    strings.TrimSpace(os.Getenv("MUSIC3_CHENGDU_BRIDGE_URL")),
		PreferChengduBridge: strings.EqualFold(strings.TrimSpace(os.Getenv("MUSIC3_CHENGDU_BRIDGE_ENABLED")), "true"),
		HTTPClient:          &http.Client{Timeout: 60 * time.Second},
	}
}

func (s *Server) EffectiveAppVersion() string {
	if v := strings.TrimSpace(s.AppVersion); v != "" {
		return v
	}
	if v := strings.TrimSpace(os.Getenv("VF_APP_VERSION")); v != "" {
		return v
	}
	if v := strings.TrimSpace(s.Spec.AppVersion); v != "" {
		return v
	}
	return "0.2.1"
}

func (s *Server) InitStoreFromEnv(ctx context.Context) error {
	if s.Store != nil {
		return nil
	}
	pgStore, configured, err := OpenPostgresTaskStoreFromEnv(ctx, s.Spec.AppID, os.Getenv)
	if err != nil {
		return err
	}
	if configured && pgStore != nil {
		s.Store = pgStore
	}
	return nil
}

func (s *Server) Close() {
	if s != nil && s.Store != nil {
		s.Store.Close()
	}
}

func contextPlaceholder() context.Context { return context.Background() }
func withShortTimeout(d time.Duration) (context.Context, context.CancelFunc) {
	return context.WithTimeout(context.Background(), d)
}

func (s *Server) renderDashboardHTML() string {
	leaseSummary := "按需申请 1 卡"
	resSummary := "空闲自动释放显存"
	modeSummary := "按需冷启"
	switch s.Spec.ExecutionMode {
	case ModeResidentCPU:
		leaseSummary = "纯 CPU 运行 (0 GPU 租约)"
		resSummary = "不占用 GPU 显存账本"
		modeSummary = "CPU 常驻 (1 副本)"
	case ModeResidentGPU:
		leaseSummary = "常驻 1 卡租约"
		resSummary = "默认保持 1 副本热态在线"
		modeSummary = "GPU 常驻 (支持手动缩零)"
	default:
		if s.Spec.GPUCount == 2 {
			leaseSummary = "双物理卡 (2 GPU)"
			resSummary = "支持本机双卡与成都跨集群桥接"
		}
	}
	normalized := strings.ReplaceAll(embeddedDashboardHTML, "\r\n", "\n")
	return strings.NewReplacer(
		"{{TITLE}}", s.Spec.DisplayName,
		"{{SUBTITLE}}", s.Spec.Subtitle,
		"{{APP_ID}}", s.Spec.AppID,
		"{{LEASE_SUMMARY}}", leaseSummary,
		"{{RESIDENCY_SUMMARY}}", resSummary,
		"{{MODE_SUMMARY}}", modeSummary,
	).Replace(normalized)
}

func (s *Server) music3LocalOnly() bool {
	if strings.TrimSpace(s.ChengduBridgeURL) != "" {
		return false
	}
	engine := strings.TrimRight(strings.TrimSpace(s.LocalEngineURL), "/")
	if s.Music3Exec != nil {
		if url := strings.TrimRight(strings.TrimSpace(s.Music3Exec.EngineURL), "/"); url != "" {
			engine = url
		}
	}
	return engine == "http://music-minimax-music3:8000" || engine == "http://music-minimax-music3.verdantflare-app.svc.cluster.local:8000"
}

func (s *Server) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if r.Method == http.MethodGet && r.URL.Path == "/healthz" {
		health := map[string]any{
			"status":          "ok",
			"appId":           s.Spec.AppID,
			"version":         s.EffectiveAppVersion(),
			"executionMode":   s.Spec.ExecutionMode,
			"gpuCount":        s.Spec.GPUCount,
			"defaultReplicas": s.Spec.DefaultReplicas,
		}
		if s.Spec.AppID == "music-minimax-music3" {
			health["localOnly"] = s.music3LocalOnly()
		}
		writeJSON(w, http.StatusOK, health)
		return
	}
	if r.URL.Path == StudioDeclarationPath || r.URL.Path == StudioAssetIndexPath || strings.HasPrefix(r.URL.Path, StudioAssetPathPrefix) {
		s.handleStudio(w, r)
		return
	}
	if r.Method == http.MethodGet && (r.URL.Path == "/" || r.URL.Path == "/dashboard") {
		html := s.renderDashboardHTML()
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		w.WriteHeader(http.StatusOK)
		_, _ = io.WriteString(w, html)
		return
	}
	if r.URL.Path == "/mcp" && r.Method == http.MethodPost {
		s.handleMCP(w, r)
		return
	}
	if strings.HasPrefix(r.URL.Path, "/api/v1/engine/") {
		s.handleEngine(w, r)
		return
	}
	if r.URL.Path == "/api/v1/tasks" || strings.HasPrefix(r.URL.Path, "/api/v1/tasks/") {
		s.handleTasks(w, r)
		return
	}
	writeErr(w, http.StatusNotFound, "NOT_FOUND", "route not found")
}

func (s *Server) handleEngine(w http.ResponseWriter, r *http.Request) {
	if strings.TrimSpace(r.Header.Get("X-User-Id")) == "" || strings.TrimSpace(r.Header.Get("X-Organization-Id")) == "" {
		writeErr(w, http.StatusUnauthorized, "UNAUTHENTICATED", "missing identity headers")
		return
	}
	sub := strings.TrimPrefix(r.URL.Path, "/api/v1/engine/")
	querySub := sub
	if strings.HasPrefix(sub, "logs/") {
		container := strings.TrimPrefix(sub, "logs/")
		sub = "logs"
		querySub = "logs?container=" + container
	} else if r.URL.RawQuery != "" {
		querySub = sub + "?" + r.URL.RawQuery
	}
	if r.Method != http.MethodGet {
		if !strings.EqualFold(strings.TrimSpace(r.Header.Get("X-App-Manage")), "true") && !s.hasValidStudioBearer(r) {
			writeErr(w, http.StatusForbidden, "PERMISSION_DENIED", "app:manage required")
			return
		}
		if sub != "reclaim" && !strings.HasPrefix(sub, "jobs/") && s.IsStopped != nil && s.IsStopped(r.Context()) {
			writeErr(w, http.StatusConflict, "APP_STOPPED", "application is stopped")
			return
		}
	}
	if s.Runtime == nil {
		writeErr(w, http.StatusServiceUnavailable, "RUNTIME_UNAVAILABLE", "runtime proxy not configured")
		return
	}
	var body []byte
	if r.Body != nil {
		body, _ = io.ReadAll(io.LimitReader(r.Body, 64<<10))
	}
	// Crucial RVC vs GPU constraint:
	// - RVC (GPUCount == 0, ModeResidentCPU) NEVER requests a :5056 GPU lease on warm/start!
	// - GPU operators (GPUCount == 1 or 2, including UVR5 manual start & Music3 2-GPU warm) acquire GPUCount cards first.
	if r.Method == http.MethodPost && sub == "warm" {
		if s.Spec.GPUCount > 0 && s.Leases != nil {
			grant, err := s.Leases.Acquire(r.Context(), LeaseAcquireRequest{
				AppID:            s.Spec.AppID,
				TaskID:           "warm-" + s.Spec.AppID,
				GPUCount:         s.Spec.GPUCount,
				K8sSlotsRequired: s.Spec.GPUCount,
				PeakBudgetMiB:    s.Spec.PeakBudgetMiB,
				PriorityClass:    s.Spec.PriorityClass,
			})
			if err != nil {
				writeErr(w, http.StatusConflict, "LEASE_REQUIRED", err.Error())
				return
			}
			body, _ = json.Marshal(map[string]any{
				"leaseId":       grant.LeaseID,
				"gpuCount":      grant.GPUCount,
				"executionMode": s.Spec.ExecutionMode,
			})
		} else if s.Spec.GPUCount == 0 {
			body, _ = json.Marshal(map[string]any{
				"gpuCount":      0,
				"cpuResident":   true,
				"executionMode": s.Spec.ExecutionMode,
			})
		}
	}
	status, resp, err := s.Runtime.Forward(r.Context(), r.Method, querySub, body)
	if err != nil {
		writeErr(w, http.StatusBadGateway, "RUNTIME_UNAVAILABLE", err.Error())
		return
	}
	if r.Method == http.MethodGet && sub == "logs" {
		var doc map[string]any
		if json.Unmarshal(resp, &doc) == nil {
			if logs, ok := doc["logs"].(string); ok {
				doc["logs"] = SanitizeAndCapLogs(logs)
				resp, _ = json.Marshal(doc)
			}
		}
	} else if r.Method == http.MethodGet && sub == "events" {
		var doc map[string]any
		if json.Unmarshal(resp, &doc) == nil {
			if items, ok := doc["items"].([]any); ok && len(items) > maxEventsCount {
				doc["items"] = items[:maxEventsCount]
				resp, _ = json.Marshal(doc)
			}
		}
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_, _ = w.Write(resp)
}

func (s *Server) handleTasks(w http.ResponseWriter, r *http.Request) {
	userID := strings.TrimSpace(r.Header.Get("X-User-Id"))
	orgID := strings.TrimSpace(r.Header.Get("X-Organization-Id"))
	projectID := strings.TrimSpace(r.Header.Get("X-Project-Id"))
	if userID == "" || orgID == "" {
		writeErr(w, http.StatusUnauthorized, "UNAUTHENTICATED", "missing identity headers")
		return
	}
	if r.URL.Path == "/api/v1/tasks" && r.Method == http.MethodGet {
		items, err := s.listTasks(r.Context(), orgID, projectID)
		if err != nil {
			writeErr(w, http.StatusInternalServerError, "INTERNAL_ERROR", err.Error())
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"items": items})
		return
	}
	if r.URL.Path == "/api/v1/tasks" && r.Method == http.MethodPost {
		var req struct {
			ProjectID      string         `json:"projectId"`
			IdempotencyKey string         `json:"idempotencyKey"`
			Params         map[string]any `json:"params"`
		}
		raw, err := io.ReadAll(io.LimitReader(r.Body, (64<<10)+1))
		var fields map[string]json.RawMessage
		if err != nil || len(raw) > 64<<10 || json.Unmarshal(raw, &fields) != nil || fields == nil || json.Unmarshal(raw, &req) != nil {
			writeErr(w, http.StatusBadRequest, "INVALID_ARGUMENT", "invalid task payload")
			return
		}
		field := removedBudgetField(fields)
		if key := removedBudgetField(req.Params); field == "" && key != "" {
			field = "params." + key
		}
		if field != "" {
			const code = "unsupported_parameter"
			writeJSON(w, http.StatusBadRequest, map[string]any{"code": code, "errorCode": code, "field": field, "message": "Remove this field and query music.budget."})
			return
		}
		if s.IsStopped != nil && s.IsStopped(r.Context()) {
			writeErr(w, http.StatusConflict, "APP_STOPPED", "application is stopped")
			return
		}
		if projectID == "" {
			projectID = strings.TrimSpace(req.ProjectID)
		}
		rec, replayed, err := s.submitTask(r.Context(), "ui", userID, orgID, projectID, strings.TrimSpace(req.IdempotencyKey), req.Params)
		if err != nil {
			if errors.Is(err, errTaskWrite) {
				writeJSON(w, http.StatusInternalServerError, map[string]any{"code": "INTERNAL_ERROR", "errorCode": "INTERNAL_ERROR", "message": err.Error(), "taskId": rec.TaskID})
				return
			}
			if errors.Is(err, ErrAppStopped) || strings.Contains(err.Error(), "APP_STOPPED") {
				writeErr(w, http.StatusConflict, "APP_STOPPED", "application is stopped")
				return
			}
			writeErr(w, http.StatusConflict, "IDEMPOTENCY_CONFLICT", err.Error())
			return
		}
		code := http.StatusCreated
		if replayed {
			code = http.StatusOK
		}
		writeJSON(w, code, rec)
		return
	}
	if strings.HasPrefix(r.URL.Path, "/api/v1/tasks/") && r.Method == http.MethodGet {
		taskID := strings.TrimPrefix(r.URL.Path, "/api/v1/tasks/")
		rec, ok, err := s.getTask(r.Context(), orgID, taskID)
		if err != nil {
			writeErr(w, http.StatusInternalServerError, "INTERNAL_ERROR", err.Error())
			return
		}
		if !ok {
			writeErr(w, http.StatusNotFound, "NOT_FOUND", "task not found")
			return
		}
		writeJSON(w, http.StatusOK, rec)
		return
	}
	writeErr(w, http.StatusMethodNotAllowed, "METHOD_NOT_ALLOWED", "method not allowed")
}

func (s *Server) handleMCP(w http.ResponseWriter, r *http.Request) {
	var rpc struct {
		JSONRPC string          `json:"jsonrpc"`
		ID      any             `json:"id"`
		Method  string          `json:"method"`
		Params  json.RawMessage `json:"params"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 256<<10)).Decode(&rpc); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]any{"jsonrpc": "2.0", "id": nil, "error": map[string]any{"code": -32700, "message": "invalid json"}})
		return
	}
	switch rpc.Method {
	case "initialize":
		writeJSON(w, http.StatusOK, map[string]any{
			"jsonrpc": "2.0",
			"id":      rpc.ID,
			"result": map[string]any{
				"protocolVersion": "2024-11-05",
				"capabilities":    map[string]any{"tools": map[string]any{}},
				"serverInfo":      map[string]any{"name": s.Spec.EffectiveServiceName(), "version": s.EffectiveAppVersion()},
			},
		})
	case "tools/list":
		tools := []map[string]any{}
		for _, t := range s.Spec.EffectiveTools() {
			tools = append(tools, map[string]any{"name": t.Name, "description": t.Description, "inputSchema": t.InputSchema})
		}
		writeJSON(w, http.StatusOK, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "result": map[string]any{"tools": tools}})
	case "tools/call":
		userID := strings.TrimSpace(r.Header.Get("X-User-Id"))
		orgID := strings.TrimSpace(r.Header.Get("X-Organization-Id"))
		if userID == "" || orgID == "" {
			writeJSON(w, http.StatusForbidden, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32001, "message": "PERMISSION_DENIED"}})
			return
		}
		var call struct {
			Name      string         `json:"name"`
			Arguments map[string]any `json:"arguments"`
		}
		err := json.Unmarshal(rpc.Params, &call)
		if err != nil || s.Spec.Tool.Name == "" || call.Name != s.Spec.Tool.Name {
			writeJSON(w, http.StatusNotFound, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32601, "message": "unknown tool"}})
			return
		}
		if rejectControls(w, rpc.ID, call.Arguments) {
			return
		}
		if s.IsStopped != nil && s.IsStopped(r.Context()) {
			writeJSON(w, http.StatusConflict, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32002, "message": "APP_STOPPED"}})
			return
		}
		if unsupportedMedia(call.Arguments) {
			writeJSON(w, http.StatusBadRequest, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32602, "message": "unsupported_audio_transport"}})
			return
		}
		for _, reqField := range s.Spec.Tool.RequiredFields {
			v, ok := call.Arguments[reqField]
			if !ok || v == nil {
				writeJSON(w, http.StatusBadRequest, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32602, "message": reqField + " is required"}})
				return
			}
			if str, isStr := v.(string); isStr && strings.TrimSpace(str) == "" {
				writeJSON(w, http.StatusBadRequest, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32602, "message": reqField + " is required"}})
				return
			}
		}
		projectID, _ := call.Arguments["project_id"].(string)
		if hdrProj := strings.TrimSpace(r.Header.Get("X-Project-Id")); hdrProj != "" && projectID != "" && hdrProj != projectID {
			writeJSON(w, http.StatusBadRequest, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32602, "message": "project_scope_mismatch"}})
			return
		}
		idemKey, _ := call.Arguments["request_id"].(string)
		if idemKey == "" {
			idemKey, _ = call.Arguments["idempotency_key"].(string)
		}
		params := cloneWithoutKeys(call.Arguments, "request_id", "idempotency_key")
		rec, _, err := s.submitTask(r.Context(), "mcp", userID, orgID, strings.TrimSpace(projectID), strings.TrimSpace(idemKey), params)
		if err != nil {
			if errors.Is(err, errTaskWrite) {
				writeJSON(w, http.StatusInternalServerError, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32603, "message": err.Error(), "data": map[string]any{"task_id": rec.TaskID}}})
				return
			}
			if errors.Is(err, ErrAppStopped) || strings.Contains(err.Error(), "APP_STOPPED") {
				writeJSON(w, http.StatusConflict, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32002, "message": "APP_STOPPED"}})
				return
			}
			if strings.HasPrefix(err.Error(), "EXECUTION_ERROR:") {
				writeJSON(w, http.StatusBadGateway, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32003, "message": err.Error()}})
				return
			}
			writeJSON(w, http.StatusConflict, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32009, "message": "IDEMPOTENCY_CONFLICT"}})
			return
		}
		res := map[string]any{
			"task_id":         rec.TaskID,
			"request_id":      rec.IdempotencyKey,
			"status":          rec.Status,
			"operator_app_id": s.Spec.AppID,
			"tool":            s.Spec.Tool.Name,
			"execution_mode":  s.Spec.ExecutionMode,
			"execution_route": rec.ExecutionRoute,
			"gpu_count":       rec.GPUCount,
			"created_at":      rec.CreatedAt,
		}
		for k, v := range rec.Result {
			res[k] = v
		}
		writeJSON(w, http.StatusOK, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "result": res})
	default:
		writeJSON(w, http.StatusBadRequest, map[string]any{"jsonrpc": "2.0", "id": rpc.ID, "error": map[string]any{"code": -32601, "message": "method not found"}})
	}
}

const fixedAudioPattern = "^vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"

var fixedAudio = regexp.MustCompile(fixedAudioPattern)

func unsupportedMedia(params map[string]any) bool {
	for name, value := range params {
		switch name {
		case "return_wav_base64", "audio_wav_base64", "source_url", "content_ref", "audio_base64", "audio_url":
			return true
		case "voice_prefix_asset_id", "audio_asset_id":
			if value == nil {
				continue
			}
			id, ok := value.(string)
			if !ok || !fixedAudio.MatchString(id) {
				return true
			}
		case "audio_asset_ids":
			ids, ok := value.([]any)
			if !ok || len(ids) == 0 {
				return true
			}
			for _, item := range ids {
				id, ok := item.(string)
				if !ok || !fixedAudio.MatchString(id) {
					return true
				}
			}
		default:
			// Operator arguments are scalar, except for the typed audio list above.
			switch value.(type) {
			case map[string]any, []any:
				return true
			}
		}
	}
	return false
}

var errTaskWrite = errors.New("task result not confirmed; check the original task before retrying")

// Only persist the outcome after execution. Never detach admission or dispatch.
func (s *Server) saveOutcome(ctx context.Context, rec TaskRecord) error {
	writeCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
	defer cancel()
	if err := s.Store.Update(writeCtx, rec); err != nil {
		return errTaskWrite
	}
	return nil
}

func (s *Server) submitTask(ctx context.Context, source, userID, orgID, projectID, idemKey string, params map[string]any) (TaskRecord, bool, error) {
	if unsupportedMedia(params) {
		return TaskRecord{}, false, errors.New("EXECUTION_ERROR:unsupported_audio_transport")
	}
	digest := computeDigest(params)
	buildRecord := func(seq int64) TaskRecord {
		now := time.Now().UTC().Format(time.RFC3339)
		return TaskRecord{
			TaskID:         s.Spec.AppID + "-" + time.Now().UTC().Format("20060102150405") + "-" + string(rune('a'+int(seq%26))),
			AppID:          s.Spec.AppID,
			Source:         source,
			UserID:         userID,
			OrganizationID: orgID,
			ProjectID:      projectID,
			IdempotencyKey: idemKey,
			ParamsDigest:   digest,
			Status:         "queued",
			GPUCount:       s.Spec.GPUCount,
			Params:         params,
			CreatedAt:      now,
			UpdatedAt:      now,
		}
	}

	if s.Store != nil {
		rec, replayed, err := s.Store.CreateOrReplay(ctx, buildRecord, orgID, projectID, idemKey, digest)
		if replayed && rec.UserID != userID {
			return TaskRecord{}, false, ErrIdempotencyConflict
		}
		if err != nil || replayed {
			return rec, replayed, err
		}
		route, gpuUsed, result, execErr := s.executeOperatorTask(ctx, rec)
		rec.ExecutionRoute = route
		rec.GPUCount = gpuUsed
		if execErr != nil {
			rec.Status = "failed"
			rec.Result = map[string]any{"error": execErr.Error()}
		} else if result != nil {
			rec.Status = "succeeded"
			rec.Result = result
		}
		rec.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
		if err := s.saveOutcome(ctx, rec); err != nil || errors.Is(execErr, errTaskWrite) {
			return TaskRecord{TaskID: rec.TaskID}, false, err
		}
		if execErr != nil {
			if errors.Is(execErr, ErrAppStopped) {
				return rec, false, ErrAppStopped
			}
			return rec, false, errors.New("EXECUTION_ERROR:" + execErr.Error())
		}
		return rec, false, nil
	}

	s.mu.Lock()
	if idemKey != "" {
		for _, t := range s.tasks {
			if t.OrganizationID == orgID && t.ProjectID == projectID && t.IdempotencyKey == idemKey {
				if t.UserID != userID || t.ParamsDigest != digest {
					s.mu.Unlock()
					return TaskRecord{}, false, ErrIdempotencyConflict
				}
				s.mu.Unlock()
				return t, true, nil
			}
		}
	}
	s.seq++
	rec := buildRecord(int64(s.seq))
	s.tasks = append(s.tasks, rec)
	idx := len(s.tasks) - 1
	s.mu.Unlock()

	route, gpuUsed, result, execErr := s.executeOperatorTask(ctx, rec)
	s.mu.Lock()
	rec.ExecutionRoute = route
	rec.GPUCount = gpuUsed
	if execErr != nil {
		rec.Status = "failed"
		rec.Result = map[string]any{"error": execErr.Error()}
	} else if result != nil {
		rec.Status = "succeeded"
		rec.Result = result
	}
	rec.UpdatedAt = time.Now().UTC().Format(time.RFC3339)
	s.tasks[idx] = rec
	s.mu.Unlock()
	if execErr != nil {
		if errors.Is(execErr, ErrAppStopped) {
			return rec, false, ErrAppStopped
		}
		return rec, false, errors.New("EXECUTION_ERROR:" + execErr.Error())
	}
	return rec, false, nil
}

func (s *Server) executeOperatorTask(ctx context.Context, rec TaskRecord) (route string, gpuUsed int, result map[string]any, err error) {
	// 1. Music RVC: CPU resident (GPUCount == 0), strictly ZERO :5056 GPU lease calls.
	if s.Spec.ExecutionMode == ModeResidentCPU || s.Spec.GPUCount == 0 {
		return "resident_cpu_0gpu", 0, map[string]any{"resident_cpu": true}, nil
	}

	// 2. MiniMax Music 3: 2-card GPU lease (gpuCount=2) + Chengdu cross-cluster bridge support.
	if s.Spec.AppID == "music-minimax-music3" {
		if s.Music3Exec != nil || s.LocalEngineURL != "" || s.ChengduBridgeURL != "" {
			if err := checkHandoff(rec); err != nil {
				return "", 0, nil, errHandoff
			}
		}
		preferBridge := s.PreferChengduBridge
		if v, ok := rec.Params["prefer_chengdu_bridge"].(bool); ok && v {
			preferBridge = true
		}
		bridgeURL := strings.TrimRight(strings.TrimSpace(s.ChengduBridgeURL), "/")
		if preferBridge && bridgeURL != "" {
			res, bErr := s.invokeMusic3ChengduBridge(ctx, bridgeURL, rec)
			return "chengdu_bridge", 0, res, bErr
		}
		if s.Music3Exec != nil {
			return s.Music3Exec.Execute(ctx, s, rec)
		}
		if s.Leases != nil {
			grant, lErr := s.Leases.Acquire(ctx, LeaseAcquireRequest{
				AppID:            s.Spec.AppID,
				TaskID:           rec.TaskID,
				GPUCount:         2,
				K8sSlotsRequired: 2,
				PeakBudgetMiB:    s.Spec.PeakBudgetMiB,
				PriorityClass:    s.Spec.PriorityClass,
			})
			if lErr != nil {
				// Automatic controlled fallback to Chengdu bridge when local 5090 2-card lease is busy/unavailable
				if bridgeURL != "" {
					res, bErr := s.invokeMusic3ChengduBridge(ctx, bridgeURL, rec)
					return "chengdu_bridge", 0, res, bErr
				}
				return "local_5090_2gpu", 2, nil, lErr
			}
			defer func() { _ = s.Leases.Release(ctx, grant.LeaseID) }()
			if localURL := strings.TrimRight(strings.TrimSpace(s.LocalEngineURL), "/"); localURL != "" {
				res, iErr := s.invokeMusic3Endpoint(ctx, localURL, rec, &grant)
				return "local_5090_2gpu", 2, res, iErr
			}
			return "local_5090_2gpu", 2, map[string]any{"lease_id": grant.LeaseID, "allocated_gpus": grant.GPUCount}, nil
		}
		return "local_5090_2gpu", 2, nil, nil
	}

	// 3. Music UVR5: resident-gpu (1 replica occupying 1 GPU card, does not scale down to 0 per task).
	if s.Spec.ExecutionMode == ModeResidentGPU {
		return "resident_gpu_1card", 1, map[string]any{"resident_gpu": true, "default_replicas": s.Spec.DefaultReplicas}, nil
	}

	// 4. Standard single-pod on-demand 1-GPU (ACE-Step, YuE2).
	if s.Leases != nil {
		grant, lErr := s.Leases.Acquire(ctx, LeaseAcquireRequest{
			AppID:            s.Spec.AppID,
			TaskID:           rec.TaskID,
			GPUCount:         s.Spec.GPUCount,
			K8sSlotsRequired: s.Spec.GPUCount,
			PeakBudgetMiB:    s.Spec.PeakBudgetMiB,
			PriorityClass:    s.Spec.PriorityClass,
		})
		if lErr != nil {
			return "on_demand_gpu", s.Spec.GPUCount, nil, lErr
		}
		defer func() { _ = s.Leases.Release(ctx, grant.LeaseID) }()
		return "on_demand_gpu", s.Spec.GPUCount, map[string]any{"lease_id": grant.LeaseID}, nil
	}
	return "on_demand_gpu", s.Spec.GPUCount, nil, nil
}

func (s *Server) invokeMusic3ChengduBridge(ctx context.Context, bridgeURL string, rec TaskRecord) (map[string]any, error) {
	client := s.HTTPClient
	if client == nil {
		client = &http.Client{Timeout: 20 * time.Minute}
	}
	// Preflight GET /health on Chengdu bridge (music3-chengdu-bridge nginx allows GET /health and POST /v1/audio/speech)
	hReq, err := http.NewRequestWithContext(ctx, http.MethodGet, bridgeURL+"/health", nil)
	if err != nil {
		return nil, err
	}
	hResp, err := client.Do(hReq)
	if err != nil {
		return nil, err
	}
	_ = hResp.Body.Close()
	if hResp.StatusCode != http.StatusOK {
		return nil, errors.New("chengdu_bridge_unhealthy")
	}
	return s.invokeMusic3Endpoint(ctx, bridgeURL, rec, nil)
}

func (s *Server) invokeMusic3Endpoint(ctx context.Context, baseURL string, rec TaskRecord, grant *LeaseGrant) (map[string]any, error) {
	var hdrs map[string]string
	if grant != nil && grant.LeaseID != "" {
		hdrs = map[string]string{
			"X-Vf-Gpu-Lease-Id":      grant.LeaseID,
			"X-Vf-Gpu-Fencing-Token": strconv.FormatInt(grant.FencingToken, 10),
		}
	}
	res, wav, err := s.invokeMusic3Raw(ctx, baseURL, rec.Params, hdrs, s.HTTPClient)
	if err != nil {
		return nil, err
	}
	if err := publishWAV(rec, res, wav); err != nil {
		return nil, err
	}
	return res, nil
}

func (s *Server) invokeMusic3Raw(ctx context.Context, baseURL string, params map[string]any, headers map[string]string, client *http.Client) (map[string]any, []byte, error) {
	if client == nil {
		client = s.HTTPClient
	}
	if client == nil {
		client = &http.Client{Timeout: 20 * time.Minute}
	}
	lyrics, _ := params["lyrics"].(string)
	instructions, _ := params["instructions"].(string)
	seed := 7
	switch v := params["seed"].(type) {
	case float64:
		seed = int(v)
	case int:
		seed = v
	}
	maxDur := 200.0
	if v, ok := params["max_duration_seconds"].(float64); ok && v > 0 {
		maxDur = v
	}
	body, _ := json.Marshal(map[string]any{
		"model":           "MiniMaxAI/MiniMax-Music3",
		"input":           lyrics,
		"instructions":    instructions,
		"seed":            seed,
		"max_new_tokens":  int(math.Ceil(maxDur * 25.0)),
		"response_format": "wav",
		"stream":          false,
	})
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, baseURL+"/v1/audio/speech", bytes.NewReader(body))
	if err != nil {
		return nil, nil, err
	}
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := client.Do(req)
	if err != nil {
		return nil, nil, err
	}
	defer resp.Body.Close()
	wav, err := io.ReadAll(io.LimitReader(resp.Body, (128<<20)+1))
	if err != nil || resp.StatusCode != http.StatusOK || len(wav) == 0 || len(wav) > 128<<20 {
		return nil, nil, errors.New("music3_inference_failed")
	}
	sum := sha256.Sum256(wav)
	return map[string]any{
		"audio_bytes":  len(wav),
		"audio_sha256": hex.EncodeToString(sum[:]),
	}, wav, nil
}

func (s *Server) listTasks(ctx context.Context, orgID, projectID string) ([]TaskRecord, error) {
	if s.Store != nil {
		return s.Store.List(ctx, orgID, projectID)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]TaskRecord, 0)
	for i := len(s.tasks) - 1; i >= 0; i-- {
		t := s.tasks[i]
		if t.OrganizationID != orgID {
			continue
		}
		if projectID != "" && t.ProjectID != projectID {
			continue
		}
		out = append(out, t)
	}
	return out, nil
}

func (s *Server) getTask(ctx context.Context, orgID, taskID string) (TaskRecord, bool, error) {
	if s.Store != nil {
		return s.Store.Get(ctx, orgID, taskID)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, t := range s.tasks {
		if t.OrganizationID == orgID && t.TaskID == taskID {
			return t, true, nil
		}
	}
	return TaskRecord{}, false, nil
}

type HTTPRuntimeForwarder struct {
	BaseURL   string
	AppID     string
	TokenPath string
	Client    *http.Client
}

func NewDefaultRuntimeForwarder(appID string) *HTTPRuntimeForwarder {
	tokenPath := os.Getenv("OPERATOR_ENGINE_TOKEN_PATH")
	if tokenPath == "" {
		tokenPath = "/var/run/secrets/verdantflare/operator-engine/token"
	}
	return &HTTPRuntimeForwarder{
		BaseURL:   os.Getenv("STATION_RUNTIME_URL"),
		AppID:     appID,
		TokenPath: tokenPath,
		Client:    &http.Client{Timeout: 15 * time.Second},
	}
}

func (f *HTTPRuntimeForwarder) Forward(ctx context.Context, method, subPath string, body []byte) (int, []byte, error) {
	rawTok, err := os.ReadFile(f.TokenPath)
	if err != nil {
		return 0, nil, errors.New("projected sa token unavailable")
	}
	url := strings.TrimRight(f.BaseURL, "/") + "/internal/v1/operator-engine/" + f.AppID + "/" + strings.TrimLeft(subPath, "/")
	req, err := http.NewRequestWithContext(ctx, method, url, bytes.NewReader(body))
	if err != nil {
		return 0, nil, err
	}
	req.Header.Set("Authorization", "Bearer "+strings.TrimSpace(string(rawTok)))
	if len(body) > 0 {
		req.Header.Set("Content-Type", "application/json")
	}
	client := f.Client
	if client == nil {
		client = &http.Client{Timeout: 15 * time.Second}
	}
	resp, err := client.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	out, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	return resp.StatusCode, out, err
}

func cloneWithoutKeys(in map[string]any, drop ...string) map[string]any {
	skip := make(map[string]bool, len(drop))
	for _, k := range drop {
		skip[k] = true
	}
	out := make(map[string]any, len(in))
	for k, v := range in {
		if !skip[k] {
			out[k] = v
		}
	}
	return out
}

func computeDigest(params map[string]any) string {
	if len(params) == 0 {
		return "empty"
	}
	b, _ := json.Marshal(params)
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

func writeErr(w http.ResponseWriter, status int, code, msg string) {
	writeJSON(w, status, map[string]any{"code": code, "errorCode": code, "message": msg})
}

func writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}
