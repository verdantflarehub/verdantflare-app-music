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

func rejectControls(w http.ResponseWriter, id any, args map[string]any) bool {
	for _, key := range []string{"budget_limit", "budget_unit", "budget_per_call", "price_ceiling", "total_budget", "points", "platform_points"} {
		if _, ok := args[key]; ok {
			writeBudgetResult(w, 400, id, map[string]any{"code": "unsupported_parameter", "field": key, "message": "Remove this field and query the operator budget tool."}, true)
			return true
		}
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
	basis := map[string]any{"count": 1}
	source, _, _ := strings.Cut(spec.Name, ".")
	var unit any

	if unsupportedMedia(args) {
		invalid("arguments.media")
		return
	}
	if source == "acestep" {
		source = "ace-step"
	}
	for _, k := range []string{"max_duration_seconds", "epochs", "batch_size", "candidate_number"} {
		if n, ok := args[k].(float64); ok {
			if n <= 0 || k == "max_duration_seconds" && source == "music3" && n > 300 {
				invalid("arguments." + k)
				return
			}
			basis[k] = n
		}
	}
	if end, ok := args["end_seconds"].(float64); ok {
		start, _ := args["start_seconds"].(float64)
		if start < 0 || end <= start {
			invalid("arguments.end_seconds")
			return
		}
		basis["duration_seconds"] = end - start
	}
	if ids, ok := args["audio_asset_ids"].([]any); ok {
		basis["input_count"] = len(ids)
	}
	if action, ok := args["action"].(string); ok {
		basis["action"] = action
	}

	writeBudgetResult(w, 200, id, map[string]any{"tool": spec.Name, "estimated_at": time.Now().UTC().Format(time.RFC3339Nano), "basis": basis,
		"status": "unknown", "items": []map[string]any{{"source": source, "unit": unit, "amount": nil}}, "reason": "rate_unknown", "points": nil}, false)
}
