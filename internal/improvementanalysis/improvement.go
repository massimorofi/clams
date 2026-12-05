package improvementanalysis

import (
	"crypto/sha1"
	"encoding/hex"
	"strings"
	"time"
)

// Queue statuses, mirroring improvement_proposals.status as defined by
// migrations/024_improvement_proposals.sql. The pipeline is one-way:
// pending -> accepted -> filed, with pending -> refused as the dead end.
// A consolidated record is written back as StatusPending so it enters that
// pipeline exactly like a raw proposal.
const (
	StatusPending  = "pending"
	StatusAccepted = "accepted"
	StatusFiled    = "filed"
	StatusRefused  = "refused"
)

// Source is recorded on improvements this service writes when the incoming
// record does not name its own origin.
const Source = "improvement-analysis"

// Improvement is one collected self-improvement, and after a pass over the
// queue, one entry of the compacted list.
//
// SourceIDs is the lineage of a consolidated record: the identifiers of every
// improvement folded into this one, in scan order and including the record's
// own identifier. It is empty for an improvement that passed through untouched,
// which is what makes "was this merged, and from what?" answerable without
// re-running the analysis.
//
// The JSON tags define the wire shape of the HTTP analysis endpoint
// (see [AnalyzeHandler]): snake_case, matching the queue columns and the
// payload the improvements UI renders after a compaction pass.
type Improvement struct {
	// ID identifies the collected improvement. When empty, Fingerprint is used
	// in the lineage so every merged source is still nameable.
	ID string `json:"id,omitempty"`
	// WorkflowID is the workflow that produced the improvement, when known.
	WorkflowID string `json:"workflow_id,omitempty"`
	// Source names the feed the improvement came from, e.g. "workflow-postmortem".
	Source string `json:"source,omitempty"`
	// Target is the codebase that should change: "clams" or "claudio".
	Target string `json:"target"`
	// Kind is "enhancement" or "bugfix".
	Kind   string `json:"kind,omitempty"`
	Title  string `json:"title"`
	Detail string `json:"detail,omitempty"`
	// Status is the queue state; empty means StatusPending.
	Status   string `json:"status,omitempty"`
	IssueURL string `json:"issue_url,omitempty"`
	// CreatedAt orders the queue. Zero means "now" when the record is stored.
	CreatedAt time.Time `json:"created_at,omitempty"`
	// SourceIDs is the merge lineage described above.
	SourceIDs []string `json:"source_ids,omitempty"`
	// Evidence carries the per-source detail behind the lineage and is stored
	// as the queue's evidence_json.
	Evidence []EvidenceEntry `json:"evidence,omitempty"`
}

// EvidenceEntry is one lineage record inside evidence_json. The queue has
// always stored evidence as a JSON array of objects (see the analyzer's
// _insert), so the lineage travels in the column the schema already has.
type EvidenceEntry struct {
	SourceID   string `json:"source_id,omitempty"`
	Title      string `json:"title,omitempty"`
	Source     string `json:"source,omitempty"`
	WorkflowID string `json:"workflow_id,omitempty"`
	Detail     string `json:"detail,omitempty"`
	// Merged marks an entry absorbed by a related merge rather than a duplicate.
	Merged bool `json:"merged,omitempty"`
}

// Key is the dedupe identity of an improvement: target plus normalized title.
// It matches the UNIQUE(target, title) guard of the queue and the
// (target, normalised title) key the Python analyzer dedupes on.
func (imp Improvement) Key() string {
	return strings.ToLower(strings.TrimSpace(imp.Target)) + "|" + NormalizeText(imp.Title)
}

// Body is the normalized text compared for similarity: title and detail
// folded into one comparable string.
func (imp Improvement) Body() string {
	return NormalizeText(imp.Title + " " + imp.Detail)
}

// Fingerprint is the stable identity of an improvement, sha1 over the dedupe
// key. It mirrors fingerprint_for() in clams.improvements.analyzer so both
// sides agree on one observation, one row. sha1 is used as a content label,
// never as a security primitive.
func (imp Improvement) Fingerprint() string {
	sum := sha1.Sum([]byte(imp.Key()))
	return hex.EncodeToString(sum[:])
}

// ResolvedID is the identifier used in lineage: the record's own ID when it
// has one, its fingerprint otherwise.
func (imp Improvement) ResolvedID() string {
	if id := strings.TrimSpace(imp.ID); id != "" {
		return id
	}
	return imp.Fingerprint()
}

// IsTerminal reports whether the improvement is out of the compaction scope:
// a filed proposal already has its issue, a refused one was rejected on
// purpose, and neither should be rewritten by an analysis pass.
func (imp Improvement) IsTerminal() bool {
	switch strings.ToLower(strings.TrimSpace(imp.Status)) {
	case StatusFiled, StatusRefused:
		return true
	default:
		return false
	}
}

// IsPending reports whether the improvement is awaiting triage.
func (imp Improvement) IsPending() bool {
	status := strings.ToLower(strings.TrimSpace(imp.Status))
	return status == "" || status == StatusPending
}

// Copy returns a deep copy so a caller's slice and a stored record never share
// lineage backing arrays.
func (imp Improvement) Copy() Improvement {
	out := imp
	out.SourceIDs = append([]string(nil), imp.SourceIDs...)
	if imp.Evidence != nil {
		out.Evidence = make([]EvidenceEntry, len(imp.Evidence))
		copy(out.Evidence, imp.Evidence)
	}
	return out
}

// normalized returns the record with its derived defaults applied: a status, a
// source, a created_at and a lineage that always names the record itself.
func (imp Improvement) normalized(now time.Time) Improvement {
	out := imp.Copy()
	if strings.TrimSpace(out.Status) == "" {
		out.Status = StatusPending
	}
	if strings.TrimSpace(out.Source) == "" {
		out.Source = Source
	}
	if out.CreatedAt.IsZero() {
		out.CreatedAt = now
	}
	return out
}
