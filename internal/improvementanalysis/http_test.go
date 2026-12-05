package improvementanalysis

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// seedAnalyzeQueue fills a store with the fixture queue the endpoint test
// runs over: a duplicate pair, a related pair and one unrelated improvement,
// five records that must come back as three.
func seedAnalyzeQueue(t *testing.T) *MemoryStore {
	t.Helper()
	store := NewMemoryStore()
	for _, imp := range []Improvement{
		improvement("IMP-200", "clams", "bugfix", dupTitleA, dupDetailA),
		improvement("IMP-201", "clams", "bugfix", dupTitleA2, dupDetailA),
		improvement("IMP-202", "clams", "enhancement", healthTitleA, healthDetail),
		improvement("IMP-203", "clams", "enhancement", healthTitleB, healthDetailB),
		improvement("IMP-204", "clams", "enhancement", unrelatedTitle, unrelatedDetail),
	} {
		if err := store.Save(context.Background(), imp); err != nil {
			t.Fatalf("seed %s: %v", imp.ID, err)
		}
	}
	return store
}

func postAnalyze(t *testing.T, handler http.Handler, body string) *httptest.ResponseRecorder {
	t.Helper()
	var reader *bytes.Reader
	if body == "" {
		reader = bytes.NewReader(nil)
	} else {
		reader = bytes.NewReader([]byte(body))
	}
	req := httptest.NewRequest(http.MethodPost, AnalyzePath, reader)
	if body != "" {
		req.Header.Set("Content-Type", "application/json")
	}
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	return rec
}

func decodeAnalyze(t *testing.T, rec *httptest.ResponseRecorder) AnalyzeResponse {
	t.Helper()
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body: %s", rec.Code, rec.Body.String())
	}
	if ct := rec.Header().Get("Content-Type"); !strings.HasPrefix(ct, "application/json") {
		t.Errorf("content type = %q, want application/json", ct)
	}
	var payload AnalyzeResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatalf("decode response: %v; body: %s", err, rec.Body.String())
	}
	return payload
}

// entryNaming returns the single consolidated entry whose lineage names every
// given source (or, for a pass-through record, whose own ID matches).
func entryNaming(t *testing.T, entries []Improvement, ids ...string) Improvement {
	t.Helper()
	var found *Improvement
	for i := range entries {
		present := map[string]bool{}
		for _, id := range entries[i].SourceIDs {
			present[id] = true
		}
		present[entries[i].ID] = true
		matches := true
		for _, id := range ids {
			if !present[id] {
				matches = false
				break
			}
		}
		if matches {
			if found != nil {
				t.Fatalf("more than one entry names %v: %+v", ids, entries)
			}
			entry := entries[i]
			found = &entry
		}
	}
	if found == nil {
		t.Fatalf("no entry names %v: %+v", ids, entries)
	}
	return *found
}

// TestAnalyzeEndpointReturnsConsolidatedList is the acceptance proof for the
// HTTP surface: with duplicate and related improvements seeded in the queue,
// POST improvements/analyze answers with the compacted list — the duplicate
// pair collapsed into one entry naming both sources, the related pair merged
// into one larger improvement with its lineage, the unrelated record passed
// through untouched.
func TestAnalyzeEndpointReturnsConsolidatedList(t *testing.T) {
	store := seedAnalyzeQueue(t)
	handler := AnalyzeHandler(store)

	rec := postAnalyze(t, handler, "")
	payload := decodeAnalyze(t, rec)

	if len(payload.Improvements) != 3 {
		t.Fatalf("expected the 5-record queue to compact to 3, got %d: %+v",
			len(payload.Improvements), payload.Improvements)
	}
	if payload.Scanned != 5 {
		t.Errorf("scanned = %d, want 5", payload.Scanned)
	}
	if payload.Duplicates != 1 {
		t.Errorf("duplicates = %d, want 1", payload.Duplicates)
	}
	if payload.Merges != 1 {
		t.Errorf("merges = %d, want 1", payload.Merges)
	}

	dup := entryNaming(t, payload.Improvements, "IMP-200", "IMP-201")
	if dup.Title != dupTitleA && dup.Title != dupTitleA2 {
		t.Errorf("duplicate entry title = %q, want one of the pair", dup.Title)
	}
	if dup.Detail != dupDetailA {
		t.Errorf("duplicate collapse must keep the body, got %q", dup.Detail)
	}

	merged := entryNaming(t, payload.Improvements, "IMP-202", "IMP-203")
	if !strings.Contains(merged.Detail, healthDetail) || !strings.Contains(merged.Detail, healthDetailB) {
		t.Errorf("merged entry lost a source detail: %q", merged.Detail)
	}

	single := entryNaming(t, payload.Improvements, "IMP-204")
	if len(single.SourceIDs) != 0 {
		t.Errorf("unrelated record must carry no lineage, got %v", single.SourceIDs)
	}

	// The pass persisted through the store: the consolidated records are
	// queued and the absorbed duplicates are gone, so the listing the UI
	// reads shows exactly the compacted answer.
	if store.Len() != 3 {
		t.Errorf("queue holds %d proposals after compaction, want 3", store.Len())
	}
	if payload.Removed != 2 {
		t.Errorf("removed = %d, want 2 absorbed records", payload.Removed)
	}
}

// TestAnalyzeEndpointGetScansSeededStore proves GET alone triggers a pass over
// the collected queue — the button's simplest invocation needs no payload.
func TestAnalyzeEndpointGetScansSeededStore(t *testing.T) {
	handler := AnalyzeHandler(seedAnalyzeQueue(t))
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, AnalyzePath, nil))

	payload := decodeAnalyze(t, rec)
	if len(payload.Improvements) != 3 {
		t.Fatalf("expected 3 consolidated entries, got %d", len(payload.Improvements))
	}
}

// TestAnalyzeEndpointCompactsPostedImprovements proves posted records are
// compacted instead of the stored queue, and that the JSON wire shape
// round-trips the lineage the UI renders.
func TestAnalyzeEndpointCompactsPostedImprovements(t *testing.T) {
	body, err := json.Marshal(map[string][]Improvement{"improvements": {
		improvement("IMP-300", "clams", "bugfix", dupTitleA, dupDetailA),
		improvement("IMP-301", "clams", "bugfix", dupTitleA2, dupDetailA),
		improvement("IMP-302", "clams", "enhancement", healthTitleA, healthDetail),
		improvement("IMP-303", "clams", "enhancement", healthTitleB, healthDetailB),
	}})
	if err != nil {
		t.Fatalf("encode request: %v", err)
	}
	rec := postAnalyze(t, AnalyzeHandler(nil), string(body))
	payload := decodeAnalyze(t, rec)

	if len(payload.Improvements) != 2 {
		t.Fatalf("expected 2 consolidated entries, got %d: %+v", len(payload.Improvements), payload.Improvements)
	}
	assertLineage(t, payload.Improvements[0], "IMP-300", "IMP-301")
	assertLineage(t, payload.Improvements[1], "IMP-302", "IMP-303")
}

// TestAnalyzeEndpointEmptyQueueAnswersEmptyList proves a store with nothing
// pending answers with an empty JSON array, not a null, so the UI list
// rendering never breaks.
func TestAnalyzeEndpointEmptyQueueAnswersEmptyList(t *testing.T) {
	rec := postAnalyze(t, AnalyzeHandler(NewMemoryStore()), "")
	payload := decodeAnalyze(t, rec)
	if payload.Improvements == nil {
		t.Fatal("improvements must decode to an empty array, not null")
	}
	if len(payload.Improvements) != 0 {
		t.Fatalf("expected no improvements, got %+v", payload.Improvements)
	}
}

// TestAnalyzeEndpointRejectsUnsupportedMethod proves the route only answers
// the two verbs the UI uses.
func TestAnalyzeEndpointRejectsUnsupportedMethod(t *testing.T) {
	rec := httptest.NewRecorder()
	AnalyzeHandler(NewMemoryStore()).ServeHTTP(
		rec, httptest.NewRequest(http.MethodDelete, AnalyzePath, nil))
	if rec.Code != http.StatusMethodNotAllowed {
		t.Fatalf("status = %d, want 405", rec.Code)
	}
}

// TestAnalyzeEndpointRejectsInvalidBody proves a malformed payload is a
// client error, not a failed pass.
func TestAnalyzeEndpointRejectsInvalidBody(t *testing.T) {
	rec := postAnalyze(t, AnalyzeHandler(nil), "{not json")
	if rec.Code != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400; body: %s", rec.Code, rec.Body.String())
	}
}

// TestAnalyzeRouteRegistersUnderImprovementsAnalyze proves the mounted route
// path contains improvements/analyze, as the UI fetches it.
func TestAnalyzeRouteRegistersUnderImprovementsAnalyze(t *testing.T) {
	if !strings.Contains(AnalyzePath, "improvements/analyze") {
		t.Fatalf("route path %q must contain improvements/analyze", AnalyzePath)
	}
	mux := http.NewServeMux()
	RegisterAnalyze(mux, seedAnalyzeQueue(t))
	rec := httptest.NewRecorder()
	mux.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, AnalyzePath, nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("mounted route answered %d, want 200", rec.Code)
	}
}
