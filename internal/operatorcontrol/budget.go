package operatorcontrol

import (
	"math"
	"net/http"
	"strings"
	"time"
)

func writeBudgetResult(w http.ResponseWriter, status int, id any, body map[string]any, failed bool) {
	rpc := map[string]any{"jsonrpc": "2.0", "id": id}
	if failed {
		rpc["error"] = map[string]any{"code": -32602, "message": body["code"], "data": body}
	} else {
		rpc["result"] = body
	}
	writeJSON(w, status, rpc)
}

func budgetSpec(target ToolSpec) ToolSpec {
	prefix, _, _ := strings.Cut(target.Name, ".")
	return ToolSpec{Name: prefix + ".budget", Description: "Estimate native costs without starting a task.", RequiredFields: []string{"tool", "arguments"},
		InputSchema: map[string]any{"type": "object", "additionalProperties": false, "required": []string{"tool", "arguments"},
			"properties": map[string]any{"tool": map[string]any{"type": "string", "enum": []string{target.Name}}, "arguments": map[string]any{"type": "object"}}}}
}

func removedBudgetField[T any](args map[string]T) string {
	for _, key := range []string{"budget_limit", "budget_unit", "budget_per_call", "price_ceiling", "total_budget", "points", "platform_points", "budget", "quote_id", "approval", "approved", "approval_id", "budget_approved"} {
		if _, ok := args[key]; ok {
			return key
		}
	}
	return ""
}

func rejectControls(w http.ResponseWriter, id any, args map[string]any) bool {
	if key := removedBudgetField(args); key != "" {
		writeBudgetResult(w, 400, id, map[string]any{"code": "unsupported_parameter", "field": key, "message": "Remove this field and query the operator budget tool."}, true)
		return true
	}
	return false
}

func validValue(value any, schema map[string]any) bool {
	switch schema["type"] {
	case "string":
		v, ok := value.(string)
		if enum, has := schema["enum"].([]string); has {
			for _, opt := range enum {
				if opt == v {
					return true
				}
			}
			return false
		}
		return ok
	case "integer", "number":
		n, ok := value.(float64)
		if !ok || (schema["type"] == "integer" && math.Trunc(n) != n) {
			return false
		}
		if enum, has := schema["enum"].([]int); has {
			for _, opt := range enum {
				if float64(opt) == n {
					return true
				}
			}
			return false
		}
		return true
	case "boolean":
		_, ok := value.(bool)
		return ok
	case "object":
		_, ok := value.(map[string]any)
		return ok
	case "array":
		values, ok := value.([]any)
		for _, v := range values {
			if !validValue(v, schema["items"].(map[string]any)) {
				return false
			}
		}
		return ok
	}
	return false
}

func (s *Server) quote(w http.ResponseWriter, r *http.Request, id any, env map[string]any) {
	spec := s.Spec.Tool
	if env["tool"] != spec.Name {
		writeBudgetResult(w, 404, id, map[string]any{"code": "tool_not_found"}, true)
		return
	}
	invalid := func(key string) {
		writeBudgetResult(w, 400, id, map[string]any{"code": "invalid_argument", "field": key}, true)
	}
	args, ok := env["arguments"].(map[string]any)
	if !ok || len(env) != 2 {
		invalid("arguments")
		return
	}
	if rejectControls(w, id, args) {
		return
	}
	props := spec.InputSchema["properties"].(map[string]any)
	for _, key := range spec.RequiredFields {
		value := args[key]
		if value == nil {
			invalid("arguments." + key)
			return
		}
		if str, ok := value.(string); ok && strings.TrimSpace(str) == "" {
			invalid("arguments." + key)
			return
		}
	}
	for key, value := range args {
		schema, _ := props[key].(map[string]any)
		if !validValue(value, schema) {
			invalid("arguments." + key)
			return
		}
	}
	project, _ := args["project_id"].(string)
	if hdr := strings.TrimSpace(r.Header.Get("X-Project-Id")); hdr != "" && hdr != project {
		writeBudgetResult(w, 403, id, map[string]any{"code": "PERMISSION_DENIED"}, true)
		return
	}
	// Use only caller-provided specifications. No ledger, media or worker access.
	source, _, _ := strings.Cut(spec.Name, ".")
	if unsupportedMedia(args) {
		invalid("arguments.media")
		return
	}
	if source == "acestep" {
		source = "ace-step"
	}
	basis, field := musicBasis(source, args)
	if field != "" {
		invalid("arguments." + field)
		return
	}

	writeBudgetResult(w, 200, id, map[string]any{"tool": spec.Name, "estimated_at": time.Now().UTC().Format(time.RFC3339Nano), "basis": basis,
		"status": "unknown", "items": []map[string]any{{"source": source, "unit": nil, "amount": nil}}, "reason": "metering_unavailable", "points": nil}, false)
}

func musicBasis(source string, args map[string]any) (map[string]any, string) {
	basis := map[string]any{"count": 1}
	for _, limit := range []struct {
		name     string
		min, max float64
	}{
		{"candidate_number", 1, 99}, {"seed", 0, 2147483647},
		{"epochs", 10, 1000}, {"batch_size", 1, 16}, {"edit_strength", 0, 1},
		{"pitch_shift", -24, 24}, {"index_rate", 0, 1}, {"filter_radius", 0, 7},
		{"rms_mix_rate", 0, 1}, {"protect", 0, 0.5}, {"crossfade_seconds", 0.05, 3},
	} {
		if n, ok := args[limit.name].(float64); ok && (n < limit.min || n > limit.max) {
			return nil, limit.name
		}
	}
	number := func(name string, fallback float64) float64 {
		if n, ok := args[name].(float64); ok {
			return n
		}
		return fallback
	}
	switch source {
	case "music3", "yue2":
		defaultDuration := 200.0
		if source == "yue2" {
			defaultDuration = 60
		}
		duration := number("max_duration_seconds", defaultDuration)
		if duration <= 0 || (source == "music3" && (duration < 1 || duration > 300)) {
			return nil, "max_duration_seconds"
		}
		basis["max_duration_seconds"] = duration
		basis["version_count"] = 1
	case "ace-step":
		mode, _ := args["mode"].(string)
		if mode == "duet_vocal" {
			if _, ok := args["audio_asset_id"].(string); !ok {
				return nil, "audio_asset_id"
			}
			basis["input_count"] = 1
		}
		if v, ok := args["preservation_mode"].(string); ok && v != "conservative" && v != "balanced" && v != "aggressive" {
			return nil, "preservation_mode"
		}
		start, hasStart := args["start_seconds"].(float64)
		end, hasEnd := args["end_seconds"].(float64)
		if mode == "repaint" || hasStart || hasEnd {
			if !hasStart || start < 0 {
				return nil, "start_seconds"
			}
			if !hasEnd || end <= start || end-start > 60 {
				return nil, "end_seconds"
			}
			if 2*number("crossfade_seconds", 1) > end-start {
				return nil, "crossfade_seconds"
			}
			basis["duration_seconds"] = end - start
			basis["segment_count"] = 1
			basis["version_count"] = 1
		}
	case "uvr5":
		basis["input_count"] = 1
	case "rvc":
		if method, ok := args["f0_method"].(string); ok && method != "rmvpe" && method != "harvest" && method != "pm" && method != "crepe" {
			return nil, "f0_method"
		}
		if action, ok := args["action"].(string); ok {
			basis["action"] = action
			if action == "train" {
				basis["epochs"] = number("epochs", 200)
				basis["batch_size"] = number("batch_size", 4)
			}
		}
		if ids, ok := args["audio_asset_ids"].([]any); ok {
			if len(ids) == 0 || len(ids) > 20 {
				return nil, "audio_asset_ids"
			}
			seen := map[string]bool{}
			for _, v := range ids {
				id, ok := v.(string)
				if !ok || seen[id] {
					return nil, "audio_asset_ids"
				}
				seen[id] = true
			}
			basis["input_count"] = len(ids)
		} else if _, ok := args["audio_asset_id"]; ok {
			basis["input_count"] = 1
		}
	}
	return basis, ""
}
