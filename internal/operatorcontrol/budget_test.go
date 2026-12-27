package operatorcontrol

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"
)

func TestOperatorBudget(t *testing.T) {
	for _, spec := range []OperatorSpec{Music3Spec(), AceStepSpec(), UVR5Spec(), RVCSpec(), YuE2Spec()} {
		t.Run(spec.AppID, func(t *testing.T) {
			s := NewServer(spec)
			s.IsStopped = func(context.Context) bool { t.Fatal("unexpected execution gate"); return true }
			name := strings.Split(spec.Tool.Name, ".")[0] + ".budget"
			call := func(method, tool, project string, args map[string]any, want int, fragment string) {
				body, _ := json.Marshal(map[string]any{"id": 1, "jsonrpc": "2.0", "method": method, "params": map[string]any{"name": tool, "arguments": args}})
				r := httptest.NewRequest("POST", "/mcp", bytes.NewReader(body))
				r.Header.Set("X-User-Id", "u")
				r.Header.Set("X-Organization-Id", "org")
				r.Header.Set("X-Project-Id", project)
				w := httptest.NewRecorder()
				s.ServeHTTP(w, r)
				if w.Code != want || !strings.Contains(w.Body.String(), fragment) || strings.Contains(w.Body.String(), "private") {
					t.Fatalf("%d %s", w.Code, w.Body.String())
				}
			}
			call("tools/list", "", "p", nil, 200, name)
			args := map[string]any{"project_id": "p"}
			for _, k := range spec.Tool.RequiredFields {
				switch k {
				case "project_id":
				case "input_file_ids":
					args[k] = []string{"private", "second"}
				case "audio_asset_id", "score_asset_id":
					args[k] = "vfa1_01990000-0000-7000-8000-000000000001"
				default:
					args[k] = "private"
				}
			}
			env := map[string]any{"tool": spec.Tool.Name, "arguments": args}
			call("tools/call", name, "p", env, 200, `"points":null`)
			call("tools/call", name, "other", env, 403, "PERMISSION_DENIED")
			args["budget_limit"] = nil
			call("tools/call", name, "p", env, 400, "unsupported_parameter")
			call("tools/call", spec.Tool.Name, "p", args, 400, "unsupported_parameter")
			for _, bad := range []string{name, "external.generate"} {
				env["tool"] = bad
				call("tools/call", name, "p", env, 404, "tool_not_found")
			}
			if len(s.tasks) != 0 {
				t.Fatal("submitted")
			}
		})
	}
}

func TestMusicBudgetMatchesMCP(t *testing.T) {
	data, err := os.ReadFile("../../services/music-mcp-server/tests/operator_budget_cases.json")
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Tool, Source string
		Args         map[string]any `json:"operator_args"`
		Basis        map[string]any
	}
	if err = json.Unmarshal(data, &cases); err != nil {
		t.Fatal(err)
	}
	specs := map[string]OperatorSpec{}
	for _, spec := range []OperatorSpec{Music3Spec(), AceStepSpec(), UVR5Spec(), RVCSpec(), YuE2Spec()} {
		specs[spec.Tool.Name] = spec
	}
	covered := map[string]bool{}
	for _, tc := range cases {
		t.Run(tc.Tool, func(t *testing.T) {
			spec, ok := specs[tc.Tool]
			if !ok {
				t.Fatal(tc.Tool)
			}
			covered[tc.Tool] = true
			s := NewServer(spec)
			s.IsStopped = func(context.Context) bool { t.Fatal("execution gate"); return true }
			body, err := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": map[string]any{
				"name": budgetSpec(spec.Tool).Name, "arguments": map[string]any{"tool": tc.Tool, "arguments": tc.Args}}})
			if err != nil {
				t.Fatal(err)
			}
			req := httptest.NewRequest("POST", "/mcp", bytes.NewReader(body))
			req.Header.Set("X-User-Id", "u")
			req.Header.Set("X-Organization-Id", "org")
			req.Header.Set("X-Project-Id", "p")
			w := httptest.NewRecorder()
			s.ServeHTTP(w, req)
			var reply struct{ Result map[string]any }
			if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &reply) != nil || len(s.tasks) != 0 {
				t.Fatalf("status %d, tasks %d", w.Code, len(s.tasks))
			}
			got := reply.Result
			if _, err := time.Parse(time.RFC3339Nano, fmt.Sprint(got["estimated_at"])); err != nil {
				t.Fatal(err)
			}
			delete(got, "estimated_at")
			want := map[string]any{"tool": tc.Tool, "basis": tc.Basis, "status": "unknown", "reason": "metering_unavailable", "points": nil,
				"items": []any{map[string]any{"source": tc.Source, "unit": nil, "amount": nil}}}
			if !reflect.DeepEqual(got, want) {
				t.Errorf("unexpected budget for %s: %v", tc.Tool, got)
			}
		})
	}
	if len(covered) != len(specs) {
		t.Fatal("missing operator coverage")
	}
}

func TestMusicBudgetRejectsInvalidSpecifications(t *testing.T) {
	for _, tc := range []struct {
		source string
		args   map[string]any
		field  string
	}{
		{"music3", map[string]any{"max_duration_seconds": 0.5}, "max_duration_seconds"},
		{"music3", map[string]any{"candidate_number": 100.0}, "candidate_number"},
		{"ace-step", map[string]any{"start_seconds": 0.0, "end_seconds": 61.0}, "end_seconds"},
		{"ace-step", map[string]any{"start_seconds": 0.0, "end_seconds": 1.0}, "crossfade_seconds"},
		{"ace-step", map[string]any{"preservation_mode": "x"}, "preservation_mode"},
		{"ace-step", map[string]any{"mode": "duet_vocal"}, "audio_asset_id"},
		{"rvc", map[string]any{"audio_asset_ids": []any{"same", "same"}}, "audio_asset_ids"},
		{"rvc", map[string]any{"epochs": 9.0}, "epochs"},
		{"rvc", map[string]any{"batch_size": 17.0}, "batch_size"},
		{"rvc", map[string]any{"pitch_shift": 25.0}, "pitch_shift"},
		{"rvc", map[string]any{"f0_method": "unknown"}, "f0_method"},
	} {
		if _, field := musicBasis(tc.source, tc.args); field != tc.field {
			t.Errorf("got %q, want %q", field, tc.field)
		}
	}
}

func TestRemovedBudgetFieldsBeforeAdmission(t *testing.T) {
	for _, spec := range []OperatorSpec{Music3Spec(), AceStepSpec(), UVR5Spec(), RVCSpec(), YuE2Spec()} {
		s := NewServer(spec)
		s.IsStopped = func(context.Context) bool { t.Fatal("entered execution gate"); return false }
		for _, field := range []string{"budget_limit", "budget_unit", "budget_per_call", "price_ceiling", "total_budget", "points", "platform_points", "budget", "quote_id", "approval", "approved", "approval_id", "budget_approved"} {
			args := map[string]any{field: nil}
			for _, tc := range []struct {
				path, field string
				body        any
			}{
				{"/api/v1/tasks", field, args},
				{"/api/v1/tasks", "params." + field, map[string]any{"params": args}},
				{"/mcp", field, map[string]any{"id": 1, "jsonrpc": "2.0", "method": "tools/call", "params": map[string]any{"name": spec.Tool.Name, "arguments": args}}},
			} {
				raw, _ := json.Marshal(tc.body)
				r := httptest.NewRequest("POST", tc.path, bytes.NewReader(raw))
				r.Header.Set("X-User-Id", "user")
				r.Header.Set("X-Organization-Id", "org")
				w := httptest.NewRecorder()
				s.ServeHTTP(w, r)
				if w.Code != 400 || !strings.Contains(w.Body.String(), "unsupported_parameter") || !strings.Contains(w.Body.String(), `"field":"`+tc.field+`"`) || len(s.tasks) != 0 {
					t.Fatal(spec.AppID, tc.field, w.Code, w.Body.String())
				}
			}
		}
	}
}
