package operatorcontrol

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
)

var errHandoff = errors.New("music3_handoff_unavailable")

func handoffKey(rec TaskRecord) string {
	request := rec.IdempotencyKey
	if request == "" {
		request = rec.TaskID
	}
	sum := sha256.Sum256([]byte(strings.Join([]string{rec.OrganizationID, rec.UserID, rec.ProjectID, request}, "\x00")))
	return hex.EncodeToString(sum[:])
}

func checkHandoff(rec TaskRecord) error {
	root := os.Getenv("MUSIC3_HANDOFF_DIR")
	if !filepath.IsAbs(root) {
		return errHandoff
	}
	if info, err := os.Stat(root); err != nil || !info.IsDir() {
		return errHandoff
	}
	// A missing task ledger does not authorize overwriting an existing delivery.
	if _, err := os.Lstat(filepath.Join(root, handoffKey(rec))); !os.IsNotExist(err) {
		return errHandoff
	}
	return nil
}

// Publish the pair in one rename. The Music service mounts this volume read-only.
func publishWAV(rec TaskRecord, result map[string]any, wav []byte) error {
	root := os.Getenv("MUSIC3_HANDOFF_DIR")
	if !filepath.IsAbs(root) {
		return errHandoff
	}
	key := handoffKey(rec)
	dir, err := os.MkdirTemp(root, ".pending-")
	if err != nil {
		return errHandoff
	}
	receipt, err := json.Marshal(map[string]any{"scope": key, "task_id": rec.TaskID,
		"audio_bytes": len(wav), "audio_sha256": result["audio_sha256"]})
	if err != nil || os.WriteFile(filepath.Join(dir, "audio.wav"), wav, 0640) != nil ||
		os.WriteFile(filepath.Join(dir, "receipt.json"), receipt, 0640) != nil ||
		os.Chmod(dir, 0750) != nil || os.Rename(dir, filepath.Join(root, key)) != nil {
		return errHandoff
	}
	return nil
}
