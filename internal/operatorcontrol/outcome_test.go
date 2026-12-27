package operatorcontrol

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"
)

type outcomeStore struct {
	TaskStore
	saved  TaskRecord
	cancel context.CancelFunc
	fail   bool
	writes int
	t      *testing.T
}

func (s *outcomeStore) CreateOrReplay(_ context.Context, build func(int64) TaskRecord, _, _, _, _ string) (TaskRecord, bool, error) {
	if s.saved.TaskID != "" {
		return s.saved, true, nil
	}
	s.saved = build(1)
	s.cancel()
	return s.saved, false, nil
}

func (s *outcomeStore) Update(ctx context.Context, rec TaskRecord) error {
	s.writes++
	if _, ok := ctx.Deadline(); !ok || ctx.Err() != nil {
		s.t.Fatal("missing independent write deadline")
	}
	if s.fail {
		return errors.New("private storage error")
	}
	s.saved = rec
	return nil
}

func TestOutcomeAfterCancellation(t *testing.T) {
	for _, fail := range []bool{false, true} {
		ctx, cancel := context.WithCancel(context.Background())
		store := &outcomeStore{cancel: cancel, fail: fail, t: t}
		server := NewServer(RVCSpec())
		server.Store = store

		submit := func(c context.Context, user string) (TaskRecord, bool, error) {
			return server.submitTask(c, "mcp", user, "org", "project", "original-key", map[string]any{})
		}
		rec, replayed, err := submit(ctx, "owner")
		cancel()
		if replayed || rec.TaskID == "" || rec.TaskID != store.saved.TaskID || store.writes != 1 {
			t.Fatal("lost original receipt")
		}
		if fail {
			if err != errTaskWrite || rec.Status != "" || rec.Result != nil {
				t.Fatal("acknowledged missing write")
			}
		} else if err != nil || rec.Status != "succeeded" {
			t.Fatal(err, rec.Status)
		}
		retry, replayed, err := submit(context.Background(), "owner")
		if err != nil || !replayed || retry.TaskID != rec.TaskID || retry.Status != store.saved.Status || store.writes != 1 {
			t.Fatal("replayed execution")
		}
		other, _, err := submit(context.Background(), "other")
		if !errors.Is(err, ErrIdempotencyConflict) || other.TaskID != "" || store.writes != 1 {
			t.Fatal("wrong owner")
		}
	}
}

func TestMusic3RunningWriteFailureStopsDispatch(t *testing.T) {
	t.Setenv("MUSIC3_HANDOFF_DIR", t.TempDir())
	t.Setenv("MUSIC3_CHENGDU_BRIDGE_URL", "")
	engine := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodGet || r.URL.Path != "/health" {
			t.Error("unexpected dispatch")
		}
		w.Write([]byte("{}"))
	}))
	defer engine.Close()
	store := &outcomeStore{cancel: func() {}, fail: true, t: t}
	server := NewServer(Music3Spec())
	server.Store = store
	server.Music3Exec = &Music3Executor{EngineURL: engine.URL}
	submit := func() (TaskRecord, bool, error) {
		return server.submitTask(context.Background(), "mcp", "owner", "org", "project", "original-key", map[string]any{})
	}
	rec, replay, err := submit()
	if replay || err != errTaskWrite || store.writes != 2 || rec.TaskID == "" || rec.Result != nil || rec.Status != "" {
		t.Fatal("expected original task ID only", err, store.writes)
	}
	again, replay, err := submit()
	if !replay || err != nil || again.TaskID != rec.TaskID || again.Status != "queued" || store.writes != 2 {
		t.Fatal("replayed original dispatch")
	}
}
