package improvementanalysis

import (
	"encoding/json"
	"fmt"
	"net/http"
)

// AnalyzePath is the HTTP route that exposes the analysis engine: one request
// runs a compaction pass and returns the consolidated improvements, which the
// improvements UI renders in place of the raw queue so the operator decides,
// per entry, whether to open an issue.
const AnalyzePath = "/api/improvements/analyze"

// AnalyzeResponse is the JSON payload of [AnalyzePath]: the compacted list
// plus the counters of the pass that produced it.
type AnalyzeResponse struct {
	// Improvements is the consolidated list: duplicates collapsed, related
	// improvements merged with their SourceIDs lineage, unrelated records
	// untouched. Never nil, so the UI always receives an array.
	Improvements []Improvement `json:"improvements"`
	Scanned      int           `json:"scanned"`
	Skipped      int           `json:"skipped"`
	Duplicates   int           `json:"duplicates"`
	Merges       int           `json:"merges"`
	Removed      int           `json:"removed"`
	Warnings     []string      `json:"warnings,omitempty"`
}

// AnalyzeHandler serves the analysis engine over HTTP.
//
// GET runs a pass over the store's collected queue. POST may carry an explicit
// {"improvements": [...]} payload to compact — the posted records win over the
// stored queue — and an empty body falls back to the store. With a store
// configured the compacted list is persisted back (and the absorbed members
// deleted), so the consolidated improvements enter the same open-issue
// lifecycle as any other pending proposal.
func AnalyzeHandler(store Store) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		switch r.Method {
		case http.MethodGet, http.MethodPost:
		default:
			w.Header().Set("Allow", "GET, POST")
			http.Error(w, "improvements/analyze: method not allowed", http.StatusMethodNotAllowed)
			return
		}
		records, err := decodeAnalyzeRequest(r)
		if err != nil {
			http.Error(w, "improvements/analyze: "+err.Error(), http.StatusBadRequest)
			return
		}
		var options []Option
		if store != nil {
			options = append(options, WithStore(store))
		}
		result, err := AnalyzeImprovements(r.Context(), records, options...)
		if err != nil {
			http.Error(w, "improvements/analyze: "+err.Error(), http.StatusInternalServerError)
			return
		}
		writeAnalyzeResponse(w, result)
	}
}

// RegisterAnalyze mounts the analysis endpoint on mux at [AnalyzePath].
func RegisterAnalyze(mux *http.ServeMux, store Store) {
	mux.Handle(AnalyzePath, AnalyzeHandler(store))
}

// decodeAnalyzeRequest reads the optional posted improvements from the body.
// A missing or empty body means "scan the store".
func decodeAnalyzeRequest(r *http.Request) ([]Improvement, error) {
	if r.Body == nil || r.ContentLength == 0 {
		return nil, nil
	}
	defer r.Body.Close()
	var payload struct {
		Improvements []Improvement `json:"improvements"`
	}
	if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
		return nil, fmt.Errorf("invalid JSON body: %w", err)
	}
	return payload.Improvements, nil
}

func writeAnalyzeResponse(w http.ResponseWriter, result *Result) {
	improvements := result.Consolidated
	if improvements == nil {
		improvements = []Improvement{}
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_ = json.NewEncoder(w).Encode(AnalyzeResponse{
		Improvements: improvements,
		Scanned:      result.Scanned,
		Skipped:      result.Skipped,
		Duplicates:   result.Duplicates,
		Merges:       result.Merges,
		Removed:      result.Removed,
		Warnings:     result.Warnings,
	})
}
